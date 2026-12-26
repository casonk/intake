"""Small cached JPEG previews of photos and videos for the web pages.

The original is rendered by :func:`intake.ocr.render_preview_png`, so in sandbox mode this process
never parses the file itself; it only shrinks the PNG that comes back.
"""

from __future__ import annotations

import hashlib
import io
import uuid
from pathlib import Path

from intake import browse, library
from intake.ocr import render_preview_png

SIDE = 360


def thumbnail(cfg: library.LibraryConfig, path: str) -> Path:
    """The cached preview of a picture or video, made on first use."""
    from PIL import Image

    source = browse.resolve_file(cfg, path)
    if browse.type_of(source) not in ("image", "video"):
        raise browse.BrowseError("That file has no preview")
    stat = source.stat()
    key = hashlib.sha256(f"{source}\0{stat.st_mtime_ns}\0{stat.st_size}".encode()).hexdigest()[:32]
    cached = cfg.db_path.parent / "thumbs" / f"{key}.jpg"
    if cached.exists():
        return cached
    try:
        with Image.open(io.BytesIO(render_preview_png(source)), formats=["PNG"]) as image:
            image.thumbnail((SIDE, SIDE))
            cached.parent.mkdir(parents=True, exist_ok=True)
            temp = cached.with_name(f".{uuid.uuid4().hex}.jpg")
            image.convert("RGB").save(temp, "JPEG", quality=80)
    except Exception as exc:
        raise browse.BrowseError(f"No preview: {type(exc).__name__}") from exc
    temp.replace(cached)
    return cached
