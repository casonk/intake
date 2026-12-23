"""Uploads in progress are logged and waited for, not processed or reported."""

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
