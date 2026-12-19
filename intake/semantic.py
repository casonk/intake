"""Semantic search over the local mail index.

The mail index (``intake.mailindex``) already holds, per message, the sender, subject and a
cleaned body excerpt.  This module embeds that text with a **local** Ollama embedding model and
keeps the vectors in an embedded Qdrant store next to the index (``data/mailvec``), so mail text
never leaves the machine and no extra service is needed.

The vector store is a rebuildable cache like the index it comes from: it holds only a point per
message (keyed by the Gmail message id) and a hash of the embedded text, and ``embed_index``
re-embeds just the messages whose text changed or are new, and drops the ones that are gone.
Nothing here touches the mailbox.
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
MAX_CHARS = 2400  # an excerpt is capped at 3000; stay well inside the model's context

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
    embedded: int = 0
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


def message_text(row: sqlite3.Row) -> str:
    """What gets embedded for a message: who, what, and the cleaned excerpt."""
    who = row["sender_name"] or row["sender"]
    parts = [f"Subject: {row['subject']}", f"From: {who} <{row['sender']}>"]
    if row["summary"]:
        parts.append(f"Summary: {row['summary']}")
    parts += ["", row["excerpt"] or ""]
    return "\n".join(parts)[:MAX_CHARS]


def point_id(gm_msgid: str) -> int:
    """A stable integer id for a Gmail message id (Qdrant ids are ints or UUIDs)."""
    return int.from_bytes(hashlib.sha256(gm_msgid.encode()).digest()[:8], "big") >> 1


def text_hash(text: str, model: str) -> str:
    return hashlib.sha256(f"{model}\0{text}".encode()).hexdigest()[:24]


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


def _ensure_collection(client, size: int) -> None:
    from qdrant_client import models  # noqa: PLC0415

    if client.collection_exists(COLLECTION):
        return
    client.create_collection(
        COLLECTION, vectors_config=models.VectorParams(size=size, distance=models.Distance.COSINE)
    )


def _stored_hashes(client) -> dict[int, str]:
    if not client.collection_exists(COLLECTION):
        return {}
    found: dict[int, str] = {}
    offset = None
    while True:
        points, offset = client.scroll(
            COLLECTION, limit=500, offset=offset, with_payload=["hash"], with_vectors=False
        )
        found.update({p.id: (p.payload or {}).get("hash", "") for p in points})
        if offset is None:
            return found


def embed_index(
    conn: sqlite3.Connection, cfg: SemanticConfig, *, limit: int | None = None, progress=None
) -> EmbedResult:
    """Embed new and changed messages, gone-from-mailbox ones included (the index keeps their
    text, so they stay searchable history), and drop vectors of rows no longer in the index."""
    from qdrant_client import models  # noqa: PLC0415

    result = EmbedResult()
    client = _client(cfg)
    try:
        stored = _stored_hashes(client)
        live: set[int] = set()
        todo: list[tuple[int, str, str, str]] = []
        for row in conn.execute("SELECT * FROM messages"):
            pid = point_id(row["gm_msgid"])
            live.add(pid)
            text = message_text(row)
            digest = text_hash(text, cfg.model)
            if stored.get(pid) == digest:
                result.unchanged += 1
            else:
                todo.append((pid, row["gm_msgid"], text, digest))
        if limit is not None:
            todo = todo[:limit]
        for start in range(0, len(todo), BATCH):
            chunk = todo[start : start + BATCH]
            vectors = embed([text for _, _, text, _ in chunk], cfg)
            _ensure_collection(client, len(vectors[0]))
            client.upsert(
                COLLECTION,
                points=[
                    models.PointStruct(
                        id=pid, vector=vector, payload={"gm_msgid": gm_msgid, "hash": digest}
                    )
                    for (pid, gm_msgid, _, digest), vector in zip(chunk, vectors, strict=True)
                ],
            )
            result.embedded += len(chunk)
            if progress:
                progress(result.embedded, len(todo))
        stale = [pid for pid in stored if pid not in live]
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
        fetch = limit * (8 if queue or live_only else 2)
        points = client.query_points(COLLECTION, query=vector, limit=fetch).points
    finally:
        client.close()
    hits: list[Hit] = []
    for point in points:
        gm_msgid = (point.payload or {}).get("gm_msgid", "")
        row = mailindex.get_message(conn, gm_msgid)
        if row is None or (live_only and row["gone"]):
            continue
        if queue and mailindex.row_queue(row) != queue:
            continue
        hits.append(Hit(gm_msgid, float(point.score), row))
        if len(hits) >= limit:
            break
    return hits
