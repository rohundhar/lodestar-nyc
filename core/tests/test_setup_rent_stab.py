"""The rent-stabilized list builder.

The hardest part to get right is the BBL, because a wrong one fails silently: every
lookup returns "not on the list" and nothing complains. So the `live` test at the bottom
checks our constructed BBLs against NYC GeoSearch, which is the only independent
authority on what a BBL actually is.

The offline tests cover the mechanics: discovering the links rather than guessing them,
reading column bands off the header, the borough coming from the file rather than the
COUNTY column, and refusing a partial extraction.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from rentsearch import config
from rentsearch.models import Borough
from rentsearch.setup.rent_stab import (
    LIST_PAGE,
    MIN_EXPECTED_BUILDINGS,
    RENT_STABILIZED_CSV,
    BoroughFile,
    bbl_for,
    discover_files,
    house_number,
)
from rentsearch.tools import http, rent_stab

UPLOADS = "https://rentguidelinesboard.cityofnewyork.us/wp-content/uploads"


@pytest.fixture(autouse=True)
def _root(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    if request.node.get_closest_marker("live") is not None:
        yield config.repo_root()
        return

    workspace = tmp_path / "root"
    (workspace / "data" / "static").mkdir(parents=True)
    (workspace / "config.yaml").write_text((config.repo_root() / "config.yaml").read_text())
    monkeypatch.setenv("RENTSEARCH_ROOT", str(workspace))
    monkeypatch.setenv("RENTSEARCH_DB", str(workspace / "data" / "test.db"))
    monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)
    config.paths.cache_clear()
    config.load_config.cache_clear()
    rent_stab._load.cache_clear()
    yield workspace
    config.paths.cache_clear()
    config.load_config.cache_clear()
    rent_stab._load.cache_clear()


def page_html(year: int = 2025, boroughs=("Manhattan", "Brooklyn", "Bronx", "Queens",
                                          "Staten-Island"), upload="2026/11") -> str:
    links = "\n".join(
        f'<a href="{UPLOADS}/{upload}/{year}-DHCR-Bldg-File-{b}.pdf">{b}</a>'
        for b in boroughs
    )
    return f"<html><body><h1>Rent Stabilized Building Lists</h1>{links}</body></html>"


# ---------- the BBL, which is what fails silently if wrong ----------


@pytest.mark.parametrize(
    "borough,block,lot,expected",
    [
        (Borough.STATEN_ISLAND, "595", "15", "5005950015"),
        (Borough.MANHATTAN, "1227", "63", "1012270063"),
        (Borough.BRONX, "3318", "56", "2033180056"),
        (Borough.BROOKLYN, "6406", "8", "3064060008"),
        (Borough.QUEENS, "15751", "19", "4157510019"),
        # Padding on both parts, which is where a hand-built BBL usually goes wrong.
        (Borough.MANHATTAN, "1", "1", "1000010001"),
        (Borough.QUEENS, "99999", "9999", "4999999999"),
    ],
)
def test_bbl_is_borough_block5_lot4(borough, block, lot, expected):
    assert bbl_for(borough, block, lot) == expected
    assert len(expected) == 10


@pytest.mark.parametrize(
    "block,lot",
    [("", "15"), ("595", ""), ("123456", "15"), ("595", "12345"), ("abc", "15")],
)
def test_an_unusable_block_or_lot_yields_no_bbl(block, lot):
    assert bbl_for(Borough.BROOKLYN, block, lot) is None


def test_stray_punctuation_in_block_or_lot_is_stripped():
    assert bbl_for(Borough.BRONX, " 3,318 ", "56.") == "2033180056"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("6 TO 14", "6"),
        ("12-22 TO 12-26", "12-22"),
        ("840A", "840A"),
        ("305", "305"),
        ("  7  ", "7"),
    ],
)
def test_house_number_takes_the_low_end_of_a_range(raw: str, expected: str):
    assert house_number(raw) == expected


# ---------- discovering the files ----------


@respx.mock
async def test_the_links_are_read_off_the_page_not_constructed():
    """The upload path (2026/11) has nothing to do with the list year (2025), so a
    constructed URL would break the first time RGB publishes a new list."""
    respx.get(LIST_PAGE).mock(return_value=httpx.Response(200, text=page_html()))
    files = await discover_files()

    assert len(files) == 5
    assert {f.borough for f in files} == set(Borough)
    assert all(f.list_year == 2025 for f in files)
    assert all("2026/11" in f.url for f in files), "the real upload path, not a guess"


async def test_the_newest_list_wins_when_several_years_are_published():
    html = page_html(2023) + page_html(2025) + page_html(2024)
    files = await discover_files(page_html=html)
    assert {f.list_year for f in files} == {2025}


async def test_a_missing_borough_is_an_error_not_a_partial_list():
    html = page_html(boroughs=("Manhattan", "Brooklyn", "Bronx", "Queens"))
    with pytest.raises(RuntimeError, match="missing: Staten Island"):
        await discover_files(page_html=html)


async def test_a_page_with_no_pdfs_fails_loudly():
    with pytest.raises(RuntimeError, match="has the page changed"):
        await discover_files(page_html="<html><body>nothing here</body></html>")


@pytest.mark.parametrize("spelling", ["Staten-Island", "Staten_Island", "StatenIsland"])
async def test_staten_island_is_recognised_however_it_is_spelled(spelling: str):
    html = page_html(boroughs=("Manhattan", "Brooklyn", "Bronx", "Queens", spelling))
    files = await discover_files(page_html=html)
    assert Borough.STATEN_ISLAND in {f.borough for f in files}


# ---------- reading the table ----------


def pdf_bytes(lines: list[str], title: str = "List of Queens Buildings") -> bytes:
    """A PDF laid out like the real ones: a title, a header row, then data -- and no
    ruling lines, which is why pdfplumber's extract_table finds nothing in the originals.
    """
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.pdfgen import canvas
    import io

    # Roughly the real x-positions, but with BLDGNO1 given extra room so a hyphenated
    # Queens range ("12-22 TO 12-26") fits inside its own band. This fixture exists to
    # test the band logic; RGB's exact spacing is covered by the real-page test below.
    # Roughly the real x-positions, but with each column given enough room that no
    # value collides with its neighbour -- an overlap makes pdfplumber merge glyphs into
    # one word ("LONG ISLAND CIT4Y1"), which is a fixture artefact and nothing to do
    # with the parser. This fixture tests the band logic; RGB's real spacing is covered
    # by the real-page test below.
    columns = [
        ("ZIP", 20), ("BLDGNO1", 55), ("STREET1", 145), ("STSUFX1", 200),
        ("BLDGNO2", 240), ("STREET2", 290), ("STSUFX2", 330), ("CITY", 370),
        ("COUNTY", 440), ("STATUS1", 485), ("STATUS2", 570), ("STATUS3", 655),
        ("BLOCK", 710), ("LOT", 755),
    ]
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=landscape(letter))
    height = landscape(letter)[1]
    pdf.setFont("Helvetica", 7)
    pdf.drawString(272, height - 24, title)
    for name, x in columns:
        pdf.drawString(x, height - 38, name)
    y = height - 52
    for line in lines:
        for (name, x), value in zip(columns, line.split("|"), strict=False):
            if value:
                pdf.drawString(x, y, value)
        y -= 10
    pdf.drawString(20, 20, "NYS Homes and Community Renewal 2025 Building Registration "
                           "File Page 1 of 1 rentguidelinesboard.cityofnewyork.us")
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()


ROW = "11101|12-22 TO 12-26|30TH|AVE||||LONG ISLAND CITY|41|MULTIPLE DWELLING A|||515|31"
CORNER = "11101|40-10|CRESCENT|ST|40-12|12TH|ST|LONG ISLAND CITY|41|MULTIPLE DWELLING A|||400|7"


@pytest.fixture
def queens_file() -> BoroughFile:
    return BoroughFile(url="local", borough=Borough.QUEENS, label="Queens", list_year=2025)


def test_a_row_is_read_from_the_column_bands(queens_file: BoroughFile):
    pytest.importorskip("reportlab")
    from rentsearch.setup.rent_stab import parse_pdf

    rows = parse_pdf(pdf_bytes([ROW]), queens_file)
    assert len(rows) == 1
    row = rows[0]
    assert row["bbl"] == "4005150031"
    assert row["address"] == "12-22 30TH AVE", "the low end of the range"
    assert row["zip"] == "11101"
    assert row["borough"] == "Queens"
    assert row["list_year"] == "2025"
    assert "MULTIPLE DWELLING A" in row["status"]


def test_the_borough_comes_from_the_file_not_the_county_column(queens_file: BoroughFile):
    """# SPEC: COUNTY holds a DHCR code (Staten Island reads 64), not the BBL borough
    digit. Reading it as the borough would put every building in the wrong place."""
    pytest.importorskip("reportlab")
    from rentsearch.setup.rent_stab import parse_pdf

    rows = parse_pdf(pdf_bytes([ROW]), queens_file)
    assert rows[0]["bbl"].startswith("4"), "Queens, from the file"
    assert not rows[0]["bbl"].startswith("41"), "not the COUNTY value"


def test_a_corner_building_gives_two_addresses_and_one_bbl(queens_file: BoroughFile):
    """A second street is another way for the address matcher to find the building."""
    pytest.importorskip("reportlab")
    from rentsearch.setup.rent_stab import parse_pdf

    rows = parse_pdf(pdf_bytes([CORNER]), queens_file)
    assert len(rows) == 2
    assert {r["address"] for r in rows} == {"40-10 CRESCENT ST", "40-12 12TH ST"}
    assert len({r["bbl"] for r in rows}) == 1, "one building"


def test_page_furniture_is_not_mistaken_for_a_building(queens_file: BoroughFile):
    pytest.importorskip("reportlab")
    from rentsearch.setup.rent_stab import parse_pdf

    rows = parse_pdf(pdf_bytes([ROW]), queens_file)
    addresses = {r["address"] for r in rows}
    assert not any("NYS Homes" in a for a in addresses)
    assert not any("ZIP" in a for a in addresses)
    assert len(rows) == 1


def test_a_row_with_no_block_or_lot_is_dropped(queens_file: BoroughFile):
    pytest.importorskip("reportlab")
    from rentsearch.setup.rent_stab import parse_pdf

    no_block = "11101|40-10|CRESCENT|ST||||LONG ISLAND CITY|41|MULTIPLE DWELLING A|||  |  "
    rows = parse_pdf(pdf_bytes([no_block]), queens_file)
    assert rows == []


# ---------- building and installing ----------


@respx.mock
async def test_a_partial_extraction_is_refused(_root: Path):
    """Three buildings is not New York City."""
    pytest.importorskip("reportlab")
    from rentsearch.setup.rent_stab import build

    respx.get(LIST_PAGE).mock(return_value=httpx.Response(200, text=page_html()))
    respx.get(url__regex=rf"{UPLOADS}/.*\.pdf").mock(
        return_value=httpx.Response(200, content=pdf_bytes([ROW]))
    )
    with pytest.raises(RuntimeError, match="refusing to install a partial list"):
        await build()
    assert not (config.paths().static / RENT_STABILIZED_CSV).exists()


@respx.mock
async def test_the_minimum_reflects_the_size_of_the_real_list():
    """NYC has ~48,000 listed buildings; the floor guards against a parse collapse."""
    assert 5_000 <= MIN_EXPECTED_BUILDINGS <= 40_000


@respx.mock
async def test_an_empty_borough_pdf_fails_rather_than_installing_four_boroughs(
    _root: Path,
):
    pytest.importorskip("reportlab")
    from rentsearch.setup.rent_stab import build

    respx.get(LIST_PAGE).mock(return_value=httpx.Response(200, text=page_html()))
    respx.get(url__regex=rf"{UPLOADS}/.*Staten-Island\.pdf").mock(
        return_value=httpx.Response(200, content=pdf_bytes([]))
    )
    respx.get(url__regex=rf"{UPLOADS}/.*\.pdf").mock(
        return_value=httpx.Response(200, content=pdf_bytes([ROW]))
    )
    with pytest.raises(RuntimeError, match="no rows extracted"):
        await build()


# ---------- the real validation ----------


@pytest.mark.live
async def test_our_bbls_match_nyc_geosearch_in_every_borough():
    """A wrong BBL fails silently -- every lookup just says "not on the list".

    GeoSearch is the city's own address-to-BBL service, so it is the authority this
    construction has to agree with. Needs the real list: run setup_rent_stab first.
    """
    import csv
    import random

    from rentsearch.geo.geocode import geosearch

    path = config.paths().static / RENT_STABILIZED_CSV
    if not path.exists():
        pytest.skip("rent_stabilized.csv has not been built")

    with path.open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    by_borough: dict[str, list[dict]] = {}
    for row in rows:
        by_borough.setdefault(row["borough"], []).append(row)
    assert len(by_borough) == 5, f"expected five boroughs, got {sorted(by_borough)}"

    random.seed(11)
    disagreements = []
    for borough, items in sorted(by_borough.items()):
        for row in random.sample(items, 3):
            bbl, _bin = await geosearch(f"{row['address']}, {borough}, NY {row['zip']}")
            if bbl is not None and bbl != row["bbl"]:
                disagreements.append(
                    f"{row['address']}, {borough}: ours {row['bbl']} vs GeoSearch {bbl}"
                )

    assert not disagreements, "\n".join(disagreements)


@pytest.mark.live
def test_the_installed_list_is_the_size_new_york_actually_is():
    """~48,000 buildings hold registered stabilized units. A collapse to a few hundred
    would still pass the column contract, so the magnitude is worth asserting."""
    path = config.paths().static / RENT_STABILIZED_CSV
    if not path.exists():
        pytest.skip("rent_stabilized.csv has not been built")

    data = rent_stab.load_list()
    assert len(data.by_bbl) > 30_000, f"only {len(data.by_bbl)} buildings"
    assert data.list_year >= 2024
    # Every borough present, including the small one.
    boroughs = {row["borough"] for row in data.by_bbl.values()}
    assert len(boroughs) == 5, boroughs


# ---------- against the real RGB layout ----------

REAL_PAGE = Path(__file__).parent / "fixtures" / "static" / "rgb_staten_island_page1.pdf"


def test_the_parser_reads_a_real_rgb_page():
    """One page of the actual 2025 Staten Island list.

    The synthetic PDFs above check edge cases, but they are laid out by reportlab. This
    one is the genuine article: RGB's fonts, spacing and page furniture. If the real
    layout shifts, this is what notices.
    """
    from rentsearch.setup.rent_stab import parse_pdf

    file = BoroughFile(url="local", borough=Borough.STATEN_ISLAND,
                       label="Staten Island", list_year=2025)
    rows = parse_pdf(REAL_PAGE.read_bytes(), file)

    assert len(rows) > 30, f"only {len(rows)} rows off a full page"
    assert all(len(r["bbl"]) == 10 and r["bbl"].isdigit() for r in rows)
    assert all(r["bbl"].startswith("5") for r in rows), "Staten Island"
    assert all(r["address"] and r["address"][0].isdigit() for r in rows)
    assert all(r["list_year"] == "2025" for r in rows)
    assert all(r["zip"].startswith("10") for r in rows), "Staten Island ZIPs"


def test_a_known_building_on_the_real_page_is_read_correctly():
    """6 TO 14 ARLO RD, block 595 lot 15 -- verified against NYC GeoSearch as
    BBL 5005950015."""
    from rentsearch.setup.rent_stab import parse_pdf

    file = BoroughFile(url="local", borough=Borough.STATEN_ISLAND,
                       label="Staten Island", list_year=2025)
    rows = parse_pdf(REAL_PAGE.read_bytes(), file)

    arlo = next(r for r in rows if r["address"] == "6 ARLO RD")
    assert arlo["bbl"] == "5005950015"
    assert arlo["block"] == "595" and arlo["lot"] == "15"
    assert "MULTIPLE DWELLING A" in arlo["status"]


def test_the_real_page_footer_is_not_read_as_a_building():
    from rentsearch.setup.rent_stab import parse_pdf

    file = BoroughFile(url="local", borough=Borough.STATEN_ISLAND,
                       label="Staten Island", list_year=2025)
    rows = parse_pdf(REAL_PAGE.read_bytes(), file)
    joined = " ".join(r["address"] for r in rows)
    assert "NYS Homes" not in joined
    assert "rentguidelinesboard" not in joined


def test_an_incomplete_header_row_is_rejected():
    """Regression: a header two columns short was accepted, and the band for the
    column before the gap silently widened to swallow the missing ones' data."""
    from rentsearch.setup.rent_stab import _column_bands

    class Word(dict):
        pass

    def words(names: list[str]) -> list[dict]:
        return [
            {"text": name, "top": 38.0, "x0": 20.0 + i * 50, "x1": 40.0 + i * 50}
            for i, name in enumerate(names)
        ]

    full = [
        "ZIP", "BLDGNO1", "STREET1", "STSUFX1", "BLDGNO2", "STREET2", "STSUFX2",
        "CITY", "COUNTY", "STATUS1", "STATUS2", "STATUS3", "BLOCK", "LOT",
    ]
    bands, top = _column_bands(words(full))
    assert len(bands) == 14
    assert top == 38.0

    # Two columns merged away, as happens when their glyphs touch.
    short = [n for n in full if n not in ("COUNTY", "STATUS1")]
    assert _column_bands(words(short)) is None, "a partial header must be refused"


def test_a_page_with_no_header_at_all_is_refused():
    from rentsearch.setup.rent_stab import _column_bands

    assert _column_bands([]) is None
    assert _column_bands([{"text": "hello", "top": 1.0, "x0": 1.0, "x1": 2.0}]) is None
