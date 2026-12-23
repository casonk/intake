"""`intake show`: the full record behind a hit, from the mailbox body or the saved text."""

from __future__ import annotations

import pytest

from intake import mailindex, semantic_show
from intake.db import init_db
from intake.semantic import SemanticError


class FakeBodies:
    def get(self, row):
        return "the full body" if row["gm_msgid"] == "1" else None


@pytest.fixture()
def conns(tmp_path):
    ocr = init_db(tmp_path / "intake.db")
    ocr.execute(
        "INSERT INTO receipts (filename, scan_date, merchant, category, receipt_dir, raw_text, "
        "translated_text, processed_at) VALUES (?,?,?,?,?,?,?,?)",
        ("a b.jpg", "2026-01-01", "Shop", "grocery", "grocery/a b.jpg", "milk", "leche", "t"),
    )
    ocr.execute(
        "INSERT INTO letters (filename, scan_date, sender, subject, category, receipt_dir, "
        "raw_text, processed_at) VALUES (?,?,?,?,?,?,?,?)",
        ("l.jpg", "2026-01-04", "Registrar", "Balance due", "letters/x", "letters/x/l.jpg", "", "t"),
    )  # fmt: skip
    ocr.commit()
    mail = mailindex.connect(tmp_path / "mail.db")
    for msgid, gone, thread in (("1", 0, "255"), ("2", 0, "256"), ("3", 1, None)):
        mail.execute(
            "INSERT INTO messages (gm_msgid, uid, thread_id, sender, sender_name, subject, "
            "sent_at, excerpt, gone, labels, first_indexed_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (msgid, int(msgid), thread, "a@x.com", "Ann", f"Subject {msgid}", "2026-02-01T10:30:00",
             "the excerpt", gone, '["INBOX"]', "t", "t"),
        )  # fmt: skip
    mail.commit()
    return mail, ocr


def test_a_live_mail_shows_its_body_and_a_gmail_link(conns):
    mail, _ = conns
    record = semantic_show.show_mail(mail, "1", bodies=FakeBodies())
    assert record["text"] == "the full body" and record["text_origin"] == "mailbox"
    assert record["url"].endswith("#all/ff") and record["notes"] == []
    assert ["From", "Ann <a@x.com>"] in record["meta"]


def test_unreadable_and_gone_mail_fall_back_to_the_excerpt_and_say_so(conns):
    mail, _ = conns
    unreadable = semantic_show.show_mail(mail, "2", bodies=FakeBodies())
    assert unreadable["text"] == "the excerpt" and "could not be read" in unreadable["notes"][0]
    gone = semantic_show.show_mail(mail, "3", bodies=None)
    assert gone["text_origin"] == "excerpt" and "left the mailbox" in gone["notes"][0]
    assert gone["url"] == ""
    with pytest.raises(SemanticError):
        semantic_show.show_mail(mail, "999")


def test_a_scan_shows_its_text_translation_and_file_link(conns):
    _, ocr = conns
    row_id = ocr.execute("SELECT id FROM receipts").fetchone()[0]
    record = semantic_show.show_scan(
        ocr, "receipts", row_id, base_url="https://f.example", root_path="receipt"
    )
    assert record["text"] == "milk" and record["translation"] == "leche"
    assert record["url"] == "https://f.example/files/receipt/grocery/a%20b.jpg"
    letter_id = ocr.execute("SELECT id FROM letters").fetchone()[0]
    blank = semantic_show.show_scan(ocr, "letters", letter_id, base_url=None, root_path="r")
    assert blank["notes"] == ["No text was read from this scan."] and blank["url"] == ""
    with pytest.raises(SemanticError):
        semantic_show.show_scan(ocr, "photos", 1, base_url=None, root_path="r")
    with pytest.raises(SemanticError):
        semantic_show.show_scan(ocr, "receipts", 9999, base_url=None, root_path="r")


def test_unreadable_stored_labels_are_shown_as_none(tmp_path, monkeypatch):
    from intake import mailindex, semantic_show

    conn = mailindex.connect(tmp_path / "labels.db")
    mailindex.upsert(
        conn,
        {"gm_msgid": "9", "uid": 9, "sender": "a@example.com", "subject": "s", "labels": "[]"},
    )
    conn.execute("UPDATE messages SET labels='not json' WHERE gm_msgid='9'")
    monkeypatch.setattr(mailindex, "row_queue", lambda row: "needs")  # it parses labels too
    record = semantic_show.show_mail(conn, "9")
    assert not any("not json" in str(value) for _, value in record["meta"])
    conn.close()
