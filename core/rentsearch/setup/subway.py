"""Build data/static/subway_stations.csv from the MTA's station list.

Source: "MTA Subway Stations" on NY Open Data (data.ny.gov, 39hk-dx4f), ~496 platforms.
No API key needed; the Socrata app token only raises a rate limit.

The dataset names its coordinates `gtfs_latitude` / `gtfs_longitude`; tools/subway.py
reads `latitude` / `longitude`, so this is where the two meet. `daytime_routes` arrives
space-separated ("1 2 3", "A C E", "SIR"), which is what the reader's splitter expects.

Platforms that share a `complex_id` are one station complex -- Times Sq-42 St has
several. The reader merges them; this builder keeps every platform row, because the
walking time should be measured to the nearest entrance of a complex, not to an average.
"""

from __future__ import annotations

import logging
from pathlib import Path

from ..config import load_secrets
from ..tools.http import get_json
from .install import InstallResult, install, to_csv

log = logging.getLogger(__name__)

DATASET_URL = "https://data.ny.gov/resource/39hk-dx4f.json"
STATIONS_CSV = "subway_stations.csv"
HEADERS = ["stop_name", "complex_id", "daytime_routes", "latitude", "longitude"]
# The real dataset has ~496 rows; this is headroom, not a guess at the count.
FETCH_LIMIT = 2000
# Below this, assume a truncated or broken download rather than install it.
MIN_EXPECTED_STATIONS = 400


def _headers() -> dict[str, str]:
    token = load_secrets().nyc_opendata_app_token
    return {"X-App-Token": token} if token else {}


def _row(raw: dict) -> dict[str, str] | None:
    stop_name = str(raw.get("stop_name", "") or "").strip()
    latitude = raw.get("gtfs_latitude")
    longitude = raw.get("gtfs_longitude")
    if not stop_name or latitude is None or longitude is None:
        return None
    try:
        latitude = float(latitude)
        longitude = float(longitude)
    except (TypeError, ValueError):
        return None
    return {
        "stop_name": stop_name,
        "complex_id": str(raw.get("complex_id", "") or "").strip(),
        "daytime_routes": str(raw.get("daytime_routes", "") or "").strip(),
        "latitude": f"{latitude:.6f}",
        "longitude": f"{longitude:.6f}",
    }


async def fetch_stations() -> list[dict[str, str]]:
    """Every platform, as rows ready for the CSV."""
    payload = await get_json(
        DATASET_URL,
        params={
            "$select": "stop_name,complex_id,daytime_routes,gtfs_latitude,gtfs_longitude",
            "$order": "complex_id,stop_name",
            "$limit": str(FETCH_LIMIT),
        },
        headers=_headers(),
    )
    if not isinstance(payload, list):
        raise RuntimeError(f"unexpected response from {DATASET_URL}")

    rows = [row for row in (_row(raw) for raw in payload) if row is not None]
    skipped = len(payload) - len(rows)
    if skipped:
        log.warning("skipped %d station row(s) with no name or coordinates", skipped)
    return rows


async def build(ctx=None, static_dir: Path | None = None) -> InstallResult:
    """Download the station list and install it. Raises rather than install bad data."""

    def log_line(message: str, level: str = "info") -> None:
        log.info(message)
        if ctx is not None:
            ctx.log(message, level)

    log_line("downloading the MTA station list from NY Open Data")
    rows = await fetch_stations()
    log_line(f"got {len(rows)} platform(s)")

    if len(rows) < MIN_EXPECTED_STATIONS:
        # A short answer means a truncated download or a changed dataset, not a city
        # that lost its subway. Refuse rather than quietly install a partial list.
        raise RuntimeError(
            f"only {len(rows)} station(s) returned, expected at least "
            f"{MIN_EXPECTED_STATIONS}; refusing to install a partial list"
        )

    complexes = len({row["complex_id"] for row in rows if row["complex_id"]})
    routes = sorted({r for row in rows for r in row["daytime_routes"].split()})
    log_line(f"{complexes} station complex(es), serving {len(routes)} route(s)")

    result = install(STATIONS_CSV, to_csv(HEADERS, rows), static_dir=static_dir)
    log_line(f"installed {result.name}: {result.rows} row(s)")
    if result.backup_path:
        log_line(f"the previous list is kept at {result.backup_path}")
    return result
