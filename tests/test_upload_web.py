"""The /upload page only ever leaves whole files in the inbox, and says what happened."""

from __future__ import annotations

import http.client
import json
import os
import threading
import time
from functools import partial
from http.server import ThreadingHTTPServer
from urllib.parse import quote

import pytest

from intake import cli, upload_web
from intake.inbox_paths import inbox_files
from intake.web import _ReportHandler

PDF = b"%PDF-1.4\n" + b"x" * 5000


@pytest.fixture
def site(tmp_path):
    inbox = tmp_path / "share" / "inbox"
    inbox.mkdir(parents=True)
    app = upload_web.UploadApp(tmp_path / "share", max_bytes=100_000)
    httpd = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(_ReportHandler, directory=str(tmp_path), upload_app=app)
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield app, inbox, f"127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    thread.join(timeout=5)
    httpd.server_close()


def _headers(app, host, **extra):
    return {
        "Origin": f"http://{host}",
        "Cookie": f"{upload_web.CSRF_COOKIE}={app.csrf_token}",
        upload_web.CSRF_HEADER: app.csrf_token,
        **extra,
    }


def _put(site, name, body=PDF, headers=None):
    app, _, host = site
    conn = http.client.HTTPConnection(host, timeout=10)
    conn.request("PUT", f"/upload/file?name={quote(name)}", body, headers or _headers(app, host))
    response = conn.getresponse()
    raw = response.read()
    conn.close()
    return response.status, json.loads(raw) if raw.startswith(b"{") else None


def _everything(inbox):
    return sorted(path.name for path in inbox.iterdir())


def test_page_offers_a_token_and_blocks_other_origins(site):
    app, _, host = site
    conn = http.client.HTTPConnection(host, timeout=10)
    conn.request("GET", "/upload")
    response = conn.getresponse()
    body = response.read().decode()
    assert response.status == 200
    assert app.csrf_token in body and "/_vendor/upload.js" in body
    assert "SameSite=Strict" in response.headers["Set-Cookie"]
    assert "connect-src 'self'" in response.headers["Content-Security-Policy"]
    conn.request("GET", "/_vendor/upload.js")
    assert conn.getresponse().status == 200
    conn.close()


def test_whole_file_is_stored_and_confirmed(site):
    status, reply = _put(site, "receipt.pdf")

    assert status == 201
    assert reply == {"ok": True, "name": "receipt.pdf", "bytes": len(PDF), "already_there": False}
    assert (site[1] / "receipt.pdf").read_bytes() == PDF
    assert _everything(site[1]) == ["receipt.pdf"]
    assert (site[1] / "receipt.pdf").stat().st_mode & 0o660 == 0o660


def test_nothing_is_overwritten_and_a_resend_is_not_duplicated(site):
    other = PDF + b"different"
    _put(site, "image.pdf")

    assert _put(site, "image.pdf", other)[1]["name"] == "image (2).pdf"
    status, reply = _put(site, "image.pdf", other)

    assert (status, reply["name"], reply["already_there"]) == (200, "image (2).pdf", True)
    assert (site[1] / "image.pdf").read_bytes() == PDF
    assert _everything(site[1]) == ["image (2).pdf", "image.pdf"]


def test_cut_off_transfer_leaves_nothing_and_is_never_listed(site):
    app, inbox, host = site
    conn = http.client.HTTPConnection(host, timeout=10)
    conn.putrequest("PUT", "/upload/file?name=cut.pdf", skip_accept_encoding=True)
    for key, value in _headers(app, host, **{"Content-Length": "50000"}).items():
        if key != "Host":
            conn.putheader(key, value)
    conn.endheaders()
    conn.send(PDF)
    deadline = time.time() + 5
    while not _everything(inbox) and time.time() < deadline:
        time.sleep(0.01)
    # Mid-transfer there is only the hidden temp file, which the daemon does not see.
    assert [name.endswith(".part") for name in _everything(inbox)] == [True]
    assert inbox_files(inbox.parent) == []

    conn.sock.shutdown(1)  # stop sending; the reply can still be read
    response = conn.getresponse()

    assert response.status == 400
    assert "cut off" in json.loads(response.read())["error"]
    assert _everything(inbox) == []
    conn.close()


@pytest.mark.parametrize(
    ("name", "body", "status"),
    [
        ("notes.exe", PDF, 415),
        ("empty.pdf", b"", 400),
        ("zeros.jpg", b"\0" * 4000, 422),
        ("big.pdf", PDF * 30, 413),
    ],
)
def test_bad_files_are_refused_and_not_kept(site, name, body, status):
    # An oversize body is not read, so send only its size for that case.
    app, inbox, host = site
    if status == 413:
        result, payload = app.receive(
            f"/upload/file?name={name}",
            None,
            headers=_headers(app, host, Host=host, **{"Content-Length": str(len(body))}),
        )
        reply = json.loads(payload)
    else:
        result, reply = _put(site, name, body)

    assert result == status and reply["ok"] is False and reply["error"]
    assert _everything(inbox) == []


@pytest.mark.parametrize(
    "change",
    [
        {"Origin": "https://evil.example"},
        {"Origin": ""},
        {upload_web.CSRF_HEADER: "wrong"},
        {"Cookie": ""},
    ],
)
def test_forged_requests_are_refused(site, change):
    app, inbox, host = site

    assert _put(site, "a.pdf", headers=_headers(app, host, **change))[0] == 403
    assert _everything(inbox) == []


def test_unknown_host_and_other_paths_are_refused(site):
    app, _, host = site

    assert _put(site, "a.pdf", headers=_headers(app, host, Host="evil.example"))[0] == 403
    conn = http.client.HTTPConnection(host, timeout=10)
    conn.request("PUT", "/intake-report.html", b"x")
    assert conn.getresponse().status == 405
    conn.close()


def test_missing_inbox_is_an_error_and_is_not_created(site):
    _, inbox, _ = site
    inbox.rmdir()

    assert _put(site, "a.pdf")[0] == 503
    assert not inbox.exists()


def test_full_disk_and_write_errors_report_failure(site, monkeypatch):
    monkeypatch.setattr(upload_web.shutil, "disk_usage", lambda _: type("U", (), {"free": 0})())
    assert _put(site, "a.pdf")[0] == 507
    monkeypatch.undo()

    def refuse(*_args, **_kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(upload_web, "publish", refuse)
    assert _put(site, "a.pdf")[0] == 500
    assert _everything(site[1]) == []


def test_publish_without_hard_links_still_never_overwrites(tmp_path, monkeypatch):
    def unsupported(*_args):
        raise OSError("no links here")

    monkeypatch.setattr(upload_web.os, "link", unsupported)
    (tmp_path / "a.pdf").write_bytes(b"old")
    part = tmp_path / ".upload-1.part"
    part.write_bytes(b"new")

    target, already_there = upload_web.publish(part, tmp_path, "a.pdf")

    assert (target.name, already_there) == ("a (2).pdf", False)
    assert (tmp_path / "a.pdf").read_bytes() == b"old"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../etc/x.pdf", "x.pdf"),
        ("C:\\photos\\IMG 1.HEIC", "IMG 1.HEIC"),
        (".hidden.pdf", "hidden.pdf"),
        ('a:b?"\x00.jpg', "a_b__.jpg"),
        ("é" * 200 + ".pdf", "é" * 88 + ".pdf"),
    ],
)
def test_names_are_made_safe(raw, expected):
    assert upload_web.safe_name(raw) == expected


@pytest.mark.parametrize(
    ("suffix", "head", "expected"),
    [
        (".pdf", b"%PDF-1.7", True),
        (".heic", b"\0\0\0\x18ftypheic", True),
        (".jpg", b"\x89PNG\r\n\x1a\n", True),
        (".webp", b"RIFF\0\0\0\0WEBP", True),
        (".mov", b"\0\0\0\x08wide", True),
        (".mp4", b"<html>", False),
        (".pdf", b"<html>", False),
    ],
)
def test_contents_must_fit_the_type(suffix, head, expected):
    assert upload_web.looks_like(suffix, head) is expected


def test_stale_temp_files_are_removed(tmp_path):
    (tmp_path / "inbox").mkdir()
    old = tmp_path / "inbox" / ".upload-old.part"
    new = tmp_path / "inbox" / ".upload-new.part"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    os.utime(old, (0, 0))

    upload_web.UploadApp(tmp_path).page(secure=True)

    assert not old.exists() and new.exists()


def test_upload_folder_setting(tmp_path):
    settings = {"receipt_dir": str(tmp_path)}

    assert cli._web_upload_dir(settings) == tmp_path
    assert cli._web_upload_dir({**settings, "web": {"uploads": False}}) is None
    assert cli._web_upload_dir({}) is None
