"""Semantic search over the local mail index.

Messages still in the mailbox are embedded from their **full body**: it is read from All Mail
(read-only, ``BODY.PEEK``), cleaned, split into overlapping chunks, and every chunk is embedded
with the message's subject and sender on top.  Messages that have left the mailbox, and messages
too large to fetch, fall back to the cleaned excerpt the index kept.  Embedding uses a **local**
Ollama model and the vectors live in an embedded Qdrant store next to the index
(``data/mailvec``), so mail text never leaves the machine and no extra service is needed.

The store is a rebuildable cache: a point per chunk with the Gmail message id and a hash, no
mail text.  ``embed_index`` re-embeds only messages whose content changed or that are new, and
drops vectors of rows no longer in the index.  The mailbox is only ever read.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MODEL = "bge-m3"  # multilingual, so the Japanese mail is searchable too
DEFAULT_URL = "http://localhost:11434"
COLLECTION = "mail"
BATCH = 16
CHUNK_CHARS = 1800  # bge-m3 takes far more; small chunks keep each vector about one topic
CHUNK_OVERLAP = 200
MAX_CHUNKS = 12  # about 20k characters per message; the rest is signatures and quoted history

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class SemanticError(RuntimeError):
    """The embedding service or vector store is unavailable."""


@dataclass(frozen=True)
class SemanticConfig:
    path: Path
    model: str = DEFAULT_MODEL
    url: str = DEFAULT_URL


@dataclass
class EmbedResult:
    embedded: int = 0  # messages
    chunks: int = 0
    full: int = 0  # messages embedded from their full body (the rest from the excerpt)
    unchanged: int = 0
    removed: int = 0


@dataclass(frozen=True)
class Hit:
    gm_msgid: str
    score: float
    row: sqlite3.Row


def config_from(settings: dict, default_path: Path) -> SemanticConfig:
    cfg = settings.get("mail_semantic")
    cfg = cfg if isinstance(cfg, dict) else {}
    url = str(cfg.get("ollama_url") or DEFAULT_URL).rstrip("/")
    host = urllib.parse.urlparse(url).hostname or ""
    if host not in _LOCAL_HOSTS and not cfg.get("allow_remote"):
        raise SemanticError(
            f"[mail_semantic] ollama_url host {host!r} is not local; mail text would leave this "
            "machine. Set allow_remote = true to permit it."
        )
    path = Path(str(cfg.get("path") or default_path.parent / "mailvec"))
    return SemanticConfig(path=path, model=str(cfg.get("model") or DEFAULT_MODEL), url=url)


def header_text(row: sqlite3.Row) -> str:
    """What every chunk of a message starts with: who and what."""
    who = row["sender_name"] or row["sender"]
    parts = [f"Subject: {row['subject']}", f"From: {who} <{row['sender']}>"]
    if row["summary"]:
        parts.append(f"Summary: {row['summary']}")
    return "\n".join(parts)


def chunk_text(body: str, max_chunks: int = MAX_CHUNKS) -> list[str]:
    """Split a body into overlapping chunks that break on line boundaries where they can."""
    body = body.strip()
    if not body:
        return []
    chunks: list[str] = []
    start = 0
    while start < len(body) and len(chunks) < max_chunks:
        end = min(start + CHUNK_CHARS, len(body))
        if end < len(body):
            cut = body.rfind("\n", start + CHUNK_CHARS // 2, end)
            end = cut if cut > start else end
        chunks.append(body[start:end].strip())
        if end >= len(body):
            break
        start = max(end - CHUNK_OVERLAP, start + 1)
    return [c for c in chunks if c]


def point_id(gm_msgid: str, chunk: int = 0) -> int:
    """A stable integer id for a chunk of a Gmail message (Qdrant ids are ints or UUIDs)."""
    digest = hashlib.sha256(f"{gm_msgid}#{chunk}".encode()).digest()
    return int.from_bytes(digest[:8], "big") >> 1


def text_hash(text: str, model: str) -> str:
    return hashlib.sha256(f"{model}\0{text}".encode()).hexdigest()[:24]


class MailboxBodies:
    """Read-only access to message bodies in All Mail, verified against the Gmail message id."""

    def __init__(self, sr, config, max_bytes: int | None = None) -> None:
        from intake import mailindex  # noqa: PLC0415
        from intake.email_provider import select_mailbox  # noqa: PLC0415

        self._sr = sr
        self._mailindex = mailindex
        self._max_bytes = max_bytes if max_bytes is not None else mailindex.MAX_FULL_FETCH_BYTES
        self._cm = sr.open_imap_connection(config)
        self._conn = self._cm.__enter__()
        status, _ = select_mailbox(self._conn, mailindex.ALL_MAIL, readonly=True)
        if status != "OK":
            self.close()
            raise SemanticError("Cannot open All Mail read-only")

    def close(self) -> None:
        self._cm.__exit__(None, None, None)

    def get(self, row: sqlite3.Row) -> str | None:
        """The full cleaned body, or None when it cannot be read (gone, too large, uid reused)."""
        if row["gone"] or not row["uid"] or (row["size"] or 0) > self._max_bytes:
            return None
        try:
            status, data = self._conn.uid("fetch", str(row["uid"]), "(X-GM-MSGID BODY.PEEK[])")
        except Exception:  # noqa: BLE001 - one bad fetch must not stop the run
            return None
        if status != "OK" or not data or not isinstance(data[0], tuple):
            return None
        if f"X-GM-MSGID {row['gm_msgid']}".encode() not in data[0][0]:
            return None  # the UID now names a different message
        payload = self._sr.extract_fetch_payload(data)
        return self._mailindex.body_text(payload, self._sr) if payload else None


class CachedBodies:
    """Bodies from the local copy first; the mailbox (if any) only for what is not stored yet.

    A body read from the mailbox is stored, so each message is fetched at most once and stays
    readable after it leaves the mailbox."""

    def __init__(self, conn: sqlite3.Connection, mailbox: MailboxBodies | None = None) -> None:
        self._conn = conn
        self._mailbox = mailbox
        self.fetched = 0

    def close(self) -> None:
        if self._mailbox is not None:
            self._mailbox.close()

    def restore(self, row: sqlite3.Row) -> str | None:
        """The full body re-read from the mailbox, kept in place of a condensed copy."""
        from intake import mailindex  # noqa: PLC0415

        body = self._mailbox.get(row) if self._mailbox is not None else None
        if body is not None:
            mailindex.store_body(self._conn, row["gm_msgid"], body)
            self._conn.commit()
        return body

    def get(self, row: sqlite3.Row) -> str | None:
        from intake import mailindex  # noqa: PLC0415

        stored = mailindex.get_body(self._conn, row["gm_msgid"])
        if stored is not None or self._mailbox is None:
            return stored
        body = self._mailbox.get(row)
        # An archived message (its local body was deleted on purpose) is read, not kept again.
        archived = "archive_stage" in row.keys() and row["archive_stage"] >= 1  # noqa: SIM118
        if body is not None and not archived:
            mailindex.store_body(self._conn, row["gm_msgid"], body)
            self._conn.commit()
            self.fetched += 1
        return body


def delete_vectors(cfg: SemanticConfig, gm_msgids: list[str]) -> int:
    """Remove every vector of the given messages (used when the archive reaches that stage)."""
    from qdrant_client import models  # noqa: PLC0415

    if not gm_msgids:
        return 0
    client = _client(cfg)
    try:
        if not client.collection_exists(COLLECTION):
            return 0
        client.delete(
            COLLECTION,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="gm_msgid", match=models.MatchAny(any=list(gm_msgids))
                        )
                    ]
                )
            ),
        )
    finally:
        client.close()
    return len(gm_msgids)


def embed(texts: list[str], cfg: SemanticConfig) -> list[list[float]]:
    """Embed texts with the local Ollama model; raises SemanticError if it cannot."""
    request = urllib.request.Request(
        f"{cfg.url}/api/embed",
        data=json.dumps({"model": cfg.model, "input": texts}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=300) as response:  # noqa: S310
            vectors = json.load(response)["embeddings"]
    except urllib.error.HTTPError as exc:
        hint = f" (pull it with: ollama pull {cfg.model})" if exc.code == 404 else ""
        raise SemanticError(f"Ollama rejected the embed request: HTTP {exc.code}{hint}") from exc
    except (urllib.error.URLError, OSError, KeyError, ValueError) as exc:
        raise SemanticError(f"Cannot reach Ollama at {cfg.url}: {exc}") from exc
    if len(vectors) != len(texts):
        raise SemanticError("Ollama returned the wrong number of embeddings")
    return vectors


def _client(cfg: SemanticConfig):
    try:
        from qdrant_client import QdrantClient  # noqa: PLC0415
    except ImportError as exc:
        raise SemanticError(
            "qdrant-client is not installed: pip install 'intake[semantic]'"
        ) from exc
    cfg.path.mkdir(parents=True, exist_ok=True)
    return QdrantClient(path=str(cfg.path))


def _ensure_collection(client, size: int, collection: str = COLLECTION) -> None:
    from qdrant_client import models  # noqa: PLC0415

    if client.collection_exists(collection):
        return
    client.create_collection(
        collection, vectors_config=models.VectorParams(size=size, distance=models.Distance.COSINE)
    )


def _stored(
    client, collection: str = COLLECTION, field: str = "gm_msgid"
) -> dict[str, tuple[str, list[int]]]:
    """key -> (content hash, point ids) for everything already embedded in a collection."""
    found: dict[str, tuple[str, list[int]]] = {}
    if not client.collection_exists(collection):
        return found
    offset = None
    while True:
        points, offset = client.scroll(
            collection,
            limit=500,
            offset=offset,
            with_payload=[field, "hash"],
            with_vectors=False,
        )
        for p in points:
            payload = p.payload or {}
            _, ids = found.setdefault(payload.get(field, ""), (payload.get("hash", ""), []))
            ids.append(p.id)
        if offset is None:
            return found


def embed_index(
    conn: sqlite3.Connection,
    cfg: SemanticConfig,
    *,
    bodies: MailboxBodies | None = None,
    limit: int | None = None,
    progress=None,
) -> EmbedResult:
    """Embed new and changed messages; full bodies when ``bodies`` can read them.

    Messages that have left the mailbox stay searchable from the excerpt the index kept."""
    from qdrant_client import models  # noqa: PLC0415

    result = EmbedResult()
    client = _client(cfg)
    try:
        stored = _stored(client)
        rows = conn.execute("SELECT * FROM messages ORDER BY sent_at DESC").fetchall()
        known = {row["gm_msgid"] for row in rows}
        for row in rows:
            if limit is not None and result.embedded >= limit:
                break
            if (
                row["archive_stage"] >= 2
            ):  # its text was archived away: keep the vectors as they are
                result.unchanged += 1
                continue
            gm = row["gm_msgid"]
            head = header_text(row)
            # Cheap hash first: a live message is fully embedded once per size (it never changes).
            live_key = text_hash(f"full\0{row['size']}\0{CHUNK_CHARS}\0{row['subject']}", cfg.model)
            old = stored.get(gm)
            if bodies is not None and old and old[0] == live_key:
                result.unchanged += 1
                continue
            body = bodies.get(row) if bodies is not None else None
            if body is None and old and old[0] == live_key:
                # gone or unreadable now, but already embedded from its full body: keep that
                result.unchanged += 1
                continue
            if body is not None:
                digest, chunks = live_key, chunk_text(body)
            else:
                chunks = chunk_text(row["excerpt"] or "")
                digest = text_hash(f"excerpt\0{head}\0{row['excerpt']}", cfg.model)
            if old and old[0] == digest:
                result.unchanged += 1
                continue
            texts = [f"{head}\n\n{c}" for c in chunks] or [head]
            vectors: list[list[float]] = []
            for start in range(0, len(texts), BATCH):
                vectors += embed(texts[start : start + BATCH], cfg)
            _ensure_collection(client, len(vectors[0]))
            if old:
                client.delete(COLLECTION, points_selector=models.PointIdsList(points=old[1]))
            client.upsert(
                COLLECTION,
                points=[
                    models.PointStruct(
                        id=point_id(gm, n),
                        vector=vector,
                        payload={"gm_msgid": gm, "hash": digest, "chunk": n},
                    )
                    for n, vector in enumerate(vectors)
                ],
            )
            result.embedded += 1
            result.chunks += len(vectors)
            result.full += int(body is not None)
            if progress:
                progress(result.embedded, result.chunks)
        stale = [pid for gm, (_, ids) in stored.items() if gm not in known for pid in ids]
        if stale:
            client.delete(COLLECTION, points_selector=models.PointIdsList(points=stale))
            result.removed = len(stale)
    finally:
        client.close()
    return result


def search(
    conn: sqlite3.Connection,
    cfg: SemanticConfig,
    query: str,
    *,
    limit: int = 10,
    queue: str | None = None,
    live_only: bool = False,
) -> list[Hit]:
    """Messages whose meaning is closest to *query*, best first.

    Messages that have left the mailbox are included (``row["gone"]``) unless ``live_only``."""
    from intake import mailindex  # noqa: PLC0415

    if not query.strip():
        return []
    client = _client(cfg)
    try:
        if not client.collection_exists(COLLECTION):
            raise SemanticError("Nothing embedded yet: run 'intake mail embed' first")
        vector = embed([query], cfg)[0]
        # Over-fetch when filtering by queue: the queue comes from labels, which are not stored.
        fetch = limit * (24 if queue or live_only else 12)
        points = client.query_points(COLLECTION, query=vector, limit=fetch).points
    finally:
        client.close()
    hits: list[Hit] = []
    seen: set[str] = set()
    for point in points:  # best chunk first; a message is reported once, by its best chunk
        gm_msgid = (point.payload or {}).get("gm_msgid", "")
        if gm_msgid in seen:
            continue
        seen.add(gm_msgid)
        row = mailindex.get_message(conn, gm_msgid)
        if row is None or (live_only and row["gone"]):
            continue
        if queue and mailindex.row_queue(row) != queue:
            continue
        hits.append(Hit(gm_msgid, float(point.score), row))
        if len(hits) >= limit:
            break
    return hits
