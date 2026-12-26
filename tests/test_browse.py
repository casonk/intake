"""Folder choices decide what is indexed, and browsing never reaches key material."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from intake import browse, library, library_job
from intake.semantic import SemanticConfig


def settings(tmp_path: Path) -> dict:
    return {"library": {"db_path": str(tmp_path / "lib.db"), "browse": [str(tmp_path / "top")]}}


def config(tmp_path: Path) -> library.LibraryConfig:
    return library.config_from(settings(tmp_path), tmp_path / "intake.db")


@pytest.fixture()
def top(tmp_path: Path) -> Path:
    top = tmp_path / "top"
    for name in ("a/private/again", "a/.hidden", "key", "b"):
        (top / name).mkdir(parents=True)
    for name in ("a/one.md", "a/private/two.md", "a/private/again/three.md", "a/id.pem"):
        (top / name).write_text("x")
    (top / "key" / "codes.md").write_text("x")
    return top


def indexed(tmp_path: Path) -> set[str]:
    cfg = config(tmp_path)
    conn = library.connect(cfg.db_path)
    library.scan(conn, cfg)
    return {r["filename"] for r in conn.execute("SELECT filename FROM files")}


def test_marks_choose_what_is_indexed_and_unmarking_forgets(tmp_path, top) -> None:
    browse.set_mark(config(tmp_path), str(top / "a"), "include")
    browse.set_mark(config(tmp_path), str(top / "a" / "private"), "exclude")
    assert indexed(tmp_path) == {"one.md"}
    browse.set_mark(config(tmp_path), str(top / "a/private/again"), "include")
    assert indexed(tmp_path) == {"one.md", "three.md"}
    browse.set_mark(config(tmp_path), str(top / "a"), "clear")
    assert indexed(tmp_path) == {"three.md"}


def test_a_folder_from_settings_can_be_excluded_on_the_page(tmp_path, top) -> None:
    conf = settings(tmp_path)
    conf["library"]["roots"] = [str(top / "a")]
    cfg = library.config_from(conf, tmp_path / "intake.db")
    browse.set_mark(cfg, str(top / "a"), "exclude")
    assert library.config_from(conf, tmp_path / "intake.db").roots == ()


@pytest.mark.parametrize("path", ["key", "a/.hidden", "key/codes.md", "a/id.pem", "..", "escape"])
def test_protected_paths_are_refused(tmp_path, top, path) -> None:
    (top / "escape").symlink_to(tmp_path)
    cfg = config(tmp_path)
    with pytest.raises(browse.BrowseError):
        browse.resolve_file(cfg, top / path)


def test_listing_hides_what_cannot_be_opened(tmp_path, top) -> None:
    cfg = config(tmp_path)
    assert [f["name"] for f in browse.listing(cfg)["folders"]] == [str(top)]
    assert [f["name"] for f in browse.listing(cfg, str(top))["folders"]] == ["a", "b"]
    page = browse.listing(cfg, str(top / "a"))
    assert [f["name"] for f in page["files"]] == ["one.md"]
    assert page["parent"] == str(top)
    with pytest.raises(browse.BrowseError):
        browse.set_mark(cfg, str(top), "include")


def test_a_run_reports_its_status(tmp_path, top, monkeypatch) -> None:
    browse.set_mark(config(tmp_path), str(top / "a"), "include")
    cfg = config(tmp_path)
    monkeypatch.setattr(library, "embed_library", lambda *a, **k: (0, 0))
    assert library_job.run(cfg, SemanticConfig(path=tmp_path / "v"))
    assert library_job.status(cfg)["phase"] == "done"
    library_job.status_path(cfg).write_text(json.dumps({"phase": "reading"}))
    assert library_job.status(cfg)["phase"] == "stopped"
