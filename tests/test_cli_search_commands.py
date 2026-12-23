"""The search, show, mail-index and career subcommands, driven through ``intake``'s own parser.

Everything is local and synthetic: a temporary index and database, a fake embedding model and a
fake mailbox. Nothing connects to a mail server or a model.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from intake import cli, mail_archive, mailindex, semantic, semantic_ocr
from intake.db import init_db

WORDS = ("trip", "job", "bill")


def fake_embed(texts, cfg):
    return [[float(t.lower().count(w)) + 0.01 for w in WORDS] for t in texts]


class Mailbox:
    """Stands in for :class:`intake.semantic.MailboxBodies`."""

    def __init__(self):
        self.closed = False

    def get(self, row):
        return f"full body about the {row['subject']}"

    def close(self):
        self.closed = True


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(semantic, "embed", fake_embed)
    monkeypatch.setattr("intake.logsetup.setup_file_logging", lambda *a, **k: None)
    mailbox = Mailbox()
    monkeypatch.setattr(cli, "_open_mailbox_bodies", lambda settings, hint: mailbox)
    settings = {
        "db_path": str(tmp_path / "intake.db"),
        "mail_index": {"path": str(tmp_path / "mail.db")},
        "email": {"shock_relay_config": str(tmp_path / "relay.yaml")},
    }
    monkeypatch.setattr(cli, "_load_settings", lambda: settings)
    conn = mailindex.connect(tmp_path / "mail.db")
    for n, subject in enumerate(("trip", "job"), start=1):
        mailindex.upsert(
            conn,
            {
                "gm_msgid": str(n),
                "uid": n,
                "sender": f"s{n}@example.com",
                "subject": subject,
                "excerpt": f"an excerpt about the {subject}",
                "labels": "[]",
                "size": 100,
            },
        )
    conn.commit()
    conn.close()

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["intake", *argv])
        cli.main()

    return SimpleNamespace(run=run, settings=settings, mailbox=mailbox, tmp=tmp_path)


def add_scan(env, **over):
    conn = init_db(Path(env.settings["db_path"]))
    row = {
        "filename": "scan.pdf",
        "scan_date": "2001-02-03",
        "receipt_dir": "general",
        "raw_text": "a bill for water",
        "category": "general",
        "processed_at": "2001-02-03",
    } | over
    conn.execute(
        f"INSERT INTO receipts ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        list(row.values()),
    )
    conn.commit()
    conn.close()


def test_mail_bodies_stores_what_the_mailbox_returns(env, capsys):
    env.run("mail", "bodies", "--limit", "1")
    out = capsys.readouterr().out
    assert "Stored 1 body(ies) locally (0 unreadable); 1 message(s)" in out
    assert env.mailbox.closed


def test_mail_embed_and_semantic_search(env, capsys):
    env.run("mail", "embed")
    assert "2 message(s) embedded (2 from the full body)" in capsys.readouterr().out
    env.run("mail", "semantic", "trip", "--limit", "1", "--excerpt")
    out = capsys.readouterr().out
    assert "trip" in out and "an excerpt about the trip" in out and "1 result(s)" in out


def test_mail_semantic_before_embedding_exits_with_the_hint(env):
    with pytest.raises(SystemExit, match="embed"):
        env.run("mail", "semantic", "trip")


def test_search_prints_hits_json_and_skipped_sources(env, capsys):
    env.run("mail", "embed", "--excerpt-only")
    capsys.readouterr()
    env.run("search", "trip", "--limit", "1", "--excerpt")
    out = capsys.readouterr().out
    assert "mail" in out and "(skipped ocr:" in out and "1 result(s)" in out
    env.run("search", "trip", "--source", "mail", "--json")
    data = json.loads(capsys.readouterr().out)
    assert data["query"] == "trip" and data["results"][0]["id"] == "1" and data["skipped"] == {}


def test_search_reports_a_remote_model_server_as_an_error(env):
    env.settings["mail_semantic"] = {"ollama_url": "http://gpu.example:11434"}
    with pytest.raises(SystemExit, match="not local"):
        env.run("search", "trip")


@pytest.mark.parametrize(
    "argv,message",
    [(("show", "mail", "abc"), "Gmail message id"), (("show", "receipts", "x"), "scan id")],
)
def test_show_rejects_a_bad_id(env, argv, message):
    with pytest.raises(SystemExit, match=message):
        env.run(*argv)


def test_show_mail_reads_the_mailbox_and_falls_back_when_it_cannot(env, capsys, monkeypatch):
    env.run("show", "mail", "1")
    assert "full body about the trip" in capsys.readouterr().out

    def broken(settings, hint):
        raise SystemExit("no mailbox")

    monkeypatch.setattr(cli, "_open_mailbox_bodies", broken)
    env.run("show", "mail", "2", "--json")
    assert json.loads(capsys.readouterr().out)["id"] == "2"


def test_show_scan_prints_translation_and_records_the_access(env, capsys, monkeypatch):
    add_scan(env, translated_text="a water bill, translated")
    env.settings["filebrowser"] = {}
    monkeypatch.setattr(
        "intake.file_links.configured_filebrowser_base_url", lambda s: "https://files.example"
    )
    env.run("show", "receipts", "1")
    out = capsys.readouterr().out
    assert "a bill for water" in out and "Translation:\na water bill, translated" in out
    assert "https://files.example" in out
    conn = mailindex.connect(env.tmp / "mail.db")
    assert conn.execute("SELECT ref FROM access WHERE source='ocr'").fetchone()[0] == "receipts:1"
    conn.close()


def test_mail_archive_plan_reports_old_scans_and_deletion_stages(env, capsys, monkeypatch):
    add_scan(env)
    deleted = []
    monkeypatch.setattr(semantic_ocr, "delete_ocr_vectors", lambda cfg, keys: deleted.extend(keys))
    env.settings["mail_archive"] = {"delete": True, "ocr_vector_years": 1}
    env.run("mail", "archive")
    out = capsys.readouterr().out
    assert "Would retire the search vectors of 1 scan(s)" in out and "Plan only" in out
    assert deleted == []
    env.run("mail", "archive", "--apply")
    assert "Retired the search vectors of 1 scan(s)" in capsys.readouterr().out
    assert deleted == ["receipts:1"]


def test_mail_archive_says_when_vectors_are_waiting_or_held(env, capsys, monkeypatch):
    report = mail_archive.Report(applied=False, vectors_pending=2, held_back=3)
    monkeypatch.setattr(mail_archive, "run", lambda *a, **k: report)
    monkeypatch.setattr(mail_archive, "run_ocr", lambda *a, **k: mail_archive.OcrReport(restored=4))
    env.run("mail", "archive")
    out = capsys.readouterr().out
    assert "2 message(s) wait for the vector stage" in out
    assert "3 message(s) held back" in out and "4 retired scan(s) were opened again" in out


def test_career_commands(env, capsys, monkeypatch):
    monkeypatch.setattr("intake.job_search_mail.fetch_actions", lambda *a, **k: [1, 2])
    monkeypatch.setattr("intake.job_search_mail.reclassify_saved", lambda s, dry_run: 3)
    env.run("career", "fetch", "--dry-run")
    env.run("career", "reclassify")
    out = capsys.readouterr().out
    assert "follow-ups saved: 2" in out and "records reclassified: 3" in out
    with pytest.raises(SystemExit, match="repo_root"):
        env.settings["career"] = {"repo_root": str(env.tmp / "missing")}
        env.run("career", "list")
    record = env.tmp / "private" / "intake-email" / "one.md"
    record.parent.mkdir(parents=True)
    record.write_text("# x\n")
    env.settings["career"] = {"repo_root": str(env.tmp)}
    env.run("career", "list")
    assert str(record) in capsys.readouterr().out


def test_opening_mailbox_bodies_needs_the_relay_config(monkeypatch):
    with pytest.raises(SystemExit, match="shock_relay_config, or else"):
        cli._open_mailbox_bodies({}, "or else")
    sr = SimpleNamespace(load_config=lambda p: "cfg", validate_imap=lambda c: None)
    monkeypatch.setattr("intake.email._load_shock_relay", lambda p: sr)
    monkeypatch.setattr(semantic, "MailboxBodies", lambda relay, config: (relay, config))
    assert cli._open_mailbox_bodies({"email": {"shock_relay_config": "r"}}, "") == (sr, "cfg")


def test_show_prints_the_note_when_only_the_excerpt_is_left(env, capsys):
    conn = mailindex.connect(env.tmp / "mail.db")
    conn.execute("UPDATE messages SET gone=1 WHERE gm_msgid='1'")
    conn.commit()
    conn.close()
    env.run("show", "mail", "1", "--no-mailbox")
    assert "(This message has left the mailbox; only the saved excerpt" in capsys.readouterr().out


def test_promos_digest_prints_model_notes(env, capsys, monkeypatch):
    from intake import promo_digest

    message = promo_digest.fetch_promos
    assert message  # the real function is replaced below: no mailbox is read
    promo = SimpleNamespace(message_id="<p@x>", subject="Sale", body="20% off")
    monkeypatch.setattr(promo_digest, "fetch_promos", lambda *a, **k: [promo])
    monkeypatch.setattr(promo_digest, "pending", lambda fetched, path: fetched)

    def summarize(item, settings, model_ok):
        model_ok.extend(["model unreachable"])
        return "summary"

    monkeypatch.setattr(promo_digest, "summarize", summarize)
    monkeypatch.setattr(promo_digest, "render_digest", lambda *a: "# digest\n")
    monkeypatch.setattr(promo_digest, "mark_digested", lambda *a, **k: None)
    env.run("promos", "digest", "--output-dir", str(env.tmp / "out"), "--no-html")
    assert "Promotions digest written" in capsys.readouterr().out
