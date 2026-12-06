"""What is within walking distance: groceries, subway, coffee, delis, parks, libraries.

Subway is plain code -- a station exists or it does not, and its lines are a matter of
record. The other five categories need judgement that rules cannot express (a bodega is
not a CVS; an NYPL branch is not a university library), so a Claude agent chooses from
candidates that code fetched, and code supplies every number.

Results are never cut off at a "reasonable" distance: the agent widens its search until
something qualifies, and the dashboard decides what counts as near or far.

# SPEC: the spec's chokepoint for "every submitted place_id must have been returned by a
# tool in this session" was the forced `submit` tool. With structured outputs there is no
# submit tool, so that guard lives here, applied to the parsed answer -- see `_resolve`,
# which drops any reference the tools never handed out. The agent also never sees a
# place_id: it picks places by a short integer ref, because transcribing a 27-character
# opaque id is something models get wrong (see _agent_tools).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from ..config import load_config
from ..llm import AgentTool, AgentTurnLimit, structured
from ..models import (
    AGENT_CATEGORIES,
    EnvironmentScan,
    Listing,
    NearbyPlace,
    PlaceCategory,
    ScanError,
    now_nyc,
)
from ..tools import places, routes, subway
from ..tools.http import HttpError
from ..tools.places import Candidate

log = logging.getLogger(__name__)

MAX_TURNS = 12
MAX_TOOL_CALLS = 15
# Rank this many stations by straight-line distance, then keep the shortest walks.
SUBWAY_CANDIDATES = 6

STARTING_TYPES: dict[str, list[str]] = {
    "grocery": ["supermarket", "grocery_store"],
    "deli": ["deli", "convenience_store"],
    "coffee": ["coffee_shop", "cafe"],
    "park": ["park"],
    "library": ["library"],
}

SYSTEM = """\
You choose which nearby places count, for a renter looking at an apartment in New York
City. Code has already fetched candidates and measured every walking time; your only job
is to decide which candidates genuinely qualify.

Call search_nearby or search_text to find candidates, then return the ones that qualify.

What each category means:
- grocery: a supermarket or full grocery store where someone does a weekly shop --
  Trader Joe's, Whole Foods, C-Town, Key Food, Food Bazaar, Lidl, Fairway. NOT delis,
  bodegas, pharmacies, liquor stores or specialty shops.
- deli: an independent New York deli or bodega -- the corner store for a sandwich, a
  coffee and a carton of milk. NOT a chain: exclude CVS, Duane Reade, Walgreens,
  Rite Aid, 7-Eleven, Walmart, Target and petrol-station shops.
- coffee: a cafe or coffee shop someone would actually sit in or stop at.
- park: a public park or playground.
- library: a FREE public library branch -- New York Public Library, Brooklyn Public
  Library, Queens Public Library. NOT a university, school, law or private library.

Rules:
- Return up to 3 places per category, the closest qualifying ones first.
- Never reject a place for being far away. If nothing qualifies within the current
  radius, call the tool again with a larger radius_m (it doubles well: 800, 1600, 3200,
  4000) until at least one place qualifies in every category.
- Identify each place by the `ref` number the tool gave it. Never invent a ref, and never
  return one a tool did not hand you.
- Give a short why_kept for each place, such as "independent bodega" or "NYPL branch".
- Judge from the place's name and types. Do not report walking times or distances
  yourself; code fills those in.
"""


class Registry:
    """The candidates the tools returned this session, numbered.

    A `ref` is the only handle the agent gets on a place; everything else -- the name,
    the coordinates, the walking time -- is read back from here, so the model cannot
    report a number code did not measure.
    """

    def __init__(self) -> None:
        self._by_ref: dict[int, Candidate] = {}
        self._refs: dict[str, int] = {}

    def add(self, candidate: Candidate) -> int:
        """Number a candidate, reusing its ref if a previous search already returned it."""
        existing = self._refs.get(candidate.place_id)
        if existing is not None:
            # Keep whichever copy carries a walking time.
            if self._by_ref[existing].walk_min is None and candidate.walk_min is not None:
                self._by_ref[existing] = candidate
            return existing
        ref = len(self._by_ref) + 1
        self._by_ref[ref] = candidate
        self._refs[candidate.place_id] = ref
        return ref

    def get(self, ref: int) -> Candidate | None:
        return self._by_ref.get(ref)

    def __len__(self) -> int:
        return len(self._by_ref)


class AgentPlace(BaseModel):
    """One place the agent kept. Code resolves everything else from tool data."""

    category: Literal["grocery", "coffee", "deli", "park", "library"]
    ref: int
    name: str = ""
    why_kept: str = ""


class AgentPlaces(BaseModel):
    places: list[AgentPlace] = []


# ---------- subway: plain code ----------


async def subway_places(
    listing: Listing, static_dir: Path | None = None
) -> tuple[list[NearbyPlace], list[ScanError]]:
    """The 3 station complexes with the shortest walks, lines merged per complex."""
    origin = (listing.location.lat, listing.location.lng)
    keep = load_config().scan.places_per_category

    try:
        candidates = subway.nearest(*origin, SUBWAY_CANDIDATES, static_dir=static_dir)
    except FileNotFoundError:
        return [], [
            ScanError(
                part="places:subway",
                message=f"{subway.SUBWAY_STATIONS_CSV} is missing; run setup_subway",
                retryable=False,
            )
        ]
    if not candidates:
        return [], []

    try:
        walks = await routes.walk_matrix(origin, [(s.lat, s.lng) for s in candidates])
    except HttpError as exc:
        return [], [
            ScanError(part="places:subway", message=str(exc), retryable=exc.retryable)
        ]

    found: list[NearbyPlace] = []
    for station, walk in zip(candidates, walks, strict=False):
        if walk is None:
            continue
        minutes, metres = walk
        found.append(
            NearbyPlace(
                category="subway",
                name=station.stop_name,
                place_id=None,  # stations are not Google places
                lat=station.lat,
                lng=station.lng,
                walk_min=minutes,
                walk_m=metres,
                lines=station.daytime_routes,
            )
        )
    found.sort(key=lambda p: p.walk_min)
    return found[:keep], []


# ---------- the agent ----------


def _agent_tools(
    listing: Listing, registry: Registry, calls: list[str]
) -> list[AgentTool]:
    """search_nearby and search_text, both numbering every candidate they return.

    # SPEC: the spec has the agent return Google `place_id`s. Those are 27-character
    # opaque strings, and asking a model to transcribe one is asking for trouble: a real
    # run produced ids with the 16-character prefix duplicated, ids with the place's name
    # spliced into them, and well-formed ids that no tool had returned. Each candidate
    # gets a short integer `ref` instead, which cannot drift into a different place and
    # is rejected outright if out of range. The place_id never reaches the model.
    """
    lat, lng = listing.location.lat, listing.location.lng
    config = load_config()

    def record(found: list[Candidate]) -> list[dict]:
        rows = []
        for candidate in found:
            ref = registry.add(candidate)
            rows.append(
                {
                    "ref": ref,
                    "name": candidate.name,
                    "primary_type": candidate.primary_type,
                    "types": candidate.types[:8],
                    "walk_min": candidate.walk_min,
                    "walk_m": candidate.walk_m,
                }
            )
        return rows

    def clamp(radius: object) -> int:
        try:
            value = int(radius)
        except (TypeError, ValueError):
            value = config.scan.start_radius_m
        return max(100, min(value, config.scan.max_radius_m))

    async def run_nearby(payload: dict) -> list[dict]:
        category = str(payload.get("category", ""))
        calls.append(f"nearby:{category}")
        types = payload.get("included_types") or STARTING_TYPES.get(category) or []
        found = await places.nearby(lat, lng, [str(t) for t in types],
                                    clamp(payload.get("radius_m")))
        return record(found)

    async def run_text(payload: dict) -> list[dict]:
        category = str(payload.get("category", ""))
        calls.append(f"text:{category}")
        found = await places.text_search(
            str(payload.get("query", "")), lat, lng, clamp(payload.get("radius_m"))
        )
        return record(found)

    categories = list(STARTING_TYPES)
    return [
        AgentTool(
            name="search_nearby",
            description=(
                "Find places of given Google Places types near the apartment. Returns up "
                "to 20 candidates with walking times already measured."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": categories},
                    "included_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Google Places types, e.g. ['supermarket'].",
                    },
                    "radius_m": {
                        "type": "integer",
                        "description": (
                            f"Search radius in metres, "
                            f"{config.scan.start_radius_m}-{config.scan.max_radius_m}."
                        ),
                    },
                },
                "required": ["category", "included_types", "radius_m"],
            },
            run=run_nearby,
        ),
        AgentTool(
            name="search_text",
            description=(
                "Free-text place search near the apartment, for when types alone are too "
                "blunt (for example 'bodega' or 'public library branch')."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": categories},
                    "query": {"type": "string"},
                    "radius_m": {"type": "integer"},
                },
                "required": ["category", "query", "radius_m"],
            },
            run=run_text,
        ),
    ]


def _resolve(
    answer: AgentPlaces, registry: Registry
) -> dict[PlaceCategory, list[NearbyPlace]]:
    """Turn the agent's choices into NearbyPlaces, using only tool-supplied numbers.

    A ref the tools never handed out is dropped: it was invented.
    """
    keep = load_config().scan.places_per_category
    grouped: dict[PlaceCategory, list[NearbyPlace]] = {}

    for choice in answer.places:
        candidate = registry.get(choice.ref)
        if candidate is None:
            log.warning(
                "environment agent returned ref %s, which no tool handed out "
                "(it offered 1-%d); dropping it",
                choice.ref,
                len(registry),
            )
            continue
        if candidate.walk_min is None or candidate.walk_m is None:
            continue
        grouped.setdefault(choice.category, []).append(
            NearbyPlace(
                category=choice.category,
                name=candidate.name,       # the tool's name, not the agent's
                place_id=candidate.place_id,
                lat=candidate.lat,
                lng=candidate.lng,
                walk_min=candidate.walk_min,
                walk_m=candidate.walk_m,
                why_kept=choice.why_kept or None,
            )
        )

    for category, found in grouped.items():
        deduped: dict[str, NearbyPlace] = {}
        for place in found:
            deduped.setdefault(place.place_id or place.name, place)
        ordered = sorted(deduped.values(), key=lambda p: p.walk_min)
        grouped[category] = ordered[:keep]
    return grouped


async def _fallback(
    listing: Listing, only: list[str] | None = None
) -> tuple[dict[PlaceCategory, list[NearbyPlace]], list[ScanError]]:
    """The 3 nearest raw Places results per category, with no judgement applied.

    `only` limits it to named categories, so a mostly-successful agent run can be topped
    up without discarding the choices it did make.
    """
    config = load_config()
    lat, lng = listing.location.lat, listing.location.lng
    grouped: dict[PlaceCategory, list[NearbyPlace]] = {}
    errors: list[ScanError] = []
    wanted = list(only) if only is not None else list(STARTING_TYPES)

    async def one(category: str) -> None:
        radius = config.scan.start_radius_m
        while radius <= config.scan.max_radius_m:
            try:
                found = await places.nearby(lat, lng, STARTING_TYPES[category], radius)
            except HttpError as exc:
                errors.append(
                    ScanError(
                        part=f"places:{category}", message=str(exc), retryable=exc.retryable
                    )
                )
                return
            if found:
                grouped[category] = [
                    NearbyPlace(
                        category=category,
                        name=c.name,
                        place_id=c.place_id,
                        lat=c.lat,
                        lng=c.lng,
                        walk_min=c.walk_min or 0,
                        walk_m=c.walk_m or 0,
                    )
                    for c in found[: config.scan.places_per_category]
                    if c.walk_min is not None
                ]
                return
            radius *= 2

    await asyncio.gather(*(one(category) for category in wanted))
    return grouped, errors


async def environment_scan(
    listing: Listing, static_dir: Path | None = None
) -> EnvironmentScan:
    """Scan one building's surroundings. Never raises."""
    config = load_config()
    errors: list[ScanError] = []
    registry = Registry()
    calls: list[str] = []
    method: Literal["agent", "fallback"] = "agent"

    subway_task = asyncio.ensure_future(subway_places(listing, static_dir))

    user = (
        f"Apartment: {listing.location.formatted_address}\n"
        f"Coordinates: {listing.location.lat}, {listing.location.lng}\n"
        f"Neighborhood: {listing.location.neighborhood or 'unknown'}\n\n"
        f"Find the qualifying places in each of these categories: "
        f"{', '.join(STARTING_TYPES)}.\n"
        f"Start with a radius of {config.scan.start_radius_m} m and widen if needed."
    )

    try:
        answer = await structured(
            model=config.models.environment_agent,
            system=SYSTEM,
            user=user,
            output=AgentPlaces,
            tools=_agent_tools(listing, registry, calls),
            max_turns=MAX_TURNS,
            max_tool_calls=MAX_TOOL_CALLS,
            module="environment_agent",
            effort="medium",
        )
        grouped = _resolve(answer, registry)
    except Exception as exc:  # noqa: BLE001 - a scan never raises
        # The agent failed or hit its turn limit: fall back wholesale.
        log.warning("environment agent failed (%s); using the raw Places fallback", exc)
        errors.append(ScanError(part="places:agent", message=str(exc), retryable=False))
        method = "fallback"
        grouped, fallback_errors = await _fallback(listing)
        errors.extend(fallback_errors)
    else:
        # The agent answered but qualified nothing in some category. Top up just those
        # rather than throwing away the choices it did make.
        missing = [c for c in STARTING_TYPES if not grouped.get(c)]
        if missing:
            log.info("environment agent qualified nothing for %s; topping up", missing)
            errors.append(
                ScanError(
                    part=f"places:{','.join(missing)}",
                    message=(
                        "the agent qualified no place in "
                        f"{', '.join(missing)}; showing the nearest raw results"
                    ),
                    retryable=False,
                )
            )
            topped_up, fallback_errors = await _fallback(listing, only=missing)
            grouped.update(topped_up)
            errors.extend(fallback_errors)

    subway_found, subway_errors = await subway_task
    errors.extend(subway_errors)
    if subway_found:
        grouped["subway"] = subway_found

    return EnvironmentScan(
        building_key=listing.building_key,
        scanned_at=now_nyc(),
        places=grouped,
        method=method,
        errors=errors,
    )


def is_cacheable(scan: EnvironmentScan) -> bool:
    """Do not cache a transient failure for the full 90-day TTL."""
    return not any(error.retryable for error in scan.errors)
