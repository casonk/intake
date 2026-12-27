"""Where a purchase was made: the store's address and number, read from receipt text.

Receipts also print addresses that are not the store: the buyer's own billing or shipping block,
a rebate mailbox, a company's head office in the footer. Those are skipped, and a record that came
from mail text gets no location at all, because nearly every address in mail is one of them.
``[locations].exclude`` in settings lists address text that is never a store (your own street).
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher

FIELDS = ("street", "city", "region", "postal_code", "country", "store_number")

_US = frozenset(
    [
        "AL",
        "AK",
        "AZ",
        "AR",
        "CA",
        "CO",
        "CT",
        "DE",
        "DC",
        "FL",
        "GA",
        "HI",
        "ID",
        "IL",
        "IN",
        "IA",
        "KS",
        "KY",
        "LA",
        "ME",
        "MD",
        "MA",
        "MI",
        "MN",
        "MS",
        "MO",
        "MT",
        "NE",
        "NV",
        "NH",
        "NJ",
        "NM",
        "NY",
        "NC",
        "ND",
        "OH",
        "OK",
        "OR",
        "PA",
        "RI",
        "SC",
        "SD",
        "TN",
        "TX",
        "UT",
        "VT",
        "VA",
        "WA",
        "WV",
        "WI",
        "WY",
        "PR",
    ]
)
_CANADA = frozenset(["AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"])

_SUFFIX = (
    r"(?:st|street|rd|road|ave?|avenue|blvd|dr|drive|hwy|highway|pkwy|parkway|lane|ln|way|ct|court"
    r"|pl|plaza|cir|circle|trl|trail|pike|sq|terrace|route|us\s*\d+)"
)
_STREET = re.compile(
    rf"(?<![\w.])(\d{{1,6}}\s+(?:[A-Za-z0-9.'-]+\s+){{0,5}}?{_SUFFIX}\b\.?"
    r"(?:\s+(?:[NSEW]\b|(?:ste|suite|unit|#)\s*#?\s*\w+))*)",
    re.IGNORECASE,
)
_US_PLACE = re.compile(
    r"(?P<before>[^|]*?)(?<![A-Za-z])(?P<region>[A-Za-z]{2})(?![A-Za-z])"
    r"[\s.,]*(?P<zip>(?<!\d)\d{5}(?:-\d{4})?(?!\d))"
)
# "Holly, MI" with no postal code: only believed next to a street line.
_US_PLACE_NO_ZIP = re.compile(r"(?P<before>[^|]*?),\s*(?P<region>[A-Z]{2})\s*(?:,?\s*USA?)?\s*$")
_CA_PLACE = re.compile(
    r"(?P<before>[^|]*?)(?<![A-Za-z])(?P<region>[A-Z]{2})[\s.,]+"
    r"(?P<zip>[A-Z]\d[A-Z]\s?\d[A-Z]\d)(?![A-Za-z0-9])"
)
_JP_POSTAL = re.compile(r"〒\s*(\d{3})-?\s?(\d{4})")
_JP_ADDRESS = re.compile(
    r"(?P<region>東京都|北海道|京都府|大阪府|[一-龠]{2,3}県)\s*"
    r"(?P<city>[一-龠ぁ-んァ-ヶー]{1,8}?[市区郡町村])(?P<street>[^\s,。]{0,30}(?:\s*\d[\d-]*)?)"
)
# What follows one of these is the buyer's address, or a company's, not the store's.
_OTHER_PARTY = re.compile(
    r"bill(?:ed|ing)?\s*(?:to|address)|ship(?:ped|ping)?\s*(?:to|address)|sold\s+to|deliver(?:y|ed)?\s+(?:to|address)"
    r"|customer\s+(?:address|info)|end.user|mail(?:ed)?\s+(?:to|in)|rebate|remit",
    re.IGNORECASE,
)
_NOT_STORE_LINE = re.compile(
    r"nmls|located\s+at|headquarter|corporate|p\.?\s?o\.?\s*box|©|copyright|\(c\)\s*20|unsubscribe"
    r"|complaints|all rights reserved|department of",
    re.IGNORECASE,
)
_OTHER_PARTY_REACH = 5  # lines an address block can run after its heading
_CITY_NOISE = re.compile(
    r"^(?:(?:invoice|receipt|address|store|usa?|\w+\s+(?:ct|rd|ave|blvd))\b[\s.-]*)+", re.IGNORECASE
)
_STORE = re.compile(r"\bstore\b\s*(?:#|no\.?|number|num)?\s*[:#.]?\s*(\d{2,6})(?![\d/.-])", re.I)
_HEADER_NUMBER = re.compile(r"^(?P<name>[^#\d]*[A-Za-z]{3}[^#]*)#\s?(\d{3,6})\s*$")
_HEADER_LINES = 8

_excluded: tuple[str, ...] = ()


def _squash(text: str) -> str:
    return re.sub(r"[^\w]", "", text).casefold()


def configure(settings: dict) -> None:
    """Take ``[locations].exclude`` from *settings*."""
    global _excluded
    section = settings.get("locations")
    values = section.get("exclude") if isinstance(section, dict) else None
    _excluded = tuple(filter(None, (_squash(str(v)) for v in values or [])))


def is_excluded(found: dict) -> bool:
    """Whether *found* is one of the configured addresses that are never a store."""
    text = _squash(" ".join(str(found.get(k) or "") for k in ("street", "city", "postal_code")))
    return any(item in text for item in _excluded)


def has_location_source(filename: str | None) -> bool:
    """Scans and photos show the store; mail text does not."""
    return not str(filename or "").lower().endswith((".txt", ".eml"))


def _tidy(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip(" ,.;:-|")


def _title(text: str) -> str:
    return text.title() if text.isupper() or text.islower() else text


def _city_from(before: str) -> tuple[str | None, str | None]:
    """Split what precedes the state into ``(street, city)``."""
    parts = [p for p in (_tidy(p) for p in before.split(",")) if p]
    if not parts:
        return None, None
    last = parts[-1]
    found = _STREET.search(before)
    street = _tidy(found.group(1)) if found else None
    # With no comma the city follows the street on the same segment.
    streets = list(_STREET.finditer(last))
    if streets:
        last = _tidy(last[streets[-1].end() :])
    # The city is the run of words at the end; anything before it is OCR noise.
    last = re.sub(r"[^A-Za-z.]+$", "", last)  # OCR punctuation before the state
    city = re.search(r"([A-Za-z][A-Za-z.'-]+(?:\s+[A-Za-z][A-Za-z.'-]+){0,2})$", last)
    name = _CITY_NOISE.sub("", city.group(1)).strip() if city else ""
    return street, _title(name) if len(name) >= 3 else None


def _us_or_canada(lines: list[str], index: int) -> dict | None:
    line = lines[index]
    for pattern, regions, country, needs_street in (
        (_US_PLACE, _US, "US", False),
        (_CA_PLACE, _CANADA, "CA", False),
        (_US_PLACE_NO_ZIP, _US, "US", True),
    ):
        match = pattern.search(line)
        # "al 49790" in running text is not a state: a code starts with a capital.
        if not match or not match.group("region")[0].isupper():
            continue
        if match.group("region").upper() not in regions:
            continue
        street, city = _city_from(match.group("before"))
        if street is None:
            for previous in reversed(lines[max(0, index - 2) : index]):
                found = _STREET.search(previous)
                if found:
                    street = _tidy(found.group(1))
                    break
        if city is None or (needs_street and street is None):
            continue
        postal = match.groupdict().get("zip")
        return {
            "street": street,
            "city": city,
            "region": match.group("region").upper(),
            "postal_code": postal,
            "country": country,
        }
    return None


def _japan(lines: list[str], index: int) -> dict | None:
    line = lines[index]
    match = _JP_ADDRESS.search(line)
    if not match:
        return None
    postal = None
    for near in lines[max(0, index - 2) : index + 1]:
        code = _JP_POSTAL.search(near)
        if code:
            postal = f"{code.group(1)}-{code.group(2)}"
    return {
        "street": _tidy(match.group("street")) or None,
        "city": match.group("city"),
        "region": match.group("region"),
        "postal_code": postal,
        "country": "JP",
    }


def _store_number(lines: list[str]) -> str | None:
    for index, line in enumerate(lines):
        match = _STORE.search(line)
        if match:
            return match.group(1)
        header = _HEADER_NUMBER.match(line.strip()) if index < _HEADER_LINES else None
        if header and not re.search(
            r"order|invoice|receipt|ticket|check|table|trans|ref|unit|suite|ste\b|rte|lane|reg",
            header.group("name"),
            re.IGNORECASE,
        ):
            return header.group(2)
    return None


def extract_location(raw_text: str | None) -> dict:
    """The store's address and number in *raw_text*; absent fields are ``None``."""
    lines = unicodedata.normalize("NFKC", raw_text or "").splitlines()
    result: dict = dict.fromkeys(FIELDS)
    skip_until = -1
    for index, line in enumerate(lines):
        if _OTHER_PARTY.search(line):
            skip_until = index + _OTHER_PARTY_REACH
        if index <= skip_until or _NOT_STORE_LINE.search(line):
            continue
        found = _us_or_canada(lines, index) or _japan(lines, index)
        if found and not is_excluded(found):
            result.update(found)
            break
    result["store_number"] = _store_number(lines)
    return result


def settle_cities(locations: list[dict]) -> None:
    """Correct an OCR slip in a city or state from what its postal code usually reads as."""
    states: dict[str, Counter] = {}
    for item in locations:
        if item.get("postal_code") and item.get("region"):
            states.setdefault(item["postal_code"][:5], Counter())[item["region"]] += 1
    for item in locations:
        codes = states.get((item.get("postal_code") or "")[:5])
        if not codes or not item.get("region"):
            continue
        best, count = codes.most_common(1)[0]
        if count >= 3 and count > 2 * codes[item["region"]]:
            item["region"] = best
    seen: dict[str, Counter] = {}
    for item in locations:
        if item.get("postal_code") and item.get("city"):
            seen.setdefault(item["postal_code"][:5], Counter())[item["city"].title()] += 1
    for item in locations:
        names = seen.get((item.get("postal_code") or "")[:5])
        if not names or not item.get("city"):
            continue
        best, count = names.most_common(1)[0]
        own = item["city"].title()
        if count >= 3 and count > names[own] and SequenceMatcher(None, own, best).ratio() >= 0.75:
            item["city"] = best


def clean_location(values: dict) -> dict:
    """Validate a model's answer; returns only the fields worth keeping."""
    if not isinstance(values, dict) or is_excluded(values):
        return {}
    cleaned = {}
    for name in FIELDS:
        value = values.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        if isinstance(value, str) and value.strip() and value.strip().lower() != "null":
            cleaned[name] = value.strip()[:120]
    if "country" in cleaned:
        cleaned["country"] = cleaned["country"].upper()
    if len(cleaned.get("region", "")) == 2:
        cleaned["region"] = cleaned["region"].upper()
    return cleaned
