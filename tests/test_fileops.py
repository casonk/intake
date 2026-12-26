"""Changes from the web page stay inside writable folders and never destroy anything."""

from __future__ import annotations

from pathlib import Path

import pytest

from intake import browse, cli, fileops, library, thumbs


def config(tmp_path: Path, **extra) -> library.LibraryConfig:
    settings = {
        "receipt_dir": str(tmp_path / "top" / "w" / "intake"),
        "library": {
            "db_path": str(tmp_path / "lib.db"),
            "browse": [str(tmp_path / "top")],
            "writable": [str(tmp_path / "top" / "w")],
            **extra,
        },
    }
    return library.config_from(settings, tmp_path / "intake.db")


@pytest.fixture()
def w(tmp_path: Path) -> Path:
    w = tmp_path / "top" / "w"
    (w / "album").mkdir(parents=True)
    (w / "intake").mkdir()
    (tmp_path / "top" / "ro").mkdir()
    (w / "album" / "note.md").write_text("hello")
    (w / "intake" / "filed.md").write_text("x")
    (tmp_path / "top" / "ro" / "keep.md").write_text("x")
    return w


def rows(cfg) -> list[str]:
    return [r[0] for r in library.connect(cfg.db_path).execute("SELECT path FROM files")]


def test_rename_and_move_keep_choices_and_rows(tmp_path, w) -> None:
    browse.set_mark(config(tmp_path), str(w / "album"), "include")
    library.scan(library.connect(config(tmp_path).db_path), config(tmp_path))
    fileops.rename(config(tmp_path), str(w / "album"), "trip")
    assert rows(config(tmp_path)) == [str(w / "trip" / "note.md")]
    assert config(tmp_path).marks == {str(w / "trip"): "include"}
    fileops.mkdir(config(tmp_path), str(w), "other")
    fileops.move(config(tmp_path), str(w / "trip" / "note.md"), str(w / "other"))
    assert rows(config(tmp_path)) == []  # moved out of every chosen folder


def test_trash_and_restore(tmp_path, w) -> None:
    cfg = config(tmp_path)
    fileops.trash(cfg, str(w / "album" / "note.md"))
    assert not (w / "album" / "note.md").exists()
    (item,) = fileops.trashed(cfg)
    (w / "album" / "note.md").write_text("newer")
    with pytest.raises(browse.BrowseError):
        fileops.restore(cfg, item["id"])
    (w / "album" / "note.md").unlink()
    fileops.restore(cfg, item["id"])
    assert (w / "album" / "note.md").read_text() == "hello" and fileops.trashed(cfg) == []


def test_upload_never_overwrites_and_takes_only_known_types(tmp_path, w) -> None:
    source = tmp_path / "upload"
    source.write_text("new")
    cfg = config(tmp_path)
    fileops.put(cfg, str(source), str(w), "a.md")
    for name in ("a.md", ".hidden.md", "../up.md", "script.sh"):
        with pytest.raises(browse.BrowseError):
            fileops.put(cfg, str(source), str(w), name)
    assert (w / "a.md").read_text() == "new" and not list(w.glob(".upload-*"))


@pytest.mark.parametrize("target", ["../ro/keep.md", "intake/filed.md", "intake", "."])
def test_protected_things_cannot_be_changed(tmp_path, w, target) -> None:
    with pytest.raises(browse.BrowseError):
        fileops.trash(config(tmp_path), str(w / target))


def test_read_only_when_nothing_is_writable(tmp_path, w) -> None:
    with pytest.raises(browse.BrowseError):
        fileops.mkdir(config(tmp_path, writable=[]), str(w), "x")


def test_every_picture_is_read_and_described(tmp_path, w, monkeypatch) -> None:
    (w / "album" / "scan.png").write_bytes(b"x")
    (w / "album" / "clip.mp4").write_bytes(b"x")
    cfg = config(tmp_path, caption_model="vision", roots=[str(w / "album")])
    monkeypatch.setattr(library, "extract_text", lambda path: "words " * 100)
    monkeypatch.setattr(library, "describe", lambda path, cfg: "a sign")
    conn = library.connect(cfg.db_path)
    library.scan(conn, cfg)
    got = {
        r["kind"]: (bool(r["text"]), r["caption"])
        for r in conn.execute("SELECT * FROM files WHERE filename != 'note.md'")
    }
    assert got == {"document": (True, "a sign"), "video": (True, "a sign")}


def test_thumbnails_are_small_and_cached(tmp_path, w, monkeypatch) -> None:
    Image = pytest.importorskip("PIL.Image")
    import io

    buffer = io.BytesIO()
    Image.new("RGB", (900, 600)).save(buffer, "PNG")
    (w / "a.jpg").write_bytes(b"x")
    calls = []
    monkeypatch.setattr(
        thumbs, "render_preview_png", lambda p: calls.append(p) or buffer.getvalue()
    )
    first = thumbs.thumbnail(config(tmp_path), str(w / "a.jpg"))
    assert thumbs.thumbnail(config(tmp_path), str(w / "a.jpg")) == first and len(calls) == 1
    with Image.open(first) as image:
        assert image.size == (360, 240)


def test_the_nightly_timer_runs_library_index() -> None:
    text = cli._build_library_manifest_text(python_executable="py", on_calendar="daily")
    assert "intake-library" in text and "library index" in text
