"""Turn an address into coordinates, a neighborhood, a borough and a tax lot.

Google Geocoding gives coordinates, the formatted address, neighborhood, ZIP and
borough; NYC GeoSearch (no key needed) gives BBL and BIN. Results outside the five
boroughs are rejected. Everything is cached permanently: same address, same answer.
"""

from __future__ import annotations

import re

from ..config import load_secrets
from ..models import Borough, Location, ParsedListing
from ..tools.http import HttpError, get_json

GOOGLE_GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
GEOSEARCH_URL = "https://geosearch.planninglabs.nyc/v2/search"

# Google reports the borough as a sublocality, and the county as an
# administrative_area_level_2. Accept either spelling.
_BOROUGH_BY_NAME = {
    "manhattan": Borough.MANHATTAN,
    "new york county": Borough.MANHATTAN,
    "bronx": Borough.BRONX,
    "the bronx": Borough.BRONX,
    "bronx county": Borough.BRONX,
    "brooklyn": Borough.BROOKLYN,
    "kings county": Borough.BROOKLYN,
    "queens": Borough.QUEENS,
    "queens county": Borough.QUEENS,
    "staten island": Borough.STATEN_ISLAND,
    "richmond county": Borough.STATEN_ISLAND,
}
# Neighborhood names Google returns in place of a borough for some addresses.
_QUEENS_HINTS = {
    "astoria", "long island city", "flushing", "jamaica", "forest hills", "sunnyside",
    "ridgewood", "woodside", "elmhurst", "jackson heights", "rego park", "bayside",
}
_BROOKLYN_HINTS = {
    "williamsburg", "bushwick", "park slope", "bed-stuy", "bedford-stuyvesant",
    "crown heights", "greenpoint", "sunset park", "bay ridge", "flatbush", "dumbo",
}


def normalize_query(text: str) -> str:
    """The cache key: case- and punctuation-insensitive."""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def build_query(details: ParsedListing) -> str:
    """An address string for geocoding. The unit is deliberately left out."""
    parts = [details.street_address.strip()]
    parts.append((details.city_or_borough or "New York").strip())
    parts.append("NY")
    if details.zip:
        parts.append(details.zip.strip())
    return ", ".join(p for p in parts if p)


def _component(result: dict, *types: str) -> str | None:
    for component in result.get("address_components", []):
        if any(t in component.get("types", []) for t in types):
            return component.get("long_name")
    return None


def _borough_of(result: dict) -> Borough | None:
    for types in (
        ("sublocality_level_1", "sublocality"),
        ("administrative_area_level_2",),
        ("locality",),
    ):
        name = _component(result, *types)
        if name and name.strip().lower() in _BOROUGH_BY_NAME:
            return _BOROUGH_BY_NAME[name.strip().lower()]
    # Some Queens and Brooklyn addresses come back with only a neighborhood name.
    neighborhood = (_component(result, "neighborhood") or "").strip().lower()
    if neighborhood in _QUEENS_HINTS:
        return Borough.QUEENS
    if neighborhood in _BROOKLYN_HINTS:
        return Borough.BROOKLYN
    return None


async def google_geocode(query: str) -> Location | None:
    """Coordinates and address components, or None if the address is not in NYC."""
    secrets = load_secrets()
    if not secrets.google_maps_api_key:
        raise HttpError("GOOGLE_MAPS_API_KEY is not set", retryable=False)

    payload = await get_json(
        GOOGLE_GEOCODE_URL,
        params={"address": query, "key": secrets.google_maps_api_key, "region": "us"},
    )
    status = payload.get("status")
    if status == "ZERO_RESULTS":
        return None
    if status != "OK":
        raise HttpError(
            f"Geocoding API status {status}: {payload.get('error_message', '')}",
            retryable=status in ("OVER_QUERY_LIMIT", "UNKNOWN_ERROR"),
        )

    results = payload.get("results") or []
    if not results:
        return None
    result = results[0]
    geometry = result.get("geometry", {}).get("location", {})
    if "lat" not in geometry or "lng" not in geometry:
        return None

    borough = _borough_of(result)
    if borough is None:
        return None  # outside the five boroughs

    return Location(
        lat=float(geometry["lat"]),
        lng=float(geometry["lng"]),
        formatted_address=result.get("formatted_address", query),
        borough=borough,
        zip=_component(result, "postal_code"),
        neighborhood=_component(result, "neighborhood"),
    )


async def geosearch(query: str) -> tuple[str | None, str | None]:
    """(BBL, BIN) for an address, from NYC GeoSearch. No API key needed."""
    payload = await get_json(GEOSEARCH_URL, params={"text": query, "size": 1})
    features = payload.get("features") or []
    if not features:
        return None, None
    properties = features[0].get("properties", {})
    pad = properties.get("addendum", {}).get("pad", {})
    bbl = pad.get("bbl") or properties.get("pad_bbl")
    bin_ = pad.get("bin") or properties.get("pad_bin")
    return (str(bbl) if bbl else None), (str(bin_) if bin_ else None)


async def geocode(details: ParsedListing, store=None) -> Location | None:
    """Geocode a parsed listing's address. None means "not a usable NYC address"."""
    return await geocode_address(build_query(details), store=store)


async def geocode_address(query: str, store=None) -> Location | None:
    """Geocode a raw address string, through the permanent cache when a store is given.

    Also used by api.save_destination, which refuses a destination it cannot geocode.
    """
    cache_key = normalize_query(query)
    if store is not None:
        cached = store.get_geocode(cache_key)
        if cached is not None:
            return cached

    location = await google_geocode(query)
    if location is None:
        return None

    # A GeoSearch miss is not fatal: the BBL is an attribute, not the identity.
    try:
        bbl, bin_ = await geosearch(location.formatted_address or query)
    except HttpError:
        bbl, bin_ = None, None
    location = location.model_copy(update={"bbl": bbl, "bin": bin_})

    if store is not None:
        store.save_geocode(cache_key, location)
    return location
