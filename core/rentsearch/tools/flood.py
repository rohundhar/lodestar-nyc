"""Flood-zone lookups against FEMA's 2007 effective map and 2015 preliminary map.

Both maps matter and they disagree: the 2007 effective map (NFHL) is what sets flood
insurance requirements, while NYC's building code applies the more restrictive of the
two. So the dashboard reports which map(s) a building is in, never a single yes/no.

Geometry is reprojected once to EPSG:2263 (NY State Plane Long Island, US survey feet)
because distances in degrees are meaningless; results are converted back to metres.

# SPEC: `lookup` returns (FloodResult, errors) rather than a bare FloodResult. The spec
# requires that "if one map's lookup fails, the other still sets the status and the
# failure is recorded as a ScanError" -- which is only possible if the caller is told
# which map failed. FloodResult alone cannot carry that.
"""

from __future__ import annotations

import functools
import json
import logging
from pathlib import Path
from typing import Any

import numpy
from pyproj import Transformer
from shapely import STRtree
from shapely import transform as shapely_transform
from shapely.geometry import Point, shape

from ..config import paths
from ..models import FloodMapHit, FloodResult, FloodStatus, ScanError

log = logging.getLogger(__name__)

EFFECTIVE_2007 = "flood_effective_2007.geojson"
PRELIMINARY_2015 = "flood_prelim_2015.geojson"

FEET_TO_METRES = 0.3048006096012192
_TO_2263 = Transformer.from_crs("EPSG:4326", "EPSG:2263", always_xy=True)

# A Special Flood Hazard Area is any A* or V* zone.
SFHA_PREFIXES = ("A", "V")


class FloodMap:
    """One map's polygons, indexed for point-in-polygon and nearest-distance queries."""

    def __init__(self, zones: list[tuple[Any, str]]):
        self.zone_names = [name for _geom, name in zones]
        self.geometries = [geom for geom, _name in zones]
        self.tree = STRtree(self.geometries) if self.geometries else None

    def __len__(self) -> int:
        return len(self.geometries)

    def hit(self, lat: float, lng: float) -> FloodMapHit:
        x, y = _TO_2263.transform(lng, lat)
        point = Point(x, y)

        if self.tree is None:
            # An empty map measures nothing; the distance is unknown, not infinite.
            return FloodMapHit(in_sfha=False, distance_to_nearest_m=None)

        for index in self.tree.query(point):
            if self.geometries[index].covers(point):
                return FloodMapHit(
                    in_sfha=True,
                    zone_at_point=self.zone_names[index],
                    distance_to_nearest_m=0.0,
                    nearest_zone=self.zone_names[index],
                )

        nearest = self.tree.nearest(point)
        geometry = self.geometries[nearest]
        # Distance to the polygon itself, not to its centroid or bounding box.
        distance_m = point.distance(geometry) * FEET_TO_METRES
        return FloodMapHit(
            in_sfha=False,
            zone_at_point=None,
            distance_to_nearest_m=round(distance_m, 1),
            nearest_zone=self.zone_names[nearest],
        )


def _is_sfha(properties: dict[str, Any]) -> bool:
    flag = str(properties.get("SFHA_TF", "")).strip().upper()
    if flag in ("T", "TRUE", "Y", "YES", "1"):
        return True
    if flag in ("F", "FALSE", "N", "NO", "0"):
        return False
    # Fall back to the zone code when SFHA_TF is absent.
    zone = str(properties.get("FLD_ZONE", "")).strip().upper()
    return zone.startswith(SFHA_PREFIXES)


@functools.lru_cache(maxsize=8)
def _load(path_str: str, _fingerprint: tuple[float, int]) -> FloodMap:
    """Load and index one GeoJSON file.

    `_fingerprint` is (mtime, size): it makes the cache key change when the file is
    replaced, so an admin static-file upload takes effect without restarting anything.
    """
    payload = json.loads(Path(path_str).read_text())
    zones: list[tuple[Any, str]] = []
    for feature in payload.get("features", []):
        properties = feature.get("properties") or {}
        if not _is_sfha(properties):
            continue
        geometry = feature.get("geometry")
        if not geometry:
            continue
        try:
            geom = shape(geometry)
        except (ValueError, AttributeError, KeyError):
            continue
        if geom.is_empty:
            continue
        # Reproject every ring once, at load time.
        zones.append((_reproject(geom), str(properties.get("FLD_ZONE", "")).strip() or "A"))
    log.debug("loaded %d SFHA polygons from %s", len(zones), path_str)
    return FloodMap(zones)


def _reproject(geom: Any) -> Any:
    """EPSG:4326 -> EPSG:2263, vectorised over each ring's coordinates."""

    def to_2263(coords: Any) -> Any:
        x, y = _TO_2263.transform(coords[:, 0], coords[:, 1])
        return numpy.column_stack([x, y])

    return shapely_transform(geom, to_2263)


def load_map(path: Path) -> FloodMap:
    """The indexed map at `path`, reloaded automatically when the file changes."""
    stat = path.stat()
    return _load(str(path), (stat.st_mtime, stat.st_size))


def map_path(name: str, static_dir: Path | None = None) -> Path:
    return (static_dir or paths().static) / name


def combine(
    effective: FloodMapHit | None, preliminary: FloodMapHit | None
) -> tuple[FloodStatus, float | None]:
    """The combined status and the smaller of the two distances.

    The distance is None when neither map could be read, which is not the same as zero.
    """
    in_2007 = bool(effective and effective.in_sfha)
    in_2015 = bool(preliminary and preliminary.in_sfha)

    if in_2007 and in_2015:
        status: FloodStatus = "both_maps"
    elif in_2007:
        status = "effective_only"
    elif in_2015:
        status = "preliminary_only"
    else:
        status = "neither"

    distances = [
        hit.distance_to_nearest_m
        for hit in (effective, preliminary)
        if hit is not None and hit.distance_to_nearest_m is not None
    ]
    return status, (min(distances) if distances else None)


def lookup(
    lat: float, lng: float, static_dir: Path | None = None
) -> tuple[FloodResult, list[ScanError]]:
    """Check one point against both maps. A missing map still yields a status."""
    errors: list[ScanError] = []
    hits: dict[str, FloodMapHit | None] = {}

    for part, name in (("flood:2007", EFFECTIVE_2007), ("flood:2015", PRELIMINARY_2015)):
        path = map_path(name, static_dir)
        try:
            hits[part] = load_map(path).hit(lat, lng)
        except FileNotFoundError:
            hits[part] = None
            errors.append(
                ScanError(
                    part=part,
                    message=f"{name} is missing; run the setup_flood job",
                    retryable=False,
                )
            )
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            hits[part] = None
            errors.append(
                ScanError(part=part, message=f"{name}: {exc}", retryable=False)
            )

    status, nearest = combine(hits["flood:2007"], hits["flood:2015"])
    return (
        FloodResult(
            status=status,
            distance_to_nearest_m=nearest,
            effective_2007=hits["flood:2007"],
            preliminary_2015=hits["flood:2015"],
        ),
        errors,
    )
