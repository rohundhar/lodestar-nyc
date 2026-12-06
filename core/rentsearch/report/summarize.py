"""Claude's one-line verdict on a listing, with pros and cons.

The input is a compact view of the enriched listing plus the flags code computed, so the
verdict can never contradict the flags beside it on the dashboard.

# SPEC: Claude returns a ReportDraft, not a ListingReport. ListingReport carries `flags`,
# which the spec itself says are "computed by code" -- under structured outputs Claude
# would have to emit them. Code composes the final report; see models.ListingReport.compose.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from ..config import load_config
from ..llm import structured
from ..models import EnrichedListing, Flag, ListingReport, ReportDraft

log = logging.getLogger(__name__)

SYSTEM = """\
You write a one-line verdict on a New York City apartment listing for the renter who is
considering it, plus up to three pros and up to three cons.

You are given everything that is known about the listing as JSON, including flags that
have already been computed from the data.

Rules:
- Use ONLY facts present in the input. Never estimate, infer or invent a number, a
  distance, a price or a fact. If something is absent, do not mention it.
- The verdict is at most 120 characters: what matters most about this listing, in plain
  language. No marketing tone, no exclamation marks.
- Pros and cons are short phrases, not sentences, and must not repeat each other.
- Prefer the concrete over the vague: "4 min to Westside Market" beats "good location".
- A flood zone, open class C violations and a long commute are serious; say so plainly.
- Do not restate every flag. Choose what a renter would most want to know.
- Do not recommend applying, contacting a broker, or acting quickly.
"""


def _compact(enriched: EnrichedListing, flags: list[Flag]) -> dict[str, Any]:
    """The listing as the summarizer sees it.

    Deliberately not the whole EnrichedListing: a full dump is mostly identifiers and
    repeated violation text, which costs tokens and buries the facts that matter.
    """
    listing = enriched.listing
    building = enriched.building
    environment = enriched.environment
    comparison = enriched.comparison

    payload: dict[str, Any] = {
        "address": listing.location.formatted_address,
        "unit": listing.details.unit,
        "neighborhood": listing.location.neighborhood,
        "rent_usd": listing.details.rent_usd,
        "beds": listing.details.beds,
        "baths": listing.details.baths,
        "sqft": listing.details.sqft,
        "no_fee": listing.details.no_fee,
        "seen_on": sorted({sighting.source.label for sighting in listing.sightings}),
        "flags": [{"kind": f.kind, "code": f.code, "text": f.text} for f in flags],
    }

    if building is not None and building.flood is not None:
        # The distance is None when neither flood map could be read, which is the normal
        # state until the datasets are built. `round(None)` raised here and, because
        # this ran outside summarize()'s try, took the whole listing down with it.
        nearest = building.flood.distance_to_nearest_m
        payload["flood"] = {"status": building.flood.status}
        if nearest is not None:
            payload["flood"]["metres_to_nearest_zone"] = round(nearest)
        else:
            payload["flood"]["note"] = "the flood maps are unavailable; status is unknown"
    if building is not None and building.rent_stab is not None:
        payload["rent_stabilized_building"] = building.rent_stab.building_on_list
    if building is not None and building.violations is not None:
        payload["violations"] = {
            "open_count": building.violations.open_count,
            "counts_by_class": building.violations.counts_by_class,
            "in_this_unit": len(building.violations.in_listing_unit),
            "window_years": building.violations.window_years,
        }

    if environment is not None and environment.places:
        payload["nearby"] = {
            category: [
                {"name": place.name, "walk_min": place.walk_min}
                | ({"lines": place.lines} if place.lines else {})
                for place in found
            ]
            for category, found in environment.places.items()
            if found
        }
        if environment.method == "fallback":
            payload["nearby_note"] = (
                "these are the nearest raw search results; they were not vetted"
            )

    if enriched.commutes:
        payload["commutes"] = [
            {
                "to": commute.destination_name,
                "transit_min": commute.transit_min,
                "transfers": commute.transfers,
                "lines": commute.lines,
            }
            for commute in enriched.commutes
        ]

    if comparison is not None and comparison.area_rent_usd is not None:
        payload["area_comparison"] = {
            "neighborhood": comparison.westegg_neighborhood,
            "statistic": comparison.statistic,
            "area_rent_usd": comparison.area_rent_usd,
            "diff_usd": comparison.diff_usd,
            "diff_pct": comparison.diff_pct,
            "bed_bucket": comparison.bed_bucket,
            "uncertain_match": comparison.match_confidence == "low",
        }

    errors = [
        error.part
        for error in (
            list(building.errors if building else [])
            + list(environment.errors if environment else [])
        )
    ]
    if errors:
        payload["data_gaps"] = sorted(set(errors))

    return payload


async def summarize(enriched: EnrichedListing, flags: list[Flag]) -> ListingReport:
    """A verdict with pros and cons. Never raises: a listing is worth showing without one.

    Building the payload is inside the try on purpose. It used to sit outside, so a bug
    in it escaped this function, propagated out of the orchestrator's enrich step, and
    discarded every scan the listing had already paid for.
    """
    try:
        payload = _compact(enriched, flags)
        draft = await structured(
            model=load_config().models.report,
            system=SYSTEM,
            user=json.dumps(payload, separators=(",", ":"), default=str),
            output=ReportDraft,
            module="summarize",
            effort="low",
        )
    except Exception as exc:  # noqa: BLE001 - a listing is still worth showing
        log.warning("summary failed for %s: %s", enriched.listing.listing_id, exc)
        return _from_flags(flags)

    return ListingReport.compose(draft, flags)


def _from_flags(flags: list[Flag]) -> ListingReport:
    """A report built from the flags alone, when Claude is unavailable."""
    bad = [f.text for f in flags if f.kind == "bad"]
    warn = [f.text for f in flags if f.kind == "warn"]
    good = [f.text for f in flags if f.kind == "good"]

    if bad:
        verdict = bad[0]
    elif good:
        verdict = good[0]
    elif warn:
        verdict = warn[0]
    else:
        verdict = "No flags raised."

    return ListingReport.compose(
        ReportDraft(verdict=verdict, pros=good[:3], cons=(bad + warn)[:3]), flags
    )
