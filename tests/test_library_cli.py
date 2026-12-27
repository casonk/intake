"""The ``intake library`` commands, and ``search``/``show`` over files, through intake's parser.

Everything is local and synthetic: a temporary folder tree and database and a fake embedding model.
"""

from __future__ import annotations

import json
import sys

import pytest

from intake import cli, library


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("INTAKE_EXTRACTOR", raising=False)
    monkeypatch.setattr("intake.logsetup.setup_file_logging", lambda *a, **k: None)
    monkeypatch.setattr(library, "embed", lambda texts, cfg: [[1.0, 0.5] for _ in texts])
    top = tmp_path / "top"
    (top / "docs").mkdir(parents=True)
    (top / "docs" / "lease.md").write_text("apartment lease")
    settings = {
        "db_path": str(tmp_path / "intake.db"),
        "mail_index": {"path": str(tmp_path / "mail.db")},
        "library": {"browse": [str(top)], "writable": [str(top)]},
    }
    monkeypatch.setattr(cli, "_load_settings", lambda: settings)
    return top, settings


@pytest.fixture()
def run(monkeypatch, capsys):
    def go(*argv: str) -> str:
        monkeypatch.setattr(sys, "argv", ["intake", *argv])
        cli.main()
        return capsys.readouterr().out

    return go


def test_choose_index_search_and_show(env, run) -> None:
    pytest.importorskip("qdrant_client")
    top, _ = env
    docs = str(top / "docs")
    with pytest.raises(SystemExit, match="Choose folders"):
        run("library", "scan")
    assert json.loads(run("library", "mark", "include", docs)) == {"ok": True, "forgotten": 0}
    assert json.loads(run("library", "browse", docs))["files"][0]["name"] == "lease.md"
    assert "1 read" in run("library", "scan")
    assert "1 embedded" in run("library", "embed")
    assert "document" in run("library", "summary")
    assert "Indexed." in run("library", "index")
    assert json.loads(run("library", "status"))["phase"] == "done"

    (hit,) = json.loads(run("search", "lease", "--source", "files", "--json"))["results"]
    assert hit["label"] == "lease.md"
    assert "apartment lease" in run("show", "files", str(hit["id"]))
    with pytest.raises(SystemExit, match="number"):
        run("show", "files", "x")

    assert json.loads(run("library", "mark", "exclude", docs))["forgotten"] == 1


def test_scan_names_folders_it_could_not_find(env, run, tmp_path) -> None:
    _, settings = env
    settings["library"]["roots"] = [str(tmp_path / "unmounted")]
    assert "skipped missing or empty folder" in run("library", "scan")


def test_changes_go_through_the_command_line(env, run, tmp_path) -> None:
    top, _ = env
    upload = tmp_path / "upload"
    upload.write_text("new")
    run("library", "mkdir", str(top), "album")
    run("library", "put", str(upload), str(top), "a.md")
    run("library", "rename", str(top / "a.md"), "b.md")
    run("library", "move", str(top / "b.md"), str(top / "album"))
    run("library", "trash", str(top / "album" / "b.md"))
    (item,) = json.loads(run("library", "trashed"))["items"]
    run("library", "restore", item["id"])
    assert (top / "album" / "b.md").read_text() == "new"
    with pytest.raises(SystemExit, match="not in the trash"):
        run("library", "restore", "nothing")


def test_thumb_prints_the_preview_path(env, run, monkeypatch) -> None:
    top, _ = env
    monkeypatch.setattr("intake.thumbs.thumbnail", lambda cfg, path: top / "t.jpg")
    assert json.loads(run("library", "thumb", "x"))["thumb"] == str(top / "t.jpg")


def test_schedule_installs_the_nightly_units(env, run, monkeypatch) -> None:
    installed = {}
    monkeypatch.setattr(
        cli, "_install_clockwork_manifest", lambda text, target: installed.update({target: text})
    )
    assert "scheduled" in run("library", "schedule", "--on-calendar", "daily")
    assert "library index" in installed["systemd-user"]


def test_the_configured_extractor_is_applied(env, run, monkeypatch) -> None:
    _, settings = env
    settings["library"]["extractor"] = "sandbox"
    # Set then delete, so that teardown removes what the command puts in the environment.
    monkeypatch.setenv("INTAKE_EXTRACTOR", "")
    monkeypatch.delenv("INTAKE_EXTRACTOR")
    run("library", "status")
    assert cli.os.environ["INTAKE_EXTRACTOR"] == "sandbox"
