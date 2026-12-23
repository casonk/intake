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


def accessed(conn, msgid, days_ago):
    mailindex.touch(conn, "mail", msgid, sent(days_ago))


def test_a_recently_opened_message_is_held_back_and_an_idle_one_ages_normally(conn):
    policy = mail_archive.policy_from({})
    accessed(conn, "old", 3)  # 3+ years old, but opened three days ago
    accessed(conn, "y6", 400)  # opened 400 days ago: idle long enough for zlib, not lzma
    plan = mail_archive.run(conn, policy, apply=True, now=NOW)
    got = codecs(conn)
    assert got["old"] == "none" and got["y6"] == "zlib" and got["y11"] == "lzma"
    assert plan.held_back >= 1
    # once it has sat untouched long enough it goes down the tiers like any other
    mail_archive.run(conn, policy, apply=True, now=NOW + timedelta(days=200))
    assert codecs(conn)["old"] == "zlib"
    mail_archive.run(conn, policy, apply=True, now=NOW + timedelta(days=800))
    assert codecs(conn)["old"] == "lzma" and mailindex.get_body(conn, "old") == TEXT


def test_opening_a_message_delays_its_staged_deletion(conn):
    policy = mail_archive.policy_from({"mail_archive": {"delete": True}})
    accessed(conn, "y6", 2)
    accessed(conn, "y11", 2000)  # idle ~5.5 years: stage 1 only
    report = mail_archive.run(conn, policy, apply=True, now=NOW, delete_vectors=lambda ids: None)
    stage = {r["gm_msgid"]: r["archive_stage"] for r in conn.execute("SELECT * FROM messages")}
    assert stage["y6"] == 0 and mailindex.get_body(conn, "y6") == TEXT
    assert stage["y11"] == 1 and report.held_back >= 1


def test_showing_a_message_records_the_access_and_restores_a_compressed_body(conn):
    from intake import semantic_show

    mail_archive.run(conn, mail_archive.policy_from({}), apply=True, now=NOW)
    assert codecs(conn)["old"] == "lzma"
    record = semantic_show.show_mail(conn, "old", bodies=None)
    assert record["text"] == TEXT
    assert codecs(conn)["old"] == "none"  # opened: back to plain until it is idle again
    row = conn.execute("SELECT last_accessed_at FROM access WHERE ref='old'").fetchone()
    assert row is not None


def make_ocr(tmp_path):
    from intake.db import init_db

    ocr = init_db(tmp_path / "intake.db")
    for filename, scan_date, text in (
        ("new.jpg", "2026-12-01", "milk"),
        ("old.jpg", "2005-01-01", "milk"),
        ("opened.jpg", "2005-01-02", "milk"),
    ):
        ocr.execute(
            "INSERT INTO receipts (filename, scan_date, merchant, category, receipt_dir, raw_text, "
            "translated_text, processed_at) VALUES (?,?,?,?,?,?,?,?)",
            (filename, scan_date, "Shop", "grocery", f"g/{filename}", text, "", "t"),
        )
    ocr.commit()
    return ocr


def test_old_scans_lose_only_their_search_vectors_and_opening_one_brings_them_back(
    tmp_path, conn, monkeypatch
):
    pytest.importorskip("qdrant_client")
    from intake import semantic, semantic_ocr

    monkeypatch.setattr(
        semantic_ocr,
        "embed",
        lambda texts, cfg: [[float(t.lower().count("milk")) + 0.1, 1.0] for t in texts],
    )
    ocr = make_ocr(tmp_path)
    ids = {r["filename"]: r["id"] for r in ocr.execute("SELECT id, filename FROM receipts")}
    cfg = semantic.SemanticConfig(path=tmp_path / "vec")
    assert semantic_ocr.embed_ocr(ocr, cfg).embedded == 3
    mailindex.touch(conn, "ocr", f"receipts:{ids['opened.jpg']}", sent(5))  # opened days ago

    policy = mail_archive.policy_from({"mail_archive": {"delete": True}})
    off = mail_archive.policy_from({})
    assert mail_archive.run_ocr(ocr, conn, off, now=NOW).retired == 0  # deletion is opt-in
    plan = mail_archive.run_ocr(ocr, conn, policy, now=NOW)
    assert (plan.retired, plan.held_back) == (1, 1) and not mailindex.retired_ocr(conn)

    deleter = lambda keys: semantic_ocr.delete_ocr_vectors(cfg, keys)  # noqa: E731
    done = mail_archive.run_ocr(ocr, conn, policy, apply=True, now=NOW, delete_vectors=deleter)
    assert done.retired == 1 and mailindex.retired_ocr(conn) == {f"receipts:{ids['old.jpg']}"}
    found = {h.row["filename"] for h in semantic_ocr.search_ocr(ocr, cfg, "milk", limit=5)}
    assert found == {"new.jpg", "opened.jpg"}  # the retired scan is no longer found by meaning
    assert (
        ocr.execute("SELECT raw_text FROM receipts WHERE filename='old.jpg'").fetchone()[0]
        == "milk"
    )

    # a later embed leaves it retired; opening it lifts the retirement and the next embed restores it
    assert semantic_ocr.embed_ocr(ocr, cfg, skip=mailindex.retired_ocr(conn)).embedded == 0
    mailindex.touch(conn, "ocr", f"receipts:{ids['old.jpg']}")
    assert not mailindex.retired_ocr(conn)
    assert semantic_ocr.embed_ocr(ocr, cfg, skip=mailindex.retired_ocr(conn)).embedded == 1
    assert "old.jpg" in {
        h.row["filename"] for h in semantic_ocr.search_ocr(ocr, cfg, "milk", limit=5)
    }


def test_ocr_vector_years_is_validated():
    assert mail_archive.policy_from({"mail_archive": {"ocr_vector_years": 0}}).ocr_vector_years == 0
    with pytest.raises(mail_archive.ArchiveError):
        mail_archive.policy_from({"mail_archive": {"ocr_vector_years": -1}})


def test_condense_text_keeps_what_is_unique_to_the_message():
    thread = (
        "Thanks, that works for me.\n\n> earlier quoted line\n"
        "https://tracking.example.com/x?y=1\nSee you Tuesday.\n\n"
        "On Mon, Dec 1, 2025 at 9:00 AM Ann <a@x.com> wrote:\nthe older message body\n"
    )
    assert mail_archive.condense_text(thread) == "Thanks, that works for me.\n\nSee you Tuesday."
    assert mail_archive.condense_text(
        "Body text that is plenty long enough to keep as it is.\n-- \nAnn\n555"
    ) == ("Body text that is plenty long enough to keep as it is.")
    quoted_only = (
        "> a\n> b\nOn Mon, Dec 1, 2025 at 9:00 AM Ann wrote:\nall of it was quoted text here"
    )
    assert mail_archive.condense_text(quoted_only) == quoted_only  # never shrinks to nothing
    assert len(mail_archive.condense_text("word " * 5000)) == mail_archive.CONDENSED_MAX_CHARS


def put(conn, msgid, days, body, gone=0, labels="[]"):
    conn.execute(
        "INSERT INTO messages (gm_msgid, uid, sender, subject, excerpt, sent_at, gone, "
        "first_indexed_at, updated_at, labels) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (msgid, abs(hash(msgid)) % 10**6, "a@x.com", "s", "ex", sent(days), gone, "t", "t", labels),
    )
    mailindex.store_body(conn, msgid, body)
    conn.commit()


REPLY = "A real reply that is plenty long enough to keep as it is."
QUOTED = REPLY + "\n> quoted\n" + "> more quoted line\n" * 30


def test_lossy_condensing_is_opt_in_age_and_access_based_and_waits_for_gone_mail(tmp_path):
    c = mailindex.connect(tmp_path / "l.db")
    put(c, "live4", 4 * 366, QUOTED)
    put(c, "gone4", 4 * 366, QUOTED, gone=1)  # 4 years old: 3y + the 1y wait for gone mail
    put(c, "young", 2 * 366, QUOTED)
    put(c, "opened", 5 * 366, QUOTED)
    mailindex.touch(c, "mail", "opened", sent(10))
    off = mail_archive.run(c, mail_archive.policy_from({}), apply=True, now=NOW)
    assert off.condensed == 0 and not mailindex.is_condensed(c, "live4")  # off by default
    on = mail_archive.policy_from({"mail_archive": {"lossy": True}})
    done = mail_archive.run(c, on, apply=True, now=NOW)
    assert done.condensed == 2  # the live one and the gone one
    assert mailindex.is_condensed(c, "live4") and not mailindex.is_condensed(c, "young")
    assert not mailindex.is_condensed(c, "opened")  # opened ten days ago
    assert mailindex.get_body(c, "live4") == REPLY
    assert mailindex.is_condensed(c, "gone4")  # 4y >= 3y + 1y
    again = mail_archive.run(c, on, apply=True, now=NOW)
    assert again.condensed == 0  # idempotent


def test_opening_a_condensed_live_message_restores_the_original_and_gone_keeps_the_note(tmp_path):
    from intake import semantic, semantic_show

    c = mailindex.connect(tmp_path / "l.db")
    put(c, "live", 5 * 366, QUOTED)
    put(c, "gone", 5 * 366, QUOTED, gone=1)
    mail_archive.run(
        c, mail_archive.policy_from({"mail_archive": {"lossy": True}}), apply=True, now=NOW
    )
    assert mailindex.is_condensed(c, "live") and mailindex.is_condensed(c, "gone")

    class Mailbox:
        def get(self, row):
            return "the full original message " + "x" * 50

        def close(self):
            pass

    full = semantic_show.show_mail(c, "live", bodies=semantic.CachedBodies(c, Mailbox()))
    assert full["text"].startswith("the full original") and full["notes"] == []
    assert not mailindex.is_condensed(c, "live")  # stored whole again
    kept = semantic_show.show_mail(c, "gone", bodies=semantic.CachedBodies(c, Mailbox()))
    assert kept["text"] == REPLY
    assert any("condensed copy" in n and "no longer available" in n for n in kept["notes"])


def test_lossy_settings_are_validated():
    ok = mail_archive.policy_from({"mail_archive": {"lossy": True, "condense_after_years": 2}})
    assert ok.lossy and ok.condense_after_years == 2
    with pytest.raises(mail_archive.ArchiveError):
        mail_archive.policy_from({"mail_archive": {"condense_after_years": 0}})
    # with lossy and delete both on, condensing must precede deleting (finance waits 10 years)
    with pytest.raises(mail_archive.ArchiveError):
        mail_archive.policy_from({"mail_archive": {"lossy": True, "delete": True}})
    assert mail_archive.policy_from(
        {"mail_archive": {"lossy": True, "delete": True, "delete_after_years": [12, 15]}}
    ).lossy


def test_reading_a_scan_through_snowbridge_counts_as_opening_it(tmp_path, conn):
    import os

    ocr = make_ocr(tmp_path)
    root = tmp_path / "share"
    (root / "g").mkdir(parents=True)
    ancient = (NOW - timedelta(days=9000)).timestamp()
    recent = (NOW - timedelta(days=4)).timestamp()
    for name, atime in (("new.jpg", ancient), ("old.jpg", ancient), ("opened.jpg", recent)):
        f = root / "g" / name
        f.write_text("x")
        os.utime(f, (atime, atime))  # atime is what the share's file system records on a read
    policy = mail_archive.policy_from({"mail_archive": {"delete": True}})
    stub = lambda keys: None  # noqa: E731

    plan = mail_archive.run_ocr(ocr, conn, policy, now=NOW, delete_vectors=stub, receipt_root=root)
    assert (plan.retired, plan.held_back) == (1, 1)  # opened.jpg was read four days ago
    blind = mail_archive.policy_from({"mail_archive": {"delete": True, "count_file_reads": False}})
    assert mail_archive.run_ocr(ocr, conn, blind, now=NOW, receipt_root=root).retired == 2
    assert mail_archive.run_ocr(ocr, conn, policy, now=NOW, receipt_root=None).retired == 2
    # a file that is not on the share says nothing, so it cannot hold a scan back
    (root / "g" / "opened.jpg").unlink()
    assert mail_archive.run_ocr(ocr, conn, policy, now=NOW, receipt_root=root).retired == 2

    done = mail_archive.run_ocr(
        ocr, conn, policy, apply=True, now=NOW, delete_vectors=stub, receipt_root=root
    )
    assert done.retired == 2 and len(mailindex.retired_ocr(conn)) == 2
    # later someone opens one of the retired scans in File Browser: it is brought back
    later = NOW + timedelta(days=10)
    os.utime(root / "g" / "old.jpg", (later.timestamp(), later.timestamp()))
    back = mail_archive.run_ocr(
        ocr, conn, policy, apply=True, now=later, delete_vectors=stub, receipt_root=root
    )
    assert back.restored == 1 and len(mailindex.retired_ocr(conn)) == 1
    assert (
        mail_archive.run_ocr(ocr, conn, policy, apply=True, now=later, receipt_root=root).restored
        == 0
    )


def test_finance_mail_is_condensed_later_than_the_rest(tmp_path):
    c = mailindex.connect(tmp_path / "f.db")
    put(c, "plain", 6 * 366, QUOTED)
    put(c, "money", 6 * 366, QUOTED, labels='["intake/processed"]')
    put(c, "oldmoney", 11 * 366, QUOTED, labels='["Intake/Processed"]')
    on = mail_archive.policy_from(
        {"mail_archive": {"lossy": True, "condense_after_years": 5, "gone_wait_years": 0}}
    )
    assert on.finance_condense_years == 10
    done = mail_archive.run(c, on, apply=True, now=NOW)
    assert done.condensed == 2
    assert mailindex.is_condensed(c, "plain") and mailindex.is_condensed(c, "oldmoney")
    assert not mailindex.is_condensed(c, "money")  # finance waits for 10 years
    with pytest.raises(mail_archive.ArchiveError):
        mail_archive.policy_from(
            {"mail_archive": {"condense_after_years": 6, "finance_condense_years": 5}}
        )
    with pytest.raises(mail_archive.ArchiveError):  # with delete on, it must precede stage one
        mail_archive.policy_from({"mail_archive": {"delete": True, "lossy": True}})


@pytest.mark.parametrize(
    "value", ["intake/processed", "", [], [""], ["  "], [1], ["ok", None], 5, {"a": 1}]
)
def test_malformed_finance_labels_are_refused(value):
    with pytest.raises(mail_archive.ArchiveError, match="finance_labels"):
        mail_archive.policy_from({"mail_archive": {"finance_labels": value}})


@pytest.mark.parametrize("stored", ["not json", "5", "null", '"intake/processed"', "[1", "{}"])
def test_unreadable_stored_labels_are_never_condensed(tmp_path, stored):
    conn = mailindex.connect(tmp_path / "idx.db")
    body = "A line of the message that matters.\n> quoted\n" * 20
    mailindex.upsert(
        conn,
        {"gm_msgid": "1", "uid": 1, "sent_at": "2000-01-01T00:00:00+00:00", "labels": []},
    )
    mailindex.store_body(conn, "1", body)
    conn.execute("UPDATE messages SET labels=?", (stored,))
    conn.commit()
    policy = mail_archive.policy_from({"mail_archive": {"lossy": True}})

    report = mail_archive.run(conn, policy, apply=True, now=NOW)

    assert report.condensed == 0
    row = conn.execute("SELECT body, codec, data, condensed FROM bodies").fetchone()
    assert not row["condensed"]
    assert "> quoted" in mailindex.unpack_body(row["body"], row["codec"], row["data"])
    conn.close()
