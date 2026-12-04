"""Geocoding: coordinates and components from Google, BBL/BIN from NYC GeoSearch."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from rentsearch.geo.geocode import (
    GEOSEARCH_URL,
    GOOGLE_GEOCODE_URL,
    build_query,
    geocode,
    geocode_address,
    normalize_query,
)
from rentsearch.models import Borough, ParsedListing
from rentsearch.tools import http
from rentsearch.tools.http import HttpError
from rentsearch.store import Store


@pytest.fixture(autouse=True)
def _keys_and_instant_backoff(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-key")
    monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)


def google(
    *,
    lat: float = 40.7963,
    lng: float = -73.9714,
    formatted: str = "305 W 98th St, New York, NY 10025, USA",
    components: list[tuple[str, list[str]]] | None = None,
    status: str = "OK",
) -> dict[str, Any]:
    if components is None:
        components = [
            ("10025", ["postal_code"]),
            ("Upper West Side", ["neighborhood"]),
            ("Manhattan", ["sublocality_level_1", "sublocality"]),
            ("New York County", ["administrative_area_level_2"]),
        ]
    if status != "OK":
        return {"status": status, "results": []}
    return {
        "status": "OK",
        "results": [
            {
                "formatted_address": formatted,
                "geometry": {"location": {"lat": lat, "lng": lng}},
                "address_components": [
                    {"long_name": name, "types": types} for name, types in components
                ],
            }
        ],
    }


def geosearch_hit(bbl: str = "1018670042", bin_: str = "1055123") -> dict[str, Any]:
    return {
        "features": [
            {"properties": {"addendum": {"pad": {"bbl": bbl, "bin": bin_}}}}
        ]
    }


def mock_both(google_payload: dict, geosearch_payload: dict | None = None):
    respx.get(GOOGLE_GEOCODE_URL).mock(return_value=httpx.Response(200, json=google_payload))
    respx.get(GEOSEARCH_URL).mock(
        return_value=httpx.Response(200, json=geosearch_payload or geosearch_hit())
    )


# ---------- query building ----------


def test_the_unit_is_left_out_of_the_geocoding_query():
    details = ParsedListing(street_address="305 W 98th St", unit="4B", rent_usd=3400, beds=1)
    query = build_query(details)
    assert "4B" not in query
    assert query == "305 W 98th St, New York, NY"


def test_borough_and_zip_are_included_when_known():
    details = ParsedListing(
        street_address="42-15 Crescent St",
        city_or_borough="Queens",
        zip="11101",
        rent_usd=2900,
        beds=1,
    )
    assert build_query(details) == "42-15 Crescent St, Queens, NY, 11101"


def test_normalize_query_is_the_cache_key():
    assert normalize_query("305 W 98th St, New York, NY") == normalize_query(
        "  305   w 98TH st , New York,  ny "
    )


# ---------- the five boroughs ----------


@respx.mock
@pytest.mark.parametrize(
    "borough_name,types,expected",
    [
        ("Manhattan", ["sublocality_level_1"], Borough.MANHATTAN),
        ("Brooklyn", ["sublocality_level_1"], Borough.BROOKLYN),
        ("Queens", ["sublocality_level_1"], Borough.QUEENS),
        ("The Bronx", ["sublocality_level_1"], Borough.BRONX),
        ("Staten Island", ["sublocality_level_1"], Borough.STATEN_ISLAND),
        ("Kings County", ["administrative_area_level_2"], Borough.BROOKLYN),
        ("Richmond County", ["administrative_area_level_2"], Borough.STATEN_ISLAND),
        ("Bronx County", ["administrative_area_level_2"], Borough.BRONX),
    ],
)
async def test_borough_is_read_from_either_spelling(borough_name, types, expected):
    mock_both(google(components=[(borough_name, types)]))
    location = await geocode_address("somewhere in nyc")
    assert location is not None
    assert location.borough == expected


@respx.mock
async def test_a_hyphenated_queens_address_geocodes_with_its_bbl():
    mock_both(
        google(
            lat=40.7516,
            lng=-73.9403,
            formatted="42-15 Crescent St, Long Island City, NY 11101, USA",
            components=[
                ("11101", ["postal_code"]),
                ("Long Island City", ["neighborhood"]),
                ("Queens", ["sublocality_level_1", "sublocality"]),
            ],
        ),
        geosearch_hit(bbl="4004030015", bin_="4005678"),
    )
    details = ParsedListing(
        street_address="42-15 Crescent St", city_or_borough="Queens", rent_usd=2900, beds=1
    )
    location = await geocode(details)
    assert location.bbl == "4004030015"
    assert location.borough == Borough.QUEENS
    assert location.neighborhood == "Long Island City"


@respx.mock
async def test_a_queens_neighborhood_without_a_borough_component_still_resolves():
    """Google sometimes returns only the neighborhood for these addresses."""
    mock_both(google(components=[("Astoria", ["neighborhood"])]))
    location = await geocode_address("31-01 Ditmars Blvd")
    assert location.borough == Borough.QUEENS


# ---------- rejections ----------


@respx.mock
async def test_an_address_outside_the_five_boroughs_returns_none():
    mock_both(
        google(
            lat=40.7440,
            lng=-74.0324,
            formatted="123 Washington St, Hoboken, NJ 07030, USA",
            components=[
                ("07030", ["postal_code"]),
                ("Hoboken", ["locality"]),
                ("Hudson County", ["administrative_area_level_2"]),
            ],
        )
    )
    assert await geocode_address("123 Washington St, Hoboken, NJ") is None


@respx.mock
async def test_zero_results_returns_none():
    respx.get(GOOGLE_GEOCODE_URL).mock(
        return_value=httpx.Response(200, json=google(status="ZERO_RESULTS"))
    )
    assert await geocode_address("not a real place at all") is None


@respx.mock
async def test_a_result_without_coordinates_returns_none():
    payload = google()
    payload["results"][0]["geometry"] = {}
    respx.get(GOOGLE_GEOCODE_URL).mock(return_value=httpx.Response(200, json=payload))
    assert await geocode_address("weird") is None


@respx.mock
async def test_over_query_limit_is_retryable():
    respx.get(GOOGLE_GEOCODE_URL).mock(
        return_value=httpx.Response(200, json=google(status="OVER_QUERY_LIMIT"))
    )
    with pytest.raises(HttpError) as exc:
        await geocode_address("anything")
    assert exc.value.retryable is True


@respx.mock
async def test_a_bad_request_status_is_not_retryable():
    respx.get(GOOGLE_GEOCODE_URL).mock(
        return_value=httpx.Response(200, json=google(status="REQUEST_DENIED"))
    )
    with pytest.raises(HttpError) as exc:
        await geocode_address("anything")
    assert exc.value.retryable is False


async def test_a_missing_api_key_is_reported_clearly(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    monkeypatch.setattr(
        "rentsearch.geo.geocode.load_secrets", lambda: __import__(
            "rentsearch.config", fromlist=["Secrets"]
        ).Secrets()
    )
    with pytest.raises(HttpError, match="GOOGLE_MAPS_API_KEY"):
        await geocode_address("anything")


# ---------- GeoSearch is not fatal ----------


@respx.mock
async def test_a_geosearch_miss_still_yields_a_location():
    """The BBL is an attribute, not the building's identity."""
    mock_both(google(), {"features": []})
    location = await geocode_address("305 W 98th St")
    assert location is not None
    assert location.bbl is None


@respx.mock
async def test_a_geosearch_outage_still_yields_a_location():
    respx.get(GOOGLE_GEOCODE_URL).mock(return_value=httpx.Response(200, json=google()))
    respx.get(GEOSEARCH_URL).mock(return_value=httpx.Response(500))
    location = await geocode_address("305 W 98th St")
    assert location is not None
    assert location.bbl is None


# ---------- caching ----------


@respx.mock
async def test_the_cache_makes_the_same_address_free(store: Store):
    google_route = respx.get(GOOGLE_GEOCODE_URL).mock(
        return_value=httpx.Response(200, json=google())
    )
    respx.get(GEOSEARCH_URL).mock(return_value=httpx.Response(200, json=geosearch_hit()))

    first = await geocode_address("305 W 98th St, New York, NY", store=store)
    second = await geocode_address("305  W  98th  St,  new york, ny", store=store)

    assert first == second
    assert google_route.call_count == 1, "the second lookup must come from the cache"


@respx.mock
async def test_an_uncacheable_miss_is_not_stored(store: Store):
    respx.get(GOOGLE_GEOCODE_URL).mock(
        return_value=httpx.Response(200, json=google(status="ZERO_RESULTS"))
    )
    assert await geocode_address("nowhere", store=store) is None
    assert store.get_geocode(normalize_query("nowhere")) is None
