"""Tax, cash given and change on a receipt, and the check that they agree with the total.

A cash sale has ``total = cash given - change``. OCR often takes the cash handed over, or the
change, for the price, so the total is replaced with that difference when it is missing or is one
of those two figures. Any other disagreement is left alone and flagged by ``intake review``: the
cash lines are misread about as often as the total.
"""

from __future__ import annotations

import re
import unicodedata

# 1,234.56 · 12. 00 · 3,12 · .60 · ¥10, 700 · ¥185
_AMOUNT = (
    r"(?:\d{1,3}(?:,\s?\d{3})+(?:\.\d{2})?(?![\d.,]\d)"
    r"|\d{1,6}[.,]\s?\d{2}(?!\d)"
    r"|(?<![\d.,])\.\d{2}(?!\d)"
    r"|(?<=[¥￥])\s?\d{1,7}(?![\d.,]))"
)
_MARK = r"\s*\*?\s*[:;=\-]?\s*(?:\(CSH\)\s*)?=?\s*(?:[$¥]\s*)?"

_TENDERED = (
    re.compile(rf"(?<![\w])(?:cash(?:\s+tender(?:ed)?)?){_MARK}({_AMOUNT})", re.IGNORECASE),
    re.compile(rf"(?<![\w])(?:(?:amount|total)\s+)?tender(?:ed)?{_MARK}({_AMOUNT})", re.IGNORECASE),
    re.compile(rf"お預か?り(?:金)?{_MARK}({_AMOUNT})"),
)
# "Oil change 29.99" is a service, so nothing but noise or an amount may precede the word.
_CHANGE = (
    re.compile(
        rf"(?:^[^A-Za-z]*(?:[A-Za-z]{{1,2}}\s+)?|\d[.,]\d\d\s+)change(?:\s+due)?{_MARK}({_AMOUNT})",
        re.IGNORECASE,
    ),
    re.compile(rf"お(?:釣|つ)り{_MARK}({_AMOUNT})"),
)
_NOT_TENDER = re.compile(r"\b(?:bitcoin|daily)\s+cash\b", re.IGNORECASE)

_TAX = re.compile(r"tax(?!\s*able)|消費税|内税|外税", re.IGNORECASE)
_NOT_TAX = re.compile(
    r"target|pre[\s-]?tax|before\s+tax|excl|tax\s*(?:id|invoice|exempt|free|i\.?d\b)|taxes?\s+on\b"
    r"|not\s+incl|discount|対象",
    re.IGNORECASE,
)
_TAX_SUMMARY = re.compile(r"total\s+tax|tax\s+total", re.IGNORECASE)
_PERCENT = re.compile(r"\d+(?:[.,]\d+)?\s*[%％]")
_END_AMOUNT = re.compile(rf"({_AMOUNT})\s*(?:円|[A-Za-z]{{1,3}})?\s*[)\]|]*\s*$")
_FIRST_AMOUNT = re.compile(rf"[^\d¥￥]{{0,20}}?[¥￥]?({_AMOUNT})")
MAX_TAX_SHARE = 0.3  # above any sales tax or VAT: a larger figure is a misread


def _value(text: str) -> float:
    text = text.replace(" ", "")
    if re.fullmatch(r"\d+,\d{2}", text):
        return float(text.replace(",", "."))
    return float(text.replace(",", ""))


def _lines(raw_text: str | None) -> list[str]:
    return unicodedata.normalize("NFKC", raw_text or "").splitlines()


def _first(lines: list[str], patterns) -> float | None:
    for pattern in patterns:
        for line in lines:
            if found := pattern.search(_NOT_TENDER.sub("", line)):
                return _value(found.group(1))
    return None


def cash_amounts(raw_text: str | None) -> tuple[float | None, float | None]:
    """``(cash given, change)`` as printed; None for what the receipt does not show."""
    lines = _lines(raw_text)
    tendered = _first(lines, _TENDERED)
    return tendered or None, _first(lines, _CHANGE)


def tax_amount(raw_text: str | None, total: float | None = None) -> float | None:
    """The sales tax charged: a printed tax total, else the sum of the distinct tax lines."""
    found: dict[tuple[str, float], float] = {}
    summary = None
    for line in _lines(raw_text):
        if not _TAX.search(line) or _NOT_TAX.search(line):
            continue
        rest = _PERCENT.sub(" ", line)
        # Columns after a printed tax total are often run onto the same line.
        if (label := _TAX_SUMMARY.search(rest)) and (
            match := _FIRST_AMOUNT.match(rest, label.end())
        ):
            summary = _value(match.group(1))
            continue
        if not (match := _END_AMOUNT.search(rest)):
            continue
        value = _value(match.group(1))
        # The same line printed twice (a second copy of the slip) counts once. Yen receipts
        # restate one included tax in several wordings, so there the figure alone identifies it.
        name = "" if "¥" in rest else " ".join(rest[: match.start()].lower().split())
        found[(name, value)] = value
    if summary is None and not found:
        return None
    tax = round(summary if summary is not None else sum(found.values()), 2)
    if total is not None and tax and tax >= abs(total) * MAX_TAX_SHARE:
        return None
    return tax


def _same(a: float, b: float) -> bool:
    return abs(a - b) < 0.005


def reconcile_total(
    total: float | None, tendered: float | None, change: float | None
) -> float | None:
    """*total*, or cash given less change when the total is missing or is one of those two."""
    if not tendered or change is None or not 0 <= change < tendered:
        return total
    if total is None or _same(total, tendered) or _same(total, change):
        return round(tendered - change, 2)
    return total


def cash_mismatch(total: float | None, tendered: float | None, change: float | None) -> bool:
    """Whether cash given less change is known and differs from the total."""
    if total is None or not tendered or change is None:
        return False
    short = abs(total - (tendered - change))
    # Without pennies, cash change is rounded to a nickel: 14.58 paid with 15.00 returns 0.40.
    nickel = round(change * 100) % 5 == 0
    return short > (0.025 if nickel else 0.005)
