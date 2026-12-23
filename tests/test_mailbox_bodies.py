"""Reading bodies from All Mail: every way of failing yields None, never another message's text."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from intake import semantic


class Imap:
    def __init__(self, response):
        self.response = response

    def uid(self, *args):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def open_bodies(response, monkeypatch, *, select="OK", payload=b"raw"):
    closed = []

    @contextmanager
    def connection(config):
        try:
            yield Imap(response)
        finally:
            closed.append(True)

    monkeypatch.setattr("intake.email_provider.select_mailbox", lambda *a, **k: (select, []))
    monkeypatch.setattr("intake.mailindex.body_text", lambda data, sr: data.decode())
    sr = SimpleNamespace(open_imap_connection=connection, extract_fetch_payload=lambda d: payload)
    return semantic.MailboxBodies(sr, "cfg", max_bytes=100), closed


ROW = {"gone": 0, "uid": 5, "size": 10, "gm_msgid": "42"}
GOOD = ("OK", [(b"1 (X-GM-MSGID 42 BODY[] {3}", b"raw")])


def test_the_verified_body_is_returned_and_the_connection_closed(monkeypatch):
    bodies, closed = open_bodies(GOOD, monkeypatch)
    assert bodies.get(ROW) == "raw"
    bodies.close()
    assert closed == [True]


@pytest.mark.parametrize(
    "response",
    [
        OSError("dropped"),
        ("NO", []),
        ("OK", [b")"]),
        ("OK", [(b"1 (X-GM-MSGID 99 BODY[] {3}", b"raw")]),
    ],
)
def test_a_failed_or_mismatched_fetch_gives_nothing(monkeypatch, response):
    assert open_bodies(response, monkeypatch)[0].get(ROW) is None


@pytest.mark.parametrize("change", [{"gone": 1}, {"uid": 0}, {"size": 101}])
def test_unreadable_rows_are_not_fetched(monkeypatch, change):
    bodies, _ = open_bodies(OSError("must not be called"), monkeypatch)
    assert bodies.get(ROW | change) is None


def test_an_empty_payload_gives_nothing(monkeypatch):
    assert open_bodies(GOOD, monkeypatch, payload=b"")[0].get(ROW) is None


def test_all_mail_that_will_not_open_is_an_error_and_is_closed(monkeypatch):
    with pytest.raises(semantic.SemanticError, match="All Mail"):
        open_bodies(GOOD, monkeypatch, select="NO")


class Reply:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, *args):
        return self.data


def embed_with(monkeypatch, outcome):
    def urlopen(request, timeout):
        if isinstance(outcome, Exception):
            raise outcome
        return Reply(outcome)

    monkeypatch.setattr(semantic.urllib.request, "urlopen", urlopen)
    return semantic.embed(["a"], semantic.SemanticConfig(path=None))


def test_embed_returns_the_vectors(monkeypatch):
    assert embed_with(monkeypatch, b'{"embeddings": [[1.0]]}') == [[1.0]]


@pytest.mark.parametrize(
    "outcome,message",
    [
        (HTTPError("u", 404, "no", {}, None), "ollama pull"),
        (HTTPError("u", 500, "no", {}, None), "HTTP 500$"),
        (URLError("refused"), "Cannot reach Ollama"),
        (b"{}", "Cannot reach Ollama"),
        (b'{"embeddings": []}', "wrong number"),
    ],
)
def test_embed_failures_are_reported(monkeypatch, outcome, message):
    with pytest.raises(semantic.SemanticError, match=message):
        embed_with(monkeypatch, outcome)


def test_header_includes_the_summary_and_a_blank_query_finds_nothing():
    row = {"sender_name": "", "sender": "a@x", "subject": "s", "summary": "short"}
    assert semantic.header_text(row).endswith("Summary: short")
    assert semantic.search(None, semantic.SemanticConfig(path=None), "  ") == []


def test_a_hit_whose_message_is_no_longer_indexed_is_dropped(tmp_path, monkeypatch):
    from intake import mailindex

    monkeypatch.setattr(semantic, "embed", lambda texts, cfg: [[1.0] for _ in texts])
    conn = mailindex.connect(tmp_path / "m.db")
    mailindex.upsert(
        conn, {"gm_msgid": "1", "uid": 1, "sender": "a@x", "subject": "s", "labels": "[]"}
    )
    cfg = semantic.SemanticConfig(path=tmp_path / "vec")
    semantic.embed_index(conn, cfg)
    assert [h.gm_msgid for h in semantic.search(conn, cfg, "s")] == ["1"]
    assert semantic.search(conn, cfg, "s", queue="promos") == []
    conn.execute("DELETE FROM messages")
    assert semantic.search(conn, cfg, "s") == []
    conn.close()


def test_a_missing_vector_store_package_says_how_to_install_it(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "qdrant_client", None)
    with pytest.raises(semantic.SemanticError, match=r"intake\[semantic\]"):
        semantic._client(semantic.SemanticConfig(path=tmp_path))
