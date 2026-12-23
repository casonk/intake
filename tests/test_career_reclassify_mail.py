"""Re-running classification on saved career records and moving their mail's label."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from intake import job_search_mail as jm

ANSWER = "rejection"
OLD = "confirmation"


def record(root, name, kind, action="- [ ] Review and complete the requested career follow-up"):
    path = root / "private" / "intake-email" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# Subject {name}\n- Kind: {kind}\n- Message-ID: <{name}@x>\n{action}\n"
        "## Email excerpt\nbody\n"
    )
    return path


def test_a_changed_kind_is_rewritten_unless_it_is_a_dry_run(tmp_path, monkeypatch):
    monkeypatch.setattr(jm, "classify", lambda subject, body: ANSWER)
    path = record(tmp_path, "a", OLD, action="- [x] Nothing to do (old)")
    record(tmp_path, "same", ANSWER)
    (tmp_path / "private" / "intake-email" / "notes.md").write_text("# no fields\n")
    before = path.read_text()
    assert jm.reclassify_records(tmp_path, dry_run=True) == [(path, "<a@x>", OLD, ANSWER)]
    assert path.read_text() == before
    jm.reclassify_records(tmp_path)
    assert f"- Kind: {ANSWER}" in path.read_text()


def test_a_record_that_stops_being_an_answer_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(jm, "classify", lambda subject, body: "request")
    record(tmp_path, "a", OLD)
    assert jm.reclassify_records(tmp_path) == []


class Imap:
    def __init__(self, folders):
        self.folders, self.expunged = folders, 0

    def select(self, name):
        return ("OK" if name.strip('"') in self.folders else "NO", [b""])

    def uid(self, command, charset, *args):
        return ("OK", [b"7 8"])

    def expunge(self):
        self.expunged += 1


def relay(conn, moves):
    @contextmanager
    def connection(config):
        yield conn

    return SimpleNamespace(
        parse_int_uid_list=lambda data: [int(x) for x in data[0].split()],
        move_message=lambda c, uid, label: moves.append((uid, label)),
        load_config=lambda path: "cfg",
        validate_imap=lambda config: None,
        open_imap_connection=connection,
    )


def test_saved_records_are_reclassified_and_their_mail_relabelled(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(jm, "classify", lambda subject, body: ANSWER)
    record(tmp_path, "a", OLD, action="- [x] Nothing to do (old)")
    moves = []
    conn = Imap({f"Jobs/{jm.LABEL_NAMES[OLD]}"})
    monkeypatch.setattr(jm, "load_shock_relay", lambda path: relay(conn, moves))
    settings = {"career": {"repo_root": str(tmp_path), "file_mail": True, "label_prefix": "Jobs"}}
    assert jm.reclassify_saved(settings, dry_run=True) == 1 and moves == []
    assert jm.reclassify_saved(settings) == 1
    assert moves == [(u, f"Jobs/{jm.LABEL_NAMES[ANSWER]}") for u in (7, 8)]
    assert conn.expunged == 1 and "relabelled: 2" in capsys.readouterr().out


def test_a_missing_source_label_moves_nothing():
    moves = []
    changed = [(None, "<a@x>", OLD, ANSWER)]
    assert jm.relabel_changed(relay(Imap(set()), moves), Imap(set()), changed, "Jobs") == 0


def test_without_file_mail_no_mailbox_is_opened(tmp_path, monkeypatch):
    monkeypatch.setattr(jm, "classify", lambda subject, body: ANSWER)
    record(tmp_path, "a", OLD, action="- [x] Nothing to do (old)")
    monkeypatch.setattr(jm, "load_shock_relay", lambda path: pytest.fail("opened the mailbox"))
    assert jm.reclassify_saved({"career": {"repo_root": str(tmp_path)}}) == 1
    with pytest.raises(RuntimeError, match="private"):
        jm.reclassify_saved({"career": {"repo_root": str(tmp_path / "none")}})
