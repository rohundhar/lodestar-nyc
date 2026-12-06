"""Build both flood-map files from FEMA's own ArcGIS services.

# SPEC: this resolves the spec's first open technical question -- "confirm where to
# download the 2015 preliminary map as GIS files for the five NYC counties". The answer
# is FEMA's PrelimPending/Prelim_NFHL service, which carries the same schema as the
# effective NFHL, so one builder handles both maps:
#
#   effective    public/NFHL              layer "Flood Hazard Zones"
#   preliminary  PrelimPending/Prelim_NFHL layer "Preliminary Flood Hazard Zones"
#
# A caveat that belongs in the data rather than in someone's memory: the preliminary
# service carries FEMA's CURRENT preliminary study for New York City, cited as
# 360497_STUDY4. NYC appealed the January 2015 preliminary maps and FEMA agreed to
# revise them, so what this downloads may be a later revision than the 2015 PFIRM. The
# file keeps its spec-mandated name, and the provenance block below records exactly
# which study the polygons came from.
#
# Two further decisions:
#   * The layer is looked up BY NAME, as the spec requires -- FEMA renumbers layers.
#   * `f=geojson` is requested rather than Esri JSON, so the server converts the rings.
#     Hand-rolling that conversion is the classic way to end up with inverted holes and
#     silently wrong point-in-polygon results.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from ..models import now_nyc
from ..tools.http import get_json
from .install import InstallResult, install

log = logging.getLogger(__name__)

BASE = "https://hazards.fema.gov/arcgis/rest/services"
# New York City is a single FIRM covering all five counties, so this one filter is
# exactly "the five NYC counties".
NYC_DFIRM_ID = "360497"
NYC_ENVELOPE = "-74.30,40.47,-73.68,40.93"

# ~1 metre at this latitude. Point-in-polygon and nearest-distance answers are compared
# against a 200 m threshold, so a metre of simplification is invisible to every question
# this project asks -- and it cuts the file to a size the reader can index quickly.
SIMPLIFY_DEGREES = 0.000009

# Only Special Flood Hazard Areas are kept: they are the only polygons the reader
# indexes, and a file of X zones would be several times the size for no answer.
WHERE = f"SFHA_TF='T' AND DFIRM_ID='{NYC_DFIRM_ID}'"
OUT_FIELDS = "FLD_ZONE,SFHA_TF,ZONE_SUBTY,SOURCE_CIT"


class FloodSource(BaseModel):
    name: str                 # the file in data/static/
    service: str              # the MapServer URL
    layer_name: str           # looked up by name, never by id
    label: str                # for logs and the provenance block


EFFECTIVE_2007 = FloodSource(
    name="flood_effective_2007.geojson",
    service=f"{BASE}/public/NFHL/MapServer",
    layer_name="Flood Hazard Zones",
    label="FEMA NFHL effective map (sets flood-insurance requirements)",
)
PRELIMINARY_2015 = FloodSource(
    name="flood_prelim_2015.geojson",
    service=f"{BASE}/PrelimPending/Prelim_NFHL/MapServer",
    layer_name="Preliminary Flood Hazard Zones",
    label="FEMA preliminary map (NYC building code follows the stricter of the two)",
)
SOURCES = (EFFECTIVE_2007, PRELIMINARY_2015)

# Below this, assume a failed or truncated download rather than install it. The real
# NYC SFHA counts are ~604 on the effective map and ~1722 on the preliminary one (the
# 2015 maps widened the floodplain considerably), so this floor catches an empty or
# truncated download without sitting right underneath a legitimate one.
MIN_EXPECTED_POLYGONS = 250

# A page of this layer is a thousand polygons with full geometry -- megabytes of JSON --
# and FEMA's preliminary service is noticeably slower than the public one. The default
# 20 s is tuned for small API replies and times out here under load.
QUERY_TIMEOUT_S = 120.0


class LayerInfo(BaseModel):
    layer_id: int
    name: str
    max_record_count: int
    object_id_field: str


async def find_layer(source: FloodSource) -> LayerInfo:
    """Locate the layer by name. FEMA renumbers layers, so the id is never assumed."""
    service = await get_json(source.service, params={"f": "json"}, timeout=60.0)
    wanted = source.layer_name.strip().lower()
    match = next(
        (
            layer
            for layer in service.get("layers", [])
            if str(layer.get("name", "")).strip().lower() == wanted
        ),
        None,
    )
    if match is None:
        available = [layer.get("name") for layer in service.get("layers", [])]
        raise RuntimeError(
            f"no layer named {source.layer_name!r} in {source.service}; "
            f"it offers: {available}"
        )

    details = await get_json(
        f"{source.service}/{match['id']}", params={"f": "json"}, timeout=60.0
    )
    return LayerInfo(
        layer_id=int(match["id"]),
        name=str(details.get("name") or match["name"]),
        max_record_count=int(details.get("maxRecordCount") or 1000),
        object_id_field=str(details.get("objectIdField") or "OBJECTID"),
    )


async def fetch_zones(source: FloodSource, layer: LayerInfo, ctx=None) -> list[dict[str, Any]]:
    """Every NYC SFHA polygon on this map, paged.

    Paging is ordered by object id: without an order, ArcGIS does not promise a stable
    sequence across pages, so rows can be repeated or missed.
    """
    url = f"{source.service}/{layer.layer_id}/query"
    page_size = min(layer.max_record_count, 1000)
    features: list[dict[str, Any]] = []
    offset = 0

    while True:
        payload = await get_json(
            url,
            timeout=QUERY_TIMEOUT_S,
            params={
                "geometry": NYC_ENVELOPE,
                "geometryType": "esriGeometryEnvelope",
                "inSR": "4326",
                "outSR": "4326",
                "spatialRel": "esriSpatialRelIntersects",
                "where": WHERE,
                "outFields": OUT_FIELDS,
                "orderByFields": layer.object_id_field,
                "resultOffset": str(offset),
                "resultRecordCount": str(page_size),
                "maxAllowableOffset": str(SIMPLIFY_DEGREES),
                "f": "geojson",
            },
        )
        if "error" in payload:
            raise RuntimeError(f"{source.name}: {payload['error'].get('message')}")

        page = payload.get("features") or []
        features.extend(page)
        if ctx is not None and page:
            ctx.log(f"{source.name}: {len(features)} polygon(s) so far")
        if len(page) < page_size:
            break
        offset += page_size
        if offset > 50_000:  # a runaway guard, not an expected limit
            raise RuntimeError(f"{source.name}: paging did not terminate")

    return features


def to_geojson(source: FloodSource, layer: LayerInfo, features: list[dict]) -> str:
    """A FeatureCollection the reader can load, with provenance recorded in the file."""
    kept: list[dict[str, Any]] = []
    citations: set[str] = set()
    zones: dict[str, int] = {}

    for feature in features:
        geometry = feature.get("geometry")
        if not geometry or geometry.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        properties = feature.get("properties") or {}
        zone = str(properties.get("FLD_ZONE") or "").strip() or "A"
        zones[zone] = zones.get(zone, 0) + 1
        if properties.get("SOURCE_CIT"):
            citations.add(str(properties["SOURCE_CIT"]))
        kept.append(
            {
                "type": "Feature",
                # Only what the reader and the contract need.
                "properties": {
                    "FLD_ZONE": zone,
                    "SFHA_TF": str(properties.get("SFHA_TF") or "T"),
                    "ZONE_SUBTY": properties.get("ZONE_SUBTY"),
                },
                "geometry": geometry,
            }
        )

    payload = {
        "type": "FeatureCollection",
        "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:OGC:1.3:CRS84"}},
        # Not part of the GeoJSON spec, and harmless to readers that ignore it. It is
        # here so that a year from now the file can say where it came from.
        "rentsearch": {
            "source": source.label,
            "service": source.service,
            "layer": layer.name,
            "layer_id": layer.layer_id,
            "dfirm_id": NYC_DFIRM_ID,
            "source_citations": sorted(citations),
            "filter": WHERE,
            "simplified_degrees": SIMPLIFY_DEGREES,
            "retrieved_at": now_nyc().isoformat(),
            "zone_counts": dict(sorted(zones.items())),
        },
        "features": kept,
    }
    return json.dumps(payload, separators=(",", ":"))


async def build_one(
    source: FloodSource, ctx=None, static_dir: Path | None = None
) -> InstallResult:
    def log_line(message: str, level: str = "info") -> None:
        log.info(message)
        if ctx is not None:
            ctx.log(message, level)

    layer = await find_layer(source)
    log_line(f"{source.name}: found layer {layer.name!r} (id {layer.layer_id})")

    features = await fetch_zones(source, layer, ctx)
    log_line(f"{source.name}: {len(features)} polygon(s) downloaded")
    if len(features) < MIN_EXPECTED_POLYGONS:
        raise RuntimeError(
            f"{source.name}: only {len(features)} polygon(s), expected at least "
            f"{MIN_EXPECTED_POLYGONS}; refusing to install a partial map"
        )

    content = to_geojson(source, layer, features)
    result = install(source.name, content, static_dir=static_dir)
    log_line(f"{source.name}: installed, {len(content) / 1_048_576:.1f} MB")
    if result.backup_path:
        log_line(f"the previous map is kept at {result.backup_path}")
    return result


async def build(ctx=None, static_dir: Path | None = None) -> list[InstallResult]:
    """Build both maps. Each is installed independently, so one failure keeps the other."""
    results: list[InstallResult] = []
    problems: list[str] = []

    for source in SOURCES:
        try:
            results.append(await build_one(source, ctx, static_dir))
        except Exception as exc:  # noqa: BLE001 - report both, do not stop at the first
            log.warning("%s failed: %s", source.name, exc)
            if ctx is not None:
                ctx.log(f"{source.name} failed: {exc}", "error")
            problems.append(f"{source.name}: {exc}")

    if problems and not results:
        raise RuntimeError("; ".join(problems))
    if problems:
        # One map is still worth having: the reader reports a status from whichever
        # loaded, and records a ScanError for the other.
        log.warning("%d of %d flood maps failed", len(problems), len(SOURCES))
    return results
