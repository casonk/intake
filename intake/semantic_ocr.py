"""Semantic search over OCR'd paper: receipts, letters and documents.

The OCR text is already in ``data/intake.db`` (``raw_text``, plus ``translated_text`` for
receipts), so nothing is read from the Snowbridge share and no file is touched.  Each row is
embedded in chunks, with a short header (merchant / sender / title ...) on every chunk, by the
same local Ollama model into a second collection of the embedded Qdrant store the mail search
uses.  Only vectors and a hash are stored; the text stays in the database.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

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

COLLECTION = "ocr"
MAX_CHUNKS = 40  # a manual can run to 100k characters; the first 70k is plenty to find it by
KINDS = ("receipts", "letters", "documents")

_SELECT = {
    "receipts": "SELECT id, filename, receipt_dir, scan_date AS date, category, merchant, total, raw_text, "
    "translated_text FROM receipts",
    "letters": "SELECT id, filename, receipt_dir, scan_date AS date, category, sender, recipient, subject, "
    "letter_date, raw_text, '' AS translated_text FROM letters",
    "documents": "SELECT id, filename, receipt_dir, scan_date AS date, category, title, issuer, subject, "
    "document_kind, model_number, raw_text, '' AS translated_text FROM documents",
}


@dataclass
class OcrResult:
    embedded: int = 0  # rows
    chunks: int = 0
    unchanged: int = 0
    removed: int = 0  # vectors


@dataclass(frozen=True)
class OcrHit:
    kind: str
    row_id: int
    score: float
    row: sqlite3.Row


def key_of(kind: str, row_id: int) -> str:
    return f"{kind}:{row_id}"


def label_of(kind: str, row) -> str:
    """A short human label for a row, used in the chunk header and in results."""
    if kind == "receipts":
        total = f"{row['total']:.2f}" if row["total"] is not None else ""
        return " | ".join(p for p in (row["merchant"], row["category"], total) if p)
    if kind == "letters":
        who = f"from {row['sender']}" if row["sender"] else ""
        return " ".join(p for p in (row["subject"], who) if p) or row["category"]
    return " | ".join(
        p for p in (row["title"], row["issuer"], row["document_kind"], row["model_number"]) if p
    )


def row_text(kind: str, row) -> tuple[str, str]:
    """(header, body) to embed for a row; body is OCR text plus its translation if any."""
    header = f"{kind[:-1].title()}: {label_of(kind, row)}\nScanned: {row['date']}"
    body = row["raw_text"] or ""
    if row["translated_text"]:
        body += "\n\nTranslation:\n" + row["translated_text"]
    return header, body


def embed_ocr(
    conn: sqlite3.Connection,
    cfg: SemanticConfig,
    *,
    kinds: tuple[str, ...] = KINDS,
    limit: int | None = None,
    progress=None,
    skip: frozenset[str] = frozenset(),
) -> OcrResult:
    """Embed new and changed OCR rows; drop vectors of rows that no longer exist.

    Rows named in *skip* (``kind:id``, vectors retired by the archive) are left unembedded."""
    from qdrant_client import models  # noqa: PLC0415

    result = OcrResult()
    client = _client(cfg)
    conn.row_factory = sqlite3.Row
    try:
        stored = _stored(client, COLLECTION, "key")
        seen: set[str] = set()
        for kind in kinds:
            for row in conn.execute(_SELECT[kind]).fetchall():
                key = key_of(kind, row["id"])
                seen.add(key)
                if key in skip:
                    continue
                header, body = row_text(kind, row)
                if not body.strip():
                    continue  # nothing was read from this scan
                digest = text_hash(f"{header}\0{body}", cfg.model)
                old = stored.get(key)
                if old and old[0] == digest:
                    result.unchanged += 1
                    continue
                if limit is not None and result.embedded >= limit:
                    continue
                texts = [f"{header}\n\n{c}" for c in chunk_text(body, MAX_CHUNKS)]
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
                            id=point_id(key, n),
                            vector=vector,
                            payload={"key": key, "kind": kind, "hash": digest, "chunk": n},
                        )
                        for n, vector in enumerate(vectors)
                    ],
                )
                result.embedded += 1
                result.chunks += len(vectors)
                if progress:
                    progress(result.embedded, result.chunks)
        # rows that were merged or deleted. Only judged for the kinds scanned this run.
        scanned = tuple(f"{k}:" for k in kinds)
        stale = [
            pid
            for key, (_, ids) in stored.items()
            if key.startswith(scanned) and key not in seen
            for pid in ids
        ]
        if stale:
            client.delete(COLLECTION, points_selector=models.PointIdsList(points=stale))
            result.removed = len(stale)
    finally:
        client.close()
    return result


def delete_ocr_vectors(cfg: SemanticConfig, keys: list[str]) -> int:
    """Remove every vector of the given scans (``kind:id`` keys); their rows are untouched."""
    from qdrant_client import models  # noqa: PLC0415

    if not keys:
        return 0
    client = _client(cfg)
    try:
        if not client.collection_exists(COLLECTION):
            return 0
        client.delete(
            COLLECTION,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[models.FieldCondition(key="key", match=models.MatchAny(any=list(keys)))]
                )
            ),
        )
    finally:
        client.close()
    return len(keys)


def search_ocr(
    conn: sqlite3.Connection,
    cfg: SemanticConfig,
    query: str,
    *,
    limit: int = 10,
    kind: str | None = None,
) -> list[OcrHit]:
    """OCR rows whose meaning is closest to *query*, best first, one hit per row."""
    if not query.strip():
        return []
    if kind and kind not in KINDS:
        raise SemanticError(f"kind must be one of {', '.join(KINDS)}")
    from qdrant_client import models  # noqa: PLC0415

    client = _client(cfg)
    try:
        if not client.collection_exists(COLLECTION):
            raise SemanticError("Nothing embedded yet: run 'intake ocr embed' first")
        vector = embed([query], cfg)[0]
        flt = (
            models.Filter(
                must=[models.FieldCondition(key="kind", match=models.MatchValue(value=kind))]
            )
            if kind
            else None
        )
        points = client.query_points(
            COLLECTION, query=vector, limit=limit * 12, query_filter=flt
        ).points
    finally:
        client.close()
    conn.row_factory = sqlite3.Row
    hits: list[OcrHit] = []
    seen: set[str] = set()
    for point in points:  # best chunk first; a row is reported once
        payload = point.payload or {}
        key = payload.get("key", "")
        if key in seen or ":" not in key:
            continue
        seen.add(key)
        found_kind, _, raw_id = key.partition(":")
        row = conn.execute(_SELECT[found_kind] + " WHERE id = ?", (int(raw_id),)).fetchone()
        if row is None:
            continue
        hits.append(OcrHit(found_kind, int(raw_id), float(point.score), row))
        if len(hits) >= limit:
            break
    return hits
