"""Build data/static/rent_stabilized.csv from the Rent Guidelines Board's PDFs.

Source: the RGB's "Rent Stabilized Building Lists" page, five borough PDFs compiled from
state (HCR/DHCR) building registrations. No API key needed.

Three things make this the fiddliest of the dataset builders:

  * **The links have to be discovered, not constructed.** The files live under a
    WordPress upload path (.../uploads/2026/11/2025-DHCR-Bldg-File-Bronx.pdf) whose date
    has nothing to do with the list year, so the page is read and the links taken from
    it. Guessing a URL would break the first time RGB publishes a new list.

  * **The tables have no ruling lines**, so pdfplumber's `extract_table` returns
    nothing. What the pages do have is a repeated header row at fixed x-positions, so
    each page's header defines the column bands and every word is assigned to a column
    by where it sits. Bands are read per page, which survives a layout that shifts.

  * **The COUNTY column is not the borough.** It holds a DHCR county code (Staten Island
    reads 64), not the BBL borough digit. The borough comes from which PDF the row was
    in, which is unambiguous -- one file per borough.

A BBL is borough(1) + block(5, zero-padded) + lot(4, zero-padded).
"""

from __future__ import annotations

import io
import logging
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from ..models import Borough
from ..tools.http import get_bytes, get_text
from .install import InstallResult, install, to_csv

log = logging.getLogger(__name__)

LIST_PAGE = (
    "https://rentguidelinesboard.cityofnewyork.us/resources/rent-stabilized-building-lists/"
)
RENT_STABILIZED_CSV = "rent_stabilized.csv"
# A plain identifier: this is a research tool reading a public page, and the site is
# told what it is without naming anybody.
USER_AGENT = "RentSearch/0.1 (local NYC rental research tool)"

HEADER_COLUMNS = (
    "ZIP", "BLDGNO1", "STREET1", "STSUFX1", "BLDGNO2", "STREET2", "STSUFX2",
    "CITY", "COUNTY", "STATUS1", "STATUS2", "STATUS3", "BLOCK", "LOT",
)
OUT_HEADERS = [
    "bbl", "address", "borough", "zip", "block", "lot", "status", "list_year",
]

# The borough each file covers, keyed by the name in its URL.
BOROUGH_BY_FILE = {
    "manhattan": Borough.MANHATTAN,
    "bronx": Borough.BRONX,
    "brooklyn": Borough.BROOKLYN,
    "queens": Borough.QUEENS,
    "staten-island": Borough.STATEN_ISLAND,
    "staten_island": Borough.STATEN_ISLAND,
    "statenisland": Borough.STATEN_ISLAND,
}
BOROUGH_LABEL = {
    Borough.MANHATTAN: "Manhattan",
    Borough.BRONX: "Bronx",
    Borough.BROOKLYN: "Brooklyn",
    Borough.QUEENS: "Queens",
    Borough.STATEN_ISLAND: "Staten Island",
}

# NYC has on the order of 25,000-30,000 rent-stabilized buildings across the five
# boroughs. Well below this means a failed or partial extraction, not a city that
# deregulated overnight.
MIN_EXPECTED_BUILDINGS = 10_000

_PDF_LINK = re.compile(
    r'https://[^\s"\']*?(?P<year>20\d{2})-DHCR-Bldg-File-(?P<borough>[A-Za-z_-]+)\.pdf',
    re.IGNORECASE,
)
# "6 TO 14" -> the low number. A range covers several addresses; the BBL is the
# dependable way to match such a building, and the low number is what a listing for it
# usually quotes.
# Queens house numbers are hyphenated ("12-22 TO 12-26"), so the low end is not just
# \d+ -- an earlier version matched only "6 TO 14" and left every Queens range address
# as the literal "12-22 TO 12-26 30TH AVE", which can never match a real listing.
_RANGE = re.compile(r"^\s*(\d+(?:-\d+)?[A-Z]?)\s+TO\s+", re.IGNORECASE)
# Every page carries a footer below the data. Recognising it keeps the log honest: a
# bare "skipped N lines" count is alarming when N is just the page count, and it would
# hide a real parsing regression inside the noise.
_FOOTER = re.compile(
    r"(Building Registration File|Page\s+\d+\s+of\s+\d+|rentguidelinesboard)",
    re.IGNORECASE,
)


class BoroughFile(BaseModel):
    url: str
    borough: Borough
    label: str
    list_year: int


def bbl_for(borough: Borough, block: str, lot: str) -> str | None:
    """borough(1) + block(5) + lot(4), zero-padded. None if either is unusable."""
    block = re.sub(r"\D", "", block or "")
    lot = re.sub(r"\D", "", lot or "")
    if not block or not lot or len(block) > 5 or len(lot) > 4:
        return None
    return f"{borough.value}{block.zfill(5)}{lot.zfill(4)}"


def house_number(raw: str) -> str:
    """The number a listing would quote. "6 TO 14" -> "6"."""
    raw = (raw or "").strip()
    match = _RANGE.match(raw)
    return match.group(1) if match else raw


def _address(number: str, street: str, suffix: str) -> str:
    parts = [house_number(number), (street or "").strip(), (suffix or "").strip()]
    return " ".join(part for part in parts if part).strip()


async def discover_files(page_html: str | None = None) -> list[BoroughFile]:
    """Read the RGB page and return the newest list's five borough PDFs."""
    html = page_html if page_html is not None else await get_text(
        LIST_PAGE, headers={"User-Agent": USER_AGENT}
    )

    found: dict[tuple[int, Borough], str] = {}
    for match in _PDF_LINK.finditer(html):
        key = match.group("borough").lower().strip("-_")
        borough = BOROUGH_BY_FILE.get(key)
        if borough is None:
            log.debug("ignoring an unrecognised borough file: %s", match.group(0))
            continue
        year = int(match.group("year"))
        found[(year, borough)] = match.group(0)

    if not found:
        raise RuntimeError(
            f"no borough PDFs found on {LIST_PAGE}; has the page changed?"
        )

    latest = max(year for year, _borough in found)
    files = [
        BoroughFile(
            url=url,
            borough=borough,
            label=BOROUGH_LABEL[borough],
            list_year=year,
        )
        for (year, borough), url in sorted(found.items(), key=lambda kv: kv[0][1].value)
        if year == latest
    ]
    missing = {b.value for b in Borough} - {f.borough.value for f in files}
    if missing:
        names = sorted(BOROUGH_LABEL[Borough(v)] for v in missing)
        raise RuntimeError(f"the {latest} list is missing: {', '.join(names)}")
    return files


# ---------- the PDF ----------


def _column_bands(words: list[dict]) -> tuple[list[tuple[str, float, float]], float] | None:
    """The column bands for one page, read off its header row.

    Returns (bands, header_top) or None when the page carries no header.
    """
    candidates: dict[int, list[dict]] = {}
    for word in words:
        if word["text"].upper() in HEADER_COLUMNS:
            candidates.setdefault(round(word["top"]), []).append(word)
    if not candidates:
        return None

    header_top, header_words = max(candidates.items(), key=lambda kv: len(kv[1]))
    found = {word["text"].upper() for word in header_words}
    missing = set(HEADER_COLUMNS) - found
    if missing:
        # Every column or none. An earlier version accepted a header two columns short,
        # and the consequence was silent: with COUNTY and STATUS1 absent from the band
        # list, the CITY band widened to cover them and swallowed three columns' worth
        # of data into one cell. A partial header means the layout is not what we think,
        # so the page is left to the previous page's bands -- and if no page ever yields
        # a full header, the build fails on the row count rather than installing
        # mis-assigned data.
        log.warning(
            "a header row is missing %s; ignoring it", ", ".join(sorted(missing))
        )
        return None

    header_words.sort(key=lambda w: w["x0"])
    starts = [w["x0"] for w in header_words]
    names = [w["text"].upper() for w in header_words]
    bands = [
        (names[i], starts[i], starts[i + 1] if i + 1 < len(starts) else float("inf"))
        for i in range(len(starts))
    ]
    return bands, float(header_top)


def _rows_from_page(page: Any, bands: list[tuple[str, float, float]], header_top: float):
    """Each data line on the page, as a {column: text} dict."""
    by_line: dict[int, list[dict]] = {}
    for word in page.extract_words():
        if word["top"] <= header_top + 1:
            continue
        by_line.setdefault(round(word["top"]), []).append(word)

    for top in sorted(by_line):
        cells: dict[str, list[str]] = {name: [] for name, _lo, _hi in bands}
        for word in sorted(by_line[top], key=lambda w: w["x0"]):
            for name, low, high in bands:
                # A small tolerance: a glyph can start a hair left of its header.
                if low - 3 <= word["x0"] < high - 3:
                    cells[name].append(word["text"])
                    break
        yield {name: " ".join(parts).strip() for name, parts in cells.items()}


def parse_pdf(content: bytes, file: BoroughFile) -> list[dict[str, str]]:
    """Every building in one borough's PDF."""
    import pdfplumber

    rows: list[dict[str, str]] = []
    footers = 0
    unparsed: list[str] = []
    bands: list[tuple[str, float, float]] | None = None
    header_top = 0.0

    with pdfplumber.open(io.BytesIO(content)) as pdf:
        for page in pdf.pages:
            words = page.extract_words()
            found = _column_bands(words)
            if found is not None:
                bands, header_top = found
            elif bands is None:
                continue  # a cover page before the first header
            # else: reuse the previous page's bands, for a page whose header is missing

            for cell in _rows_from_page(page, bands, header_top):
                built = _to_rows(cell, file)
                if built:
                    rows.extend(built)
                    continue
                line = " ".join(value for value in cell.values() if value)
                if not line:
                    continue
                if _FOOTER.search(line):
                    footers += 1
                else:
                    unparsed.append(line[:160])

    log.info(
        "%s: %d page footer(s) skipped, as expected (one per page)", file.label, footers
    )
    if unparsed:
        # These are the ones that matter: lines that looked like data and were not.
        log.warning(
            "%s: %d line(s) could not be parsed as buildings; first: %r",
            file.label, len(unparsed), unparsed[0],
        )
    return rows


def _to_rows(cell: dict[str, str], file: BoroughFile) -> list[dict[str, str]]:
    """One PDF line becomes one row per address it gives for the building.

    A corner building lists a second street (BLDGNO2/STREET2/STSUFX2). Emitting it as
    its own row gives the address matcher a second way in, while both rows carry the
    same BBL so a BBL match still sees one building.
    """
    bbl = bbl_for(file.borough, cell.get("BLOCK", ""), cell.get("LOT", ""))
    if bbl is None:
        return []

    primary = _address(cell.get("BLDGNO1", ""), cell.get("STREET1", ""),
                       cell.get("STSUFX1", ""))
    if not primary or not re.match(r"^\d", primary):
        # Without a house number this is a header, footer or page-break artefact.
        return []

    status = " / ".join(
        part for part in (
            cell.get("STATUS1", ""), cell.get("STATUS2", ""), cell.get("STATUS3", "")
        ) if part
    )
    base = {
        "bbl": bbl,
        "borough": file.label,
        "zip": re.sub(r"\D", "", cell.get("ZIP", ""))[:5],
        "block": re.sub(r"\D", "", cell.get("BLOCK", "")),
        "lot": re.sub(r"\D", "", cell.get("LOT", "")),
        "status": status,
        "list_year": str(file.list_year),
    }
    rows = [{**base, "address": primary}]

    secondary = _address(cell.get("BLDGNO2", ""), cell.get("STREET2", ""),
                         cell.get("STSUFX2", ""))
    if secondary and re.match(r"^\d", secondary) and secondary != primary:
        rows.append({**base, "address": secondary})
    return rows


# ---------- building ----------


async def build(ctx=None, static_dir: Path | None = None, list_year: int | None = None
                ) -> InstallResult:
    def log_line(message: str, level: str = "info") -> None:
        log.info(message)
        if ctx is not None:
            ctx.log(message, level)

    files = await discover_files()
    if list_year is not None and files[0].list_year != list_year:
        raise RuntimeError(
            f"the page offers the {files[0].list_year} list, not {list_year}"
        )
    log_line(f"the {files[0].list_year} list: {len(files)} borough PDFs")

    rows: list[dict[str, str]] = []
    for file in files:
        content = await get_bytes(file.url, headers={"User-Agent": USER_AGENT})
        found = parse_pdf(content, file)
        buildings = len({row["bbl"] for row in found})
        log_line(
            f"{file.label}: {buildings} building(s), {len(found)} address row(s) "
            f"from {len(content) // 1024} KB"
        )
        if not found:
            raise RuntimeError(f"{file.label}: no rows extracted; has the layout changed?")
        rows.extend(found)

    buildings = len({row["bbl"] for row in rows})
    log_line(f"{buildings} building(s) in total, {len(rows)} address row(s)")
    if buildings < MIN_EXPECTED_BUILDINGS:
        raise RuntimeError(
            f"only {buildings} building(s) extracted, expected at least "
            f"{MIN_EXPECTED_BUILDINGS}; refusing to install a partial list"
        )

    result = install(RENT_STABILIZED_CSV, to_csv(OUT_HEADERS, rows), static_dir=static_dir)
    log_line(f"installed {result.name}: {result.rows} row(s)")
    if result.backup_path:
        log_line(f"the previous list is kept at {result.backup_path}")
    return result
