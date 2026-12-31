"""Naming where photos were taken, and searching by it. All places here are invented."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from intake import library, places
from intake.semantic import SemanticConfig, SemanticError


def _line(name, plain, lat, lon, cls, code) -> str:
    return "\t".join(["1", name, plain, "", str(lat), str(lon), cls, code, "ZZ", "", "01"])


def _fetch(url: str) -> bytes:
    if url.endswith("admin1CodesASCII.txt"):
        return b"ZZ.01\tExample Province\tExample Province\t1\n"
    data = io.BytesIO()
    rows = [
        _line("Sampletown", "Sampletown", 10.0, 20.0, "P", "PPL"),
        _line("Ōkami Kōgen", "Okami Kogen", 10.01, 20.01, "S", "RSRT"),
        _line("Far Peak", "Far Peak", 11.0, 20.0, "T", "MT"),
        _line("A Bank", "A Bank", 10.0, 20.0, "S", "BANK"),
    ]
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("ZZ.txt", "\n".join(rows))
    return data.getvalue()


def _photo(path: Path, lat: float | None = None, lon: float = 0.0) -> None:
    image = Image.new("RGB", (8, 8))
    exif = Image.Exif()
    if lat is not None:
        exif[0x8825] = {
            1: "N" if lat >= 0 else "S",
            2: (abs(lat), 0.0, 0.0),
            3: "E" if lon >= 0 else "W",
            4: (abs(lon), 0.0, 0.0),
        }
    image.save(path, exif=exif.tobytes())


def test_gps_is_read_with_its_hemisphere(tmp_path: Path) -> None:
    _photo(tmp_path / "a.jpg", -10.5, -20.25)
    _photo(tmp_path / "b.jpg")
    assert places.read_gps(tmp_path / "a.jpg") == (-10.5, -20.25)
    assert places.read_gps(tmp_path / "b.jpg") is None


def test_names_are_the_nearby_features_town_and_region(tmp_path: Path) -> None:
    assert places.build(tmp_path / "places.db", ["ZZ"], fetch=_fetch) == 3
    names = places.Places(tmp_path / "places.db")
    assert names.describe(10.0, 20.0) == (
        "Okami Kogen (Ōkami Kōgen), Sampletown, Example Province, ZZ"
    )
    assert names.describe(-40.0, 0.0) == ""


def test_filed_photos_are_found_by_place_without_their_documents(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("INTAKE_EXTRACTOR", raising=False)
    monkeypatch.setattr(library, "extract_text", lambda path: "")
    receipts = tmp_path / "intake"
    for folder in ("general", "cards", "inbox"):
        (receipts / folder).mkdir(parents=True)
    _photo(receipts / "general" / "20250101_1200.jpg", 10.0, 20.0)
    (receipts / "general" / "20250101_1200.intake.json").write_text("{}")
    (receipts / "cards" / "20250101_1200.jpg").write_bytes(
        (receipts / "general" / "20250101_1200.jpg").read_bytes()
    )
    (receipts / "general" / "bill.pdf").write_bytes(b"x")
    (receipts / "general" / "bill.intake.json").write_text("{}")
    _photo(receipts / "inbox" / "waiting.jpg", 10.0, 20.0)
    places.build(tmp_path / "data" / "places.db", ["ZZ"], fetch=_fetch)
    cfg = library.config_from(
        {"receipt_dir": str(receipts), "library": {"filed_media": True}},
        tmp_path / "data" / "intake.db",
    )
    conn = library.connect(cfg.db_path)

    library.scan(conn, cfg, receipt_root=receipts)

    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2

    class NoVectors:
        def collection_exists(self, name):
            return False

        def close(self):
            pass

    monkeypatch.setattr(library, "_client", lambda cfg: NoVectors())
    vectors = SemanticConfig(path=tmp_path / "vectors")
    (hit,) = library.search_library(conn, vectors, "okami kogen")
    assert hit.score == 1.0 and hit.row["filename"] == "20250101_1200.jpg"


def test_the_sandbox_answers_with_a_position(tmp_path: Path) -> None:
    from intake import extractor_worker
    from intake.extractor_service import ENDPOINTS

    _photo(tmp_path / "a.jpg", 10.0, 20.0)
    assert ENDPOINTS["/gps"] == "gps"
    assert extractor_worker.run("gps", tmp_path / "a.jpg") == b'{"gps": [10.0, 20.0]}'


def test_your_own_places_come_first_and_change_the_signature(tmp_path: Path) -> None:
    places.build(tmp_path / "places.db", ["ZZ"], fetch=_fetch)
    plain = places.Places(tmp_path / "places.db")
    cfg = library.config_from(
        {"library": {"my_places": {"Cabin": [10.0, 20.0, 1.0]}}}, tmp_path / "intake.db"
    )
    mine = places.Places(tmp_path / "places.db", cfg.named_places)
    assert mine.describe(10.0, 20.0).startswith("Cabin, Okami Kogen")
    assert places.Places(tmp_path / "none.db", cfg.named_places).describe(10.0, 20.0) == "Cabin"
    assert mine.signature != plain.signature
    with pytest.raises(SemanticError):
        library.config_from({"library": {"my_places": {"Cabin": [1]}}}, tmp_path / "intake.db")
