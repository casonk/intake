"""Tax, cash and change are read from a receipt, and the total is checked against them."""

from __future__ import annotations

import sys
from datetime import date

import pytest

from intake import ai, amounts, cli, db
from intake.parse import parse_receipt
from intake.report import generate_reports


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Cash 60.00\nChange 4,12", (60.0, 4.12)),
        ("Cash Tendered 12. 00\nChange 0. 93", (12.0, 0.93)),
        ("a TENDER 15.00 CHANGE 0.40", (15.0, 0.4)),
        ("Tendered: 100.00 (CSH)\nChange: 1.40", (100.0, 1.4)),
        ("*CASH* 7,00\nCHANGE DUE .22", (7.0, 0.22)),
        ("Cash ¥10, 700\nChange ¥6,025", (10700.0, 6025.0)),
        ("お預り ¥1,000\nお釣り ¥120", (1000.0, 120.0)),
        ("CASH 0.00\nCHANGE 12.30", (None, 12.3)),
        ("Oil change 29.99\nCashier 12.00\nCash back 20.00\nCASH DUE 12.00", (None, None)),
        ("You bought Bitcoin Cash 5.11", (None, None)),
    ],
)
def test_cash_and_change(text, expected) -> None:
    assert amounts.cash_amounts(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Sales Tax State of Michigan @ 6% $2.07", 2.07),
        ("Tax (9.25%) 12.14", 12.14),
        ("Sales Tax: .60", 0.6),
        ("TAX 0.66\nTAX 0.66", 0.66),
        ("T1 Tax 1.00\nT2 Tax 0.50", 1.5),
        ("State tax 1.00\nCity tax 0.50\nTotal Tax 1.50", 1.5),
        ("(Consumption Tax ¥182)\n(10%Target ¥2, 002 Tax ¥182)", 182.0),
        ("Taxable 40.00\nTax ID 12.00\nSUBTOTAL TAs 1.00", None),
        ("TAX 90.00", None),
        ("Sales tax may apply to some items", None),
        ("TOTAL TAX...... 6.65 |acknowledges receipt of a copy", 6.65),
        ("Sales tax not included. -5.50\nState Tax @ 6.000%: 2.01", 2.01),
        ("(内 TAX ¥360)\nCHER = TAX ¥360)", 360.0),
    ],
)
def test_tax(text, expected) -> None:
    assert amounts.tax_amount(text, 100.0 if "¥" not in text else 2002.0) == expected


@pytest.mark.parametrize("total", [None, 20.0, 9.07])
def test_a_total_that_took_a_cash_figure_is_corrected(total) -> None:
    assert amounts.reconcile_total(total, 20.0, 9.07) == 10.93


def test_any_other_disagreement_is_left_and_flagged() -> None:
    assert amounts.reconcile_total(13.99, 15.0, 0.40) == 13.99
    assert amounts.cash_mismatch(13.99, 15.0, 0.40)
    assert not amounts.cash_mismatch(14.60, 15.0, 0.40)
    assert not amounts.cash_mismatch(14.58, 15.0, 0.40)  # change rounded to a nickel
    assert amounts.cash_mismatch(14.58, 15.0, 0.41)
    assert amounts.reconcile_total(12.3, 0.0, 12.3) == 12.3


RECEIPT = "Corner Shop\nSales Tax 6% 0.60\nTotal 20.00\nCash 20.00\nChange 9.40\n"


def test_parsing_stores_all_the_fields() -> None:
    receipt = parse_receipt("20260101_1200.pdf", RECEIPT)
    assert (receipt.total, receipt.tax, receipt.cash_tendered, receipt.change_due) == (
        10.6,
        0.6,
        20.0,
        9.4,
    )


def test_the_models_answer_is_held_to_the_same_check() -> None:
    receipt = parse_receipt("20260101_1200.pdf", "Corner Shop\n")
    read = ai.merge_ai_result(
        receipt, {"total": 20, "cash_tendered": 20, "change_due": 9.4, "tax": 0.6}
    )
    assert (read.total, read.tax) == (10.6, 0.6)


def row(name: str, text: str, total: float) -> dict:
    return {
        "filename": name,
        "scan_date": date(2026, 1, 1).isoformat(),
        "merchant": "corner shop",
        "total": total,
        "category": "general",
        "receipt_dir": f"general/{name}",
        "raw_text": text,
    }


def test_stored_receipts_are_reread_planned_then_applied(tmp_path, monkeypatch, capsys) -> None:
    settings = {"db_path": str(tmp_path / "i.db"), "receipt_dir": str(tmp_path)}
    conn = db.init_db(tmp_path / "i.db")
    db.upsert_receipt(conn, row("a.pdf", RECEIPT, 20.0))
    db.upsert_receipt(conn, row("b.pdf", "Cash 15.00\nChange 0.40\n", 13.99))
    db.upsert_receipt(conn, row("c.pdf", RECEIPT, 20.0))
    db.update_receipt_fields(conn, "c.pdf", {"total": 19.0}, source="manual-correct")
    # As rows stored before these columns existed.
    conn.execute("UPDATE receipts SET tax = NULL, cash_tendered = NULL, change_due = NULL")
    conn.commit()
    monkeypatch.setattr(cli, "_load_settings", lambda: settings)
    monkeypatch.setattr("intake.logsetup.setup_file_logging", lambda *a, **k: None)

    def run(*argv: str) -> str:
        monkeypatch.setattr(sys, "argv", ["intake", *argv])
        cli.main()
        return capsys.readouterr().out

    assert "Plan only" in run("amounts")
    assert db.get_receipt(conn, "a.pdf")["total"] == 20.0

    out = run("amounts", "--apply")
    assert "1 total(s) corrected" in out and "b.pdf" in out and "c.pdf" in out
    a = db.get_receipt(conn, "a.pdf")
    assert (a["total"], a["tax"], a["change_due"]) == (10.6, 0.6, 9.4)
    assert db.get_receipt(conn, "c.pdf")["total"] == 19.0

    reasons = {r["filename"]: r["review_reason_summary"] for r in db.query_flagged(conn)}
    assert "cash_math_mismatch" in reasons["b.pdf"] and "cash_math" not in reasons.get("a.pdf", "")

    run("correct", "b.pdf", "--total", "14.60", "--tax", "0.61")
    assert db.get_receipt(conn, "b.pdf")["tax"] == 0.61

    assert "0 receipt(s) updated" in run("amounts", "--apply")

    written = generate_reports(conn, tmp_path / "out", fmt="both")
    for path in written:
        if path.name.startswith("intake-report") or path.name in ("report.md", "report.html"):
            assert "Tax by Merchant" in path.read_text()
    assert any("Tax by Merchant" in p.read_text() for p in written)
