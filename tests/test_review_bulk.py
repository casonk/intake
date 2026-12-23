"""Selecting several messages on the review page and acting on them together."""

from __future__ import annotations

from urllib.parse import urlencode

import pytest

from intake import mailindex as mi
from intake.mail_actions import MailActionError
from intake.review_web import MailApp

HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "Origin": "https://host.example",
    "Host": "host.example",
}


class Actions:
    def __init__(self, broken=()):
        self.calls, self.broken = [], set(broken)

    def _do(self, *call):
        self.calls.append(call)
        if call[1] in self.broken:
            raise MailActionError("no")

    def return_to_inbox(self, msgid):
        self._do("inbox", msgid)

    def file_under(self, msgid, queue):
        self._do("file", msgid, queue)

    def set_read(self, msgid, read):
        self._do("read", msgid, read)


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "mail.db"
    conn = mi.connect(path)
    for n in range(1, 8):
        mi.upsert(conn, {"gm_msgid": str(n), "uid": n, "subject": f"S{n}", "labels": ["\\Inbox"]})
    conn.commit()
    conn.close()
    return path


def post(app, fields):
    body = urlencode([("csrf", app.csrf_token), *fields]).encode()
    return app.post(
        "/mail/bulk", body, headers=HEADERS, cookie_header=f"intake_csrf={app.csrf_token}"
    )


def page(app, path="/mail/q/needs"):
    return app.get(path).body.decode()


def test_queue_rows_are_selectable_and_only_local_review_is_offered_read_only(db_path):
    text = page(MailApp(db_path))
    assert text.count('type="checkbox"') == 7 and 'action="/mail/bulk"' in text
    assert "Mark reviewed" in text and "Return to Inbox" not in text
    assert "Return to Inbox" in page(MailApp(db_path, actions=Actions()), "/mail")


def test_marking_reviewed_moves_the_selection_out_of_needs_you(db_path):
    app = MailApp(db_path)
    response = post(app, [("action", "reviewed"), ("back", "needs"), ("id", "1"), ("id", "2")])
    assert response.status == 303
    assert response.headers["Location"] == "/mail/q/needs?done_count=2&failed_count=0"
    assert page(app).count('type="checkbox"') == 5
    assert "Applied to 2 message(s)." in page(app, response.headers["Location"])


@pytest.mark.parametrize(
    "action,call",
    [
        ("inbox", ("inbox", "1")),
        ("file:promos", ("file", "1", "promos")),
        ("read", ("read", "1", True)),
        ("unread", ("read", "1", False)),
    ],
)
def test_each_mailbox_choice_reaches_its_action(db_path, action, call):
    actions = Actions()
    post(MailApp(db_path, actions=actions), [("action", action), ("back", "x"), ("id", "1")])
    assert actions.calls == [call]


def test_failures_are_counted_and_a_dead_mailbox_stops_the_run(db_path):
    actions = Actions(broken={"2", "3", "4"})
    ids = [("id", str(n)) for n in (1, 2, 3, 4, 5, 1, 99)] + [("id", "bad id")]
    response = post(MailApp(db_path, actions=actions), [("action", "read"), *ids])
    assert [c[1] for c in actions.calls] == ["1", "2", "3", "4"]
    assert response.headers["Location"] == "/mail?done_count=1&failed_count=5"
    assert "5 failed or were not attempted" in page(MailApp(db_path), response.headers["Location"])


@pytest.mark.parametrize("action", ["delete", "inbox"])
def test_unknown_or_unavailable_actions_change_nothing(db_path, action):
    assert post(MailApp(db_path), [("action", action), ("id", "1")]).status == 404


def test_bulk_needs_the_csrf_token(db_path):
    response = MailApp(db_path).post("/mail/bulk", b"action=reviewed&id=1", headers=HEADERS)
    assert response.status == 403


def test_counts_in_the_address_are_never_reflected(db_path):
    assert "script" not in page(MailApp(db_path), "/mail?done_count=<b>&failed_count=1").split(
        "</style>"
    )[1].replace('<script src="/_portfolio/chrome.js" defer></script>', "")
