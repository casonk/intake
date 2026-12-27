"""Store location read from receipt text."""

from __future__ import annotations

import argparse

import pytest

from intake import cli, location
from intake.ai import merge_ai_result
from intake.db import get_receipt, init_db, update_receipt_fields, upsert_receipt
from intake.parse import parse_receipt
from intake.report import _tax_by_location, _tax_by_merchant


@pytest.fixture(autouse=True)
def _no_exclusions():
    location.configure({})
    yield
    location.configure({})


def _found(text: str) -> tuple:
    result = location.extract_location(text)
    return result["street"], result["city"], result["region"], result["postal_code"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "KROGER\n12 Oak Road\nExampleville, MI 48000",
            ("12 Oak Road", "Exampleville", "MI", "48000"),
        ),
        ("12 Oak Rd Exampleville NE 68000-1234", ("12 Oak Rd", "Exampleville", "NE", "68000-1234")),
        ("12 OAK RD\nEXAMPLEVILLE, MI", ("12 OAK RD", "Exampleville", "MI", None)),
        ("INVOICE - Exampleville’MI48000", (None, "Exampleville", "MI", "48000")),
        ("2000 Sample Ave\nRegina SK S4R 1H1", ("2000 Sample Ave", "Regina", "SK", "S4R 1H1")),
        ("〒370-0000 群馬県高崎市見本町1-1", ("見本町1-1", "高崎市", "群馬県", "370-0000")),
    ],
)
def test_address_forms(text, expected):
    assert _found(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Bill To:\nSam Sample\n12 Oak Rd\nExampleville, MI 48000",
        "Mail to: Rebate 150 Sample Dr. Houston, TX 77000",
        "Sample Inc. is located at 9 Sample St, New York, NY 10000",
        "total al 49790",
        "Holly, MI",
        "Thank you",
        "",
    ],
)
def test_other_addresses_are_not_the_store(text):
    assert _found(text) == (None, None, None, None)


def test_excluded_address_is_skipped():
    location.configure({"locations": {"exclude": ["Home Lake"]}})
    text = "4 Home Lake Rd\nHolly, MI 48000\n12 Oak Rd\nExampleville, MI 48001"
    assert _found(text)[1] == "Exampleville"
    assert location.clean_location({"street": "4 Home Lake Road", "city": "Holly"}) == {}


def test_store_number():
    assert location.extract_location("STORE 133\n1 Main St")["store_number"] == "133"
    assert location.extract_location("THREE FORKS #1381")["store_number"] == "1381"
    assert location.extract_location("ORDER #1381")["store_number"] is None


def test_clean_location():
    cleaned = location.clean_location(
        {"city": " Holly ", "region": "mi", "country": "us", "store_number": 12, "street": "null"}
    )
    assert cleaned == {"city": "Holly", "region": "MI", "country": "US", "store_number": "12"}
    assert location.clean_location(None) == {}


def test_city_spelling_follows_the_postal_code():
    rows = [{"city": "Hood River", "postal_code": "97000"} for _ in range(3)]
    rows.append({"city": "Hond River", "postal_code": "97000"})
    rows.append({"city": "Elsewhere", "postal_code": "97000"})
    rows.append({"city": None, "postal_code": "97000"})
    location.settle_cities(rows)
    assert [r["city"] for r in rows[3:]] == ["Hood River", "Elsewhere", None]


def test_scans_are_read_and_mail_is_not():
    text = "SHOP\n12 Oak Rd\nExampleville, MI 48000\nTOTAL 5.00"
    assert parse_receipt("20260101_1200.jpg", text).city == "Exampleville"
    assert parse_receipt("email_1_INBOX.txt", text).city is None


def test_model_address_replaces_the_parsed_one_whole():
    receipt = parse_receipt("20260101_1200.jpg", "SHOP\n12 Oak Rd\nExampleville, MI 48000")
    merged = merge_ai_result(receipt, {"location": {"city": "Holly", "region": "mi"}})
    assert (merged.city, merged.region, merged.street) == ("Holly", "MI", None)
    number = merge_ai_result(receipt, {"location": {"store_number": "7"}})
    assert (number.city, number.store_number) == ("Exampleville", "7")


def _row(name: str, **extra) -> dict:
    return {
        "filename": name,
        "scan_date": "2026-01-01",
        "merchant": "shop",
        "total": 10.6,
        "category": "general",
        "receipt_dir": "general",
        "raw_text": "SHOP\n12 Oak Rd\nExampleville, MI 48000",
        "tax": 0.6,
        **extra,
    }


def test_stored_and_reported(tmp_path):
    conn = init_db(tmp_path / "intake.db")
    upsert_receipt(conn, _row("a.jpg"))
    upsert_receipt(conn, _row("b.jpg", city="Holly", region="MI"))
    upsert_receipt(conn, _row("email_1_INBOX.txt"))
    assert get_receipt(conn, "a.jpg")["city"] == "Exampleville"
    assert get_receipt(conn, "b.jpg")["street"] is None
    assert [r["group"] for r in _tax_by_location(conn)] == ["Exampleville, MI", "Holly, MI"]
    assert sorted(r["location"] for r in _tax_by_merchant(conn)) == [
        "",
        "Exampleville, MI",
        "Holly, MI",
    ]


def test_locations_command(tmp_path, capsys):
    db = tmp_path / "intake.db"
    conn = init_db(db)
    for name in ("a.jpg", "cleared.jpg"):
        upsert_receipt(conn, _row(name))
    conn.execute(
        "UPDATE receipts SET street=NULL, city=NULL, region=NULL, postal_code=NULL, country=NULL"
    )
    conn.commit()
    update_receipt_fields(conn, "cleared.jpg", {"city": "X"}, source="correct")
    update_receipt_fields(conn, "cleared.jpg", {"city": None}, source="correct")
    args = argparse.Namespace(db=str(db), apply=False, receipt_dir=str(tmp_path))
    cli._cmd_locations(args, {})
    assert "1 receipt(s) would update" in capsys.readouterr().out
    assert get_receipt(conn, "a.jpg")["city"] is None
    args.apply = True
    cli._cmd_locations(args, {})
    assert get_receipt(conn, "a.jpg")["city"] == "Exampleville"
    assert get_receipt(conn, "cleared.jpg")["city"] is None


def test_state_follows_the_postal_code_and_street_leaves_the_city():
    rows = [{"region": "MI", "city": "Riverview", "postal_code": "48000"} for _ in range(3)]
    rows.append({"region": "MT", "city": "Riverview", "postal_code": "48000"})
    rows.append({"region": None, "city": None, "postal_code": "48000"})
    location.settle_cities(rows)
    assert [r["region"] for r in rows[3:]] == ["MI", None]
    assert _found("LYTHAM CT Exampleville, OH 43000")[1] == "Exampleville"
