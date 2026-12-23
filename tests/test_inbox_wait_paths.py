"""Uploads that are still arriving: one-shot processing and the daemon loop leave them alone."""

from __future__ import annotations

import argparse
import signal
import time

import pytest

from intake import cli, inbox_watch


def test_a_vanished_file_is_neither_tracked_nor_quiet(tmp_path):
    watch = inbox_watch.InboxWatch(1, 2)
    watch.observe([tmp_path / "gone.pdf"])
    assert watch.quiet_seconds(tmp_path / "gone.pdf") == 0.0 and not watch.due()
    assert inbox_watch.AgeWatch().quiet_seconds(tmp_path / "gone.pdf") == 0.0


def test_process_waits_for_a_file_that_just_changed(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(inbox_watch, "DEFAULT_SETTLE_SECONDS", 3600.0)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "new.pdf").write_bytes(b"%PDF-1.4 part")
    cli._cmd_process(
        argparse.Namespace(db=str(tmp_path / "db.sqlite"), dry_run=True, receipt_dir=None),
        {"receipt_dir": str(tmp_path)},
    )
    assert "Waiting: new.pdf changed too recently" in capsys.readouterr().out


class Daemon:
    """Run ``_cmd_daemon`` with no real sleeping or signals; stop after *seconds* of waiting."""

    def __init__(self, tmp_path, monkeypatch, seconds, on_second=None):
        self.handlers, self.ticks, self.passes = {}, 0, []
        self.seconds, self.on_second = seconds, on_second
        self.args = argparse.Namespace(install=False, interval=60, db=str(tmp_path / "db.sqlite"))
        monkeypatch.setattr(signal, "signal", self.handlers.__setitem__)
        monkeypatch.setattr(time, "sleep", self.sleep)
        monkeypatch.setattr(cli, "_process_inbox", self.process)
        monkeypatch.setattr(cli.sys.stdout, "reconfigure", lambda **k: None, raising=False)
        monkeypatch.setattr(cli.sys.stderr, "reconfigure", lambda **k: None, raising=False)

    def process(self, *args, **kwargs):
        self.passes.append(1)
        return 1, 0

    def sleep(self, _):
        self.ticks += 1
        if self.on_second:
            self.on_second(self.ticks)
        if self.ticks >= self.seconds:
            self.handlers[signal.SIGTERM](signal.SIGTERM, None)


def test_daemon_processes_at_the_poll_and_again_when_a_file_settles(tmp_path, monkeypatch, capsys):
    upload = tmp_path / "inbox" / "a.pdf"
    upload.parent.mkdir()

    def arrive(tick):
        if tick == 1:
            upload.write_bytes(b"%PDF-1.4")

    daemon = Daemon(tmp_path, monkeypatch, inbox_watch.DEFAULT_POLL_SECONDS + 1, arrive)
    cli._cmd_daemon(daemon.args, {"receipt_dir": str(tmp_path)})
    out = capsys.readouterr().out
    assert "[inbox] nothing new" in out and "[inbox] settled: 1 processed" in out
    assert "intake daemon stopped" in out and daemon.passes == [1]


@pytest.mark.parametrize("present", [True, False])
def test_daemon_survives_an_unreadable_or_missing_volume_while_sleeping(
    tmp_path, monkeypatch, capsys, present
):
    root = tmp_path / "share"
    root.mkdir()
    listed = []

    def listing(path):
        listed.append(path)
        if len(listed) > 1:
            raise OSError("share went away")
        return []

    def unmount(tick):
        if not present and tick == 1:
            root.rmdir()

    monkeypatch.setattr(cli, "_intake_receipt_files", listing)
    daemon = Daemon(tmp_path, monkeypatch, inbox_watch.DEFAULT_POLL_SECONDS + 1, unmount)
    cli._cmd_daemon(daemon.args, {"receipt_dir": str(root)})
    assert ("[inbox] ERROR: share went away" in capsys.readouterr().err) is present


def test_process_waits_longer_for_an_empty_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(inbox_watch, "DEFAULT_BROKEN_SECONDS", 3600.0)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "empty.pdf").write_bytes(b"")
    cli._cmd_process(
        argparse.Namespace(db=str(tmp_path / "db.sqlite"), dry_run=True, receipt_dir=None),
        {"receipt_dir": str(tmp_path)},
    )
    assert "empty.pdf is empty or unreadable, possibly still uploading" in capsys.readouterr().out


def test_an_upload_that_resumes_during_a_batch_is_left_for_later(tmp_path, monkeypatch, capsys):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "a.pdf").write_bytes(b"%PDF-1.4")

    monkeypatch.setattr(inbox_watch, "DEFAULT_SETTLE_SECONDS", 10.0)

    class Resumes(inbox_watch.InboxWatch):
        asked = 0

        def quiet_seconds(self, path):
            self.asked += 1
            return 100.0 if self.asked == 1 else 0.0  # rewritten since the batch started

    routed = []
    monkeypatch.setattr(
        "intake.document_routing.route_inbox_document", lambda *a, **k: routed.append(a)
    )
    watch = Resumes(10, 20)
    assert cli._process_inbox(
        {"receipt_dir": str(tmp_path)}, tmp_path / "db.sqlite", watch=watch
    ) == (0, 0)
    assert not routed and "a.pdf changed again" in capsys.readouterr().out


def test_daemon_processes_files_already_there_at_the_poll(tmp_path, monkeypatch, capsys):
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "a.pdf").write_bytes(b"%PDF-1.4")
    daemon = Daemon(tmp_path, monkeypatch, 1)
    cli._cmd_daemon(daemon.args, {"receipt_dir": str(tmp_path)})
    assert "1 receipt file(s) found" in capsys.readouterr().out and daemon.passes == [1]
