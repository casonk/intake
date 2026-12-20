"""One query over mail and OCR: merged ranking, source filter, gone mail, missing stores."""

from __future__ import annotations

import pytest

pytest.importorskip("qdrant_client")

from intake import mailindex, semantic, semantic_all, semantic_ocr  # noqa: E402
from intake.db import init_db  # noqa: E402

TOPICS = ("milk", "printer", "tuition")


def fake_embed(texts, cfg):
    return [[float(t.lower().count(w)) + 0.01 for w in TOPICS] for t in texts]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(semantic, "embed", fake_embed)
    monkeypatch.setattr(semantic_ocr, "embed", fake_embed)
    ocr = init_db(tmp_path / "intake.db")
    ocr.execute(
        "INSERT INTO letters (filename, scan_date, sender, subject, category, receipt_dir, "
        "raw_text, processed_at) VALUES (?,?,?,?,?,?,?,?)",
        ("l.jpg", "2026-01-04", "Registrar", "Balance due", "letters/general", "r",
         "tuition tuition overdue", "2026-01-04T00:00:00"),
    )  # fmt: skip
    ocr.commit()
    mail = mailindex.connect(tmp_path / "mail.db")
    mail.execute(
        "INSERT INTO messages (gm_msgid, uid, sender, subject, sent_at, excerpt, gone, first_indexed_at, "
        "updated_at) VALUES ('1',1,'bursar@x.edu','Tuition reminder','2026-02-01',"
        "'tuition tuition due now',1,'2026-02-01','2026-02-01')"
    )
    mail.execute(
        "INSERT INTO messages (gm_msgid, uid, sender, subject, sent_at, excerpt, gone, first_indexed_at, "
        "updated_at) VALUES ('2',2,'shop@x.com','Milk sale','2026-02-02',"
        "'milk milk milk',0,'2026-02-02','2026-02-02')"
    )
    mail.commit()
    cfg = semantic.SemanticConfig(path=tmp_path / "vec")
    return mail, ocr, cfg


def test_merges_both_sources_by_score_and_keeps_gone_mail_evidence(env):
    mail, ocr, cfg = env
    semantic.embed_index(mail, cfg)
    semantic_ocr.embed_ocr(ocr, cfg)
    found = semantic_all.search_all(mail, ocr, cfg, "tuition", limit=5)
    assert {r.source for r in found.results} >= {"mail", "letters"}
    assert found.results == sorted(found.results, key=lambda r: r.score, reverse=True)
    gone = next(r for r in found.results if r.source == "mail" and r.gone)
    assert "tuition" in gone.excerpt  # the stored evidence survives the message leaving
    live = semantic_all.search_all(mail, ocr, cfg, "tuition", sources=("mail",), live_only=True)
    assert not any(r.gone for r in live.results)


def test_an_unembedded_store_is_skipped_but_both_missing_is_an_error(env):
    mail, ocr, cfg = env
    semantic.embed_index(mail, cfg)
    found = semantic_all.search_all(mail, ocr, cfg, "tuition")
    assert "ocr" in found.skipped and found.results
    other = semantic.SemanticConfig(path=cfg.path.parent / "empty")
    with pytest.raises(semantic.SemanticError):
        semantic_all.search_all(mail, ocr, other, "tuition")
    with pytest.raises(semantic.SemanticError, match="source"):
        semantic_all.search_all(mail, ocr, cfg, "x", sources=("mms",))


def test_cli_json_output_is_one_parseable_document(env, tmp_path, capsys):
    import argparse
    import json

    from intake import cli

    mail, ocr, cfg = env
    semantic.embed_index(mail, cfg)
    semantic_ocr.embed_ocr(ocr, cfg)
    mail.close()
    ocr.close()
    settings = {
        "db_path": str(tmp_path / "intake.db"),
        "mail_index": {"path": str(tmp_path / "mail.db")},
        "mail_semantic": {"path": str(cfg.path)},
    }
    args = argparse.Namespace(
        query="tuition", source=None, limit=5, live_only=False, excerpt=False, json=True
    )
    cli._cmd_search(args, settings)
    doc = json.loads(capsys.readouterr().out)
    assert doc["query"] == "tuition" and doc["skipped"] == {}
    assert {r["source"] for r in doc["results"]} >= {"mail", "letters"}
    assert {"score", "date", "label", "where", "gone", "excerpt"} <= set(doc["results"][0])


def test_hits_link_to_their_sources(env):
    mail, ocr, cfg = env
    mail.execute("UPDATE messages SET thread_id='1872685153078471352' WHERE gm_msgid='1'")
    mail.commit()
    semantic.embed_index(mail, cfg)
    semantic_ocr.embed_ocr(ocr, cfg)
    found = semantic_all.search_all(
        mail, ocr, cfg, "tuition", limit=5, receipt_base_url="https://files.example.internal"
    )
    mail_hit = next(r for r in found.results if r.source == "mail" and r.gone)
    assert mail_hit.url.startswith("https://mail.google.com/mail/u/0/#all/")
    assert mail_hit.id == "1"
    letter = next(r for r in found.results if r.source == "letters")
    assert letter.url == "https://files.example.internal/files/receipt/r/l.jpg"
    assert letter.id.isdigit()
    no_mail_thread = next(r for r in found.results if r.source == "mail" and not r.gone)
    assert no_mail_thread.url == ""  # no thread id, so no guessed link


def test_scan_url_handles_files_folders_and_spaces():
    row = {"receipt_dir": "grocery/a b.pdf", "filename": "a b.pdf"}
    base = "https://f.example"
    assert semantic_all.scan_url(row, base_url=base, root_path="receipt").endswith(
        "/files/receipt/grocery/a%20b.pdf"
    )
    folder = {"receipt_dir": "email/documents", "filename": "e_1.txt"}
    assert semantic_all.scan_url(folder, base_url=base, root_path="receipt").endswith(
        "/files/receipt/email/documents/e_1.txt"
    )
    assert (
        semantic_all.scan_url(
            {"receipt_dir": "", "filename": "x.pdf"}, base_url=base, root_path="r"
        )
        == ""
    )
    assert semantic_all.scan_url(folder, base_url=None, root_path="receipt") == ""
