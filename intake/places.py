"""Name where a photo was taken, offline, from its GPS position.

The names come from GeoNames country files (https://www.geonames.org, CC BY 4.0), downloaded whole by
``intake library places`` and kept in a local SQLite file. No position ever leaves this machine: the only
requests are for whole country files.
"""

from __future__ import annotations

import hashlib
import io
import math
import re
import sqlite3
import urllib.request
import zipfile
from pathlib import Path

BASE_URL = "https://download.geonames.org/export/dump"
TOWN_KM = 30.0  # how far the nearest town may be
NEAR_KM = 3.0  # how far a named resort, peak, park or lake may be
NEAR_NAMES = 5
# Feature classes and codes worth naming: towns, areas and parks, resorts, peaks, lakes and ponds.
_CLASSES = frozenset({"P", "L"})
_CODES = frozenset({"RSRT", "MT", "PK", "LK", "PND", "FLLS", "BCH", "ISL", "PASS", "SPNG"})


def read_gps(path: Path) -> tuple[float, float] | None:
    """The position in a picture's EXIF data. Parses the file, so untrusted ones go to the sandbox."""
    from PIL import Image  # noqa: PLC0415

    if path.suffix.lower() in (".heic", ".heif"):
        from intake.ocr import register_heif  # noqa: PLC0415

        register_heif()
    with Image.open(path) as image:
        gps = image.getexif().get_ifd(0x8825)
    try:
        lat, lon = (sum(float(value) / 60**i for i, value in enumerate(gps[tag])) for tag in (2, 4))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    lat = -lat if str(gps.get(1, "")).upper().startswith("S") else lat
    lon = -lon if str(gps.get(3, "")).upper().startswith("W") else lon
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat, lon) == (0, 0):
        return None
    return round(lat, 6), round(lon, 6)


def _rows(lines, admins: dict[str, str]):
    for line in lines:
        part = line.rstrip("\n").split("\t")
        if len(part) < 11 or not (part[6] in _CLASSES or part[7] in _CODES):
            continue
        name, plain = part[1], part[2]
        yield (
            float(part[4]),
            float(part[5]),
            f"{plain} ({name})" if plain and name != plain else name,
            part[6],
            admins.get(f"{part[8]}.{part[10]}", ""),
            part[8],
        )


def _download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=300) as response:  # noqa: S310  (fixed https host)
        return response.read()


def build(db_path: Path, countries: list[str], *, fetch=_download) -> int:
    """Download the country files and replace their rows; returns how many places are kept."""
    for code in countries:
        if not re.fullmatch(r"[A-Z]{2}", code):
            raise ValueError(f"{code!r} is not a two-letter country code")
    admins = {}
    for line in fetch(f"{BASE_URL}/admin1CodesASCII.txt").decode("utf-8").splitlines():
        part = line.split("\t")
        if len(part) >= 3:
            admins[part[0]] = part[2]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS places"
            " (lat REAL, lon REAL, name TEXT, class TEXT, admin TEXT, country TEXT)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS places_at ON places (lat, lon)")
        for code in countries:
            archive = zipfile.ZipFile(io.BytesIO(fetch(f"{BASE_URL}/{code}.zip")))
            with archive, archive.open(f"{code}.txt") as member:
                text = io.TextIOWrapper(member, encoding="utf-8")
                conn.execute("DELETE FROM places WHERE country = ?", (code,))
                conn.executemany("INSERT INTO places VALUES (?,?,?,?,?,?)", _rows(text, admins))
        conn.commit()  # all countries or none
        return conn.execute("SELECT COUNT(*) FROM places").fetchone()[0]
    finally:
        conn.close()


def _km(lat: float, lon: float, other_lat: float, other_lon: float) -> float:
    east = (other_lon - lon) * math.cos(math.radians(lat))
    return 111.2 * math.hypot(other_lat - lat, east)


class Places:
    """Look names up in the file :func:`build` made and among your own places; empty without either."""

    def __init__(self, db_path: Path, named: tuple[tuple[str, float, float, float], ...] = ()):
        self.conn = sqlite3.connect(db_path, timeout=30) if db_path.exists() else None
        # Changes whenever the gazetteer is rebuilt, so stored names are worked out again.
        self.signature = str(db_path.stat().st_mtime_ns) if self.conn else ""
        self.named = named  # (name, latitude, longitude, radius in km)
        if named:
            self.signature += ":" + hashlib.sha256(repr(named).encode()).hexdigest()[:12]

    def describe(self, lat: float, lon: float) -> str:
        """Nearby names, the nearest town and the region, for example for a search index."""
        mine = [n for n, a, b, km in self.named if _km(lat, lon, a, b) <= km]
        if self.conn is None:
            return ", ".join(mine)
        d_lat = TOWN_KM / 111.2
        d_lon = d_lat / max(math.cos(math.radians(lat)), 0.01)
        found = sorted(
            (_km(lat, lon, r[0], r[1]), r[2], r[3], r[4], r[5])
            for r in self.conn.execute(
                "SELECT lat, lon, name, class, admin, country FROM places"
                " WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                (lat - d_lat, lat + d_lat, lon - d_lon, lon + d_lon),
            )
        )
        near = [name for km, name, cls, _, _ in found if km <= NEAR_KM and cls != "P"]
        town = next(((n, a, c) for km, n, cls, a, c in found if cls == "P" and km <= TOWN_KM), None)
        names = mine + near[:NEAR_NAMES] + [part for part in town or () if part]
        return ", ".join(dict.fromkeys(names))

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
