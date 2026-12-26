"""Change files from the web Files page: upload, new folder, rename, move, trash and restore.

Changes are allowed only inside ``[library] writable`` folders, never under the intake folder (the
pipeline tracks what is there), never through a symlink and never over an existing name. A move
stays on one drive, so it is a single rename that cannot stop half way. Nothing is deleted: a
trashed item moves to ``.intake-trash`` in its writable folder, from where it can be restored.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from intake import browse, library
from intake.browse import BrowseError

TRASH = ".intake-trash"


def _root_of(cfg: library.LibraryConfig, path: Path) -> Path | None:
    for root in cfg.writable:
        if root.is_dir() and path.is_relative_to(root.resolve()):
            return root.resolve()
    return None


def writable(cfg: library.LibraryConfig, folder: Path) -> bool:
    protected = cfg.protected
    if protected is not None and folder.is_relative_to(protected.resolve()):
        return False
    return _root_of(cfg, folder) is not None


def _folder(cfg: library.LibraryConfig, path: str) -> Path:
    folder = browse.resolve(cfg, path)
    if not folder.is_dir():
        raise BrowseError("That is not a folder")
    if not writable(cfg, folder):
        raise BrowseError("Changes are not allowed in that folder")
    return folder


def _item(cfg: library.LibraryConfig, path: str) -> Path:
    """A file or folder that may be renamed, moved or trashed."""
    if Path(path).is_symlink():
        raise BrowseError("Links cannot be changed here")
    item = browse.resolve(cfg, path)
    if not writable(cfg, item.parent) or any(item == r.resolve() for r in cfg.writable):
        raise BrowseError("Changes are not allowed there")
    if item.is_file() and not library._supported(item):
        raise BrowseError("That type of file cannot be changed here")
    if item.is_dir():
        for folder, dirs, _ in os.walk(item):
            if any(os.path.ismount(os.path.join(folder, d)) for d in dirs):
                raise BrowseError("That folder has a drive mounted inside it")
        protected = cfg.protected
        if os.path.ismount(item) or (protected and protected.resolve().is_relative_to(item)):
            raise BrowseError("That folder cannot be changed")
    return item


def _name(cfg: library.LibraryConfig, name: str, *, is_file: bool) -> str:
    if (
        not name
        or name != name.strip()
        or name.startswith(".")
        or "/" in name
        or "\0" in name
        or len(name.encode()) > 240
    ):
        raise BrowseError("That name cannot be used")
    if not is_file and name.lower() in cfg.exclude:
        raise BrowseError("That folder name is reserved")
    if is_file and not library._supported(Path(name)):
        raise BrowseError("Only photos, videos and documents can be kept here")
    return name


def _rename(source: Path, target: Path) -> None:
    if os.path.lexists(target):
        raise BrowseError("Something with that name is already there")
    try:
        os.rename(source, target)
    except OSError as exc:
        raise BrowseError(f"Could not move it: {exc.strerror}") from exc


def _follow(cfg: library.LibraryConfig, old: Path, new: Path) -> None:
    """Keep folder choices and indexed rows with an item that moved, so nothing is re-read."""

    def moved(value: str) -> str:
        path = Path(value)
        return str(new / path.relative_to(old)) if path.is_relative_to(old) else value

    saved = library.load_marks(cfg.marks_path)
    if any(Path(p).is_relative_to(old) for p in saved):
        browse.save_marks(cfg, {moved(p): mark for p, mark in saved.items()})
    marks = {moved(p): mark for p, mark in cfg.marks.items()}
    conn = library.connect(cfg.db_path)
    try:
        for row in conn.execute("SELECT id, path, root FROM files").fetchall():
            path = Path(row["path"])
            if not path.is_relative_to(old):
                continue
            target = Path(moved(row["path"]))
            if library.state_of(marks, target.parent) != "include":
                conn.execute("DELETE FROM files WHERE id = ?", (row["id"],))
                continue
            root = Path(moved(row["root"]))
            if not target.is_relative_to(root):
                root = target.parent
            conn.execute("DELETE FROM files WHERE path = ?", (str(target),))
            conn.execute(
                "UPDATE files SET path = ?, root = ?, filename = ?, topic = ? WHERE id = ?",
                (str(target), str(root), target.name, library.topic_of(target, root), row["id"]),
            )
        conn.commit()
    finally:
        conn.close()


def mkdir(cfg: library.LibraryConfig, parent: str, name: str) -> None:
    target = _folder(cfg, parent) / _name(cfg, name, is_file=False)
    try:
        target.mkdir()
    except OSError as exc:
        raise BrowseError(f"Could not create it: {exc.strerror}") from exc


def rename(cfg: library.LibraryConfig, path: str, name: str) -> None:
    item = _item(cfg, path)
    target = item.with_name(_name(cfg, name, is_file=item.is_file()))
    _rename(item, target)
    _follow(cfg, item, target)


def move(cfg: library.LibraryConfig, path: str, folder: str) -> None:
    item, destination = _item(cfg, path), _folder(cfg, folder)
    if destination.is_relative_to(item):
        raise BrowseError("A folder cannot be moved into itself")
    if item.stat().st_dev != destination.stat().st_dev:
        raise BrowseError("Moving between drives is not supported")
    target = destination / item.name
    _rename(item, target)
    _follow(cfg, item, target)


def put(cfg: library.LibraryConfig, source: str, folder: str, name: str) -> None:
    """Add an uploaded file (*source* is the web server's temporary copy)."""
    destination = _folder(cfg, folder)
    target = destination / _name(cfg, name, is_file=True)
    part = destination / f".upload-{uuid.uuid4().hex}"
    try:
        shutil.copyfile(source, part)
        os.link(part, target)  # fails, rather than overwrites, if the name is taken
    except FileExistsError as exc:
        raise BrowseError("Something with that name is already there") from exc
    except OSError as exc:
        raise BrowseError(f"Could not save it: {exc.strerror}") from exc
    finally:
        part.unlink(missing_ok=True)


def trash(cfg: library.LibraryConfig, path: str) -> None:
    item = _item(cfg, path)
    root = _root_of(cfg, item)
    slot = root / TRASH / uuid.uuid4().hex
    slot.mkdir(parents=True)
    (slot / "meta.json").write_text(
        json.dumps({"from": str(item), "when": datetime.now().isoformat(timespec="seconds")})
    )
    (slot / "item").mkdir()
    try:
        _rename(item, slot / "item" / item.name)
    except BrowseError:
        shutil.rmtree(slot)  # only our own empty slot
        raise
    conn = library.connect(cfg.db_path)
    try:
        gone = [
            (r["id"],)
            for r in conn.execute("SELECT id, path FROM files")
            if Path(r["path"]).is_relative_to(item)
        ]
        conn.executemany("DELETE FROM files WHERE id = ?", gone)
        conn.commit()
    finally:
        conn.close()


def _slots(cfg: library.LibraryConfig):
    for root in cfg.writable:
        for slot in sorted((root / TRASH).glob("*")):
            try:
                meta = json.loads((slot / "meta.json").read_text())
                held = next((slot / "item").iterdir())
            except (OSError, ValueError, StopIteration):
                continue
            yield slot, meta, held


def trashed(cfg: library.LibraryConfig) -> list[dict]:
    items = [
        {"id": slot.name, "from": meta["from"], "when": meta["when"], "folder": held.is_dir()}
        for slot, meta, held in _slots(cfg)
    ]
    return sorted(items, key=lambda i: i["when"], reverse=True)


def restore(cfg: library.LibraryConfig, ident: str) -> None:
    for slot, meta, held in _slots(cfg):
        if slot.name != ident:
            continue
        target = Path(meta["from"])
        folder = _folder(cfg, str(target.parent))
        _rename(held, folder / target.name)
        shutil.rmtree(slot)  # now empty apart from our own note
        return
    raise BrowseError("That is not in the trash")
