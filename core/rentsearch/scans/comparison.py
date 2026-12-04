"""Is this rent high or low for the neighborhood?

Compares the asking rent against the West Egg heatmap's figure for the same
neighborhood and bedroom count. The hard part is matching Google's neighborhood name to
West Egg's, which is a judgement call ("Clinton" and "Hell's Kitchen" are one place), so
it goes: exact alias, then Claude, and every answer is remembered.

Studios get no comparison: the map has no studio figures, and inventing one would be
worse than leaving it blank.
"""

from __future__ import annotations

import logging
from pathlib import Path

from pydantic import BaseModel
from rapidfuzz import fuzz, process

from ..config import load_config
from ..llm import structured
from ..models import Borough, ComparisonResult, Listing
from ..tools import westegg
from ..tools.westegg import BedBucket, RentMap

log = logging.getLogger(__name__)

SOURCE_LABEL = "West Egg Development heatmap"
HINT_COUNT = 5

BOROUGH_NAMES = {
    Borough.MANHATTAN: "Manhattan",
    Borough.BRONX: "Bronx",
    Borough.BROOKLYN: "Brooklyn",
    Borough.QUEENS: "Queens",
    Borough.STATEN_ISLAND: "Staten Island",
}

SYSTEM = """\
You match a neighborhood name from Google Maps to the neighborhood names used by a NYC
rent heatmap, so that an apartment's rent can be compared with the right area.

Return the ONE heatmap name that refers to the same place, or "none" if no name on the
list covers that location.

Judge by what New Yorkers mean, not by spelling:
- The same place often has two names: Clinton and Hell's Kitchen; Bedford-Stuyvesant and
  Bed-Stuy; Fort George and Washington Heights.
- A small neighborhood is often inside a larger named area on the map. If the heatmap has
  no name for the small one, return the larger area that contains it.
- Use the coordinates to decide when names are ambiguous.
- Never return a name that is not on the list.

Confidence:
- high: the same place, or an exact synonym.
- medium: the location is inside the returned area, but the names differ.
- low: a guess based mostly on proximity.
"""


class NeighborhoodMatch(BaseModel):
    westegg_name: str          # one name from the list, or "none"
    confidence: str            # "high" | "medium" | "low"
    reason: str = ""


def bed_bucket(beds: float) -> BedBucket | None:
    """1BR / 2BR / 3+BR, rounding fractional beds down. Studios are out of scope."""
    whole = int(beds)
    if whole <= 0:
        return None
    if whole == 1:
        return "1BR"
    if whole == 2:
        return "2BR"
    return "3+BR"


def _diff(listing_rent: int, area_rent: int) -> tuple[int, float]:
    diff_usd = listing_rent - area_rent
    diff_pct = round(diff_usd / area_rent * 100, 1)
    return diff_usd, diff_pct


async def _match_neighborhood(
    listing: Listing, rent_map: RentMap, store
) -> tuple[str | None, str, str | None]:
    """(West Egg name, method, confidence) for this listing's Google neighborhood."""
    google_name = listing.location.neighborhood
    if not google_name:
        return None, "none", None

    # 1. An answer we already have -- from the alias table or a previous Claude call.
    if store is not None:
        remembered = store.get_neighborhood_alias(google_name)
        if remembered is not None:
            name, confidence = remembered
            return name, "alias", confidence

    # 2. An exact match against the map's own names needs no model at all.
    exact = next(
        (
            name
            for name in rent_map.names()
            if westegg.normalize_name(name) == westegg.normalize_name(google_name)
        ),
        None,
    )
    if exact:
        if store is not None:
            store.save_neighborhood_alias(google_name, exact, "high", "exact")
        return exact, "alias", "high"

    # 3. Ask Claude, once per Google name, ever.
    area = BOROUGH_NAMES.get(listing.location.borough) if listing.location.borough else None
    in_area = rent_map.names(area) or rent_map.names()
    if not in_area:
        return None, "none", None

    hints = [
        name
        for name, _score, _index in process.extract(
            google_name, in_area, scorer=fuzz.WRatio, limit=HINT_COUNT
        )
    ]
    user = (
        f"Address: {listing.location.formatted_address}\n"
        f"Google neighborhood: {google_name}\n"
        f"Coordinates: {listing.location.lat}, {listing.location.lng}\n"
        f"Borough: {area or 'unknown'}\n\n"
        f"Closest names by spelling (hints only, may all be wrong): {', '.join(hints)}\n\n"
        f"Every heatmap name in this area:\n"
        + "\n".join(f"- {name}" for name in in_area)
    )

    try:
        answer = await structured(
            model=load_config().models.neighborhood_match,
            system=SYSTEM,
            user=user,
            output=NeighborhoodMatch,
            module="neighborhood_match",
            effort="low",
        )
    except Exception as exc:  # noqa: BLE001 - a scan never raises
        log.warning("neighborhood match failed for %r: %s", google_name, exc)
        return None, "none", None

    chosen = (answer.westegg_name or "").strip()
    confidence = answer.confidence if answer.confidence in ("high", "medium", "low") else "low"

    if chosen.lower() in ("", "none"):
        # A "none" is still an answer worth remembering, so we never ask twice.
        if store is not None:
            store.save_neighborhood_alias(google_name, None, confidence, "claude")
        return None, "claude", confidence

    # Guard: the model must return a name that is actually on the list.
    valid = next(
        (
            name
            for name in in_area
            if westegg.normalize_name(name) == westegg.normalize_name(chosen)
        ),
        None,
    )
    if valid is None:
        log.warning("neighborhood match invented the name %r; ignoring it", chosen)
        if store is not None:
            store.save_neighborhood_alias(google_name, None, "low", "claude")
        return None, "claude", "low"

    if store is not None:
        store.save_neighborhood_alias(google_name, valid, confidence, "claude")
    return valid, "claude", confidence


async def compare(
    listing: Listing, store=None, static_dir: Path | None = None
) -> ComparisonResult:
    """Compare this listing's rent with its neighborhood's. Never raises."""
    bucket = bed_bucket(listing.details.beds)

    try:
        rent_map = westegg.load_map(static_dir)
    except FileNotFoundError:
        return ComparisonResult(
            match_method="none",
            bed_bucket=bucket,
            note=f"{westegg.WESTEGG_RENTS_CSV} is missing; run the capture_westegg job",
        )
    except (OSError, ValueError) as exc:
        return ComparisonResult(
            match_method="none", bed_bucket=bucket, note=f"rent map unreadable: {exc}"
        )

    label = f"{SOURCE_LABEL}, {rent_map.period}" if rent_map.period else SOURCE_LABEL

    if bucket is None:
        return ComparisonResult(
            match_method="none",
            bed_bucket=None,
            statistic=rent_map.statistic,
            period=rent_map.period,
            note=f"{label}: no studio figures on the map",
        )

    name, method, confidence = await _match_neighborhood(listing, rent_map, store)
    if name is None:
        return ComparisonResult(
            match_method="none" if method == "none" else method,
            match_confidence=confidence if method == "claude" else None,
            bed_bucket=bucket,
            statistic=rent_map.statistic,
            period=rent_map.period,
            note=f"{label}: no matching neighborhood",
        )

    area = rent_map.rent(name, bucket)
    if area is None:
        return ComparisonResult(
            westegg_neighborhood=name,
            match_method=method,
            match_confidence=confidence if method == "claude" else None,
            bed_bucket=bucket,
            statistic=rent_map.statistic,
            period=rent_map.period,
            note=f"{label}: no {bucket} figure for {name}",
        )

    diff_usd, diff_pct = _diff(listing.details.rent_usd, area.rent_usd)
    return ComparisonResult(
        westegg_neighborhood=name,
        match_method=method,
        match_confidence=confidence if method == "claude" else None,
        bed_bucket=bucket,
        area_rent_usd=area.rent_usd,
        statistic=area.statistic,
        period=area.period,
        diff_usd=diff_usd,
        diff_pct=diff_pct,
        note=label,
    )
