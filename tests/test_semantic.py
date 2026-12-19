"""Semantic mail search: embedding, incremental refresh, ranking and the local-only guard."""

from __future__ import annotations

import pytest

pytest.importorskip("qdrant_client")

from intake import mailindex, semantic  # noqa: E402

TOPICS = ("trip", "job", "bill")


def fake_embed(texts, cfg):
    """A deterministic stand-in: one axis per topic word, so ranking is predictable."""
    return [[float(t.lower().count(w)) + 0.01 for w in TOPICS] for t in texts]


@pytest.fixture()
def index(tmp_path, monkeypatch):
    monkeypatch.setattr(semantic, "embed", fake_embed)
    conn = mailindex.connect(tmp_path / "mail.db")
    for n, (subject, excerpt) in enumerate(
        [("Your trip", "trip trip lodging"), ("Application", "job job role"), ("Invoice", "bill")]
    ):
        mailindex.upsert(
            conn,
            {
                "gm_msgid": f"m{n}",
                "uid": n,
                "sender": f"s{n}@example.com",
                "subject": subject,
                "excerpt": excerpt,
                "labels": "[]",
            },
        )
    conn.commit()
    return conn, semantic.SemanticConfig(path=tmp_path / "vec")


def test_search_ranks_by_meaning_and_embeds_incrementally(index):
    conn, cfg = index
    first = semantic.embed_index(conn, cfg)
    assert (first.embedded, first.unchanged, first.removed) == (3, 0, 0)
    assert semantic.embed_index(conn, cfg).unchanged == 3
    assert semantic.search(conn, cfg, "trip", limit=1)[0].gm_msgid == "m0"
    assert semantic.search(conn, cfg, "job", limit=1)[0].gm_msgid == "m1"


def test_changed_messages_refresh_and_gone_ones_stay_searchable(index):
    conn, cfg = index
    semantic.embed_index(conn, cfg)
    conn.execute("UPDATE messages SET excerpt='bill bill' WHERE gm_msgid='m1'")
    conn.execute("UPDATE messages SET gone=1 WHERE gm_msgid='m2'")
    conn.commit()
    result = semantic.embed_index(conn, cfg)
    assert (result.embedded, result.removed) == (1, 0)
    top = semantic.search(conn, cfg, "bill", limit=5)
    assert top[0].gm_msgid == "m2" and top[0].row["gone"]
    live = [hit.gm_msgid for hit in semantic.search(conn, cfg, "bill", limit=5, live_only=True)]
    assert "m2" not in live and live[0] == "m1"


def test_vectors_of_rows_deleted_from_the_index_are_dropped(index):
    conn, cfg = index
    semantic.embed_index(conn, cfg)
    conn.execute("DELETE FROM messages WHERE gm_msgid='m0'")
    conn.commit()
    assert semantic.embed_index(conn, cfg).removed == 1


def test_search_before_embedding_says_so(index):
    conn, cfg = index
    with pytest.raises(semantic.SemanticError, match="embed"):
        semantic.search(conn, cfg, "trip")


def test_remote_ollama_is_refused_unless_allowed(tmp_path):
    settings = {"mail_semantic": {"ollama_url": "http://mail-gpu.example:11434"}}
    with pytest.raises(semantic.SemanticError, match="not local"):
        semantic.config_from(settings, tmp_path / "mailindex.db")
    settings["mail_semantic"]["allow_remote"] = True
    assert semantic.config_from(settings, tmp_path / "mailindex.db").url.startswith("http://mail")


def test_point_ids_and_hashes_are_stable():
    assert semantic.point_id("x") == semantic.point_id("x") != semantic.point_id("y")
    assert semantic.text_hash("a", "m1") != semantic.text_hash("a", "m2")
