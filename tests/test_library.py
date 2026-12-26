"""The library indexes unfiled photos and documents without touching them."""

from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path

import pytest

from intake import library, semantic_all
from intake.semantic import SemanticConfig, SemanticError


def make(tmp_path: Path, **kw) -> tuple[library.LibraryConfig, Path, sqlite3.Connection]:
    root = tmp_path / "docs"
    root.mkdir()
    cfg = library.LibraryConfig(db_path=tmp_path / "library.db", roots=(root,), **kw)
    return cfg, root, library.connect(cfg.db_path)


def names(conn) -> set[str]:
    return {r["filename"] for r in conn.execute("SELECT filename FROM files")}


def test_scan_reads_sorts_and_leaves_files_alone(tmp_path: Path) -> None:
    cfg, root, conn = make(tmp_path)
    (root / "home").mkdir()
    note = root / "home" / "lease 2025-03-04.md"
    note.write_text("apartment lease")
    with zipfile.ZipFile(root / "cv.docx", "w") as z:
        z.writestr("word/document.xml", "<w:p><w:t>resume &amp; skills</w:t></w:p>")
    (root / "clip.mp4").write_bytes(b"x")
    before = sorted(p.name for p in root.rglob("*"))

    done = library.scan(conn, cfg)

    assert done.read == 3 and done.errors == 0
    row = conn.execute("SELECT * FROM files WHERE filename = ?", (note.name,)).fetchone()
    assert (row["kind"], row["topic"], row["date"]) == ("document", "docs/home", "2025-03-04")
    text = conn.execute("SELECT text FROM files WHERE filename = 'cv.docx'").fetchone()[0]
    assert text.strip() == "resume & skills"
    assert sorted(p.name for p in root.rglob("*")) == before
    assert library.scan(conn, cfg).unchanged == 3


def test_scan_skips_keys_hidden_links_and_what_intake_filed(tmp_path: Path) -> None:
    cfg, root, conn = make(tmp_path)
    for folder in ("key", ".git", "inbox"):
        (root / folder).mkdir()
        (root / folder / "secret.pdf").write_bytes(b"x")
    (root / "filed.pdf").write_bytes(b"x")
    (root / "filed.intake.json").write_text("{}")
    (root / "mail-copy.txt").write_text("body")
    outside = tmp_path / "outside.md"
    outside.write_text("no")
    (root / "link.md").symlink_to(outside)
    (root / "clip.mp4").write_bytes(b"x")

    library.scan(conn, cfg, receipt_root=root)

    assert names(conn) == {"clip.mp4"}


def test_removed_files_are_forgotten_but_an_empty_root_is_not(tmp_path: Path) -> None:
    cfg, root, conn = make(tmp_path)
    (root / "a.md").write_text("a")
    (root / "b.md").write_text("b")
    library.scan(conn, cfg)
    (root / "a.md").unlink()
    assert library.scan(conn, cfg).removed == 1
    (root / "b.md").unlink()  # nothing left: indistinguishable from an unmounted drive
    done = library.scan(conn, cfg)
    assert done.missing_roots == [str(root)] and names(conn) == {"b.md"}


def test_pictures_are_described_and_retried_when_the_model_fails(tmp_path, monkeypatch) -> None:
    cfg, root, conn = make(tmp_path, caption_model="vision")
    (root / "IMG_20240102.jpg").write_bytes(b"x")
    monkeypatch.setattr(library, "extract_text", lambda path: "")
    monkeypatch.setattr(library, "_exif_date", lambda path: "")

    def down(path, cfg):
        raise library.CaptionError("down")

    monkeypatch.setattr(library, "describe", down)
    assert library.scan(conn, cfg).caption_errors == 1
    monkeypatch.setattr(library, "describe", lambda path, cfg: "a dog on a beach")
    assert library.scan(conn, cfg).read == 1
    row = conn.execute("SELECT * FROM files").fetchone()
    assert (row["kind"], row["caption"], row["date"]) == ("photo", "a dog on a beach", "2024-01-02")


def test_a_remote_model_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SemanticError):
        library.config_from({"library": {"ollama_url": "http://example.com"}}, tmp_path / "x.db")


def test_embed_search_show_and_combined(tmp_path, monkeypatch) -> None:
    pytest.importorskip("qdrant_client")
    cfg, root, conn = make(tmp_path, links={str(tmp_path / "docs"): "docs"})
    (root / "beach.md").write_text("beach")
    (root / "tax.md").write_text("tax")
    library.scan(conn, cfg)
    monkeypatch.setattr(
        library, "embed", lambda texts, cfg: [[1.0, float("tax" in t)] for t in texts]
    )
    vectors = SemanticConfig(path=tmp_path / "vec")

    assert library.embed_library(conn, vectors) == (2, 0)
    assert library.embed_library(conn, vectors) == (0, 0)
    found = semantic_all.search_all(
        conn,
        conn,
        vectors,
        "tax",
        sources=("files",),
        library_conn=conn,
        library_cfg=cfg,
        receipt_base_url="https://files.example",
    )
    top = found.results[0]
    assert (top.label, top.source) == ("tax.md", "files")
    assert top.url == "https://files.example/files/docs/tax.md"
    record = library.show_file(conn, cfg, int(top.id), base_url=None)
    assert record["text"] == "tax" and record["url"] == ""

    (root / "tax.md").unlink()
    library.scan(conn, cfg)
    assert library.embed_library(conn, vectors) == (0, 1)


def test_files_without_a_library_are_reported(tmp_path: Path) -> None:
    with pytest.raises(SemanticError, match="library"):
        semantic_all.search_all(None, None, SemanticConfig(path=tmp_path), "q", sources=("files",))
