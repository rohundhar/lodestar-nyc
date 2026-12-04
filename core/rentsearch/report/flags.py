"""Red and green flags. Rules live here; thresholds live in config.yaml.

Every flag is computed by code from facts already gathered, never by Claude. The
summarizer receives them as input so its verdict and the flags can never disagree.
"""

from __future__ import annotations

from ..config import load_config
from ..models import EnrichedListing, Flag

# The two rent thresholds the spec names. The distance thresholds come from
# config.yaml's `badges`, whose "ok" bound is exactly the figure each rule uses.
BELOW_AREA_PCT = -10.0
ABOVE_AREA_PCT = 15.0


def _ok_bound(category: str, fallback: int) -> int:
    near_ok = load_config().badges.get(category)
    return near_ok[1] if near_ok else fallback


def compute_flags(enriched: EnrichedListing) -> list[Flag]:
    """Every flag that applies to this listing, worst first within each kind."""
    config = load_config()
    flags: list[Flag] = []

    def add(kind: str, code: str, text: str) -> None:
        flags.append(Flag(kind=kind, code=code, text=text))

    # ---- flood ----
    flood = enriched.building.flood if enriched.building else None
    if flood is not None:
        if flood.status in ("both_maps", "effective_only"):
            add("bad", "FLOOD_ZONE", "In a flood zone on FEMA's 2007 effective map")
        elif flood.status == "preliminary_only":
            add(
                "warn",
                "FLOOD_ZONE_PRELIM",
                "In a flood zone on the 2015 preliminary map only",
            )

        near_m = config.scan.near_flood_m
        nearest = flood.distance_to_nearest_m
        if flood.status == "neither" and nearest is not None and 0 < nearest <= near_m:
            add(
                "warn",
                "NEAR_FLOOD",
                f"{int(nearest)} m from the nearest flood zone",
            )

    # ---- violations ----
    violations = enriched.building.violations if enriched.building else None
    if violations is not None:
        open_class_c = sum(
            1 for item in violations.items if item.is_open and item.hazard_class == "C"
        )
        if open_class_c:
            add(
                "bad",
                "OPEN_CLASS_C",
                f"{open_class_c} open class C (immediately hazardous) violation"
                + ("s" if open_class_c > 1 else ""),
            )
        if violations.in_listing_unit:
            count = len(violations.in_listing_unit)
            add(
                "warn",
                "UNIT_HAS_VIOLATIONS",
                f"{count} violation{'s' if count > 1 else ''} recorded in this unit",
            )

    # ---- rent stabilization ----
    rent_stab = enriched.building.rent_stab if enriched.building else None
    if rent_stab is not None and rent_stab.building_on_list:
        add(
            "good",
            "RENT_STAB_BUILDING",
            f"Building has registered rent-stabilized units ({rent_stab.list_year} list)",
        )

    # ---- rent vs. the area ----
    comparison = enriched.comparison
    if comparison is not None and comparison.diff_pct is not None:
        where = comparison.westegg_neighborhood or "the area"
        if comparison.diff_pct <= BELOW_AREA_PCT:
            add(
                "good",
                "BELOW_AREA",
                f"{abs(comparison.diff_pct):.1f}% below the {where} {comparison.statistic}",
            )
        elif comparison.diff_pct >= ABOVE_AREA_PCT:
            add(
                "warn",
                "ABOVE_AREA",
                f"{comparison.diff_pct:.1f}% above the {where} {comparison.statistic}",
            )

    # ---- walking ----
    places = enriched.environment.places if enriched.environment else {}

    subway = (places.get("subway") or [None])[0]
    subway_bound = _ok_bound("default", 12)
    if subway is not None and subway.walk_min > subway_bound:
        add(
            "warn",
            "SUBWAY_FAR",
            f"{subway.walk_min} min walk to the nearest subway ({subway.name})",
        )

    grocery = (places.get("grocery") or [None])[0]
    grocery_bound = _ok_bound("grocery", 15)
    if grocery is not None and grocery.walk_min > grocery_bound:
        add(
            "warn",
            "GROCERY_FAR",
            f"{grocery.walk_min} min walk to the nearest grocery store",
        )

    # ---- commute ----
    commute_bound = _ok_bound("commute", 45)
    for commute in enriched.commutes:
        if commute.transit_min is not None and commute.transit_min > commute_bound:
            add(
                "warn",
                "COMMUTE_LONG",
                f"{commute.transit_min} min to {commute.destination_name}",
            )

    order = {"bad": 0, "warn": 1, "good": 2}
    flags.sort(key=lambda flag: order[flag.kind])
    return flags
