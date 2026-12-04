"""Flood lookups: the four statuses, real distances, and a missing map.

The fixtures are hand-built (see fixtures/static/make_flood_fixtures.py), so these tests
prove the lookup *math* -- point-in-polygon, nearest distance, status combination -- not
that the real FEMA data says any particular thing about a real address.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rentsearch.models import FloodMapHit
from rentsearch.tools import flood
from rentsearch.tools.flood import EFFECTIVE_2007, PRELIMINARY_2015, combine, lookup

STATIC = Path(__file__).parent / "fixtures" / "static"

# Points chosen against the fixture polygons; see the fixture builder for the layout.
RED_HOOK = (40.6750, -74.0125)        # in both maps
PIER_11 = (40.7040, -74.0060)         # 2007 effective map only
GOWANUS = (40.6750, -73.9900)         # 2015 preliminary map only
UPPER_WEST_SIDE = (40.7963, -73.9714)  # neither map
ROCKAWAY = (40.5750, -73.8200)        # a VE zone, 2007 only


@pytest.fixture(autouse=True)
def _clear_map_cache():
    flood._load.cache_clear()
    yield
    flood._load.cache_clear()


def at(point: tuple[float, float], static_dir: Path = STATIC):
    return lookup(point[0], point[1], static_dir=static_dir)


# ---------- the four statuses ----------


def test_a_point_in_both_maps():
    result, errors = at(RED_HOOK)
    assert errors == []
    assert result.status == "both_maps"
    assert result.effective_2007.in_sfha is True
    assert result.preliminary_2015.in_sfha is True
    assert result.distance_to_nearest_m == 0.0


def test_a_point_in_the_2007_effective_map_only():
    result, errors = at(PIER_11)
    assert errors == []
    assert result.status == "effective_only"
    assert result.effective_2007.in_sfha is True
    assert result.preliminary_2015.in_sfha is False


def test_a_point_in_the_2015_preliminary_map_only():
    result, errors = at(GOWANUS)
    assert errors == []
    assert result.status == "preliminary_only"
    assert result.effective_2007.in_sfha is False
    assert result.preliminary_2015.in_sfha is True


def test_a_point_in_neither_map():
    result, errors = at(UPPER_WEST_SIDE)
    assert errors == []
    assert result.status == "neither"
    assert result.distance_to_nearest_m > 0


# ---------- zones and distances ----------


def test_the_zone_at_the_point_is_reported():
    result, _ = at(RED_HOOK)
    assert result.effective_2007.zone_at_point == "AE"


def test_a_velocity_zone_counts_as_a_flood_zone():
    result, _ = at(ROCKAWAY)
    assert result.status == "effective_only"
    assert result.effective_2007.zone_at_point == "VE"


def test_distance_is_zero_inside_and_positive_outside():
    inside, _ = at(RED_HOOK)
    outside, _ = at(UPPER_WEST_SIDE)
    assert inside.distance_to_nearest_m == 0.0
    assert outside.distance_to_nearest_m > 0.0


def test_distance_is_in_metres_and_plausible():
    """The Upper West Side is kilometres from the fixture polygons, not degrees."""
    result, _ = at(UPPER_WEST_SIDE)
    assert 1_000 < result.distance_to_nearest_m < 50_000


def test_the_smaller_of_the_two_distances_is_reported():
    result, _ = at(UPPER_WEST_SIDE)
    both = [
        result.effective_2007.distance_to_nearest_m,
        result.preliminary_2015.distance_to_nearest_m,
    ]
    assert result.distance_to_nearest_m == min(both)


def test_the_nearest_zone_is_named_even_when_outside():
    result, _ = at(UPPER_WEST_SIDE)
    assert result.effective_2007.nearest_zone in {"AE", "VE"}
    assert result.effective_2007.zone_at_point is None


def test_an_x_zone_is_not_treated_as_a_flood_zone():
    """FLD_ZONE X with SFHA_TF=F is mapped but outside the hazard area."""
    # The X-zone box sits around 40.755, -73.975; a point inside it must read "neither".
    result, _ = lookup(40.7550, -73.9750, static_dir=STATIC)
    assert result.status == "neither"
    assert result.effective_2007.in_sfha is False


# ---------- a missing or broken map ----------


def test_a_missing_preliminary_map_still_yields_a_status(tmp_path: Path):
    """# SPEC: "if one map's lookup fails, the other still sets the status"."""
    (tmp_path / EFFECTIVE_2007).write_text((STATIC / EFFECTIVE_2007).read_text())
    result, errors = at(RED_HOOK, static_dir=tmp_path)

    assert result.status == "effective_only"
    assert result.effective_2007.in_sfha is True
    assert result.preliminary_2015 is None
    assert [e.part for e in errors] == ["flood:2015"]
    assert errors[0].retryable is False


def test_a_missing_effective_map_still_yields_a_status(tmp_path: Path):
    (tmp_path / PRELIMINARY_2015).write_text((STATIC / PRELIMINARY_2015).read_text())
    result, errors = at(GOWANUS, static_dir=tmp_path)

    assert result.status == "preliminary_only"
    assert result.effective_2007 is None
    assert [e.part for e in errors] == ["flood:2007"]


def test_both_maps_missing_reports_both_errors(tmp_path: Path):
    result, errors = at(RED_HOOK, static_dir=tmp_path)
    assert result.status == "neither"
    assert {e.part for e in errors} == {"flood:2007", "flood:2015"}


def test_a_corrupt_map_file_is_an_error_not_a_crash(tmp_path: Path):
    (tmp_path / EFFECTIVE_2007).write_text("{ not json")
    (tmp_path / PRELIMINARY_2015).write_text((STATIC / PRELIMINARY_2015).read_text())
    result, errors = at(GOWANUS, static_dir=tmp_path)
    assert result.status == "preliminary_only"
    assert [e.part for e in errors] == ["flood:2007"]


# ---------- status combination, in isolation ----------


def inside() -> FloodMapHit:
    return FloodMapHit(in_sfha=True, zone_at_point="AE", distance_to_nearest_m=0.0)


def outside(distance: float = 300.0) -> FloodMapHit:
    return FloodMapHit(in_sfha=False, distance_to_nearest_m=distance, nearest_zone="AE")


@pytest.mark.parametrize(
    "effective,preliminary,status",
    [
        (inside(), inside(), "both_maps"),
        (inside(), outside(), "effective_only"),
        (outside(), inside(), "preliminary_only"),
        (outside(), outside(), "neither"),
        (inside(), None, "effective_only"),
        (None, inside(), "preliminary_only"),
        (outside(), None, "neither"),
        (None, None, "neither"),
    ],
)
def test_combine(effective, preliminary, status):
    assert combine(effective, preliminary)[0] == status


def test_combine_takes_the_smaller_distance():
    assert combine(outside(500.0), outside(120.0))[1] == 120.0
    assert combine(outside(500.0), None)[1] == 500.0


# ---------- reloading ----------


def test_replacing_a_map_file_takes_effect_without_a_restart(tmp_path: Path):
    """An admin static-file upload must not leave the worker on a stale index."""
    import json

    target = tmp_path / EFFECTIVE_2007
    (tmp_path / PRELIMINARY_2015).write_text('{"type":"FeatureCollection","features":[]}')
    target.write_text('{"type":"FeatureCollection","features":[]}')
    assert at(RED_HOOK, static_dir=tmp_path)[0].status == "neither"

    target.write_text((STATIC / EFFECTIVE_2007).read_text())
    assert at(RED_HOOK, static_dir=tmp_path)[0].status == "effective_only"


# ---------- the empty state must survive a round trip ----------


def test_a_result_with_no_map_data_round_trips_through_json(tmp_path: Path):
    """Regression: `float("inf")` dumps to JSON null, which then fails to load back
    into a required float -- so with the flood files missing, every enriched listing
    became unreadable the moment it was saved. The distance is now nullable."""
    from rentsearch.models import FloodResult

    result, errors = at(RED_HOOK, static_dir=tmp_path)
    assert len(errors) == 2
    assert result.distance_to_nearest_m is None

    restored = FloodResult.model_validate_json(result.model_dump_json())
    assert restored == result


def test_an_empty_map_file_gives_an_unknown_distance_not_zero(tmp_path: Path):
    """Zero would read as "inside a flood zone"; the truth is that nothing is mapped."""
    empty = '{"type":"FeatureCollection","features":[]}'
    (tmp_path / EFFECTIVE_2007).write_text(empty)
    (tmp_path / PRELIMINARY_2015).write_text(empty)

    result, errors = at(RED_HOOK, static_dir=tmp_path)
    assert errors == []
    assert result.status == "neither"
    assert result.distance_to_nearest_m is None
    assert result.effective_2007.distance_to_nearest_m is None


def test_combine_returns_no_distance_when_neither_map_measured():
    assert combine(None, None)[1] is None
    unmeasured = FloodMapHit(in_sfha=False, distance_to_nearest_m=None)
    assert combine(unmeasured, None)[1] is None
    # One real measurement is still used.
    assert combine(unmeasured, outside(300.0))[1] == 300.0
