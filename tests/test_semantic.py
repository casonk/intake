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


class FakeBodies:
    """Stands in for MailboxBodies: full text for the messages it knows, None for the rest."""

    def __init__(self, texts):
        self.texts = texts
        self.reads = 0

    def get(self, row):
        self.reads += 1
        return self.texts.get(row["gm_msgid"])


def test_chunk_text_overlaps_and_is_bounded():
    assert semantic.chunk_text("   ") == []
    assert semantic.chunk_text("short") == ["short"]
    long = "\n".join(f"line {n} " + "x" * 80 for n in range(400))
    chunks = semantic.chunk_text(long)
    assert 1 < len(chunks) <= semantic.MAX_CHUNKS
    assert all(len(c) <= semantic.CHUNK_CHARS for c in chunks)
    assert chunks[0].splitlines()[-1] in chunks[1]  # the overlap carries context across a cut


def test_full_body_is_chunked_and_found_by_text_past_the_excerpt(index):
    conn, cfg = index
    body = "intro\n" + "filler\n" * 600 + "the bill is due"
    bodies = FakeBodies({"m2": body})
    result = semantic.embed_index(conn, cfg, bodies=bodies)
    assert result.full == 1 and result.chunks > result.embedded  # m2 became several chunks
    again = semantic.embed_index(conn, cfg, bodies=bodies)
    assert again.embedded == 0 and again.unchanged == 3
    hits = semantic.search(conn, cfg, "bill", limit=5)
    assert [h.gm_msgid for h in hits].count("m2") == 1  # one hit per message, not per chunk


def test_gone_message_keeps_its_full_body_vectors(index):
    conn, cfg = index
    semantic.embed_index(conn, cfg, bodies=FakeBodies({"m1": "job " * 900}))
    conn.execute("UPDATE messages SET gone=1 WHERE gm_msgid='m1'")
    conn.commit()
    result = semantic.embed_index(conn, cfg, bodies=FakeBodies({}))
    assert result.embedded == 0  # not downgraded to its excerpt
    assert semantic.search(conn, cfg, "job", limit=1)[0].gm_msgid == "m1"


def test_bodies_are_kept_locally_and_read_from_the_mailbox_at_most_once(tmp_path):
    from intake import mailindex

    conn = mailindex.connect(tmp_path / "m.db")
    for msgid, uid, size, gone in (
        ("1", 1, 100, 0),
        ("2", 2, 100, 0),
        ("3", 3, 100, 1),
        ("4", 4, 900_000, 0),
    ):
        conn.execute(
            "INSERT INTO messages (gm_msgid, uid, sender, subject, excerpt, size, gone, "
            "sent_at, first_indexed_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (msgid, uid, "a@x.com", f"s{msgid}", "ex", size, gone, f"2026-01-0{uid}", "t", "t"),
        )  # fmt: skip
    conn.commit()
    # only live messages small enough to fetch are wanted
    assert [r["gm_msgid"] for r in mailindex.missing_bodies(conn)] == ["2", "1"]

    class Mailbox:
        calls = 0

        def get(self, row):
            Mailbox.calls += 1
            return f"body {row['gm_msgid']}" if row["gm_msgid"] == "1" else None

        def close(self):
            pass

    cached = semantic.CachedBodies(conn, Mailbox())
    rows = {r["gm_msgid"]: r for r in conn.execute("SELECT * FROM messages")}
    assert cached.get(rows["1"]) == "body 1" and cached.get(rows["1"]) == "body 1"
    assert Mailbox.calls == 1  # the second read came from the local copy
    assert cached.get(rows["2"]) is None  # unreadable: nothing is stored for it
    assert mailindex.get_body(conn, "1") == "body 1" and mailindex.get_body(conn, "2") is None
    assert [r["gm_msgid"] for r in mailindex.missing_bodies(conn)] == ["2"]
    # with no mailbox at all, a stored body still serves
    offline = semantic.CachedBodies(conn, None)
    assert offline.get(rows["1"]) == "body 1" and offline.get(rows["2"]) is None


def test_a_stored_body_is_what_gets_embedded_and_shown(tmp_path, monkeypatch):
    from intake import mailindex, semantic_show

    conn = mailindex.connect(tmp_path / "m.db")
    conn.execute(
        "INSERT INTO messages (gm_msgid, uid, sender, subject, excerpt, gone, first_indexed_at, "
        "updated_at) VALUES ('9',9,'a@x.com','s','short excerpt',1,'t','t')"
    )
    mailindex.store_body(conn, "9", "the whole saved message")
    conn.commit()
    record = semantic_show.show_mail(conn, "9", bodies=None)  # gone, no mailbox: still full
    assert record["text"] == "the whole saved message" and record["text_origin"] == "stored"
    assert record["notes"] == ["This message has left the mailbox; this is the copy saved locally."]
