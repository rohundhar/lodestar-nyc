"""Is this building on the rent-stabilized building list?

The NYC Rent Guidelines Board publishes one PDF per borough, compiled from state (HCR)
building registrations. setup/rent_stab.py converts them to rent_stabilized.csv; this
module only reads it.

Two limits are inherent to the source and are surfaced rather than hidden:
  * the lists name *buildings*, not apartments, so a hit means the building has at least
    one registered stabilized unit -- never that this listing is stabilized;
  * a building absent from the list is `None`, not False: the lists are known to be
    incomplete, so "no match" is not proof of no stabilized units.
"""

from __future__ import annotations

import csv
import functools
import logging
from pathlib import Path

from rapidfuzz import fuzz, process

from ..config import paths
from ..models import RentStabResult, normalize_address

log = logging.getLogger(__name__)

RENT_STABILIZED_CSV = "rent_stabilized.csv"
# A high bar: an address match is a fallback for a missing BBL, not a fuzzy guess.
ADDRESS_MATCH_THRESHOLD = 92

# The RGB lists carry a bare building address ("120 W 97th Street") while Google returns
# a full formatted address ("120 W 97th St, New York, NY 10025, USA"). Matching one
# against the other needs the street part alone, with street types spelled consistently.
_STREET_TYPES = {
    "st": "street", "str": "street",
    "ave": "avenue", "av": "avenue",
    "blvd": "boulevard", "boul": "boulevard",
    "rd": "road", "dr": "drive", "ln": "lane", "ct": "court",
    "pl": "place", "plz": "plaza", "pkwy": "parkway", "pky": "parkway",
    "ter": "terrace", "terr": "terrace", "sq": "square", "cir": "circle",
    "hwy": "highway", "expy": "expressway", "tpke": "turnpike",
    "n": "north", "s": "south", "e": "east", "w": "west",
    "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest",
}


def _house_number(normalized: str) -> str:
    """The leading house number, which two different buildings never share."""
    first = normalized.split(" ", 1)[0] if normalized else ""
    return first if any(char.isdigit() for char in first) else ""


def normalize_street(address: str) -> str:
    """The street portion of an address, with street types spelled out.

    "120 W 97th St, New York, NY 10025, USA" -> "120 west 97th street"
    """
    street = (address or "").split(",")[0]
    words = normalize_address(street).split()
    return " ".join(_STREET_TYPES.get(word, word) for word in words)


class RentStabList:
    """One year's list, indexed by BBL and by normalized address."""

    def __init__(self, rows: list[dict[str, str]]):
        self.list_year = 0
        self.by_bbl: dict[str, dict[str, str]] = {}
        self.by_address: dict[str, dict[str, str]] = {}
        for row in rows:
            bbl = (row.get("bbl") or "").strip()
            address = normalize_street(row.get("address") or "")
            try:
                self.list_year = max(self.list_year, int(row.get("list_year") or 0))
            except ValueError:
                pass
            if bbl:
                self.by_bbl[bbl] = row
            if address:
                self.by_address[address] = row
        self._address_keys = list(self.by_address)

    def __len__(self) -> int:
        return max(len(self.by_bbl), len(self.by_address))

    def match_address(self, address: str) -> dict[str, str] | None:
        normalized = normalize_street(address)
        if not normalized:
            return None
        if normalized in self.by_address:
            return self.by_address[normalized]
        if not self._address_keys:
            return None
        # token_set_ratio, so a house number plus street name still matches when one
        # side carries an extra word; the house number must still agree (below).
        best = process.extractOne(
            normalized,
            self._address_keys,
            scorer=fuzz.token_set_ratio,
            score_cutoff=ADDRESS_MATCH_THRESHOLD,
        )
        if not best:
            return None
        if _house_number(best[0]) != _house_number(normalized):
            # token_set_ratio is generous; two different buildings on one street must
            # never match each other.
            return None
        return self.by_address[best[0]]


@functools.lru_cache(maxsize=4)
def _load(path_str: str, _fingerprint: tuple[float, int]) -> RentStabList:
    """Load the list. `_fingerprint` is (mtime, size) so a replaced file reloads."""
    with open(path_str, newline="") as handle:
        rows = list(csv.DictReader(handle))
    log.debug("loaded %d rent-stabilized rows from %s", len(rows), path_str)
    return RentStabList(rows)


def load_list(static_dir: Path | None = None) -> RentStabList:
    path = (static_dir or paths().static) / RENT_STABILIZED_CSV
    stat = path.stat()
    return _load(str(path), (stat.st_mtime, stat.st_size))


def lookup(
    bbl: str | None, address: str | None, static_dir: Path | None = None
) -> RentStabResult:
    """BBL first; fall back to a high-confidence address match. Raises if the file is missing."""
    data = load_list(static_dir)

    if bbl and bbl in data.by_bbl:
        return RentStabResult(building_on_list=True, list_year=data.list_year, match_method="bbl")

    if address:
        row = data.match_address(address)
        if row is not None:
            return RentStabResult(
                building_on_list=True, list_year=data.list_year, match_method="address"
            )

    # Absent from the list. The lists are incomplete, so this is "unknown", not "no".
    return RentStabResult(building_on_list=None, list_year=data.list_year, match_method="none")
