"""Browse folders, choose which ones the library indexes, and name the files that may be opened.

Everything here is read-only on the files. It only reaches inside ``[library] browse`` (by default
the home folder and ``/mnt``), never inside a hidden or excluded folder, and only names files of a
type the library can index, so key stores and configuration files are not offered at all.

The choices are marks on folders, ``include`` or ``exclude``, kept in ``data/library-folders.json``.
A folder is indexed when the nearest mark at or above it says ``include``.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from intake import library
from intake.media import (
    IMAGE_RECEIPT_SUFFIXES,
    PDF_RECEIPT_SUFFIXES,
    VIDEO_RECEIPT_SUFFIXES,
)

PAGE = 100
MARKS = ("include", "exclude", "clear")


class BrowseError(RuntimeError):
    """The path may not be browsed, or does not exist."""


def resolve(cfg: library.LibraryConfig, path: str | Path) -> Path:
    """The real path, if it is inside an allowed location and through no excluded folder."""
    try:
        real = Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise BrowseError("No such file or folder") from exc
    if not any(real.is_relative_to(base.resolve()) for base in cfg.browse):
        raise BrowseError("That location is outside what may be browsed")
    folders = real.parts if real.is_dir() else real.parts[:-1]
    if any(p.startswith(".") or p.lower() in cfg.exclude for p in folders[1:]):
        raise BrowseError("That folder is excluded")
    if real.name.startswith("."):
        raise BrowseError("That file is hidden")
    return real


def type_of(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in IMAGE_RECEIPT_SUFFIXES:
        return "image"
    if suffix in VIDEO_RECEIPT_SUFFIXES:
        return "video"
    if suffix in PDF_RECEIPT_SUFFIXES:
        return "pdf"
    return "text" if suffix in library.TEXT_SUFFIXES else "office"


def resolve_file(cfg: library.LibraryConfig, path: str | Path) -> Path:
    real = resolve(cfg, path)
    if not real.is_file() or not library._supported(real):
        raise BrowseError("That is not a file that can be opened here")
    return real


def listing(cfg: library.LibraryConfig, path: str = "", *, offset: int = 0) -> dict:
    """One folder: its subfolders with their marks, and a page of its files. No path = the roots."""
    if not path:
        bases = [b.resolve() for b in cfg.browse if b.is_dir()]
        return {
            "writable": False,
            "path": "",
            "parent": None,
            "folders": [_folder(cfg, b, str(b)) for b in bases],
            "files": [],
            "total": 0,
            "offset": 0,
            "state": "",
            "mark": "",
        }
    here = resolve(cfg, path)
    if not here.is_dir():
        raise BrowseError("That is not a folder")
    folders, files = [], []
    try:
        entries = sorted(os.scandir(here), key=lambda e: e.name.lower())
    except PermissionError as exc:
        raise BrowseError("No permission to read that folder") from exc
    for entry in entries:
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        child = Path(entry.path)
        if entry.is_dir():
            if entry.name.lower() not in cfg.exclude:
                folders.append(_folder(cfg, child, entry.name))
        elif library._supported(child):
            files.append(child)
    offset = max(0, offset)
    shown = []
    for child in files[offset : offset + PAGE]:
        try:
            stat = child.stat()
        except OSError:
            continue
        shown.append(
            {
                "name": child.name,
                "path": str(child),
                "type": type_of(child),
                "size": stat.st_size,
                "date": datetime.fromtimestamp(stat.st_mtime).date().isoformat(),
            }
        )
    at_base = any(here == b.resolve() for b in cfg.browse)
    from intake import fileops  # noqa: PLC0415

    return {
        "writable": fileops.writable(cfg, here),
        "path": str(here),
        "parent": "" if at_base else str(here.parent),
        "state": library.state_of(cfg.marks, here),
        "mark": cfg.marks.get(str(here), ""),
        "folders": folders,
        "files": shown,
        "total": len(files),
        "offset": offset,
    }


def _folder(cfg: library.LibraryConfig, path: Path, name: str) -> dict:
    return {
        "name": name,
        "path": str(path),
        "mark": cfg.marks.get(str(path), ""),
        "state": library.state_of(cfg.marks, path),
    }


def set_mark(cfg: library.LibraryConfig, path: str, mark: str) -> None:
    """Include, exclude or clear one folder; files no longer selected are forgotten at once."""
    if mark not in MARKS:
        raise BrowseError(f"mark must be one of {', '.join(MARKS)}")
    folder = resolve(cfg, path)
    if not folder.is_dir():
        raise BrowseError("Only folders can be chosen")
    if mark == "include" and any(folder == b.resolve() for b in cfg.browse):
        raise BrowseError("Choose a folder inside it, not a whole top-level location")
    saved = library.load_marks(cfg.marks_path)
    saved[str(folder)] = mark
    if mark == "clear" and str(folder) not in cfg.settings_roots:
        del saved[str(folder)]
    save_marks(cfg, saved)


def save_marks(cfg: library.LibraryConfig, saved: dict[str, str]) -> None:
    cfg.marks_path.parent.mkdir(parents=True, exist_ok=True)
    temp = cfg.marks_path.with_suffix(".tmp")
    temp.write_text(json.dumps(saved, indent=2, sort_keys=True))
    temp.replace(cfg.marks_path)


def forget_unselected(conn: sqlite3.Connection, marks: dict[str, str]) -> int:
    gone = [
        (r["id"],)
        for r in conn.execute("SELECT id, path FROM files")
        if library.state_of(marks, Path(r["path"]).parent) != "include"
    ]
    conn.executemany("DELETE FROM files WHERE id = ?", gone)
    conn.commit()
    return len(gone)
