"""Archiving: compress harder with age (lossless); delete only in opt-in stages by age."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from intake import mail_archive, mailindex

NOW = datetime(2026, 12, 20, tzinfo=UTC)
TEXT = ("A fairly ordinary billing statement is now available. " * 40).strip()


def sent(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat(timespec="seconds")


@pytest.fixture()
def conn(tmp_path):
    c = mailindex.connect(tmp_path / "m.db")
    for msgid, days in (("new", 10), ("mid", 400), ("old", 1200), ("y6", 6 * 366), ("y11", 11 * 366),
                        ("y16", 16 * 366), ("y26", 26 * 366)):  # fmt: skip
        c.execute(
            "INSERT INTO messages (gm_msgid, uid, sender, subject, excerpt, summary, sent_at, "
            "first_indexed_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (msgid, abs(hash(msgid)) % 10**6, "a@x.com", f"s {msgid}", "excerpt", "summary",
             sent(days), "t", "t"),
        )  # fmt: skip
        mailindex.store_body(c, msgid, TEXT)
    c.commit()
    return c


def codecs(conn):
    return {r["gm_msgid"]: r["codec"] for r in conn.execute("SELECT gm_msgid, codec FROM bodies")}


def test_policy_defaults_and_validation():
    policy = mail_archive.policy_from({})
    assert (policy.zlib_after_days, policy.lzma_after_days, policy.delete) == (180, 730, False)
    assert policy.delete_years == (5, 10, 15, 25)
    for bad in (
        {"zlib_after_days": 900, "lzma_after_days": 100},
        {"delete_after_years": [10, 5]},
        {"delete_after_years": [0, 5]},
        {"delete_after_years": [1, 2, 3, 4, 5]},
        {"zlib_after_days": "soon"},
    ):
        with pytest.raises(mail_archive.ArchiveError):
            mail_archive.policy_from({"mail_archive": bad})
    assert (
        mail_archive.policy_from({"mail_archive": {"delete": "yes"}}).delete is False
    )  # only true


def test_a_plan_changes_nothing_and_applying_compresses_by_age_losslessly(conn):
    policy = mail_archive.policy_from({})
    plan = mail_archive.run(conn, policy, now=NOW)
    assert plan.compressed == 6 and not plan.applied and set(codecs(conn).values()) == {"none"}
    done = mail_archive.run(conn, policy, apply=True, now=NOW)
    assert codecs(conn)["new"] == "none" and codecs(conn)["mid"] == "zlib"
    assert codecs(conn)["old"] == "lzma" and codecs(conn)["y26"] == "lzma"
    assert done.bytes_after < done.bytes_before / 3  # plain text shrinks well
    assert all(mailindex.get_body(conn, g) == TEXT for g in codecs(conn))  # restored on read
    again = mail_archive.run(conn, policy, apply=True, now=NOW)
    assert again.compressed == 0  # idempotent
    # a message that ages further is recompressed harder, from its restored text
    later = mail_archive.run(conn, policy, apply=True, now=NOW + timedelta(days=800))
    assert codecs(conn)["mid"] == "lzma" and later.compressed >= 2
    assert mailindex.get_body(conn, "mid") == TEXT


def test_nothing_is_deleted_unless_deletion_is_switched_on(conn):
    mail_archive.run(conn, mail_archive.policy_from({}), apply=True, now=NOW)
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 7
    assert conn.execute("SELECT COUNT(*) FROM bodies").fetchone()[0] == 7
    assert conn.execute("SELECT MAX(archive_stage) FROM messages").fetchone()[0] == 0


def test_deletion_happens_in_stages_by_age(conn):
    policy = mail_archive.policy_from({"mail_archive": {"delete": True}})
    removed: list[str] = []
    plan = mail_archive.run(conn, policy, now=NOW, delete_vectors=removed.extend)
    assert plan.stages == {1: 4, 2: 3, 3: 2, 4: 1} and removed == []  # planned, not done

    mail_archive.run(conn, policy, apply=True, now=NOW, delete_vectors=removed.extend)
    stage = {r["gm_msgid"]: r["archive_stage"] for r in conn.execute("SELECT * FROM messages")}
    assert stage == {"new": 0, "mid": 0, "old": 0, "y6": 1, "y11": 2, "y16": 3}  # y26 is gone
    assert mailindex.get_body(conn, "y6") is None and mailindex.get_body(conn, "old") == TEXT
    row = conn.execute(
        "SELECT excerpt, summary, subject FROM messages WHERE gm_msgid='y11'"
    ).fetchone()
    assert (row["excerpt"], row["summary"], row["subject"]) == ("", "", "s y11")  # header stays
    keep = conn.execute("SELECT excerpt FROM messages WHERE gm_msgid='y6'").fetchone()
    assert keep["excerpt"] == "excerpt"  # stage 1 removes only the body
    assert sorted(removed) == ["y16", "y26"]  # vectors go at stage 3, and with the record at 4
    assert conn.execute("SELECT gm_msgid FROM tombstones").fetchone()[0] == "y26"
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE gm_msgid='y26'").fetchone()[0] == 0
    assert (
        mail_archive.run(conn, policy, apply=True, now=NOW, delete_vectors=removed.extend).stages
        == {}
    )


def test_the_vector_stage_waits_when_there_is_no_vector_store(conn):
    policy = mail_archive.policy_from({"mail_archive": {"delete": True}})
    report = mail_archive.run(conn, policy, apply=True, now=NOW, delete_vectors=None)
    assert report.vectors_pending == 2 and 3 not in report.stages and 4 not in report.stages
    assert conn.execute("SELECT MAX(archive_stage) FROM messages").fetchone()[0] == 2
    # a later run that can reach the vectors finishes the job
    done = mail_archive.run(conn, policy, apply=True, now=NOW, delete_vectors=lambda ids: None)
    assert done.stages == {3: 2, 4: 1}


def test_archived_messages_are_not_fetched_or_stored_again(conn):
    policy = mail_archive.policy_from({"mail_archive": {"delete": True}})
    mail_archive.run(conn, policy, apply=True, now=NOW, delete_vectors=lambda ids: None)
    assert "y6" not in [r["gm_msgid"] for r in mailindex.missing_bodies(conn)]

    from intake import semantic

    class Mailbox:
        def get(self, row):
            return "fetched"

        def close(self):
            pass

    row = conn.execute("SELECT * FROM messages WHERE gm_msgid='y6'").fetchone()
    assert semantic.CachedBodies(conn, Mailbox()).get(row) == "fetched"
    assert mailindex.get_body(conn, "y6") is None  # shown, but not kept again


def test_due_runs_once_a_day(conn):
    assert mail_archive.due(conn, NOW)
    mail_archive.run(conn, mail_archive.policy_from({}), apply=True, now=NOW)
    assert not mail_archive.due(conn, NOW + timedelta(hours=3))
    assert mail_archive.due(conn, NOW + timedelta(hours=25))
    assert mail_archive.run_if_due(conn, {"mail_archive": {"auto": False}}) is None


def test_an_older_database_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.executescript(
        "CREATE TABLE bodies (gm_msgid TEXT PRIMARY KEY, body TEXT NOT NULL, stored_at TEXT NOT NULL);"
        "INSERT INTO bodies VALUES ('1', 'kept text', 't');"
        "CREATE TABLE messages (gm_msgid TEXT PRIMARY KEY, uid INTEGER NOT NULL, thread_id TEXT,"
        " message_id TEXT, sender TEXT NOT NULL DEFAULT '', sender_name TEXT NOT NULL DEFAULT '',"
        " recipients TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL DEFAULT '', sent_at TEXT,"
        " labels TEXT NOT NULL DEFAULT '[]', in_inbox INTEGER NOT NULL DEFAULT 0,"
        " unread INTEGER NOT NULL DEFAULT 0, size INTEGER NOT NULL DEFAULT 0,"
        " excerpt TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', reviewed_at TEXT,"
        " first_indexed_at TEXT NOT NULL, updated_at TEXT NOT NULL, gone INTEGER NOT NULL DEFAULT 0);"
    )
    raw.commit()
    raw.close()
    conn = mailindex.connect(path)
    assert mailindex.get_body(conn, "1") == "kept text"
    assert conn.execute("SELECT archive_stage FROM messages").fetchall() == []
    mailindex.store_body(conn, "2", "more", "zlib")
    assert mailindex.get_body(conn, "2") == "more"


def test_vectors_are_deleted_at_their_stage_and_archived_text_is_not_re_embedded(
    tmp_path, monkeypatch
):
    pytest.importorskip("qdrant_client")
    from intake import semantic

    monkeypatch.setattr(
        semantic,
        "embed",
        lambda texts, cfg: [[float(t.lower().count("milk")) + 0.1, 1.0] for t in texts],
    )
    conn = mailindex.connect(tmp_path / "m.db")
    for msgid in ("a", "b"):
        conn.execute(
            "INSERT INTO messages (gm_msgid, uid, sender, subject, excerpt, sent_at, "
            "first_indexed_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (msgid, ord(msgid), "x@y.com", "milk", "milk milk", sent(100), "t", "t"),
        )  # fmt: skip
    conn.commit()
    cfg = semantic.SemanticConfig(path=tmp_path / "vec")
    assert semantic.embed_index(conn, cfg).embedded == 2
    assert len(semantic.search(conn, cfg, "milk", limit=5)) == 2

    conn.execute("UPDATE messages SET archive_stage=2, excerpt='' WHERE gm_msgid='a'")
    conn.commit()
    again = semantic.embed_index(conn, cfg)
    assert again.embedded == 0 and again.removed == 0  # a's text is gone, but its vectors stay
    assert len(semantic.search(conn, cfg, "milk", limit=5)) == 2

    semantic.delete_vectors(cfg, ["a"])
    assert [h.gm_msgid for h in semantic.search(conn, cfg, "milk", limit=5)] == ["b"]
