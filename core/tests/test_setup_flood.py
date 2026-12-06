"""The flood-map builder.

The offline tests mock FEMA and check the mechanics: the layer is found by name, paging
terminates, a short download is refused, provenance is recorded.

The real validation is the `live` test at the bottom. It asks FEMA's own service what
zone sits at a set of points and compares the answer with what the local reader says --
which exercises the whole chain at once: download, simplification, the reprojection to
EPSG:2263, and the point-in-polygon query. Nothing offline can prove that chain, because
a hand-drawn fixture cannot reproduce real NFHL geometry or catch a swapped axis order.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from rentsearch import config
from rentsearch.setup.flood import (
    EFFECTIVE_2007,
    MIN_EXPECTED_POLYGONS,
    NYC_DFIRM_ID,
    PRELIMINARY_2015,
    SOURCES,
    build_one,
    fetch_zones,
    find_layer,
    to_geojson,
)
from rentsearch.setup.install import ContractFailed
from rentsearch.tools import flood, http


@pytest.fixture(autouse=True)
def _root(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # A live test reads the real installed maps, so it must not be redirected into an
    # empty workspace -- the same trap that once made a live test fail against a
    # placeholder API key.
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
    flood._load.cache_clear()
    yield workspace
    config.paths.cache_clear()
    config.load_config.cache_clear()
    flood._load.cache_clear()


def service_json(layers: list[tuple[int, str]]) -> dict:
    return {"mapName": "NFHL", "layers": [{"id": i, "name": n} for i, n in layers]}


def layer_json(name: str, max_records: int = 1000) -> dict:
    return {"name": name, "maxRecordCount": max_records, "objectIdField": "OBJECTID"}


# One anchor per borough, because the contract requires a real citywide file to have
# features in all five -- a fixture clustered in one borough is rightly rejected.
BOROUGH_ANCHORS = [
    (40.60, -74.10),   # Staten Island
    (40.85, -73.90),   # Bronx
    (40.65, -73.95),   # Brooklyn
    (40.75, -73.85),   # Queens
    (40.78, -73.97),   # Manhattan
]


def polygon(index: int, zone: str = "AE") -> dict:
    """A tiny square, cycling through the boroughs so a batch covers the city."""
    base_lat, base_lng = BOROUGH_ANCHORS[index % len(BOROUGH_ANCHORS)]
    step = (index // len(BOROUGH_ANCHORS)) * 0.0004
    south = base_lat + step
    west = base_lng + step
    return {
        "type": "Feature",
        "properties": {
            "FLD_ZONE": zone, "SFHA_TF": "T", "ZONE_SUBTY": None,
            "SOURCE_CIT": "360497_FIS1",
        },
        "geometry": {
            "type": "Polygon",
            "coordinates": [[
                [west, south], [west + 0.002, south], [west + 0.002, south + 0.002],
                [west, south + 0.002], [west, south],
            ]],
        },
    }


def page(count: int, start: int = 0) -> dict:
    return {
        "type": "FeatureCollection",
        "features": [polygon(start + i) for i in range(count)],
    }


def mock_service(source, layer_id: int, layer_name: str, pages: list[dict]):
    respx.get(source.service).mock(
        return_value=httpx.Response(200, json=service_json([(layer_id, layer_name)]))
    )
    respx.get(f"{source.service}/{layer_id}").mock(
        return_value=httpx.Response(200, json=layer_json(layer_name))
    )
    respx.get(f"{source.service}/{layer_id}/query").mock(
        side_effect=[httpx.Response(200, json=p) for p in pages]
    )


# ---------- finding the layer ----------


@respx.mock
async def test_the_layer_is_found_by_name_not_by_id():
    """# SPEC: "find the Flood Hazard Zones layer by name (don't hard-code its ID)".
    FEMA renumbers layers; the name is the stable handle."""
    respx.get(EFFECTIVE_2007.service).mock(
        return_value=httpx.Response(
            200,
            json=service_json([
                (0, "Something Else"),
                (99, "Flood Hazard Zones"),      # a different id than today's 28
                (27, "Flood Hazard Boundaries"),  # a near-miss name
            ]),
        )
    )
    respx.get(f"{EFFECTIVE_2007.service}/99").mock(
        return_value=httpx.Response(200, json=layer_json("Flood Hazard Zones", 2000))
    )
    layer = await find_layer(EFFECTIVE_2007)
    assert layer.layer_id == 99
    assert layer.max_record_count == 2000


@respx.mock
async def test_a_renamed_layer_fails_loudly_and_lists_what_exists():
    respx.get(EFFECTIVE_2007.service).mock(
        return_value=httpx.Response(200, json=service_json([(1, "Flood Zones Renamed")]))
    )
    with pytest.raises(RuntimeError, match="no layer named"):
        await find_layer(EFFECTIVE_2007)


@respx.mock
async def test_the_boundaries_layer_is_not_mistaken_for_the_zones_layer():
    """"Flood Hazard Boundaries" is lines, not polygons -- a near-miss worth excluding."""
    respx.get(EFFECTIVE_2007.service).mock(
        return_value=httpx.Response(200, json=service_json([(27, "Flood Hazard Boundaries")]))
    )
    with pytest.raises(RuntimeError, match="no layer named"):
        await find_layer(EFFECTIVE_2007)


# ---------- paging ----------


@respx.mock
async def test_paging_collects_every_page_and_stops_at_a_short_one():
    mock_service(EFFECTIVE_2007, 28, "Flood Hazard Zones",
                 [page(1000, 0), page(1000, 1000), page(240, 2000)])
    layer = await find_layer(EFFECTIVE_2007)
    features = await fetch_zones(EFFECTIVE_2007, layer)
    assert len(features) == 2240


@respx.mock
async def test_paging_is_ordered_so_rows_are_not_repeated_or_missed():
    """ArcGIS does not promise a stable sequence across pages without an order."""
    mock_service(EFFECTIVE_2007, 28, "Flood Hazard Zones", [page(10)])
    layer = await find_layer(EFFECTIVE_2007)
    await fetch_zones(EFFECTIVE_2007, layer)

    query = respx.calls[-1].request.url.params
    assert query["orderByFields"] == "OBJECTID"
    assert query["f"] == "geojson", "the server converts the rings, not us"
    assert query["outSR"] == "4326"
    assert f"DFIRM_ID='{NYC_DFIRM_ID}'" in query["where"]
    assert "SFHA_TF='T'" in query["where"]


@respx.mock
async def test_a_service_error_is_raised_not_silently_empty():
    mock_service(EFFECTIVE_2007, 28, "Flood Hazard Zones",
                 [{"error": {"message": "Invalid or missing input parameters."}}])
    layer = await find_layer(EFFECTIVE_2007)
    with pytest.raises(RuntimeError, match="Invalid or missing"):
        await fetch_zones(EFFECTIVE_2007, layer)


# ---------- assembling the file ----------


def test_the_file_records_where_it_came_from():
    """So that a year from now the file can say which study produced it."""
    from rentsearch.setup.flood import LayerInfo

    layer = LayerInfo(layer_id=21, name="Preliminary Flood Hazard Zones",
                      max_record_count=1000, object_id_field="OBJECTID")
    payload = json.loads(
        to_geojson(PRELIMINARY_2015, layer, [polygon(0), polygon(1, "VE")])
    )
    meta = payload["rentsearch"]
    assert meta["layer"] == "Preliminary Flood Hazard Zones"
    assert meta["dfirm_id"] == NYC_DFIRM_ID
    assert meta["source_citations"] == ["360497_FIS1"]
    assert meta["zone_counts"] == {"AE": 1, "VE": 1}
    assert meta["retrieved_at"]
    assert "PrelimPending" in meta["service"]


def test_only_the_properties_the_reader_needs_are_kept():
    from rentsearch.setup.flood import LayerInfo

    layer = LayerInfo(layer_id=28, name="Flood Hazard Zones",
                      max_record_count=2000, object_id_field="OBJECTID")
    payload = json.loads(to_geojson(EFFECTIVE_2007, layer, [polygon(0)]))
    assert set(payload["features"][0]["properties"]) == {
        "FLD_ZONE", "SFHA_TF", "ZONE_SUBTY"
    }


def test_a_feature_with_no_geometry_is_dropped():
    from rentsearch.setup.flood import LayerInfo

    layer = LayerInfo(layer_id=28, name="Flood Hazard Zones",
                      max_record_count=2000, object_id_field="OBJECTID")
    broken = {"type": "Feature", "properties": {"FLD_ZONE": "AE"}, "geometry": None}
    line = {"type": "Feature", "properties": {"FLD_ZONE": "AE"},
            "geometry": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]}}
    payload = json.loads(to_geojson(EFFECTIVE_2007, layer, [polygon(0), broken, line]))
    assert len(payload["features"]) == 1


# ---------- installing ----------


@respx.mock
async def test_a_full_build_installs_a_map_the_reader_can_use(_root: Path):
    mock_service(EFFECTIVE_2007, 28, "Flood Hazard Zones", [page(MIN_EXPECTED_POLYGONS)])
    result = await build_one(EFFECTIVE_2007)

    path = config.paths().static / EFFECTIVE_2007.name
    assert path.exists()
    assert result.backup_path is None

    # The builder and the reader agree -- the real contract between them.
    loaded = flood.load_map(path)
    assert len(loaded) == MIN_EXPECTED_POLYGONS


@respx.mock
async def test_a_truncated_download_is_refused(_root: Path):
    mock_service(EFFECTIVE_2007, 28, "Flood Hazard Zones", [page(12)])
    with pytest.raises(RuntimeError, match="refusing to install a partial map"):
        await build_one(EFFECTIVE_2007)
    assert not (config.paths().static / EFFECTIVE_2007.name).exists()


@respx.mock
async def test_a_failed_build_leaves_a_working_map_alone(_root: Path):
    """The reason install stages the file first."""
    mock_service(EFFECTIVE_2007, 28, "Flood Hazard Zones", [page(MIN_EXPECTED_POLYGONS)])
    await build_one(EFFECTIVE_2007)
    target = config.paths().static / EFFECTIVE_2007.name
    before = target.read_bytes()

    respx.reset()
    mock_service(EFFECTIVE_2007, 28, "Flood Hazard Zones", [page(3)])
    with pytest.raises(RuntimeError):
        await build_one(EFFECTIVE_2007)
    assert target.read_bytes() == before


@respx.mock
async def test_geometry_outside_nyc_is_refused_by_the_contract(_root: Path):
    """A file in the wrong projection, or the wrong city, must not install."""
    london = dict(polygon(0))
    london["geometry"] = {
        "type": "Polygon",
        "coordinates": [[[-0.12, 51.5], [-0.11, 51.5], [-0.11, 51.51], [-0.12, 51.5]]],
    }
    pages = [{"type": "FeatureCollection",
              "features": [london] * MIN_EXPECTED_POLYGONS}]
    mock_service(EFFECTIVE_2007, 28, "Flood Hazard Zones", pages)

    with pytest.raises(ContractFailed, match="outside NYC"):
        await build_one(EFFECTIVE_2007)


# ---------- both maps ----------


def test_the_two_sources_are_distinct_services_and_names():
    assert EFFECTIVE_2007.name != PRELIMINARY_2015.name
    assert EFFECTIVE_2007.service != PRELIMINARY_2015.service
    assert "public/NFHL" in EFFECTIVE_2007.service
    assert "PrelimPending" in PRELIMINARY_2015.service
    assert len(SOURCES) == 2


@respx.mock
async def test_one_map_failing_still_installs_the_other(_root: Path):
    """# SPEC: "if one map's lookup fails, the other still sets the status"."""
    from rentsearch.setup.flood import build

    mock_service(EFFECTIVE_2007, 28, "Flood Hazard Zones",
                 [page(MIN_EXPECTED_POLYGONS)])
    respx.get(PRELIMINARY_2015.service).mock(return_value=httpx.Response(500))

    results = await build()
    assert [r.name for r in results] == [EFFECTIVE_2007.name]
    assert (config.paths().static / EFFECTIVE_2007.name).exists()
    assert not (config.paths().static / PRELIMINARY_2015.name).exists()


@respx.mock
async def test_both_maps_failing_raises(_root: Path):
    from rentsearch.setup.flood import build

    respx.get(EFFECTIVE_2007.service).mock(return_value=httpx.Response(500))
    respx.get(PRELIMINARY_2015.service).mock(return_value=httpx.Response(500))
    with pytest.raises(RuntimeError):
        await build()


# ---------- the real validation ----------


@pytest.mark.live
async def test_the_local_reader_agrees_with_femas_own_service():
    """The whole chain, against the only oracle that matters.

    Asks FEMA what zone is at each point and compares with what the installed files
    say. A swapped axis order, a bad reprojection or mangled multipolygon rings would
    all show up here as a disagreement -- and in none of the offline tests.

    Needs the real maps built: run the setup_flood job first.
    """
    from rentsearch.setup.flood import find_layer
    from rentsearch.tools.http import get_json

    points = [
        ("Red Hook", 40.6750, -74.0125),
        ("Rockaway Beach", 40.5830, -73.8150),
        ("Coney Island", 40.5755, -73.9707),
        ("Gowanus", 40.6740, -73.9900),
        ("Upper West Side", 40.7963, -73.9714),
        ("Midtown", 40.7549, -73.9840),
        ("City Island", 40.8468, -73.7890),
        ("Flushing", 40.7640, -73.8300),
    ]

    urls = {}
    for source in SOURCES:
        layer = await find_layer(source)
        urls[source.name] = f"{source.service}/{layer.layer_id}/query"

    class NoAnswer(Exception):
        """FEMA did not answer. Not the same thing as FEMA disagreeing."""

    async def fema_zone(url: str, lat: float, lng: float) -> str | None:
        # FEMA's preliminary service answers slowly; the default 20 s times out.
        try:
            payload = await get_json(url, timeout=90.0, params={
                "geometry": f"{lng},{lat}", "geometryType": "esriGeometryPoint",
                "inSR": "4326", "spatialRel": "esriSpatialRelIntersects",
                "where": f"SFHA_TF='T' AND DFIRM_ID='{NYC_DFIRM_ID}'",
                "outFields": "FLD_ZONE", "returnGeometry": "false", "f": "json",
            })
        except Exception as exc:  # noqa: BLE001 - a slow service is not a wrong answer
            raise NoAnswer(str(exc)) from exc
        if "error" in payload:
            raise NoAnswer(str(payload["error"]))
        features = payload.get("features") or []
        return features[0]["attributes"]["FLD_ZONE"] if features else None

    # An unreachable oracle must not read as a disagreement. This test talks to a
    # third-party service that is sometimes slow, and a test that fails at random is
    # worse than no test -- it teaches everyone to ignore the failure.
    disagreements: list[str] = []
    unanswered: list[str] = []
    compared = 0

    for name, lat, lng in points:
        result, errors = flood.lookup(lat, lng)
        assert not errors, f"{name}: {errors}"

        local = (
            result.effective_2007.zone_at_point if result.effective_2007 else None,
            result.preliminary_2015.zone_at_point if result.preliminary_2015 else None,
        )
        try:
            remote = (
                await fema_zone(urls[EFFECTIVE_2007.name], lat, lng),
                await fema_zone(urls[PRELIMINARY_2015.name], lat, lng),
            )
        except NoAnswer as exc:
            unanswered.append(f"{name}: {exc}")
            continue

        compared += 1
        if local != remote:
            disagreements.append(f"{name}: local {local} vs FEMA {remote}")

    assert not disagreements, "\n".join(disagreements)
    if compared < 3:
        pytest.skip(
            f"FEMA answered for only {compared} of {len(points)} points: "
            + "; ".join(unanswered[:3])
        )


@pytest.mark.live
def test_all_four_statuses_occur_in_the_real_maps():
    """If the two maps were the same file, `preliminary_only` could never happen."""
    seen = set()
    lat = 40.50
    while lat <= 40.92 and len(seen) < 4:
        lng = -74.26
        while lng <= -73.70:
            seen.add(flood.lookup(lat, lng)[0].status)
            lng += 0.01
        lat += 0.01

    assert {"neither", "both_maps", "preliminary_only", "effective_only"} <= seen, seen
