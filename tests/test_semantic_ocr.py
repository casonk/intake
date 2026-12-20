"""Semantic search over OCR text: embedding, incremental refresh, kind filter, deletions."""

from __future__ import annotations

import pytest

pytest.importorskip("qdrant_client")

from intake import semantic, semantic_ocr  # noqa: E402
from intake.db import init_db  # noqa: E402

TOPICS = ("milk", "printer", "tuition")


def fake_embed(texts, cfg):
    return [[float(t.lower().count(w)) + 0.01 for w in TOPICS] for t in texts]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(semantic, "embed", fake_embed)
    monkeypatch.setattr(semantic_ocr, "embed", fake_embed)
    conn = init_db(tmp_path / "intake.db")
    stamp = "2026-01-01T00:00:00"
    conn.execute(
        "INSERT INTO receipts (filename, scan_date, merchant, category, receipt_dir, raw_text, "
        "translated_text, processed_at) VALUES (?,?,?,?,?,?,?,?)",
        ("a.pdf", "2026-01-01", "Corner Shop", "grocery", "r", "milk milk eggs", "", stamp),
    )
    conn.execute(
        "INSERT INTO receipts (filename, scan_date, merchant, category, receipt_dir, raw_text, "
        "translated_text, processed_at) VALUES (?,?,?,?,?,?,?,?)",
        ("blank.pdf", "2026-01-02", "Nowhere", "general", "r", "", "", stamp),
    )
    conn.execute(
        "INSERT INTO receipts (filename, scan_date, merchant, category, receipt_dir, raw_text, "
        "translated_text, processed_at) VALUES (?,?,?,?,?,?,?,?)",
        ("jp.jpg", "2026-01-03", "Shop", "general", "r", "牛乳", "tuition tuition tuition", stamp),
    )
    conn.execute(
        "INSERT INTO letters (filename, scan_date, sender, subject, category, receipt_dir, "
        "raw_text, processed_at) VALUES (?,?,?,?,?,?,?,?)",
        ("l.jpg", "2026-01-04", "Registrar", "Balance due", "letters/general", "r",
         "tuition tuition overdue", stamp),
    )  # fmt: skip
    conn.execute(
        "INSERT INTO documents (filename, scan_date, title, category, receipt_dir, raw_text, "
        "processed_at) VALUES (?,?,?,?,?,?,?)",
        ("d.pdf", "2026-01-05", "Printer manual", "documents/reference", "r", "printer " * 900, stamp),
    )  # fmt: skip
    conn.commit()
    return conn, semantic.SemanticConfig(path=tmp_path / "vec")


def test_embeds_nonempty_rows_once_and_ranks_by_meaning(env):
    conn, cfg = env
    first = semantic_ocr.embed_ocr(conn, cfg)
    assert first.embedded == 4 and first.chunks > 4  # the blank scan is skipped; the manual chunks
    assert semantic_ocr.embed_ocr(conn, cfg).unchanged == 4
    top = semantic_ocr.search_ocr(conn, cfg, "tuition", limit=1)[0]
    assert (top.kind, top.row["filename"]) == ("letters", "l.jpg")
    printer = semantic_ocr.search_ocr(conn, cfg, "printer", limit=5)
    assert [h.row["filename"] for h in printer].count("d.pdf") == 1  # one hit per row


def test_translation_is_embedded_and_kind_filters(env):
    conn, cfg = env
    semantic_ocr.embed_ocr(conn, cfg)
    found = semantic_ocr.search_ocr(conn, cfg, "tuition", limit=3, kind="receipts")
    assert found[0].row["filename"] == "jp.jpg"  # only its translation mentions it
    assert {h.kind for h in found} == {"receipts"}  # the letter about tuition is filtered out
    with pytest.raises(semantic.SemanticError, match="kind"):
        semantic_ocr.search_ocr(conn, cfg, "milk", kind="photos")


def test_changed_rows_refresh_and_deleted_rows_drop_their_vectors(env):
    conn, cfg = env
    semantic_ocr.embed_ocr(conn, cfg)
    conn.execute("UPDATE letters SET raw_text='printer printer' WHERE filename='l.jpg'")
    conn.execute("DELETE FROM documents WHERE filename='d.pdf'")
    conn.commit()
    result = semantic_ocr.embed_ocr(conn, cfg)
    assert result.embedded == 1 and result.removed > 0
    assert semantic_ocr.search_ocr(conn, cfg, "printer", limit=1)[0].row["filename"] == "l.jpg"


def test_a_partial_run_does_not_drop_other_kinds(env):
    conn, cfg = env
    semantic_ocr.embed_ocr(conn, cfg)
    assert semantic_ocr.embed_ocr(conn, cfg, kinds=("letters",)).removed == 0
    assert semantic_ocr.search_ocr(conn, cfg, "milk", limit=1, kind="receipts")


def test_search_before_embedding_says_so(env):
    conn, cfg = env
    with pytest.raises(semantic.SemanticError, match="ocr embed"):
        semantic_ocr.search_ocr(conn, cfg, "milk")
