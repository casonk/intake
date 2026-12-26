"""One whole indexing run (scan, then embed), with a lock and a status file the web page reads."""

from __future__ import annotations

import fcntl
import json
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from intake import library
from intake.semantic import SemanticConfig

EMBED_BATCH = 50  # the vector store is released between batches so searches can get in


def status_path(cfg: library.LibraryConfig) -> Path:
    return cfg.db_path.with_suffix(".status.json")


@contextmanager
def _lock(cfg: library.LibraryConfig):
    """Yield True when this process holds the indexing lock."""
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    with cfg.db_path.with_suffix(".lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def status(cfg: library.LibraryConfig) -> dict:
    try:
        saved = json.loads(status_path(cfg).read_text())
    except (OSError, ValueError):
        saved = {}
    with _lock(cfg) as free:
        running = not free
    if not running and saved.get("phase") in {"reading", "embedding"}:
        saved.update(phase="stopped", message="The last run did not finish; run it again.")
    return {
        "running": running,
        "phase": saved.get("phase", ""),
        "message": saved.get("message", ""),
        "updated": saved.get("updated", ""),
    }


def run(cfg: library.LibraryConfig, vectors: SemanticConfig, *, receipt_root=None) -> bool:
    """Scan and embed everything selected. False when a run is already going."""

    def note(phase: str, message: str) -> None:
        status_path(cfg).write_text(
            json.dumps(
                {
                    "phase": phase,
                    "message": message,
                    "updated": datetime.now().isoformat(timespec="seconds"),
                }
            )
        )

    with _lock(cfg) as free:
        if not free:
            return False
        conn = library.connect(cfg.db_path)
        try:
            note("reading", "Reading files…")
            done = library.scan(
                conn,
                cfg,
                receipt_root=receipt_root,
                progress=lambda n: note("reading", f"Reading files: {n} so far"),
            )
            total = 0
            while True:
                note("embedding", f"Preparing search: {total} file(s)")
                embedded, _ = library.embed_library(conn, vectors, limit=EMBED_BATCH)
                total += embedded
                if embedded < EMBED_BATCH:
                    break
            message = f"{done.read} new or changed, {done.errors} unreadable"
            if done.caption_errors:
                message += f", {done.caption_errors} not described yet"
            note("done", message)
        except Exception as exc:
            note("failed", f"{type(exc).__name__}: {exc}"[:300])
            raise
        finally:
            conn.close()
    return True
