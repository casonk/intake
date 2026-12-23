"""The inbox is ``inbox/``; its old name is still watched, and links follow the folder's own name."""

from intake import cli, file_links, inbox_paths, inbox_watch


def test_both_inbox_names_are_read(tmp_path):
    for name in ("inbox", "intake"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "IMG_1.JPG").write_bytes(b"x")
    assert [p.parent.name for p in inbox_paths.inbox_files(tmp_path)] == ["inbox", "intake"]


def test_neither_inbox_is_a_tracked_folder(tmp_path):
    for name in ("inbox", "intake", "exhaust", "general"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.pdf").write_bytes(b"x")
    assert [p.parent.name for p in cli._tracked_receipt_files(tmp_path)] == ["general"]


def test_same_name_in_two_inboxes_is_watched_separately(tmp_path):
    now = [0.0]
    watch = inbox_watch.InboxWatch(120, 600, clock=lambda: now[0])
    paths = []
    for name in ("inbox", "intake"):
        (tmp_path / name).mkdir()
        paths.append(tmp_path / name / "IMG_1.JPG")
    paths[0].write_bytes(b"x")
    watch.observe(paths[:1])
    now[0] = 200
    paths[1].write_bytes(b"y")
    watch.observe(paths)
    assert inbox_watch.split_settled(paths, watch, 120, 600) == ([paths[0]], [paths[1]])


def test_link_root_follows_the_folder_until_it_is_renamed():
    root = file_links.configured_filebrowser_receipt_root
    assert root({"receipt_dir": "/data/receipt"}) == "receipt"
    assert root({"receipt_dir": "/data/intake"}) == "intake"
