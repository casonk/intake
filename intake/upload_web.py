"""Upload page, served by ``intake serve`` under ``/upload``, that puts whole files into the inbox.

One ``PUT`` per file carries the raw bytes. They are written to a hidden ``.part`` file in the inbox,
which the inbox watcher ignores, and only a complete, plausible file is then published under its real
name. A transfer that breaks leaves nothing behind, and an existing file is never overwritten.

Every upload needs a per-process CSRF token (``SameSite=Strict`` cookie *and* request header) plus an
``Origin`` that matches the ``Host``; the server's Host-header guard applies first.
"""

from __future__ import annotations

import contextlib
import filecmp
import hmac
import html
import json
import os
import re
import secrets
import shutil
import time
import unicodedata
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import BinaryIO
from urllib.parse import parse_qs, urlsplit

from intake.extractor_service import DEFAULT_MAX_BYTES
from intake.inbox_paths import INBOX_DIRNAME
from intake.media import (
    IMAGE_RECEIPT_SUFFIXES,
    SUPPORTED_RECEIPT_SUFFIXES,
    VIDEO_RECEIPT_SUFFIXES,
    receipt_suffix,
)

CSRF_COOKIE = "intake_upload_csrf"
CSRF_HEADER = "X-Intake-CSRF"
CSP = (
    "default-src 'none'; style-src 'self' 'unsafe-inline'; script-src 'self'; "
    "connect-src 'self'; img-src 'self' data:; form-action 'none'; "
    "frame-ancestors 'none'; base-uri 'none'"
)
PART_PREFIX = ".upload-"
PART_SUFFIX = ".part"
STALE_PART_SECONDS = 24 * 60 * 60
# A transfer that sends nothing for this long is abandoned.
IDLE_TIMEOUT_SECONDS = 120.0
FREE_SPACE_MARGIN = 256 * 1024 * 1024
MAX_NAME_BYTES = 180
_CHUNK = 1024 * 1024
_IMAGE_MAGIC = (
    b"\xff\xd8\xff",
    b"\x89PNG\r\n\x1a\n",
    b"GIF87a",
    b"GIF89a",
    b"II*\x00",
    b"MM\x00*",
    b"BM",
)
_ISO_BOXES = (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot")


class UploadError(Exception):
    """A refused or failed upload; the message is shown to the person uploading."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def safe_name(raw: str) -> str:
    """Reduce a client's file name to one plain, visible path component of a supported type."""
    name = unicodedata.normalize("NFC", raw).replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if unicodedata.category(c)[0] != "C")
    name = re.sub(r'[<>:"|?*]', "_", name).strip().lstrip(". ")
    suffix = Path(name).suffix
    if suffix.lower() not in SUPPORTED_RECEIPT_SUFFIXES:
        raise UploadError(415, "This file type is not supported.")
    stem = name[: -len(suffix)]
    while len((stem + suffix).encode("utf-8")) > MAX_NAME_BYTES:
        stem = stem[:-1]
    return (stem.strip() or "upload") + suffix


def looks_like(suffix: str, head: bytes) -> bool:
    """Whether the first bytes fit the kind of file the name claims (not a full decode)."""
    if suffix == ".pdf":
        return b"%PDF-" in head[:1024]
    if suffix in VIDEO_RECEIPT_SUFFIXES:
        return head[4:8] in _ISO_BOXES
    if suffix in IMAGE_RECEIPT_SUFFIXES:
        # Phones sometimes name one image format as another, so any image type passes.
        webp = head[:4] == b"RIFF" and head[8:12] == b"WEBP"
        return head.startswith(_IMAGE_MAGIC) or webp or head[4:8] == b"ftyp"
    return False


def _candidates(folder: Path, name: str):
    suffix = Path(name).suffix
    stem = name[: -len(suffix)]
    yield folder / name
    for number in range(2, 1000):
        yield folder / f"{stem} ({number}){suffix}"


def publish(part: Path, folder: Path, name: str) -> tuple[Path, bool]:
    """Give *part* a free name in *folder*. Return ``(path, already_there)``; never overwrite."""
    for target in _candidates(folder, name):
        try:
            os.link(part, target)  # atomic, and fails rather than replace an existing file
        except FileExistsError:
            # The same file sent again (say, after the reply was lost) is not stored twice.
            with contextlib.suppress(OSError):
                if filecmp.cmp(part, target, shallow=False):
                    part.unlink()
                    return target, True
            continue
        except OSError:
            # A filesystem without hard links.
            if target.exists():
                continue
            os.rename(part, target)
            return target, False
        part.unlink()
        return target, False
    raise UploadError(409, "Too many files already have this name.")


class UploadApp:
    """Routes ``/upload`` requests into ``<receipt_dir>/inbox``."""

    def __init__(self, receipt_dir: Path | str, *, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        self.inbox = Path(receipt_dir) / INBOX_DIRNAME
        self.max_bytes = max_bytes
        self.csrf_token = secrets.token_urlsafe(32)

    # -- page ----------------------------------------------------------------------------

    def page(self, *, secure: bool) -> tuple[bytes, dict[str, str]]:
        self._remove_stale_parts()
        accept = ",".join(sorted(SUPPORTED_RECEIPT_SUFFIXES))
        warning = (
            ""
            if self.inbox.is_dir()
            else '<p class="card bad">The inbox folder is not available. Uploads will fail.</p>'
        )
        body = (
            "<!doctype html><html lang=en><head><meta charset=utf-8>"
            '<meta name=viewport content="width=device-width,initial-scale=1">'
            "<title>Upload · Intake</title>"
            '<link rel=stylesheet href="/_portfolio/theme.css">'
            f"<style>{_STYLE}</style>"
            '<script src="/_portfolio/chrome.js" defer></script>'
            '<script src="/_vendor/upload.js" defer></script></head><body><main>'
            '<p><a href="/intake-report.html">&larr; Intake</a></p><h1>Upload to the inbox</h1>'
            f"{warning}"
            f'<label class="pick">Choose files<input id="files" type="file" multiple '
            f'accept="{html.escape(accept)}" data-token="{self.csrf_token}" '
            f'data-max="{self.max_bytes}"></label>'
            '<p id="summary" class="summary" role="status" aria-live="polite"></p>'
            '<ul id="list"></ul>'
            f'<p class="muted">Up to {self.max_bytes // (1024 * 1024)} MiB per file. '
            "Keep this page open until every file says Received.</p>"
            "<noscript><p>This page needs JavaScript.</p></noscript></main></body></html>"
        )
        cookie = f"{CSRF_COOKIE}={self.csrf_token}; Path=/upload; HttpOnly; SameSite=Strict"
        return body.encode("utf-8"), {
            "Content-Security-Policy": CSP,
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Set-Cookie": cookie + ("; Secure" if secure else ""),
        }

    def _remove_stale_parts(self) -> None:
        """Drop temp files left by a server that was killed mid-upload."""
        with contextlib.suppress(OSError):
            for part in self.inbox.glob(f"{PART_PREFIX}*{PART_SUFFIX}"):
                if time.time() - part.stat().st_mtime > STALE_PART_SECONDS:
                    part.unlink()

    # -- upload --------------------------------------------------------------------------

    def receive(self, raw_path: str, stream: BinaryIO, *, headers) -> tuple[int, bytes]:
        """Store one uploaded file. Return ``(status, JSON body)``."""
        try:
            payload = self._receive(raw_path, stream, headers)
            status = 200 if payload["already_there"] else 201
        except UploadError as exc:
            payload, status = {"ok": False, "error": str(exc)}, exc.status
        return status, json.dumps(payload).encode("utf-8") + b"\n"

    def _check_request(self, headers) -> None:
        origin = headers.get("Origin") or ""
        if not origin or urlsplit(origin).netloc != (headers.get("Host") or ""):
            raise UploadError(403, "Cross-origin request refused.")
        jar = SimpleCookie()
        try:
            jar.load(headers.get("Cookie", ""))
        except CookieError:
            raise UploadError(403, "Bad cookie.") from None
        cookie_token = jar[CSRF_COOKIE].value if CSRF_COOKIE in jar else ""
        for candidate in (cookie_token, headers.get(CSRF_HEADER) or ""):
            if not hmac.compare_digest(candidate.encode(), self.csrf_token.encode()):
                raise UploadError(403, "This page is out of date. Reload it and try again.")

    def _receive(self, raw_path: str, stream: BinaryIO, headers) -> dict:
        self._check_request(headers)
        name = safe_name((parse_qs(urlsplit(raw_path).query).get("name") or [""])[0])
        try:
            length = int(headers.get("Content-Length") or "")
        except ValueError:
            raise UploadError(411, "The upload did not say how large it is.") from None
        if length <= 0:
            raise UploadError(400, "The file is empty. If it is in iCloud, download it first.")
        if length > self.max_bytes:
            raise UploadError(413, "The file is too large.")
        # Never create the inbox: a missing one usually means the share is not mounted.
        if not self.inbox.is_dir():
            raise UploadError(503, "The inbox folder is not available. Nothing was saved.")

        part = self.inbox / f"{PART_PREFIX}{secrets.token_hex(8)}{PART_SUFFIX}"
        try:
            if shutil.disk_usage(self.inbox).free < length + FREE_SPACE_MARGIN:
                raise UploadError(507, "The disk is too full. Nothing was saved.")
            head = self._write(part, stream, length)
            if not looks_like(receipt_suffix(name), head):
                raise UploadError(
                    422, "The contents do not match the file type; the file may be damaged."
                )
            target, already_there = publish(part, self.inbox, name)
        except OSError as exc:
            print(f"[upload] failed: {name}: {exc}", flush=True)
            raise UploadError(500, "The server could not save the file.") from None
        finally:
            with contextlib.suppress(OSError):
                part.unlink()
        print(f"[upload] received: {target.name} ({length} bytes)", flush=True)
        return {"ok": True, "name": target.name, "bytes": length, "already_there": already_there}

    @staticmethod
    def _write(part: Path, stream: BinaryIO, length: int) -> bytes:
        """Copy exactly *length* bytes to *part*, flushed to disk. Return the first bytes."""
        head = b""
        remaining = length
        # Group-writable, like files arriving over the share.
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o660)
        with os.fdopen(fd, "wb") as handle:
            with contextlib.suppress(OSError):
                os.fchmod(handle.fileno(), 0o660)
            while remaining:
                try:
                    chunk = stream.read(min(_CHUNK, remaining))
                except OSError:  # includes the idle timeout and a reset connection
                    chunk = b""
                if not chunk:
                    raise UploadError(400, "The transfer was cut off. Nothing was saved.")
                if len(head) < 1024:
                    head += chunk[: 1024 - len(head)]
                handle.write(chunk)
                remaining -= len(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        return head


_STYLE = """
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 var(--font,system-ui,sans-serif)}
main{max-width:70rem;margin:0 auto;padding:16px}
a{color:var(--accent);text-decoration:none}h1{font-size:20px;margin:0 0 12px}
.pick{display:block;padding:18px;text-align:center;border-radius:10px;background:var(--accent);color:var(--accent-ink);font-weight:600;cursor:pointer}
.pick input{position:absolute;opacity:0;width:1px;height:1px}
ul{list-style:none;margin:0;padding:0}
li,.card{padding:10px 12px;margin:0 0 8px;border:1px solid var(--border);border-radius:10px;background:var(--surface)}
.name{display:block;word-break:break-all;font-weight:600}
progress{width:100%}
.summary{font-size:17px;font-weight:600;min-height:1.45em}
.ok .state,.summary.ok{color:var(--ok,#2e9d5b)}.bad,.bad .state,.summary.bad{color:var(--danger,#d64545)}
.muted{color:var(--muted);font-size:13px}
li button{display:block;margin-top:6px;padding:6px 12px;border:1px solid var(--border);border-radius:8px;background:var(--surface2);color:var(--text);font:inherit}
"""
