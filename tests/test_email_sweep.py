"""The one-off sweep of old automated mail (``intake email sweep``)."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from intake import cli, inbox_triage
from intake.db import init_db


def raw(sender, subject, **extra):
    lines = [f"From: {sender}", f"Subject: {subject}", f"Message-ID: <{subject}@x>"]
    lines += [f"{k.replace('_', '-')}: {v}" for k, v in extra.items()]
    return ("\n".join(lines) + "\n\n").encode()


MESSAGES = {
    1: raw("friend@example.org", "Hello"),
    2: raw("a@shop.example", "Winter sale", List_Unsubscribe="<x>"),
    3: raw("automated@airbnb.com", "Your reservation is confirmed"),
    4: raw("noreply@service.example", "Data ready"),
}


class Imap:
    def __init__(self):
        self.searches, self.expunged = [], False

    def select(self, mailbox, readonly=False):
        self.readonly = readonly
        return ("OK", [b"1"])

    def uid(self, command, *args):
        if command == "search":
            self.searches.append(args[1:])
            return ("OK", [b"4 3 2 1"])
        return ("OK", [MESSAGES[int(args[0])]])

    def expunge(self):
        self.expunged = True


@pytest.fixture()
def env(tmp_path, monkeypatch):
    conn, moved = Imap(), []

    @contextmanager
    def connection(config):
        yield conn

    config = SimpleNamespace(
        imap=SimpleNamespace(mailboxes=["INBOX"], search_charset=None, username="me@example.com")
    )
    sr = SimpleNamespace(
        load_config=lambda path: config,
        validate_imap=lambda c: None,
        open_imap_connection=connection,
        parse_int_uid_list=lambda data: [int(x) for x in data[0].split()],
        extract_fetch_payload=lambda fetched: fetched[0],
        decode_mime_header=lambda v: str(v or ""),
        move_message=lambda c, uid, label: moved.append((uid, label)),
    )
    settings = {"email": {"shock_relay_config": "relay.yaml"}, "db_path": str(tmp_path / "db")}
    monkeypatch.setattr(cli, "_load_settings", lambda: settings)
    monkeypatch.setattr("intake.logsetup.setup_file_logging", lambda *a, **k: None)
    monkeypatch.setattr("intake.email._load_shock_relay", lambda path: sr)
    monkeypatch.setattr(inbox_triage, "_KEPT_LOGGED", set())

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["intake", "email", "sweep", *argv])
        cli.main()

    return SimpleNamespace(run=run, conn=conn, moved=moved, sr=sr, config=config, tmp=tmp_path)


def test_it_only_plans_unless_told_to_apply(env, capsys):
    env.run()
    out = capsys.readouterr().out
    assert "2 would file, 2 kept" in out and "Plan only" in out
    assert env.moved == [] and env.conn.readonly
    assert env.conn.searches[0][0] == "BEFORE"


def test_apply_files_oldest_first_and_leaves_trip_and_personal_mail(env, capsys):
    env.run("--apply", "--older-than-days", "30")
    assert env.moved == [(2, "intake/promos"), (4, "intake/notices")]
    assert env.conn.expunged and "2 filed" in capsys.readouterr().out


def test_the_limit_counts_filed_mail_so_later_runs_get_further(env):
    env.run("--apply", "--limit", "1")
    env.run("--apply", "--limit", "1")
    assert env.moved == [(2, "intake/promos"), (4, "intake/notices")]


def test_the_age_must_be_positive(env):
    with pytest.raises(SystemExit, match="at least 1"):
        env.run("--older-than-days", "0")
    with pytest.raises(ValueError, match="at least 1"):
        inbox_triage.run_triage(
            env.sr, env.config, {}, init_db(env.tmp / "x.db"), older_than_days=0
        )
