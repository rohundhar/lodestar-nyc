"""Contract checks for the six files in data/static/.

Each builder writes to a temporary file, validates it here, and only then swaps it in.
The same checks back the `validate_static` job and the Admin page's upload box, so a bad
dataset is caught in one place however it arrives.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from .config import paths
from .models import Borough

FLOOD_FILES = ("flood_effective_2007.geojson", "flood_prelim_2015.geojson")
CSV_COLUMNS: dict[str, set[str]] = {
    "rent_stabilized.csv": {"bbl", "address", "list_year"},
    "subway_stations.csv": {
        "stop_name", "complex_id", "daytime_routes", "latitude", "longitude",
    },
    "westegg_rents.csv": {"neighborhood", "bed_bucket", "rent_usd"},
    "neighborhood_aliases.csv": {"google_name", "westegg_name"},
}
ALL_FILES = (*FLOOD_FILES, *CSV_COLUMNS)

# Files that travel with one of the six and are installed by the same builder. They are
# checked on install like any other, but they are not datasets in their own right.
#
# # SPEC: the spec lists six static files, and the API reports exactly those six to the
# # dashboard. The heatmap's outlines (used to place a listing in a neighborhood by its
# # coordinates) belong to westegg_rents.csv, so they ride along with it rather than
# # appearing as a seventh dataset. A CSV uploaded by hand has no outlines, and matching
# # then falls back to names, as before.
COMPANION_FILES = {"westegg_boundaries.geojson": "westegg_rents.csv"}

# Rough bounds for the five boroughs, to catch a file in the wrong projection.
NYC_BOUNDS = (-74.30, 40.47, -73.68, 40.93)  # west, south, east, north


def _check_flood(path: Path) -> list[str]:
    """Valid EPSG:4326 polygons carrying FLD_ZONE and SFHA_TF, in every borough."""
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return [f"unreadable: {exc}"]

    features = payload.get("features")
    if not isinstance(features, list) or not features:
        return ["no features"]

    problems: list[str] = []
    boroughs_seen: set[str] = set()
    sfha_count = 0
    west, south, east, north = NYC_BOUNDS

    for index, feature in enumerate(features):
        properties = feature.get("properties") or {}
        if "FLD_ZONE" not in properties:
            problems.append(f"feature {index}: no FLD_ZONE")
        if "SFHA_TF" not in properties:
            problems.append(f"feature {index}: no SFHA_TF")
        if str(properties.get("SFHA_TF", "")).strip().upper() in ("T", "TRUE", "Y", "1"):
            sfha_count += 1

        geometry = feature.get("geometry") or {}
        if geometry.get("type") not in ("Polygon", "MultiPolygon"):
            problems.append(f"feature {index}: {geometry.get('type')!r} is not a polygon")
            continue
        for lng, lat in _coords(geometry):
            if not (west <= lng <= east and south <= lat <= north):
                problems.append(
                    f"feature {index}: point ({lng:.4f}, {lat:.4f}) is outside NYC -- "
                    f"is the file in EPSG:4326?"
                )
                break
            boroughs_seen.add(_borough_of(lat, lng))
        if len(problems) > 20:
            problems.append("... more problems not shown")
            break

    if not sfha_count:
        problems.append("no Special Flood Hazard Area features (SFHA_TF true)")
    missing = {b.name for b in Borough} - boroughs_seen
    if missing and len(features) > 50:
        # Only meaningful for a real citywide file, not a small fixture.
        problems.append(f"no features in: {', '.join(sorted(missing))}")
    return problems


def _check_outlines(path: Path) -> list[str]:
    """Named EPSG:4326 polygons: the neighborhood outlines that go with the rent map."""
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return [f"unreadable: {exc}"]
    features = payload.get("features") if isinstance(payload, dict) else None
    if not isinstance(features, list) or not features:
        return ["no features"]

    problems: list[str] = []
    west, south, east, north = NYC_BOUNDS
    for index, feature in enumerate(features):
        name = str(((feature or {}).get("properties") or {}).get("name") or "").strip()
        if not name:
            problems.append(f"feature {index}: no name")
        geometry = (feature or {}).get("geometry") or {}
        if geometry.get("type") not in ("Polygon", "MultiPolygon"):
            problems.append(f"feature {index}: {geometry.get('type')!r} is not a polygon")
            continue
        if any(
            not (west <= lng <= east and south <= lat <= north)
            for lng, lat in _coords(geometry)
        ):
            problems.append(f"feature {index} ({name}): outside NYC -- is it EPSG:4326?")
        if len(problems) > 20:
            problems.append("... more problems not shown")
            break
    return problems


def _coords(geometry: dict) -> list[tuple[float, float]]:
    """Every coordinate pair, however deeply nested."""
    out: list[tuple[float, float]] = []

    def walk(node) -> None:
        if (
            isinstance(node, (list, tuple))
            and len(node) == 2
            and all(isinstance(v, (int, float)) for v in node)
        ):
            out.append((float(node[0]), float(node[1])))
            return
        if isinstance(node, (list, tuple)):
            for child in node:
                walk(child)

    walk(geometry.get("coordinates"))
    return out


def _borough_of(lat: float, lng: float) -> str:
    """A crude assignment, only good enough to check coverage."""
    if lat > 40.785 and lng > -73.935:
        return Borough.BRONX.name
    if lng < -74.05:
        return Borough.STATEN_ISLAND.name
    if lat < 40.74 and lng > -73.96:
        return Borough.BROOKLYN.name
    if lng > -73.92:
        return Borough.QUEENS.name
    if lat < 40.70:
        return Borough.BROOKLYN.name
    return Borough.MANHATTAN.name


def _check_csv(path: Path, required: set[str], name: str) -> list[str]:
    try:
        with path.open(newline="") as handle:
            reader = csv.DictReader(handle)
            columns = set(reader.fieldnames or [])
            rows = list(reader)
    except OSError as exc:
        return [f"unreadable: {exc}"]

    problems: list[str] = []
    missing = required - columns
    if missing:
        problems.append(f"missing column(s): {', '.join(sorted(missing))}")
    if not rows:
        problems.append("no data rows")
        return problems

    if name == "westegg_rents.csv" and not missing:
        from .tools.westegg import AreaRent, validate_rows

        parsed: list[AreaRent] = []
        for index, row in enumerate(rows, start=2):
            try:
                parsed.append(
                    AreaRent(
                        neighborhood=str(row["neighborhood"]).strip(),
                        area=str(row.get("area", "")).strip(),
                        bed_bucket=str(row["bed_bucket"]).strip(),
                        rent_usd=int(float(row["rent_usd"])),
                        statistic=str(row.get("statistic", "median")).strip(),
                        period=str(row.get("period", "")).strip(),
                    )
                )
            except Exception as exc:  # noqa: BLE001
                problems.append(f"row {index}: {exc}")
        problems.extend(validate_rows(parsed))

    if name == "rent_stabilized.csv" and not missing:
        bad = [
            row["bbl"]
            for row in rows
            if not (str(row.get("bbl", "")).strip().isdigit()
                    and len(str(row["bbl"]).strip()) == 10)
        ]
        if bad:
            problems.append(f"{len(bad)} row(s) have a BBL that is not 10 digits")

    if name == "subway_stations.csv" and not missing:
        west, south, east, north = NYC_BOUNDS
        outside = 0
        for row in rows:
            try:
                lat, lng = float(row["latitude"]), float(row["longitude"])
            except (TypeError, ValueError):
                outside += 1
                continue
            if not (west <= lng <= east and south <= lat <= north):
                outside += 1
        if outside:
            problems.append(f"{outside} station(s) have coordinates outside NYC")

    return problems[:21]


def validate_path(name: str, path: Path) -> list[str]:
    """Apply `name`'s contract to a file at any path.

    Separate from validate_file so a setup job can check a staged file before it
    replaces the live one -- see setup/install.py.
    """
    if not path.exists():
        return ["missing"]
    if name in FLOOD_FILES:
        return _check_flood(path)
    if name in COMPANION_FILES:
        return _check_outlines(path)
    required = CSV_COLUMNS.get(name)
    if required is None:
        return [f"no contract defined for {name!r}"]
    return _check_csv(path, required, name)


def validate_file(name: str, static_dir: Path | None = None) -> list[str]:
    """Problems with one static file in data/static/. An empty list means it passes."""
    return validate_path(name, (static_dir or paths().static) / name)


def validate_all(static_dir: Path | None = None) -> dict[str, list[str]]:
    """Every static file, checked. `{name: problems}`; empty list means it passes."""
    return {name: validate_file(name, static_dir) for name in ALL_FILES}
