"""The West Egg Development NYC rent heatmap, captured once into a table.

setup/westegg.py reads the heatmap page (its data ships inside the HTML) and writes one
row per neighborhood and bedroom bucket, plus the neighborhood outlines. This module
only reads the result.

Two limits come from the source itself: the map has no studio figures, and its
neighborhood names are its own. A listing is placed by its coordinates inside an
outline where the outlines exist (`locate`); matching Google's names to the map's is the
fallback, and the job of scans/comparison.py.

# SPEC: the spec's interface is `names(area)` but never defines `area`; its vocabulary
# exists only inside the heatmap. Here `area` is the borough, which is what the CSV
# records and what the neighborhood matcher can actually supply. Isolated behind this
# module, so it is cheap to change once the real map is captured.
"""

from __future__ import annotations

import csv
import functools
import json
import logging
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from ..config import paths

log = logging.getLogger(__name__)

WESTEGG_RENTS_CSV = "westegg_rents.csv"
WESTEGG_BOUNDARIES = "westegg_boundaries.geojson"
BedBucket = Literal["1BR", "2BR", "3+BR"]
BED_BUCKETS: tuple[BedBucket, ...] = ("1BR", "2BR", "3+BR")

# A figure outside these bounds means a bad capture, not a cheap or dear neighborhood.
# SPEC: the spec bounds every value by the map legend, $1,800-$8,000. That legend is the
# 1BR colour scale; the real figures run from ~$1,600 (Staten Island 1BRs) to $15,000+
# (Tribeca 3BRs), and the page itself scales 3BR colours up to $20,100.
SANITY_MIN_USD = 800
SANITY_MAX_USD = 30_000


class AreaRent(BaseModel):
    neighborhood: str
    area: str                 # the borough
    bed_bucket: BedBucket
    rent_usd: int
    statistic: str            # as labelled on the map, e.g. "median"
    period: str               # e.g. "Q3 2026"
    region: str = ""          # the map's own area label, e.g. "North Brooklyn"
    comps: int | None = None  # rented listings the figure is the median of; 0 = map estimate
    method: str = ""          # in_boundary | within_<r>m | map_estimate | manual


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


def _optional_int(value) -> int | None:
    text = str(value if value is not None else "").strip()
    return int(float(text)) if text else None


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
                        region=str(raw.get("region") or "").strip(),
                        comps=_optional_int(raw.get("comps")),
                        method=str(raw.get("method") or "").strip(),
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
        if not SANITY_MIN_USD <= row.rent_usd <= SANITY_MAX_USD:
            problems.append(
                f"{row.neighborhood} {row.bed_bucket}: ${row.rent_usd:,} is not a "
                f"plausible NYC rent (${SANITY_MIN_USD:,}-${SANITY_MAX_USD:,})"
            )
    if not rows:
        problems.append("no rows")
    return problems


# ---------- placing a point inside an outline ----------


class _Outlines:
    def __init__(self, features: list[dict]):
        from shapely.geometry import shape
        from shapely.strtree import STRtree

        self.names: list[str] = []
        geometries = []
        for feature in features:
            try:
                geometries.append(shape(feature["geometry"]))
                self.names.append(str(feature["properties"]["name"]))
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        self.geometries = geometries
        self.tree = STRtree(geometries) if geometries else None

    def locate(self, lat: float, lng: float) -> str | None:
        if self.tree is None:
            return None
        from shapely.geometry import Point

        hits = list(self.tree.query(Point(lng, lat), predicate="within"))
        if not hits:
            return None
        # Outlines can overlap slightly; the smallest one is the most specific.
        best = min(hits, key=lambda index: self.geometries[index].area)
        return self.names[best]


@functools.lru_cache(maxsize=2)
def _load_outlines(path_str: str, _fingerprint: tuple[float, int]) -> _Outlines:
    try:
        features = json.loads(Path(path_str).read_text()).get("features") or []
    except (OSError, ValueError, AttributeError) as exc:
        log.warning("West Egg outlines unreadable: %s", exc)
        features = []
    return _Outlines(features)


def locate(lat: float, lng: float, static_dir: Path | None = None) -> str | None:
    """The map's name for the neighborhood whose outline contains this point.

    None when the point is in no outline, or when there are no outlines at all (a rent
    table uploaded by hand comes without them).
    """
    path = (static_dir or paths().static) / WESTEGG_BOUNDARIES
    try:
        stat = path.stat()
    except OSError:
        return None
    return _load_outlines(str(path), (stat.st_mtime, stat.st_size)).locate(lat, lng)
