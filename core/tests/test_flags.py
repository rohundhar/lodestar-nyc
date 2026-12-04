"""One case per flag rule, at and either side of its threshold."""

from __future__ import annotations

import pytest

from rentsearch.models import (
    ComparisonResult,
    FloodMapHit,
    FloodResult,
    NearbyPlace,
    RentStabResult,
    Violation,
    ViolationsResult,
)
from rentsearch.report.flags import compute_flags
from tests.conftest import sample_enriched


def codes(**over) -> set[str]:
    """The flag codes raised for an enriched listing patched with `over`."""
    enriched = sample_enriched()
    for field, value in over.items():
        if field in ("flood", "rent_stab", "violations"):
            setattr(enriched.building, field, value)
        elif field == "places":
            enriched.environment.places = value
        else:
            setattr(enriched, field, value)
    return {flag.code for flag in compute_flags(enriched)}


def flood(status: str, distance: float = 0.0) -> FloodResult:
    inside = status in ("both_maps", "effective_only")
    return FloodResult(
        status=status,
        distance_to_nearest_m=distance,
        effective_2007=FloodMapHit(
            in_sfha=inside, distance_to_nearest_m=distance, nearest_zone="AE"
        ),
        preliminary_2015=FloodMapHit(
            in_sfha=status in ("both_maps", "preliminary_only"),
            distance_to_nearest_m=distance,
            nearest_zone="AE",
        ),
    )


def violations(*items: Violation, unit: list[Violation] | None = None) -> ViolationsResult:
    return ViolationsResult(
        window_years=5,
        open_count=sum(1 for v in items if v.is_open),
        counts_by_class={},
        in_listing_unit=unit or [],
        items=list(items),
    )


def violation(hazard: str = "C", is_open: bool = True, apartment: str | None = None):
    return Violation(
        violation_id=f"v-{hazard}-{is_open}-{apartment}",
        hazard_class=hazard,
        is_open=is_open,
        status="NOT COMPLIED WITH",
        description="x",
        apartment=apartment,
    )


def place(category: str, walk_min: int, name: str = "Somewhere") -> NearbyPlace:
    return NearbyPlace(
        category=category, name=name, place_id="p", lat=0.0, lng=0.0,
        walk_min=walk_min, walk_m=walk_min * 80,
    )


def comparison(diff_pct: float | None) -> ComparisonResult:
    return ComparisonResult(
        westegg_neighborhood="Upper West Side",
        match_method="alias",
        bed_bucket="1BR",
        area_rent_usd=3800,
        statistic="median",
        period="Q3 2026",
        diff_usd=int(3800 * (diff_pct or 0) / 100),
        diff_pct=diff_pct,
    )


# ---------- flood ----------


@pytest.mark.parametrize(
    "status,expected",
    [
        ("both_maps", "FLOOD_ZONE"),
        ("effective_only", "FLOOD_ZONE"),
        ("preliminary_only", "FLOOD_ZONE_PREL" "IM"),
        ("neither", None),
    ],
)
def test_one_flag_per_flood_status(status: str, expected: str | None):
    raised = codes(flood=flood(status, distance=0.0 if status != "neither" else 5_000))
    if expected is None:
        assert not {"FLOOD_ZONE", "FLOOD_ZONE_PRELIM"} & raised
    else:
        assert expected in raised


@pytest.mark.parametrize(
    "distance,fires",
    [(1.0, True), (199.0, True), (200.0, True), (201.0, False), (5_000.0, False)],
)
def test_near_flood_fires_only_within_the_configured_distance(distance: float, fires: bool):
    raised = codes(flood=flood("neither", distance=distance))
    assert ("NEAR_FLOOD" in raised) is fires


def test_a_listing_in_a_zone_is_not_also_flagged_as_near_one():
    raised = codes(flood=flood("effective_only", distance=0.0))
    assert "FLOOD_ZONE" in raised
    assert "NEAR_FLOOD" not in raised


# ---------- violations ----------


def test_an_open_class_c_is_bad():
    assert "OPEN_CLASS_C" in codes(violations=violations(violation("C", is_open=True)))


def test_a_closed_class_c_is_not_flagged():
    assert "OPEN_CLASS_C" not in codes(violations=violations(violation("C", is_open=False)))


def test_an_open_class_a_is_not_a_class_c_flag():
    assert "OPEN_CLASS_C" not in codes(violations=violations(violation("A", is_open=True)))


def test_violations_in_the_listings_own_unit_are_a_warning():
    item = violation("B", apartment="4B")
    assert "UNIT_HAS_VIOLATIONS" in codes(violations=violations(item, unit=[item]))


def test_no_violations_raises_neither_flag():
    raised = codes(violations=violations())
    assert not {"OPEN_CLASS_C", "UNIT_HAS_VIOLATIONS"} & raised


# ---------- stabilization ----------


def test_a_stabilized_building_is_good():
    assert "RENT_STAB_BUILDING" in codes(
        rent_stab=RentStabResult(building_on_list=True, list_year=2026, match_method="bbl")
    )


def test_an_unlisted_building_is_not_flagged_either_way():
    assert "RENT_STAB_BUILDING" not in codes(
        rent_stab=RentStabResult(building_on_list=None, list_year=2026, match_method="none")
    )


# ---------- rent vs. the area ----------


@pytest.mark.parametrize(
    "diff_pct,expected",
    [
        (-25.0, "BELOW_AREA"),
        (-10.1, "BELOW_AREA"),
        (-10.0, "BELOW_AREA"),   # at the threshold
        (-9.9, None),
        (0.0, None),
        (14.9, None),
        (15.0, "ABOVE_AREA"),    # at the threshold
        (30.0, "ABOVE_AREA"),
    ],
)
def test_rent_comparison_thresholds(diff_pct: float, expected: str | None):
    raised = codes(comparison=comparison(diff_pct))
    if expected is None:
        assert not {"BELOW_AREA", "ABOVE_AREA"} & raised
    else:
        assert expected in raised


def test_a_studio_with_no_comparison_raises_no_rent_flag():
    raised = codes(comparison=ComparisonResult(match_method="none"))
    assert not {"BELOW_AREA", "ABOVE_AREA"} & raised


# ---------- walking and commuting ----------


@pytest.mark.parametrize("walk,fires", [(5, False), (12, False), (13, True), (30, True)])
def test_subway_far_uses_the_configured_bound(walk: int, fires: bool):
    raised = codes(places={"subway": [place("subway", walk)]})
    assert ("SUBWAY_FAR" in raised) is fires


@pytest.mark.parametrize("walk,fires", [(8, False), (15, False), (16, True), (25, True)])
def test_grocery_far_uses_its_own_bound(walk: int, fires: bool):
    raised = codes(places={"grocery": [place("grocery", walk)]})
    assert ("GROCERY_FAR" in raised) is fires


def test_only_the_nearest_place_in_a_category_decides():
    raised = codes(
        places={"grocery": [place("grocery", 4), place("grocery", 40)]}
    )
    assert "GROCERY_FAR" not in raised


def test_a_category_with_no_places_raises_nothing():
    raised = codes(places={})
    assert not {"SUBWAY_FAR", "GROCERY_FAR"} & raised


@pytest.mark.parametrize("minutes,fires", [(20, False), (45, False), (46, True), (90, True)])
def test_commute_long_uses_the_configured_bound(minutes: int, fires: bool):
    enriched = sample_enriched()
    enriched.commutes[0].transit_min = minutes
    assert ("COMMUTE_LONG" in {f.code for f in compute_flags(enriched)}) is fires


def test_a_commute_with_no_route_raises_no_flag():
    enriched = sample_enriched()
    enriched.commutes[0].transit_min = None
    assert "COMMUTE_LONG" not in {f.code for f in compute_flags(enriched)}


def test_one_flag_per_long_destination():
    enriched = sample_enriched()
    second = enriched.commutes[0].model_copy(
        update={"destination_id": 2, "destination_name": "Office", "transit_min": 70}
    )
    enriched.commutes[0].transit_min = 80
    enriched.commutes.append(second)
    long_flags = [f for f in compute_flags(enriched) if f.code == "COMMUTE_LONG"]
    assert len(long_flags) == 2
    assert {"Campus", "Office"} == {f.text.split(" to ")[1] for f in long_flags}


# ---------- shape ----------


def test_flags_are_ordered_worst_first():
    enriched = sample_enriched()
    enriched.building.flood = flood("effective_only")
    enriched.building.violations = violations(violation("C"))
    enriched.comparison = comparison(-20.0)
    kinds = [f.kind for f in compute_flags(enriched)]
    assert kinds == sorted(kinds, key=lambda k: {"bad": 0, "warn": 1, "good": 2}[k])


def test_every_flag_has_a_human_readable_text():
    enriched = sample_enriched()
    enriched.building.flood = flood("both_maps")
    enriched.building.violations = violations(violation("C"))
    for flag in compute_flags(enriched):
        assert flag.text and flag.text[0].isupper() or flag.text[0].isdigit()


def test_a_scan_that_failed_entirely_raises_no_flags():
    """A missing part must not look like a clean bill of health."""
    enriched = sample_enriched()
    enriched.building.flood = None
    enriched.building.violations = None
    enriched.building.rent_stab = None
    enriched.environment.places = {}
    enriched.commutes = []
    enriched.comparison = ComparisonResult(match_method="none")
    assert compute_flags(enriched) == []
