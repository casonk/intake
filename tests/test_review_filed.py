"""The "Filed today" feed: what left the Inbox, or arrived already filed, in the last day."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from intake import mailindex as mi
from intake.review_web import MailApp

NOW = datetime.now(UTC).isoformat()
OLD = (datetime.now(UTC) - timedelta(days=30)).isoformat()


@pytest.fixture()
def conn(tmp_path):
    conn = mi.connect(tmp_path / "mail.db")
    yield conn
    conn.close()


def put(conn, gm, labels, sent_at=OLD):
    mi.upsert(
        conn,
        {"gm_msgid": gm, "uid": int(gm), "subject": f"S{gm}", "labels": labels, "sent_at": sent_at},
    )


def filed(conn):
    return [row["gm_msgid"] for row in mi.recently_filed(conn)]


def test_every_way_of_leaving_the_inbox_is_recorded(conn):
    for gm in ("1", "2", "3"):
        put(conn, gm, ["\\Inbox"])
    assert filed(conn) == []
    put(conn, "1", ["intake/promos"])  # a sync that re-reads the message
    mi.update_state(conn, mi.Attrs(uid=2, gm_msgid="2", labels=["intake/notices"]))
    mi.apply_local(conn, "3", add=["intake/notes"], remove=["\\Inbox"])
    assert sorted(filed(conn)) == ["1", "2", "3"]
    mi.apply_local(conn, "3", add=["\\Inbox"])  # returned: no longer filed
    put(conn, "1", ["\\Inbox"])
    assert filed(conn) == ["2"]


def test_new_mail_counts_only_if_recent_and_not_sent(conn):
    put(conn, "1", ["intake/promos"], NOW)
    put(conn, "2", ["intake/promos"], OLD)
    put(conn, "3", ["\\Sent"], NOW)
    put(conn, "4", ["\\Inbox"], NOW)
    assert filed(conn) == ["1"]
    put(conn, "1", ["intake/promos"], NOW)  # seeing it again changes nothing
    assert filed(conn) == ["1"]


def test_yesterdays_filing_drops_off_and_the_page_lists_the_rest(conn, tmp_path):
    put(conn, "1", ["intake/promos"], NOW)
    put(conn, "2", ["intake/promos"], NOW)
    conn.execute("UPDATE messages SET filed_at=? WHERE gm_msgid='2'", (OLD,))
    conn.commit()
    text = MailApp(tmp_path / "mail.db").get("/mail/filed").body.decode()
    assert "Filed in the last 24 hours" in text and "S1" in text and "S2" not in text


def test_an_older_database_gains_the_column(tmp_path):
    conn = mi.connect(tmp_path / "old.db")
    conn.execute("ALTER TABLE messages DROP COLUMN filed_at")
    conn.close()
    upgraded = mi.connect(tmp_path / "old.db")
    assert mi.recently_filed(upgraded) == []
    upgraded.close()
