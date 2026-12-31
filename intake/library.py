"""Index photos and documents that intake did not file, so ``intake search`` can find them.

Only folders named in ``[library] roots`` or chosen on the Files page (:mod:`intake.browse`) are walked.  Every file is **read, never moved,
renamed or written**.  Each one is sorted into a kind (photo, screenshot, document, video), a
topic (its folder) and a date, and its text is kept in ``data/library.db``: the text layer or OCR
of a document or picture, and, when ``caption_model`` is set, a local vision model's description of
every picture and of one frame of every video.
The text is then embedded into its own collection of the local vector store.

PDFs and pictures are parsed by :mod:`intake.ocr`, so ``INTAKE_EXTRACTOR=sandbox`` applies here too.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import sqlite3
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from intake import file_links, places, sandbox
from intake.inbox_paths import UNFILED_DIRNAMES
from intake.media import (
    IMAGE_RECEIPT_SUFFIXES,
    VIDEO_RECEIPT_SUFFIXES,
    is_supported_receipt,
)
from intake.ocr import extract_text, read_gps, render_preview_png
from intake.semantic import (
    BATCH,
    SemanticConfig,
    SemanticError,
    _client,
    _ensure_collection,
    _stored,
    chunk_text,
    embed,
    point_id,
    text_hash,
)

COLLECTION = "library"
SOURCE = "files"
MAX_CHUNKS = 40
MAX_TEXT = 100_000  # characters kept per file
MAX_PLAIN_BYTES = 2_000_000  # read from a text file, or one member of an office file
DOCUMENT_TEXT = 200  # a picture with at least this much OCR text is a scanned document
TEXT_SUFFIXES = frozenset({".txt", ".md", ".tex", ".csv", ".html", ".htm"})
OFFICE_MEMBERS = {".docx": "word/document.xml", ".xlsx": "xl/sharedStrings.xml"}
# Never walked, whatever the roots say: key material and code, not things to search by meaning.
ALWAYS_EXCLUDED = frozenset(
    {"key", "keys", "keepass", "luks", "gnupg", "node_modules", "venv", "__pycache__"}
)
DEFAULT_OLLAMA = "http://localhost:11434"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_NAME_DATE = re.compile(r"(?<!\d)((?:19|20)\d\d)[-_]?(0[1-9]|1[0-2])[-_]?([0-2]\d|3[01])(?!\d)")
CAPTION_PROMPT = (
    "Describe this picture for a search index in two to four plain sentences: what it shows, the "
    "setting, notable objects, any readable names or words. Do not guess who people are. "
    "Reply with the description only, with no introduction."
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    root TEXT NOT NULL,
    filename TEXT NOT NULL,
    topic TEXT NOT NULL,
    kind TEXT NOT NULL,
    date TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    caption TEXT NOT NULL DEFAULT '',
    caption_model TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    gps TEXT,                               -- "lat,lon", "" for none, NULL until read
    place TEXT NOT NULL DEFAULT '',
    place_sig TEXT NOT NULL DEFAULT ''      -- which gazetteer named the place
);
"""


class CaptionError(RuntimeError):
    """The local vision model could not describe a picture."""


@dataclass(frozen=True)
class LibraryConfig:
    db_path: Path
    roots: tuple[Path, ...]
    exclude: frozenset[str] = ALWAYS_EXCLUDED
    caption_model: str = ""
    ollama_url: str = DEFAULT_OLLAMA
    links: dict[str, str] = field(default_factory=dict)  # local folder -> File Browser folder
    skip: frozenset[str] = frozenset()  # folders marked "exclude"
    marks: dict[str, str] = field(default_factory=dict)
    marks_path: Path = Path("data/library-folders.json")
    settings_roots: frozenset[str] = frozenset()
    browse: tuple[Path, ...] = ()
    extractor: str = ""  # "sandbox" or "local"; empty leaves INTAKE_EXTRACTOR alone
    writable: tuple[Path, ...] = ()  # where the web Files page may change things
    protected: Path | None = None  # the intake folder, never changed from the page
    filed: Path | None = None  # the intake folder, when its filed photos are indexed too
    places_db: Path | None = None  # the gazetteer built by ``intake library places``
    named_places: tuple[tuple[str, float, float, float], ...] = ()  # [library.my_places]


@dataclass
class ScanResult:
    read: int = 0
    unchanged: int = 0
    removed: int = 0
    errors: int = 0
    caption_errors: int = 0
    missing_roots: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class LibraryHit:
    row_id: int
    score: float
    row: sqlite3.Row


def load_marks(path: Path) -> dict[str, str]:
    try:
        saved = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SemanticError(f"Cannot read the folder choices in {path}: {exc}") from exc
    return {str(k): str(v) for k, v in saved.items()}


def state_of(marks: dict[str, str], folder: Path) -> str:
    """``include`` or ``exclude`` from the nearest mark at or above *folder*; else empty."""
    for candidate in (folder, *folder.parents):
        mark = marks.get(str(candidate))
        if mark in ("include", "exclude"):
            return mark
    return ""


def _named_places(value: object) -> tuple[tuple[str, float, float, float], ...]:
    """``[library.my_places]``: ``"Name" = [latitude, longitude, radius_km]``."""
    if value is None:
        return ()
    try:
        found = tuple(
            (str(name), float(lat), float(lon), float(km)) for name, (lat, lon, km) in value.items()
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise SemanticError(
            '[library.my_places] entries are "Name" = [latitude, longitude, radius_km]'
        ) from exc
    return found


def config_from(settings: dict, default_db: Path) -> LibraryConfig:
    cfg = settings.get("library")
    cfg = cfg if isinstance(cfg, dict) else {}
    url = str(cfg.get("ollama_url") or DEFAULT_OLLAMA).rstrip("/")
    host = urllib.parse.urlparse(url).hostname or ""
    if host not in _LOCAL_HOSTS:
        raise SemanticError(
            f"[library] ollama_url host {host!r} is not local; pictures would leave this machine"
        )
    links = cfg.get("links") if isinstance(cfg.get("links"), dict) else {}
    db_path = Path(str(cfg.get("db_path") or default_db.parent / "library.db"))
    marks_path = db_path.parent / "library-folders.json"
    named = [str(Path(str(r)).expanduser()) for r in cfg.get("roots") or []]
    receipt_dir = str(settings.get("receipt_dir") or "")
    filed = Path(receipt_dir).expanduser() if receipt_dir and cfg.get("filed_media") else None
    marks = dict.fromkeys(named, "include") | load_marks(marks_path)
    if filed:
        marks.setdefault(str(filed), "include")
    browse = cfg.get("browse") or [str(Path.home()), "/mnt"]
    writable = cfg.get("writable")
    if writable is None:
        writable = [str(Path.home() / n) for n in ("Pictures", "Documents", "Downloads")]
    return LibraryConfig(
        db_path=db_path,
        roots=tuple(
            Path(p)
            for p, mark in sorted(marks.items())
            if mark == "include" and state_of(marks, Path(p).parent) != "include"
        ),
        skip=frozenset(p for p, mark in marks.items() if mark == "exclude"),
        marks=marks,
        marks_path=marks_path,
        settings_roots=frozenset(named),
        browse=tuple(Path(str(b)).expanduser() for b in browse),
        extractor=str(cfg.get("extractor") or ""),
        writable=tuple(Path(str(w)).expanduser() for w in writable),
        protected=Path(receipt_dir).expanduser() if receipt_dir else None,
        filed=filed,
        places_db=db_path.parent / "places.db",
        named_places=_named_places(cfg.get("my_places")),
        exclude=ALWAYS_EXCLUDED | {str(x).lower() for x in cfg.get("exclude") or []},
        caption_model=str(cfg.get("caption_model") or ""),
        ollama_url=url,
        links={str(k): str(v) for k, v in links.items()},
    )


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    have = {row["name"] for row in conn.execute("PRAGMA table_info(files)")}
    for column, kind in (
        ("gps", "TEXT"),
        ("place", "TEXT NOT NULL DEFAULT ''"),
        ("place_sig", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in have:
            conn.execute(f"ALTER TABLE files ADD COLUMN {column} {kind}")
    return conn


def _supported(path: Path) -> bool:
    suffix = path.suffix.lower()
    return suffix in TEXT_SUFFIXES or suffix in OFFICE_MEMBERS or is_supported_receipt(path)


def _already_filed(path: Path, receipt_root: Path | None) -> bool:
    """Whether intake already tracks this file (or it is one of intake's own companions)."""
    if path.name.lower().endswith(".ocr.txt") or path.with_suffix(".intake.json").exists():
        return True
    if receipt_root is None or not path.is_relative_to(receipt_root):
        return False
    top = path.relative_to(receipt_root).parts[0]
    # Under the intake folder, text files are filed mail copies; uploads still waiting are not ours.
    return top in UNFILED_DIRNAMES or path.suffix.lower() in TEXT_SUFFIXES


def _filed_media(path: Path, cfg: LibraryConfig) -> bool:
    """A photo or video intake filed, to be searchable by what and where it shows."""
    if cfg.filed is None or not path.is_relative_to(cfg.filed):
        return False
    top = path.relative_to(cfg.filed).parts[0]
    pictured = IMAGE_RECEIPT_SUFFIXES | VIDEO_RECEIPT_SUFFIXES
    return top not in {*UNFILED_DIRNAMES, "email"} and path.suffix.lower() in pictured


def walk(cfg: LibraryConfig, root: Path, receipt_root: Path | None):
    """The indexable files under *root*; symlinks and hidden or excluded folders are skipped."""
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".")
            and d.lower() not in cfg.exclude
            and os.path.join(folder, d) not in cfg.skip
            and Path(folder, d) != cfg.db_path.parent / "thumbs"
        )
        for name in sorted(files):
            path = Path(folder) / name
            if name.startswith(".") or path.is_symlink() or not _supported(path):
                continue
            if _filed_media(path, cfg) or not _already_filed(path, receipt_root):
                yield path


def _plain_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in OFFICE_MEMBERS:
        with zipfile.ZipFile(path) as archive, archive.open(OFFICE_MEMBERS[suffix]) as member:
            raw = member.read(MAX_PLAIN_BYTES).decode("utf-8", "replace")
        raw = raw.replace("</w:p>", "\n").replace("</si>", "\n")
        return html.unescape(re.sub(r"<[^>]*>", "", raw))
    with path.open("rb") as handle:
        raw = handle.read(MAX_PLAIN_BYTES).decode("utf-8", "replace")
    if suffix in {".html", ".htm"}:
        raw = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", raw)
        raw = html.unescape(re.sub(r"<[^>]*>", " ", raw))
    return raw


def describe(path: Path, cfg: LibraryConfig) -> str:
    """What a picture shows, from the local vision model."""
    png = render_preview_png(path)
    request = urllib.request.Request(
        f"{cfg.ollama_url}/api/generate",
        data=json.dumps(
            {
                "model": cfg.caption_model,
                "prompt": CAPTION_PROMPT,
                "images": [base64.b64encode(png).decode()],
                "stream": False,
                "think": False,
                "options": {"temperature": 0, "num_predict": 200},
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=300) as response:  # noqa: S310
            answer = str(json.load(response).get("response", "")).strip()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise CaptionError(str(exc)) from exc
    if not answer:
        raise CaptionError("the model returned nothing")
    return answer


def _exif_date(path: Path) -> str:
    """The day a photo was taken. Skipped in sandbox mode, where this process opens no pictures."""
    if sandbox.enabled():
        return ""
    try:
        from PIL import Image  # noqa: PLC0415

        with Image.open(path) as image:
            exif = image.getexif()
            taken = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)
        return datetime.strptime(str(taken)[:10], "%Y:%m:%d").date().isoformat()
    except Exception:  # noqa: BLE001 - no usable date in the picture
        return ""


def date_of(path: Path, mtime: float) -> str:
    """From the file name, else the camera, else the file's modification time."""
    found = _NAME_DATE.search(path.name)
    if found:
        return "-".join(found.groups())
    if path.suffix.lower() in IMAGE_RECEIPT_SUFFIXES and (taken := _exif_date(path)):
        return taken
    return datetime.fromtimestamp(mtime).date().isoformat()


def kind_of(path: Path, text: str) -> str:
    suffix = path.suffix.lower()
    if suffix in VIDEO_RECEIPT_SUFFIXES:
        return "video"
    if suffix not in IMAGE_RECEIPT_SUFFIXES:
        return "document"
    if "screenshot" in path.name.lower() or "screen shot" in path.name.lower():
        return "screenshot"
    return "document" if len(text.strip()) >= DOCUMENT_TEXT else "photo"


def topic_of(path: Path, root: Path) -> str:
    """The folder a file is in, two levels deep, under the root's own name."""
    return "/".join((root.name, *path.relative_to(root).parts[:-1][:2]))


def _read_text(path: Path) -> str:
    """The text layer or OCR of a file; for a video, OCR of one representative frame."""
    suffix = path.suffix.lower()
    if suffix in TEXT_SUFFIXES or suffix in OFFICE_MEMBERS:
        return _plain_text(path)
    try:
        return extract_text(path)
    except sandbox.SandboxUnavailable:
        raise
    except Exception:
        if suffix in VIDEO_RECEIPT_SUFFIXES:
            return ""  # no readable frame: still found by name and folder
        raise


def _wants_caption(path: Path, cfg: LibraryConfig, row) -> bool:
    """Every picture and video gets a description, including ones full of text."""
    pictured = IMAGE_RECEIPT_SUFFIXES | VIDEO_RECEIPT_SUFFIXES
    if not cfg.caption_model or path.suffix.lower() not in pictured:
        return False
    return row is None or row["caption_model"] != cfg.caption_model


def locate(conn: sqlite3.Connection, cfg: LibraryConfig, progress=None) -> int:
    """Read each picture's position once and name it; returns how many names changed."""
    names = places.Places(cfg.places_db, cfg.named_places) if cfg.places_db else None
    named = 0
    try:
        rows = conn.execute("SELECT id, path, gps, place, place_sig FROM files").fetchall()
        for count, row in enumerate(rows, 1):
            path, gps = Path(row["path"]), row["gps"]
            if path.suffix.lower() not in IMAGE_RECEIPT_SUFFIXES:
                continue
            if gps is None:
                if not path.is_file():
                    continue
                try:
                    found = read_gps(path)
                except sandbox.SandboxUnavailable:
                    break  # transient, or a sandbox from before this: try again next run
                except Exception:  # noqa: BLE001 - no readable position in this picture
                    found = None
                gps = f"{found[0]},{found[1]}" if found else ""
                conn.execute("UPDATE files SET gps = ? WHERE id = ?", (gps, row["id"]))
            if names and names.signature and row["place_sig"] != names.signature:
                place = names.describe(*map(float, gps.split(","))) if gps else ""
                named += place != row["place"]
                conn.execute(
                    "UPDATE files SET place = ?, place_sig = ? WHERE id = ?",
                    (place, names.signature, row["id"]),
                )
            conn.commit()
            if progress:
                progress(count)
    finally:
        if names:
            names.close()
    return named


def scan(
    conn: sqlite3.Connection,
    cfg: LibraryConfig,
    *,
    receipt_root: Path | None = None,
    limit: int | None = None,
    retry_errors: bool = False,
    progress=None,
) -> ScanResult:
    """Read new and changed files; forget files that are gone from a root that is still there."""
    from intake import browse  # noqa: PLC0415

    result = ScanResult()
    if cfg.marks:
        result.removed += browse.forget_unselected(conn, cfg.marks)
    for root in cfg.roots:
        if not root.is_dir() or not any(root.iterdir()):
            result.missing_roots.append(str(root))  # perhaps an unmounted drive: keep its rows
            continue
        seen: set[str] = set()
        for path in walk(cfg, root, receipt_root):
            key = str(path)
            seen.add(key)
            try:
                stat = path.stat()
            except OSError:
                continue
            row = conn.execute("SELECT * FROM files WHERE path = ?", (key,)).fetchone()
            same = bool(row) and (row["size"], row["mtime_ns"]) == (stat.st_size, stat.st_mtime_ns)
            retry = same and retry_errors and row["error"]
            if same and not retry and (row["error"] or not _wants_caption(path, cfg, row)):
                result.unchanged += 1
                continue
            if limit is not None and result.read >= limit:
                continue
            text = caption = model = error = ""
            try:
                text = _read_text(path)[:MAX_TEXT]
                kind = kind_of(path, text)
                if _wants_caption(path, cfg, None):
                    try:
                        caption, model = describe(path, cfg), cfg.caption_model
                    except CaptionError:
                        result.caption_errors += 1  # left unmarked, so the next run tries again
            except sandbox.SandboxUnavailable:
                raise  # transient: record nothing
            except Exception as exc:  # noqa: BLE001 - one bad file must not stop the run
                kind, error = kind_of(path, ""), f"{type(exc).__name__}: {exc}"[:300]
                result.errors += 1
            conn.execute(
                "INSERT INTO files (path, root, filename, topic, kind, date, size, mtime_ns, text,"
                " caption, caption_model, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(path) DO UPDATE SET root=excluded.root, topic=excluded.topic, kind=excluded.kind,"
                " date=excluded.date, size=excluded.size, mtime_ns=excluded.mtime_ns,"
                " text=excluded.text, caption=excluded.caption,"
                " caption_model=excluded.caption_model, error=excluded.error,"
                " gps=NULL, place='', place_sig=''",
                (
                    key,
                    str(root),
                    path.name,
                    topic_of(path, root),
                    kind,
                    date_of(path, stat.st_mtime),
                    stat.st_size,
                    stat.st_mtime_ns,
                    text,
                    caption,
                    model,
                    error,
                ),
            )
            conn.commit()
            result.read += 1
            if progress:
                progress(result.read)
        gone = [
            (r["id"],)
            for r in conn.execute("SELECT id, path FROM files WHERE root = ?", (str(root),))
            if r["path"] not in seen
        ]
        conn.executemany("DELETE FROM files WHERE id = ?", gone)
        conn.commit()
        result.removed += len(gone)
    locate(conn, cfg)
    return result


def summary(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """File counts by topic and kind: how the library is sorted."""
    return conn.execute(
        "SELECT topic, kind, COUNT(*) AS n FROM files GROUP BY topic, kind ORDER BY topic, kind"
    ).fetchall()


def row_text(row) -> tuple[str, str]:
    header = (
        f"{row['kind'].title()}: {row['filename']}\nFolder: {row['topic']}\nDate: {row['date']}"
    )
    if row["place"]:
        header += f"\nPlace: {row['place']}"
    return header, "\n\n".join(p for p in (row["caption"], row["text"].strip()) if p)


def embed_library(
    conn: sqlite3.Connection, cfg: SemanticConfig, *, limit: int | None = None, progress=None
) -> tuple[int, int]:
    """Embed new and changed rows and drop vectors of removed ones: (embedded, vectors removed).

    A file with no text is still embedded by its name, folder and date."""
    from qdrant_client import models  # noqa: PLC0415

    embedded = removed = 0
    client = _client(cfg)
    try:
        stored = _stored(client, COLLECTION, "key")
        seen: set[str] = set()
        for row in conn.execute("SELECT * FROM files").fetchall():
            key = str(row["id"])
            seen.add(key)
            header, body = row_text(row)
            digest = text_hash(f"{header}\0{body}", cfg.model)
            old = stored.get(key)
            if (old and old[0] == digest) or (limit is not None and embedded >= limit):
                continue
            texts = [f"{header}\n\n{c}" for c in chunk_text(body, MAX_CHUNKS)] or [header]
            vectors: list[list[float]] = []
            for start in range(0, len(texts), BATCH):
                vectors += embed(texts[start : start + BATCH], cfg)
            _ensure_collection(client, len(vectors[0]), COLLECTION)
            if old:
                client.delete(COLLECTION, points_selector=models.PointIdsList(points=old[1]))
            client.upsert(
                COLLECTION,
                points=[
                    models.PointStruct(
                        id=point_id(f"file:{key}", n),
                        vector=vector,
                        payload={"key": key, "hash": digest, "chunk": n},
                    )
                    for n, vector in enumerate(vectors)
                ],
            )
            embedded += 1
            if progress:
                progress(embedded)
        stale = [pid for key, (_, ids) in stored.items() if key not in seen for pid in ids]
        if stale:
            client.delete(COLLECTION, points_selector=models.PointIdsList(points=stale))
            removed = len(stale)
    finally:
        client.close()
    return embedded, removed


def _fold(text: str) -> str:
    """Lower case without accents, so "kogen" finds "Kōgen"."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _placed(conn: sqlite3.Connection, query: str) -> list[int]:
    """Files whose place name contains *query* as whole words, newest first."""
    wanted = _fold(query).strip()
    if len(wanted) < 3:
        return []
    pattern = re.compile(rf"(?<!\w){re.escape(wanted)}(?!\w)")
    rows = conn.execute("SELECT id, place FROM files WHERE place != '' ORDER BY date DESC, id")
    return [r["id"] for r in rows if pattern.search(_fold(r["place"]))]


def search_library(
    conn: sqlite3.Connection, cfg: SemanticConfig, query: str, *, limit: int = 10
) -> list[LibraryHit]:
    """Files taken at a place named *query*, then those closest in meaning, one hit per file."""
    if not query.strip():
        return []
    ranked: list[tuple[int, float]] = [(row_id, 1.0) for row_id in _placed(conn, query)]
    client = _client(cfg)
    try:
        if client.collection_exists(COLLECTION):
            points = client.query_points(
                COLLECTION, query=embed([query], cfg)[0], limit=limit * 12
            ).points
            for point in points:
                key = (point.payload or {}).get("key", "")
                if key.isdigit():
                    ranked.append((int(key), float(point.score)))
        elif not ranked:
            if not conn.execute("SELECT 1 FROM files LIMIT 1").fetchone():
                raise SemanticError(
                    "No files indexed yet: choose folders on the Files page, then index them"
                )
            raise SemanticError("Nothing embedded yet: run 'intake library embed' first")
    finally:
        client.close()
    hits: list[LibraryHit] = []
    seen: set[object] = set()
    for row_id, score in ranked:
        row = conn.execute("SELECT * FROM files WHERE id = ?", (row_id,)).fetchone()
        if row is None:
            continue
        copy = (row["filename"], row["size"])  # the same picture filed in two folders
        if copy in seen:
            continue
        seen.add(copy)
        hits.append(LibraryHit(row_id, score, row))
        if len(hits) >= limit:
            break
    return hits


def url_of(row, cfg: LibraryConfig, *, base_url: str | None) -> str:
    """The File Browser link of a file, when its folder is one the share exposes."""
    path = Path(row["path"])
    for local, shared in cfg.links.items():
        if path.is_relative_to(local):
            return (
                file_links.filebrowser_uri(
                    path.relative_to(local), base_url=base_url, root_path=shared
                )
                or ""
            )
    return ""


def show_file(
    conn: sqlite3.Connection, cfg: LibraryConfig, row_id: int, *, base_url: str | None
) -> dict:
    row = conn.execute("SELECT * FROM files WHERE id = ?", (row_id,)).fetchone()
    if row is None:
        raise SemanticError("That file is not in the library")
    meta = [
        [label, str(row[key])]
        for label, key in (
            ("Kind", "kind"),
            ("Folder", "topic"),
            ("Date", "date"),
            ("Place", "place"),
            ("Description", "caption"),
            ("File", "path"),
        )
        if row[key]
    ]
    notes = [f"This file could not be read: {row['error']}"] if row["error"] else []
    from intake import browse  # noqa: PLC0415

    try:
        opened = str(browse.resolve_file(cfg, row["path"]))
    except browse.BrowseError:
        opened = ""
    return {
        "path": opened,
        "file_type": browse.type_of(Path(opened)) if opened else "",
        "source": SOURCE,
        "id": str(row_id),
        "title": row["filename"],
        "meta": meta,
        "text": row["text"],
        "text_origin": "file",
        "translation": "",
        "url": url_of(row, cfg, base_url=base_url),
        "notes": notes,
    }
