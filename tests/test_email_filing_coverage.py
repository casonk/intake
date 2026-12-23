"""Filing GitHub notification mail, and the card, Schwab, booking and ride mail parsers."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from intake import email as intake_email
from intake import email_finance as finance


class Imap:
    def __init__(self, messages, select_ok=True, search_ok=True):
        self.messages, self.select_ok, self.search_ok = messages, select_ok, search_ok
        self.expunged = False

    def select(self, mailbox, readonly=False):
        return ("OK" if self.select_ok else "NO", [b"1"])

    def uid(self, command, *args):
        if command == "search":
            status = "OK" if self.search_ok else "NO"
            return (status, [b" ".join(str(u).encode() for u in self.messages)])
        return ("OK", [self.messages[int(args[0])]])

    def expunge(self):
        self.expunged = True


def mail(sender, subject):
    return f"From: {sender}\nSubject: {subject}\n\n".encode()


def file_github(conn, monkeypatch, *, dry_run=False, **email_cfg):
    moved = []
    for name in ("_file_message_to_processed_label", "_move_message_without_marking_read"):
        monkeypatch.setattr(
            intake_email,
            name,
            lambda sr, c, uid, *, source_mailbox, processed_label, _n=name: (
                moved.append((uid, processed_label, _n.startswith("_file"))) or True
            ),
        )

    @contextmanager
    def connection(config):
        yield conn

    sr = SimpleNamespace(
        open_imap_connection=connection,
        build_search_terms=lambda **kw: ["ALL"],
        parse_int_uid_list=lambda data: [int(x) for x in data[0].split()],
        extract_fetch_payload=lambda fetched: fetched[0],
        decode_mime_header=lambda v: str(v or ""),
    )
    config = SimpleNamespace(imap=SimpleNamespace(mailboxes=["INBOX"], search_charset=None))
    filed = intake_email._file_codecov_notifications(
        sr,
        config,
        {"email": email_cfg},
        since_days=1,
        limit=10,
        dry_run=dry_run,
        verbose=True,
    )
    return filed, moved


MESSAGES = {
    1: mail('"codecov[bot]" <notifications@github.com>', "Re: a pull request"),
    2: mail("bot <notifications@github.com>", "[o/r] Run failed: CI - main"),
    3: mail("a person <notifications@github.com>", "Re: an issue"),
    4: b"",
}


def test_codecov_mail_is_filed_read_and_ci_mail_unread(monkeypatch, capsys):
    conn = Imap(MESSAGES)
    filed, moved = file_github(conn, monkeypatch)
    assert filed == 2 and conn.expunged
    assert moved == [(1, "GitHub/Codecov", True), (2, "GitHub/CI", False)]
    assert "Codecov filed" in capsys.readouterr().out


def test_a_blank_label_or_a_dry_run_moves_nothing(monkeypatch, capsys):
    conn = Imap(MESSAGES)
    filed, moved = file_github(conn, monkeypatch, dry_run=True, ci_label="")
    assert filed == 1 and moved == [] and not conn.expunged
    assert "would file" in capsys.readouterr().out
    assert file_github(conn, monkeypatch, ci_label="", codecov_label="") == (0, [])


@pytest.mark.parametrize("broken", [{"select_ok": False}, {"search_ok": False}])
def test_an_unusable_mailbox_files_nothing(monkeypatch, broken):
    assert file_github(Imap(MESSAGES, **broken), monkeypatch) == (0, [])


SCHWAB = "Schwab <donotreply@mail.schwab.com>"
AMEX = "Amex <americanexpress@welcome.americanexpress.com>"


@pytest.mark.parametrize(
    "subject,sender,body,processed_by",
    [
        ("Your eConfirms are ready", SCHWAB, "", "email-schwab-econfirm"),
        ("Loan initiated: today", SCHWAB, "A margin loan. AMOUNT $1,000.00", "email-schwab-margin-loan"),
        ("Confirmed: your request", SCHWAB, "Your funds transfer", "email-schwab-transfer"),
        ("A tender offer for you", SCHWAB, "details", "email-schwab-tender-offer"),
        ("Third-party access preferences", SCHWAB, "", "email-schwab"),
        ("Weekly Account Snapshot", AMEX, "", "email-account-snapshot"),
        ("Terms of Service update", AMEX, "", "email-terms-update"),
        ("A message from your host", "H <a@property.booking.com>", "hi", "email-booking-correspondence"),
    ],
)  # fmt: skip
def test_account_notices_are_documents(subject, sender, body, processed_by):
    parsed = finance._extract_recent_account_activity_email(subject, sender, body)
    assert parsed["processed_by"].startswith(processed_by)
    assert "total" not in parsed


@pytest.mark.parametrize(
    "subject,sender",
    [
        ("SMBC Trust Bank Notification of Card Transaction", "service@smbctb.co.jp"),
        ("Binance.US | Your USD deposit is available to use", "do-not-reply@post.binance.us"),
    ],
)
def test_a_notice_without_the_expected_figures_is_not_parsed(subject, sender):
    assert finance._extract_recent_account_activity_email(subject, sender, "nothing here") is None


def test_receipts_missing_an_amount_are_not_parsed():
    assert (
        finance._extract_booking_receipt_email(
            "This is your receipt", "noreply-payments@booking.com", "Property name\nInn\n"
        )
        is None
    )
    assert (
        finance._extract_uber_ride_receipt_email(
            "Your Tuesday trip with Uber", "noreply@uber.com", "no total line"
        )
        is None
    )


@pytest.mark.parametrize(
    "subject,sender",
    [("Our Black Friday campaign", "info@smbctb.co.jp"), ("Your plan will renew", "customerservice@tello.com")],
)  # fmt: skip
def test_known_non_receipt_notices(subject, sender):
    assert finance._is_known_non_receipt_notice(subject, sender, "")


@pytest.mark.parametrize(
    "subject,sender",
    [("Interest rate update", "noreply@info.wise.com"), ("Target has been reached", "noreply@wise.com")],
)  # fmt: skip
def test_wise_rate_notices_are_not_receipts(subject, sender):
    assert finance._is_known_non_receipt_notice(subject, sender, "")


@pytest.mark.parametrize(
    "subject,sender,processed_by",
    [
        ("Your coverage resumes", "customerservice@e.progressive.com", "email-progressive-policy-status"),
        ("Your booking is confirmed", "noreply@booking.com", "email-booking-confirmation"),
    ],
)  # fmt: skip
def test_policy_and_booking_notices(subject, sender, processed_by):
    parsed = finance._extract_recent_account_activity_email(subject, sender, "")
    assert parsed["processed_by"] == processed_by and "total" not in parsed


@pytest.mark.parametrize("status", ["unmatched-rechecked", "triage-keep"])
def test_an_already_judged_message_is_only_filed_as_a_notice(tmp_path, monkeypatch, capsys, status):
    from intake.db import init_db, record_email_receipt

    db = init_db(tmp_path / "db.sqlite")
    status = intake_email.UNMATCHED_RECHECKED_STATUS if status == "unmatched-rechecked" else status
    record_email_receipt(db, 5, "INBOX", "<m@x>", "s", "shop@example.com", "", 0, status=status)

    @contextmanager
    def connection(config):
        yield Imap({5: b"From: shop@example.com\nSubject: s\nMessage-ID: <m@x>\n\nbody\n"})

    sr = SimpleNamespace(
        load_config=lambda path: SimpleNamespace(
            imap=SimpleNamespace(mailboxes=["INBOX"], search_charset=None)
        ),
        validate_imap=lambda config: None,
        open_imap_connection=connection,
        extract_fetch_payload=lambda fetched: fetched[0],
        decode_mime_header=lambda v: str(v or ""),
    )
    monkeypatch.setattr(intake_email, "_load_shock_relay", lambda path: sr)
    monkeypatch.setattr(intake_email, "_search_receipt_uids", lambda *a, **k: [5])
    monkeypatch.setattr(intake_email, "_file_unmatched_notice", lambda *a, **k: True)
    monkeypatch.setattr(intake_email, "_process_reply_messages", lambda *a, **k: 0)

    def broken(*args, **kwargs):
        raise RuntimeError("labels unavailable")

    monkeypatch.setattr(intake_email, "_file_codecov_notifications", broken)
    settings = {
        "receipt_dir": str(tmp_path / "r"),
        "email": {"shock_relay_config": "relay.yaml"},
    }
    result = intake_email.fetch_receipts(settings, db, verbose=True)
    out = capsys.readouterr().out
    assert result.skipped == 1 and "filed to notices" in out
    assert "Codecov mail filing degraded: labels unavailable" in out
    db.close()
