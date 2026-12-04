"""Google Places API (New): what is near a building.

A thin client with no judgement in it. Deciding whether a result is a real NYC deli or
a CVS is the environment agent's job (scans/environment.py); this module only fetches
candidates and attaches walking times.
"""

from __future__ import annotations

import logging

from pydantic import BaseModel

from ..config import load_secrets
from .http import HttpError, post_json
from .routes import LatLng, walk_matrix

log = logging.getLogger(__name__)

NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
TEXT_URL = "https://places.googleapis.com/v1/places:searchText"

# At most 20 results per call, which is also the API's cap.
MAX_RESULTS = 20
FIELD_MASK = (
    "places.id,places.displayName,places.primaryType,places.types,places.location"
)


class Candidate(BaseModel):
    """One place the agent may choose, with its walking time already filled in."""

    place_id: str
    name: str
    primary_type: str | None = None
    types: list[str] = []
    lat: float
    lng: float
    walk_min: int | None = None
    walk_m: int | None = None


def _headers() -> dict[str, str]:
    key = load_secrets().google_maps_api_key
    if not key:
        raise HttpError("GOOGLE_MAPS_API_KEY is not set", retryable=False)
    return {
        "X-Goog-Api-Key": key,
        "X-Goog-FieldMask": FIELD_MASK,
        "Content-Type": "application/json",
    }


def _to_candidates(payload: dict) -> list[Candidate]:
    out: list[Candidate] = []
    for place in payload.get("places") or []:
        location = place.get("location") or {}
        place_id = place.get("id")
        name = (place.get("displayName") or {}).get("text")
        if not place_id or not name:
            continue
        if "latitude" not in location or "longitude" not in location:
            continue
        out.append(
            Candidate(
                place_id=str(place_id),
                name=str(name),
                primary_type=place.get("primaryType"),
                types=[str(t) for t in (place.get("types") or [])],
                lat=float(location["latitude"]),
                lng=float(location["longitude"]),
            )
        )
    return out


async def _with_walking(origin: LatLng, candidates: list[Candidate]) -> list[Candidate]:
    """Fill walk_min/walk_m with one Routes matrix call, then sort by walking time."""
    if not candidates:
        return []
    try:
        walks = await walk_matrix(origin, [(c.lat, c.lng) for c in candidates])
    except HttpError as exc:
        log.warning("walking times unavailable (%s); returning candidates unsorted", exc)
        return candidates

    filled: list[Candidate] = []
    for candidate, walk in zip(candidates, walks, strict=False):
        if walk is None:
            filled.append(candidate)
            continue
        minutes, metres = walk
        filled.append(candidate.model_copy(update={"walk_min": minutes, "walk_m": metres}))

    filled.sort(key=lambda c: (c.walk_min is None, c.walk_min or 0))
    return filled


async def nearby(
    lat: float, lng: float, types: list[str], radius_m: int
) -> list[Candidate]:
    """Places of the given Google types within `radius_m`, nearest walk first."""
    if not types:
        return []
    payload = await post_json(
        NEARBY_URL,
        json={
            "includedTypes": types,
            "maxResultCount": MAX_RESULTS,
            "rankPreference": "DISTANCE",
            "locationRestriction": {
                "circle": {
                    "center": {"latitude": lat, "longitude": lng},
                    "radius": float(radius_m),
                }
            },
        },
        headers=_headers(),
    )
    return await _with_walking((lat, lng), _to_candidates(payload))


async def text_search(
    query: str, lat: float, lng: float, radius_m: int
) -> list[Candidate]:
    """Free-text place search, biased to the building's surroundings."""
    if not query.strip():
        return []
    payload = await post_json(
        TEXT_URL,
        json={
            "textQuery": query,
            "maxResultCount": MAX_RESULTS,
            "locationBias": {
                "circle": {
                    "center": {"latitude": lat, "longitude": lng},
                    "radius": float(radius_m),
                }
            },
        },
        headers=_headers(),
    )
    return await _with_walking((lat, lng), _to_candidates(payload))
