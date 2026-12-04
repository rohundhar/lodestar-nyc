"""MTA subway stations, from the downloaded station list.

Subway is the one environment category that is plain code rather than the agent: a
station either exists at a location or it does not, and the lines it serves are a matter
of record. setup/subway.py builds subway_stations.csv; this module only reads it.

Stations in a complex (for example the 96 St 1/2/3 platforms) share a complex_id, so
their lines are merged and the complex is reported once.
"""

from __future__ import annotations

import csv
import functools
import logging
import math
import re
from pathlib import Path

from pydantic import BaseModel

from ..config import paths

log = logging.getLogger(__name__)

SUBWAY_STATIONS_CSV = "subway_stations.csv"
EARTH_RADIUS_M = 6_371_000.0


class Station(BaseModel):
    stop_name: str
    complex_id: str
    daytime_routes: list[str] = []
    lat: float
    lng: float


def _routes(raw: str) -> list[str]:
    """"1 2 3" or "A,C,E" -> ["1", "2", "3"] / ["A", "C", "E"]."""
    return [token for token in re.split(r"[\s,/|]+", (raw or "").strip()) if token]


@functools.lru_cache(maxsize=4)
def _load(path_str: str, _fingerprint: tuple[float, int]) -> list[Station]:
    stations: list[Station] = []
    with open(path_str, newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                stations.append(
                    Station(
                        stop_name=(row.get("stop_name") or "").strip(),
                        complex_id=str(row.get("complex_id") or "").strip(),
                        daytime_routes=_routes(row.get("daytime_routes") or ""),
                        lat=float(row["latitude"]),
                        lng=float(row["longitude"]),
                    )
                )
            except (KeyError, TypeError, ValueError):
                log.debug("skipping malformed station row: %r", row)
    log.debug("loaded %d subway stations from %s", len(stations), path_str)
    return stations


def stations(static_dir: Path | None = None) -> list[Station]:
    """Every station. Raises FileNotFoundError if the list has not been built."""
    path = (static_dir or paths().static) / SUBWAY_STATIONS_CSV
    stat = path.stat()
    return list(_load(str(path), (stat.st_mtime, stat.st_size)))


def haversine_m(a_lat: float, a_lng: float, b_lat: float, b_lng: float) -> float:
    """Straight-line metres between two points, for ranking before routing."""
    phi1, phi2 = math.radians(a_lat), math.radians(b_lat)
    d_phi = phi2 - phi1
    d_lambda = math.radians(b_lng - a_lng)
    h = (
        math.sin(d_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))


def merge_complexes(found: list[Station]) -> list[Station]:
    """One entry per station complex, with every platform's lines merged.

    Each complex keeps the position of the *first* platform in `found`, and the output
    preserves that order -- so passing a distance-sorted list in means every complex
    reports its closest platform, which is the one a walking time should measure to.
    """
    by_complex: dict[str, Station] = {}
    for station in found:
        # A blank complex_id means "not part of a complex": key it to itself.
        key = station.complex_id or f"{station.stop_name}@{station.lat},{station.lng}"
        existing = by_complex.get(key)
        if existing is None:
            by_complex[key] = station.model_copy(deep=True)
            continue
        merged = list(existing.daytime_routes)
        for route in station.daytime_routes:
            if route not in merged:
                merged.append(route)
        by_complex[key] = existing.model_copy(update={"daytime_routes": merged})
    return list(by_complex.values())


def nearest(
    lat: float, lng: float, limit: int, static_dir: Path | None = None
) -> list[Station]:
    """The `limit` nearest station complexes by straight-line distance.

    Platforms are ranked before merging, so each complex is represented by its closest
    platform rather than by whichever one happened to come first in the file.
    """
    platforms = stations(static_dir)
    platforms.sort(key=lambda s: haversine_m(lat, lng, s.lat, s.lng))
    return merge_complexes(platforms)[:limit]
