"""The full record behind a search hit, for reading it without leaving the search page.

Read-only: a scan comes from the receipts database (its OCR text and translation), and a mail is
its index row plus its body: the local copy when there is one, else read from the mailbox with
``BODY.PEEK`` (never marks it read) and then kept locally. Mail with no stored body that cannot be
read, such as mail that has left the mailbox or a message over the size limit, falls back to the
cleaned excerpt kept in the index, and says so.
"""

from __future__ import annotations

import json
import sqlite3

from intake import mailindex, review_web, semantic_ocr
from intake.semantic import SemanticError
from intake.semantic_all import scan_url

SOURCES = ("mail", *semantic_ocr.KINDS)


def _meta(*pairs: tuple[str, object]) -> list[list[str]]:
    return [[label, str(value)] for label, value in pairs if value not in (None, "")]


def show_mail(conn: sqlite3.Connection, gm_msgid: str, *, bodies=None) -> dict:
    row = mailindex.get_message(conn, gm_msgid)
    if row is None:
        raise SemanticError("That message is not in the mail index")
    stored = mailindex.get_body(conn, gm_msgid)
    condensed = stored is not None and mailindex.is_condensed(conn, gm_msgid)
    if condensed and bodies is not None and not row["gone"] and hasattr(bodies, "restore"):
        full = bodies.restore(row)  # the original is still in Gmail: opening it brings it back
        if full is not None:
            stored, condensed = full, False
    body = stored if stored is not None else (bodies.get(row) if bodies is not None else None)
    origin = "stored" if stored is not None else "mailbox"
    mailindex.touch(conn, "mail", gm_msgid)
    if stored is not None and row["archive_stage"] == 0:
        # Opened, so it moves back out of the compressed tier; retention recompresses it once idle.
        packed = conn.execute("SELECT codec FROM bodies WHERE gm_msgid=?", (gm_msgid,)).fetchone()
        if packed and packed["codec"] != "none":
            mailindex.store_body(conn, gm_msgid, stored, condensed=condensed)
            conn.commit()
    sender = f"{row['sender_name']} <{row['sender']}>" if row["sender_name"] else row["sender"]
    try:
        labels = ", ".join(json.loads(row["labels"] or "[]"))
    except ValueError:
        labels = ""
    notes = []
    if body is None and row["gone"]:
        notes.append("This message has left the mailbox; only the saved excerpt is available.")
    elif body is None:
        notes.append(
            "The full body could not be read from the mailbox (too large or unavailable); "
            "showing the saved excerpt."
        )
    elif row["gone"]:
        notes.append("This message has left the mailbox; this is the copy saved locally.")
    if condensed:
        notes.append(
            "This is a condensed copy (quoted replies, signatures and links removed)"
            + (
                "; the original is no longer available."
                if row["gone"]
                else "; the original is in Gmail."
            )
        )
    return {
        "source": "mail",
        "id": gm_msgid,
        "title": row["subject"] or "(no subject)",
        "meta": _meta(
            ("From", sender),
            ("To", row["recipients"]),
            ("Date", (row["sent_at"] or "")[:16].replace("T", " ")),
            ("Queue", mailindex.row_queue(row)),
            ("Labels", labels),
            ("Summary", row["summary"]),
        ),
        "text": body if body is not None else row["excerpt"],
        "text_origin": origin if body is not None else "excerpt",
        "translation": "",
        "url": review_web.gmail_url(row["thread_id"]) or "",
        "notes": notes,
    }


def show_scan(
    conn: sqlite3.Connection, kind: str, row_id: int, *, base_url: str | None, root_path: str
) -> dict:
    if kind not in semantic_ocr.KINDS:
        raise SemanticError(f"source must be one of {', '.join(SOURCES)}")
    conn.row_factory = sqlite3.Row
    query = semantic_ocr._SELECT[kind] + " WHERE id = ?"
    row = conn.execute(query, (row_id,)).fetchone()
    if row is None:
        raise SemanticError("That scan is not in the database")
    keys = row.keys()

    def get(name: str) -> object:
        return row[name] if name in keys else ""

    return {
        "source": kind,
        "id": str(row_id),
        "title": semantic_ocr.label_of(kind, row) or row["filename"],
        "meta": _meta(
            ("Kind", kind[:-1].title()),
            ("Scanned", row["date"]),
            ("Category", row["category"]),
            ("Merchant", get("merchant")),
            ("Total", get("total")),
            ("From", get("sender") or get("issuer")),
            ("To", get("recipient")),
            ("Subject", get("subject")),
            ("Letter date", get("letter_date")),
            ("Document kind", get("document_kind")),
            ("Model", get("model_number")),
            ("File", row["filename"]),
        ),
        "text": row["raw_text"] or "",
        "text_origin": "ocr",
        "translation": get("translated_text") or "",
        "url": scan_url(row, base_url=base_url, root_path=root_path),
        "notes": [] if row["raw_text"] else ["No text was read from this scan."],
    }
