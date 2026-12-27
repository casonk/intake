"""Failure and refusal paths of the library: nothing is lost, and what went wrong is said."""

from __future__ import annotations

import io
import json
import os
import urllib.error
import zipfile
from pathlib import Path

import pytest

from intake import browse, fileops, library, library_job, sandbox, thumbs
from intake.semantic import SemanticConfig, SemanticError


def config(tmp_path: Path, **library_settings) -> library.LibraryConfig:
    (tmp_path / "top").mkdir(exist_ok=True)
    settings = {
        "db_path": str(tmp_path / "lib.db"),
        "browse": [str(tmp_path / "top")],
        "writable": [str(tmp_path / "top")],
        **library_settings,
    }
    return library.config_from({"library": settings}, tmp_path / "intake.db")


def refused(message: str, call, *args) -> None:
    with pytest.raises(browse.BrowseError, match=message):
        call(*args)


def test_unreadable_folder_choices_are_reported(tmp_path) -> None:
    (tmp_path / "library-folders.json").write_text("{not json")
    with pytest.raises(SemanticError, match="Cannot read"):
        config(tmp_path)


def test_web_pages_are_indexed_without_their_scripts(tmp_path) -> None:
    page = tmp_path / "a.html"
    page.write_text("<script>var hidden</script><p>lease &amp; keys</p>")
    text = library._plain_text(page)
    assert "lease & keys" in text and "hidden" not in text


@pytest.mark.parametrize(
    ("reply", "message"),
    [(urllib.error.URLError("down"), "down"), (b'{"response": " "}', "nothing")],
)
def test_a_model_that_fails_or_says_nothing_is_an_error(
    tmp_path, monkeypatch, reply, message
) -> None:
    def answer(request, timeout):
        if isinstance(reply, Exception):
            raise reply
        return io.BytesIO(reply)

    monkeypatch.setattr(library, "render_preview_png", lambda path: b"png")
    monkeypatch.setattr(library.urllib.request, "urlopen", answer)
    with pytest.raises(library.CaptionError, match=message):
        library.describe(tmp_path / "a.jpg", config(tmp_path))


def test_the_models_description_is_returned(tmp_path, monkeypatch) -> None:
    sent = {}

    def answer(request, timeout):
        sent.update(json.loads(request.data), url=request.full_url)
        return io.BytesIO(b'{"response": " a dog "}')

    monkeypatch.setattr(library, "render_preview_png", lambda path: b"png")
    monkeypatch.setattr(library.urllib.request, "urlopen", answer)
    assert library.describe(tmp_path / "a.jpg", config(tmp_path, caption_model="v")) == "a dog"
    assert sent["model"] == "v" and sent["url"].startswith("http://localhost")


def test_the_camera_date_is_used_but_never_read_in_the_sandbox(tmp_path, monkeypatch) -> None:
    image_module = pytest.importorskip("PIL.Image")
    photo = tmp_path / "photo.jpg"
    exif = image_module.Exif()
    exif[0x0132] = "2023:05:06 10:00:00"
    image_module.new("RGB", (4, 4)).save(photo, exif=exif)

    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    assert library.date_of(photo, 0) == "2023-05-06"
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    assert library._exif_date(photo) == ""


def test_screenshots_and_scanned_pages_are_told_from_photos(tmp_path) -> None:
    assert library.kind_of(tmp_path / "Screenshot 1.png", "") == "screenshot"
    assert library.kind_of(tmp_path / "scan.png", "word " * 100) == "document"


def test_extraction_failures(tmp_path, monkeypatch) -> None:
    def fail(error):
        def extract(path):
            raise error

        monkeypatch.setattr(library, "extract_text", extract)

    fail(sandbox.SandboxUnavailable("off"))
    with pytest.raises(sandbox.SandboxUnavailable):
        library._read_text(tmp_path / "a.pdf")
    fail(ValueError("bad"))
    with pytest.raises(ValueError):
        library._read_text(tmp_path / "a.pdf")
    assert library._read_text(tmp_path / "a.mp4") == ""


def test_a_bad_file_is_recorded_and_retried_only_when_asked(tmp_path) -> None:
    cfg = config(tmp_path, roots=[str(tmp_path / "top" / "docs")])
    docs = tmp_path / "top" / "docs"
    docs.mkdir()
    (docs / "broken.docx").write_text("not a zip")
    (docs / "ok.md").write_text("fine")
    conn = library.connect(cfg.db_path)

    assert library.scan(conn, cfg, limit=1).read == 1
    assert library.scan(conn, cfg).errors == 0
    assert library.scan(conn, cfg).unchanged == 2
    assert library.scan(conn, cfg, retry_errors=True).errors == 1
    bad = conn.execute("SELECT id FROM files WHERE error != ''").fetchone()[0]
    assert "could not be read" in library.show_file(conn, cfg, bad, base_url=None)["notes"][0]
    with pytest.raises(SemanticError, match="not in the library"):
        library.show_file(conn, cfg, 999, base_url=None)

    with zipfile.ZipFile(docs / "broken.docx", "w") as archive:
        archive.writestr("word/document.xml", "<w:t>mended</w:t>")
    assert library.scan(conn, cfg).errors == 0


def test_a_sandbox_that_is_down_records_nothing(tmp_path, monkeypatch) -> None:
    cfg = config(tmp_path, roots=[str(tmp_path / "top")])
    (tmp_path / "top" / "a.pdf").write_bytes(b"x")

    def down(path):
        raise sandbox.SandboxUnavailable("off")

    monkeypatch.setattr(library, "extract_text", down)
    conn = library.connect(cfg.db_path)
    with pytest.raises(sandbox.SandboxUnavailable):
        library.scan(conn, cfg)
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0


def test_the_index_is_updated_and_searched_one_hit_per_file(tmp_path, monkeypatch) -> None:
    pytest.importorskip("qdrant_client")
    cfg = config(tmp_path, roots=[str(tmp_path / "top")])
    for name in ("a.md", "b.md"):
        (tmp_path / "top" / name).write_text("long text " * 2000)
    conn = library.connect(cfg.db_path)
    library.scan(conn, cfg)
    monkeypatch.setattr(library, "embed", lambda texts, cfg: [[1.0, 0.5] for _ in texts])
    vectors = SemanticConfig(path=tmp_path / "vec")

    assert library.search_library(conn, vectors, " ") == []
    with pytest.raises(SemanticError, match="Nothing embedded"):
        library.search_library(conn, vectors, "text")
    counted: list[int] = []
    library.embed_library(conn, vectors, progress=counted.append)
    assert counted == [1, 2]
    conn.execute("UPDATE files SET caption = 'changed' WHERE filename = 'a.md'")
    conn.commit()
    assert library.embed_library(conn, vectors) == (1, 0)
    assert len(library.search_library(conn, vectors, "text", limit=1)) == 1
    conn.execute("DELETE FROM files WHERE filename = 'b.md'")
    conn.commit()
    assert [h.row["filename"] for h in library.search_library(conn, vectors, "text")] == ["a.md"]


def test_a_file_outside_the_shared_folders_has_no_link(tmp_path) -> None:
    cfg = config(tmp_path, links={str(tmp_path / "shared"): "shared"})
    assert library.url_of({"path": str(tmp_path / "other" / "a.md")}, cfg, base_url=None) == ""


def test_browsing_refuses_what_it_cannot_show(tmp_path, monkeypatch) -> None:
    cfg = config(tmp_path)
    top = tmp_path / "top"
    (top / ".env").write_text("x")
    (top / "a.md").write_text("x")
    (tmp_path / "outside.md").write_text("x")
    refused("No such", browse.resolve, cfg, top / "missing")
    refused("outside", browse.resolve, cfg, tmp_path / "outside.md")
    refused("hidden", browse.resolve, cfg, top / ".env")
    refused("not a folder", browse.listing, cfg, str(top / "a.md"))
    refused("mark must be", browse.set_mark, cfg, str(top), "maybe")
    refused("Only folders", browse.set_mark, cfg, str(top / "a.md"), "include")
    assert [browse.type_of(Path(n)) for n in ("a.mp4", "a.pdf", "a.md", "a.docx")] == [
        "video",
        "pdf",
        "text",
        "office",
    ]

    def denied(path):
        raise PermissionError

    monkeypatch.setattr(browse.os, "scandir", denied)
    refused("No permission", browse.listing, cfg, str(top))


def test_a_file_that_vanishes_while_listing_is_left_out(tmp_path, monkeypatch) -> None:
    cfg = config(tmp_path)
    (tmp_path / "top" / "a.md").write_text("x")
    real = Path.stat

    def gone(self, **kwargs):
        if self.name == "a.md" and supported:
            raise OSError
        return real(self, **kwargs)

    supported: list[bool] = []
    monkeypatch.setattr(
        library, "_supported", lambda path: supported.append(True) or path.suffix == ".md"
    )
    monkeypatch.setattr(Path, "stat", gone)
    assert browse.listing(cfg, str(tmp_path / "top"))["files"] == []


def test_changes_that_are_refused(tmp_path, monkeypatch) -> None:
    cfg = config(tmp_path)
    top = tmp_path / "top"
    (top / "album" / "inner").mkdir(parents=True)
    (top / "album" / "a.md").write_text("x")
    (top / "setup.sh").write_text("x")
    (top / "link.md").symlink_to(top / "album" / "a.md")
    album = str(top / "album")

    refused("not a folder", fileops.mkdir, cfg, str(top / "album" / "a.md"), "new")
    refused("Links", fileops.trash, cfg, str(top / "link.md"))
    refused("type of file", fileops.trash, cfg, str(top / "setup.sh"))
    refused("reserved", fileops.mkdir, cfg, str(top), "keys")
    refused("cannot be used", fileops.mkdir, cfg, str(top), " spaced")
    refused("Could not create", fileops.mkdir, cfg, str(top), "album")
    refused("already there", fileops.rename, cfg, str(top / "album" / "a.md"), "a.md")
    refused("into itself", fileops.move, cfg, album, str(top / "album" / "inner"))

    monkeypatch.setattr(fileops.os.path, "ismount", lambda p: str(p).endswith("inner"))
    refused("drive mounted", fileops.trash, cfg, album)
    monkeypatch.setattr(fileops.os.path, "ismount", lambda p: str(p).endswith("album"))
    refused("cannot be changed", fileops.trash, cfg, album)


def test_a_move_the_disk_rejects_changes_nothing(tmp_path, monkeypatch) -> None:
    cfg = config(tmp_path)
    note = tmp_path / "top" / "a.md"
    note.write_text("x")

    def fail(*args, **kwargs):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(fileops.os, "rename", fail)
    refused("Read-only", fileops.trash, cfg, str(note))
    assert note.exists() and fileops.trashed(cfg) == []
    monkeypatch.setattr(fileops.shutil, "copyfile", fail)
    refused("Could not save", fileops.put, cfg, str(note), str(note.parent), "b.md")


def test_moves_between_drives_are_refused(tmp_path, monkeypatch) -> None:
    cfg = config(tmp_path)
    top = tmp_path / "top"
    (top / "other").mkdir()
    (top / "a.md").write_text("x")
    real = Path.stat

    def two_drives(self, **kwargs):
        result = real(self, **kwargs)
        if self.name != "other":
            return result
        fields = list(result)
        fields[2] = result.st_dev + 1
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "stat", two_drives)
    refused("between drives", fileops.move, cfg, str(top / "a.md"), str(top / "other"))


def test_rows_follow_a_moved_file_and_a_damaged_trash_slot_is_ignored(tmp_path) -> None:
    top = tmp_path / "top"
    (top / "a" / "deep").mkdir(parents=True)
    (top / "b").mkdir()
    (top / "a" / "deep" / "note.md").write_text("x")
    (top / "a" / "other.md").write_text("x")
    cfg = config(tmp_path, roots=[str(top / "a"), str(top / "b")])
    conn = library.connect(cfg.db_path)
    library.scan(conn, cfg)

    fileops.move(cfg, str(top / "a" / "deep" / "note.md"), str(top / "b"))
    rows = {r["path"]: r["root"] for r in conn.execute("SELECT path, root FROM files")}
    assert rows[str(top / "b" / "note.md")] == str(top / "b")
    assert str(top / "a" / "other.md") in rows

    (top / fileops.TRASH / "half").mkdir(parents=True)
    assert fileops.trashed(cfg) == []


def test_only_one_indexing_run_at_a_time_and_a_failure_is_recorded(tmp_path, monkeypatch) -> None:
    cfg = config(tmp_path, roots=[str(tmp_path / "top")])
    vectors = SemanticConfig(path=tmp_path / "v")
    with library_job._lock(cfg) as free:
        assert free and library_job.status(cfg)["running"]
        assert library_job.run(cfg, vectors) is False

    batches = iter([library_job.EMBED_BATCH, 0])
    monkeypatch.setattr(library, "embed_library", lambda *a, **k: (next(batches), 0))
    done = library.ScanResult(read=1, caption_errors=2)
    monkeypatch.setattr(library, "scan", lambda *a, **k: k["progress"](1) or done)
    assert library_job.run(cfg, vectors)
    assert "2 not described yet" in library_job.status(cfg)["message"]

    def broken(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(library, "scan", broken)
    with pytest.raises(OSError):
        library_job.run(cfg, vectors)
    status = library_job.status(cfg)
    assert status["phase"] == "failed" and "disk" in status["message"]


def test_previews_are_made_once_and_only_for_pictures(tmp_path, monkeypatch) -> None:
    image_module = pytest.importorskip("PIL.Image")
    cfg = config(tmp_path)
    photo = tmp_path / "top" / "a.jpg"
    photo.write_bytes(b"x")
    (tmp_path / "top" / "a.md").write_text("x")
    png = io.BytesIO()
    image_module.new("RGB", (900, 600)).save(png, "PNG")
    monkeypatch.setattr(thumbs, "render_preview_png", lambda path: png.getvalue())

    refused("no preview", thumbs.thumbnail, cfg, str(tmp_path / "top" / "a.md"))
    first = thumbs.thumbnail(cfg, str(photo))
    with image_module.open(first) as made:
        assert max(made.size) == thumbs.SIDE
    monkeypatch.setattr(thumbs, "render_preview_png", lambda path: b"junk")
    assert thumbs.thumbnail(cfg, str(photo)) == first
    photo.write_bytes(b"changed")
    refused("No preview", thumbs.thumbnail, cfg, str(photo))


def test_restoring_one_of_two_trashed_files(tmp_path) -> None:
    cfg = config(tmp_path)
    top = tmp_path / "top"
    for name in ("a.md", "b.md"):
        (top / name).write_text(name)
        fileops.trash(cfg, str(top / name))
    # The later slot first, so that looking it up passes over the other one.
    for ident in sorted((i["id"] for i in fileops.trashed(cfg)), reverse=True):
        fileops.restore(cfg, ident)
    assert sorted(p.name for p in top.glob("*.md")) == ["a.md", "b.md"]


def test_a_file_that_vanishes_during_a_scan_is_skipped(tmp_path, monkeypatch) -> None:
    cfg = config(tmp_path, roots=[str(tmp_path / "top")])
    (tmp_path / "top" / "a.md").write_text("x")
    monkeypatch.setattr(library, "walk", lambda *a: iter([tmp_path / "top" / "gone.md"]))
    done = library.scan(library.connect(cfg.db_path), cfg)
    assert (done.read, done.errors) == (0, 0)
