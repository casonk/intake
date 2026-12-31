"""One semantic query over indexed mail, OCR'd scans and library files, merged by similarity.

Both stores use the same local model and cosine distance, so scores are comparable. A store that
has not been embedded yet is skipped and reported, not treated as an error.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from intake import file_links, library, mailindex, review_web, semantic, semantic_ocr
from intake.media import is_supported_receipt
from intake.semantic import SemanticConfig, SemanticError

SOURCES = ("mail", "ocr", library.SOURCE)


@dataclass
class Result:
    source: str  # "mail", "files" or the OCR kind ("receipts", "letters", "documents")
    score: float
    date: str
    label: str
    where: str  # queue for mail, filename for scans
    gone: bool = False
    excerpt: str = ""
    id: str = ""  # with the source, what `intake show` opens
    url: str = ""  # where the source opens: the Gmail conversation, or the scan in File Browser
    path: str = ""  # a library file on this machine, for the web page's preview


@dataclass
class Combined:
    results: list[Result] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)


def snippet(text: str, width: int = 240) -> str:
    """The first *width* characters of *text* on one line, ellipsized."""
    flat = re.sub(r"\s+", " ", text or "").strip()
    return flat if len(flat) <= width else flat[: width - 1].rstrip() + "…"


def scan_relative(row) -> PurePosixPath | None:
    """Where a scan sits under the receipt root, from its stored location."""
    folder = str(row["receipt_dir"] or "").strip().strip("/")
    name = str(row["filename"] or "")
    if not folder or not name:
        return None
    path = PurePosixPath(folder)
    return path if path.suffix and is_supported_receipt(folder) else path / name


def scan_url(row, *, base_url: str | None, root_path: str) -> str:
    """The File Browser link of a scan, from its stored location (no mount is needed)."""
    relative = scan_relative(row)
    if relative is None:
        return ""
    return file_links.filebrowser_uri(relative, base_url=base_url, root_path=root_path) or ""


def search_all(
    mail_conn: sqlite3.Connection,
    ocr_conn: sqlite3.Connection,
    cfg: SemanticConfig,
    query: str,
    *,
    limit: int = 10,
    sources: tuple[str, ...] = SOURCES,
    live_only: bool = False,
    receipt_base_url: str | None = None,
    receipt_root_path: str = file_links.DEFAULT_FILEBROWSER_RECEIPT_ROOT,
    library_conn: sqlite3.Connection | None = None,
    library_cfg: library.LibraryConfig | None = None,
) -> Combined:
    """The *limit* best matches across the chosen *sources*, best first."""
    for source in sources:
        if source not in SOURCES:
            raise SemanticError(f"source must be one of {', '.join(SOURCES)}")
    out = Combined()
    if "mail" in sources:
        try:
            for hit in semantic.search(mail_conn, cfg, query, limit=limit, live_only=live_only):
                row = hit.row
                out.results.append(
                    Result(
                        "mail",
                        hit.score,
                        (row["sent_at"] or "")[:10],
                        f"{row['sender'][:30]} | {row['subject']}",
                        mailindex.row_queue(row),
                        bool(row["gone"]),
                        snippet(row["excerpt"]),
                        hit.gm_msgid,
                        review_web.gmail_url(row["thread_id"]) or "",
                    )
                )
        except SemanticError as exc:
            out.skipped["mail"] = str(exc)
    if "ocr" in sources:
        try:
            for hit in semantic_ocr.search_ocr(ocr_conn, cfg, query, limit=limit):
                row = hit.row
                out.results.append(
                    Result(
                        hit.kind,
                        hit.score,
                        (row["date"] or "")[:10],
                        semantic_ocr.label_of(hit.kind, row),
                        row["filename"],
                        False,
                        snippet(row["raw_text"]),
                        str(hit.row_id),
                        scan_url(row, base_url=receipt_base_url, root_path=receipt_root_path),
                    )
                )
        except SemanticError as exc:
            out.skipped["ocr"] = str(exc)
    if library.SOURCE in sources:
        try:
            if library_conn is None or library_cfg is None:
                raise SemanticError(
                    "No library yet: set [library] roots, then 'intake library scan'"
                )
            for hit in library.search_library(library_conn, cfg, query, limit=limit):
                row = hit.row
                out.results.append(
                    Result(
                        library.SOURCE,
                        hit.score,
                        row["date"],
                        row["filename"],
                        f"{row['kind']} in {row['topic']}",
                        False,
                        snippet(
                            ". ".join(filter(None, (row["place"], row["caption"] or row["text"])))
                        ),
                        str(hit.row_id),
                        library.url_of(row, library_cfg, base_url=receipt_base_url),
                        row["path"],
                    )
                )
        except SemanticError as exc:
            out.skipped[library.SOURCE] = str(exc)
    if len(out.skipped) == len(sources):
        raise SemanticError("; ".join(out.skipped.values()))
    out.results.sort(key=lambda r: r.score, reverse=True)
    del out.results[limit:]
    return out
