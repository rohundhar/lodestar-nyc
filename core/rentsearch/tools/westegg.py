"""The West Egg Development NYC rent heatmap, captured once into a table.

The heatmap is a picture, not an API, so setup/westegg.py captures it (automatically if
the page loads its data as JSON, otherwise through the manual procedure in
docs/capture_westegg.md). This module only reads the result.

Two limits come from the source itself: the map has no studio figures, and its
neighborhood names are its own -- matching Google's names to them is the job of
scans/comparison.py.

# SPEC: the spec's interface is `names(area)` but never defines `area`; its vocabulary
# exists only inside the heatmap. Here `area` is the borough, which is what the CSV
# records and what the neighborhood matcher can actually supply. Isolated behind this
# module, so it is cheap to change once the real map is captured.
"""

from __future__ import annotations

import csv
import functools
import logging
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from ..config import paths

log = logging.getLogger(__name__)

WESTEGG_RENTS_CSV = "westegg_rents.csv"
BedBucket = Literal["1BR", "2BR", "3+BR"]
BED_BUCKETS: tuple[BedBucket, ...] = ("1BR", "2BR", "3+BR")

# The map's own legend bounds. A value outside them means a bad capture.
LEGEND_MIN_USD = 1_800
LEGEND_MAX_USD = 8_000


class AreaRent(BaseModel):
    neighborhood: str
    area: str                 # the borough
    bed_bucket: BedBucket
    rent_usd: int
    statistic: str            # as labelled on the map, e.g. "median"
    period: str               # e.g. "Q3 2026"


def normalize_name(name: str) -> str:
    """Case- and punctuation-insensitive key for a neighborhood name."""
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


class RentMap:
    def __init__(self, rows: list[AreaRent]):
        self.rows = rows
        self.by_key: dict[tuple[str, str], AreaRent] = {
            (normalize_name(r.neighborhood), r.bed_bucket): r for r in rows
        }
        self.period = rows[0].period if rows else ""
        self.statistic = rows[0].statistic if rows else ""

    def __len__(self) -> int:
        return len(self.rows)

    def rent(self, neighborhood: str, bucket: BedBucket) -> AreaRent | None:
        return self.by_key.get((normalize_name(neighborhood), bucket))

    def names(self, area: str | None = None) -> list[str]:
        """Every neighborhood name on the map, or just those in one borough."""
        wanted = normalize_name(area) if area else None
        seen: dict[str, None] = {}
        for row in self.rows:
            if wanted and normalize_name(row.area) != wanted:
                continue
            seen.setdefault(row.neighborhood, None)
        return list(seen)


@functools.lru_cache(maxsize=4)
def _load(path_str: str, _fingerprint: tuple[float, int]) -> RentMap:
    rows: list[AreaRent] = []
    with open(path_str, newline="") as handle:
        for raw in csv.DictReader(handle):
            try:
                bucket = str(raw["bed_bucket"]).strip()
                if bucket not in BED_BUCKETS:
                    continue
                rows.append(
                    AreaRent(
                        neighborhood=str(raw["neighborhood"]).strip(),
                        area=str(raw.get("area", "")).strip(),
                        bed_bucket=bucket,
                        rent_usd=int(float(raw["rent_usd"])),
                        statistic=str(raw.get("statistic", "median")).strip(),
                        period=str(raw.get("period", "")).strip(),
                    )
                )
            except (KeyError, TypeError, ValueError):
                log.debug("skipping malformed West Egg row: %r", raw)
    log.debug("loaded %d West Egg rows from %s", len(rows), path_str)
    return RentMap(rows)


def load_map(static_dir: Path | None = None) -> RentMap:
    """The captured heatmap. Raises FileNotFoundError if it has not been captured."""
    path = (static_dir or paths().static) / WESTEGG_RENTS_CSV
    stat = path.stat()
    return _load(str(path), (stat.st_mtime, stat.st_size))


def rent(
    neighborhood: str, bucket: BedBucket, static_dir: Path | None = None
) -> AreaRent | None:
    return load_map(static_dir).rent(neighborhood, bucket)


def names(area: str | None = None, static_dir: Path | None = None) -> list[str]:
    return load_map(static_dir).names(area)


def validate_rows(rows: list[AreaRent]) -> list[str]:
    """Contract checks for a captured or uploaded file. Used by validate_static."""
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = (normalize_name(row.neighborhood), row.bed_bucket)
        if key in seen:
            problems.append(f"duplicate row for {row.neighborhood} {row.bed_bucket}")
        seen.add(key)
        if not LEGEND_MIN_USD <= row.rent_usd <= LEGEND_MAX_USD:
            problems.append(
                f"{row.neighborhood} {row.bed_bucket}: ${row.rent_usd:,} is outside the "
                f"map legend (${LEGEND_MIN_USD:,}-${LEGEND_MAX_USD:,}+)"
            )
    if not rows:
        problems.append("no rows")
    return problems
