"""Uploads in progress are logged and waited for, not processed or reported."""

from types import SimpleNamespace

import pytest

from intake import cli, inbox_watch


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def test_change_restarts_the_wait(tmp_path, capsys):
    clock = Clock()
    watch = inbox_watch.InboxWatch(120, 600, clock=clock)
    path = tmp_path / "a.pdf"
    path.write_bytes(b"")
    watch.observe([path])
    assert "new file: a.pdf" in capsys.readouterr().out

    clock.now = 100
    path.write_bytes(b"more")
    watch.observe([path])
    assert "still changing: a.pdf" in capsys.readouterr().out

    clock.now = 219
    assert not watch.due()
    assert inbox_watch.split_settled([path], watch, 120, 600) == ([], [path])
    clock.now = 220
    assert watch.due()
    assert inbox_watch.split_settled([path], watch, 120, 600) == ([path], [])
    watch.mark_handled()
    assert not watch.due()
    clock.now = 700
    assert watch.due(), "the longer wait for broken files is a second threshold"


def test_unobserved_change_is_not_settled(tmp_path):
    clock = Clock()
    watch = inbox_watch.InboxWatch(120, 600, clock=clock)
    path = tmp_path / "a.pdf"
    path.write_bytes(b"x")
    watch.observe([path])
    clock.now = 500
    path.write_bytes(b"xy")
    assert watch.quiet_seconds(path) == 0


def test_live_photo_pair_waits_together(tmp_path):
    clock = Clock()
    watch = inbox_watch.InboxWatch(120, 600, clock=clock)
    still, video = tmp_path / "IMG_1.JPG", tmp_path / "IMG_1.MOV"
    still.write_bytes(b"x")
    watch.observe([still])
    clock.now = 200
    video.write_bytes(b"y")
    watch.observe([still, video])
    assert inbox_watch.split_settled([still, video], watch, 120, 600)[0] == []


def test_empty_file_is_reported_only_after_the_longer_wait(tmp_path, monkeypatch):
    inbox = tmp_path / "intake"
    inbox.mkdir()
    path = inbox / "IMG_1.JPG"
    path.write_bytes(b"")
    sent = []
    monkeypatch.setattr(
        "intake.notify.send_corrupt_intake_notifications",
        lambda settings, names: (sent.extend(names), ({}, {}))[1],
    )
    clock = Clock()
    watch = inbox_watch.InboxWatch(120, 600, clock=clock)
    settings = {
        "receipt_dir": str(tmp_path),
        "inbox_settle_seconds": 120,
        "inbox_corrupt_after_seconds": 600,
    }
    watch.observe([path])
    for now, expected in ((200, []), (600, ["IMG_1.JPG"])):
        clock.now = now
        cli._process_inbox(settings, tmp_path / "db.sqlite", notified_corrupt=set(), watch=watch)
        assert sent == expected


def test_one_shot_run_skips_a_fresh_file(tmp_path):
    inbox = tmp_path / "intake"
    inbox.mkdir()
    (inbox / "a.pdf").write_bytes(b"x")
    settings = {"receipt_dir": str(tmp_path), "inbox_settle_seconds": 120}
    assert cli._process_inbox(settings, tmp_path / "db.sqlite") == (0, 0)
    assert (inbox / "a.pdf").exists()


@pytest.mark.parametrize("key", ["inbox_settle_seconds", "inbox_corrupt_after_seconds"])
@pytest.mark.parametrize(
    "value", [-1, float("nan"), float("inf"), float("-inf"), "nan", "soon", "", True, [5], None]
)
def test_unusable_wait_settings_are_refused(key, value):
    with pytest.raises(ValueError, match=key):
        inbox_watch.broken_seconds({key: value})


def test_wait_settings_keep_corrupt_at_least_settle():
    settings = {"inbox_settle_seconds": 900, "inbox_corrupt_after_seconds": 0}
    assert inbox_watch.settle_seconds(settings) == 900
    assert inbox_watch.broken_seconds(settings) == 900
    assert inbox_watch.settle_seconds({"inbox_settle_seconds": 0}) == 0


def test_process_refuses_a_bad_wait_setting_before_touching_uploads(tmp_path, capsys):
    upload = tmp_path / "inbox" / "partial.pdf"
    upload.parent.mkdir()
    upload.write_bytes(b"")
    args = SimpleNamespace(receipt_dir=str(tmp_path), db=str(tmp_path / "x.db"))

    with pytest.raises(SystemExit) as exc:
        cli._cmd_process(args, {"inbox_settle_seconds": -1})

    assert exc.value.code == 1
    assert "inbox_settle_seconds" in capsys.readouterr().err
    assert upload.exists() and not (tmp_path / "x.db").exists()
