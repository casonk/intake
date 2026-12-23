"""Per-sender rules: added on the review page, followed by Inbox triage."""

from __future__ import annotations

from email.message import Message
from urllib.parse import urlencode

import pytest

from intake import inbox_triage
from intake import mailindex as mi
from intake.review_web import MailApp

HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "Origin": "https://host.example",
    "Host": "host.example",
}
SENDER = "shop@example.com"


@pytest.fixture()
def app(tmp_path):
    path = tmp_path / "mail.db"
    conn = mi.connect(path)
    mi.upsert(conn, {"gm_msgid": "1", "uid": 1, "sender": SENDER, "labels": ["\\Inbox"]})
    mi.upsert(conn, {"gm_msgid": "2", "uid": 2, "labels": ["\\Inbox"]})
    conn.commit()
    conn.close()
    return MailApp(path)


def post(app, path, **fields):
    body = urlencode({"csrf": app.csrf_token, **fields}).encode()
    return app.post(path, body, headers=HEADERS, cookie_header=f"intake_csrf={app.csrf_token}")


def rules(app):
    conn = mi.connect(app.db_path)
    try:
        return mi.sender_rules(conn)
    finally:
        conn.close()


def text(app, path):
    return app.get(path).body.decode()


def test_a_rule_is_added_from_a_message_listed_changed_and_removed(app):
    assert "Save rule" in text(app, "/mail/m/1") and "No rules yet" in text(app, "/mail/rules")
    response = post(app, "/mail/m/1/rule", queue="promos")
    assert response.headers["Location"] == "/mail/m/1?done=ruled"
    post(app, "/mail/m/1/rule", queue="keep")
    assert rules(app) == {SENDER: "keep"}
    assert 'value="keep" selected' in text(app, "/mail/m/1") and SENDER in text(app, "/mail/rules")
    assert post(app, "/mail/rules/delete", sender=SENDER).status == 303
    assert rules(app) == {}


def test_an_unknown_choice_or_a_message_without_a_sender_makes_no_rule(app):
    assert post(app, "/mail/m/1/rule", queue="trash").status == 404
    assert post(app, "/mail/m/2/rule", queue="promos").status == 404
    assert "Save rule" not in text(app, "/mail/m/2") and rules(app) == {}


def headers(subject, **extra):
    msg = Message()
    msg["From"], msg["Subject"] = f"Shop <{SENDER}>", subject
    for key, value in extra.items():
        msg[key.replace("_", "-")] = value
    return msg


def classify(subject, rule, **extra):
    return inbox_triage.classify_headers(headers(subject, **extra), sender_rules={SENDER: rule})


@pytest.mark.parametrize("rule,kind", [("promos", "promo"), ("notices", "notice")])
def test_a_filing_rule_files_mail_the_headers_would_keep(rule, kind):
    decision = classify("Hello there", rule)
    assert (decision.kind, decision.label) == (kind, f"intake/{rule}")


def test_a_filing_rule_never_hides_money_security_or_career_mail():
    for subject in ("Your receipt", "Security alert", "Your application status"):
        assert classify(subject, "promos").kind == "keep"


def test_a_keep_rule_beats_bulk_headers():
    assert classify("Winter sale", "keep", List_Unsubscribe="<x>").kind == "keep"


def test_triage_reads_the_saved_rules_and_copes_without_an_index(tmp_path, app):
    assert inbox_triage._sender_rules({"mail_index": {"path": str(tmp_path / "none.db")}}) == {}
    post(app, "/mail/m/1/rule", queue="notices")
    assert inbox_triage._sender_rules({"mail_index": {"path": str(app.db_path)}}) == {
        SENDER: "notices"
    }
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database" * 100)
    assert inbox_triage._sender_rules({"mail_index": {"path": str(broken)}}) == {}
