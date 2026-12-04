"""The whole pipeline against fakes -- the spec's phase-7 pass bar.

Two alerts carrying five listings, of which one is the same apartment advertised on two
sites and two are different units in one building, give four listings over three
buildings. A second run must add nothing.
"""

from __future__ import annotations

from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

import httpx
import pytest
import respx

from rentsearch import llm
from rentsearch.geo.geocode import GEOSEARCH_URL, GOOGLE_GEOCODE_URL
from rentsearch.ingest.parse_alert import AlertDraft, ListingDraft
from rentsearch.models import NYC_TZ, ReportDraft
from rentsearch.orchestrator import run
from rentsearch.scans.comparison import NeighborhoodMatch
from rentsearch.scans.environment import AgentPlace, AgentPlaces
from rentsearch.store import Store
from rentsearch.tools import http, rent_stab, subway, westegg
from rentsearch.tools.hpd import DATASET_URL
from rentsearch.tools.places import NEARBY_URL, TEXT_URL
from rentsearch.tools.routes import MATRIX_URL, ROUTES_URL
from tests.conftest import sample_destination
from tests.test_gmail_imap import FakeIMAP

STATIC = Path(__file__).parent / "fixtures" / "static"

# ---- the three buildings in the fixture mailbox ----
BUILDINGS = {
    "305 W 98th St": {
        "lat": 40.7963, "lng": -73.9714, "bbl": "1018670042",
        "formatted": "305 W 98th St, New York, NY 10025, USA",
        "neighborhood": "Upper West Side",
    },
    "120 W 97th St": {
        "lat": 40.7951, "lng": -73.9686, "bbl": "1021430015",
        "formatted": "120 W 97th St, New York, NY 10025, USA",
        "neighborhood": "Upper West Side",
    },
    "1 Wall St": {
        "lat": 40.7074, "lng": -74.0113, "bbl": "1000470001",
        "formatted": "1 Wall St, New York, NY 10005, USA",
        "neighborhood": "Financial District",
    },
}

# ---- the five listings across two alerts ----
STREETEASY_ROWS = [
    ("305 W 98th St", "4B", 3400, 1.0),
    ("305 W 98th St", "7C", 4100, 2.0),   # a second unit in the same building
    ("120 W 97th St", "12C", 3900, 1.0),
]
CORCORAN_ROWS = [
    ("305 W 98th St", "Apt 4B", 3400, 1.0),  # the same apartment, another site
    ("1 Wall St", "30A", 5200, 1.0),
]


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-key")
    monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)
    for module in (rent_stab, subway, westegg):
        module._load.cache_clear()
    from rentsearch.tools import flood

    flood._load.cache_clear()
    yield


def alert_bytes(message_id: str, sender: str, rows: list[tuple]) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = message_id
    msg["From"] = sender
    msg["Subject"] = "New listings"
    msg["Date"] = "Tue, 01 Dec 2026 06:00:00 -0500"
    body = "\n".join(f"{addr} #{unit} ${rent:,} {beds} bed" for addr, unit, rent, beds in rows)
    msg.set_content(body)
    return msg.as_bytes()


@pytest.fixture
def mailbox() -> FakeIMAP:
    return FakeIMAP(
        {
            "INBOX": [
                alert_bytes("<se-1@streeteasy.com>", "StreetEasy <a@streeteasy.com>",
                            STREETEASY_ROWS)
            ],
            "RentSearch": [
                alert_bytes("<corc-1@corcoran.com>", "Corcoran <a@corcoran.com>",
                            CORCORAN_ROWS)
            ],
        }
    )


def _geocode_response(request: httpx.Request) -> httpx.Response:
    address = dict(request.url.params).get("address", "")
    for key, info in BUILDINGS.items():
        if key.lower() in address.lower():
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "results": [
                        {
                            "formatted_address": info["formatted"],
                            "geometry": {
                                "location": {"lat": info["lat"], "lng": info["lng"]}
                            },
                            "address_components": [
                                {"long_name": info["neighborhood"], "types": ["neighborhood"]},
                                {"long_name": "Manhattan",
                                 "types": ["sublocality_level_1", "sublocality"]},
                                {"long_name": "10025", "types": ["postal_code"]},
                            ],
                        }
                    ],
                },
            )
    return httpx.Response(200, json={"status": "ZERO_RESULTS", "results": []})


def _geosearch_response(request: httpx.Request) -> httpx.Response:
    text = dict(request.url.params).get("text", "")
    for key, info in BUILDINGS.items():
        if key.lower() in text.lower():
            return httpx.Response(
                200,
                json={
                    "features": [
                        {"properties": {"addendum": {"pad": {"bbl": info["bbl"],
                                                              "bin": "1000001"}}}}
                    ]
                },
            )
    return httpx.Response(200, json={"features": []})


PLACE_RESULTS = {
    "places": [
        {
            "id": f"p-{i}",
            "displayName": {"text": name},
            "primaryType": kind,
            "types": [kind],
            "location": {"latitude": 40.795 + i / 1000, "longitude": -73.972},
        }
        for i, (name, kind) in enumerate(
            [
                ("Westside Market", "grocery_store"),
                ("Tony's Deli", "deli"),
                ("Joe Coffee", "coffee_shop"),
                ("Riverside Park", "park"),
                ("NYPL Bloomingdale", "library"),
            ]
        )
    ]
}


def mock_http() -> None:
    respx.get(GOOGLE_GEOCODE_URL).mock(side_effect=_geocode_response)
    respx.get(GEOSEARCH_URL).mock(side_effect=_geosearch_response)
    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=[]))
    respx.post(NEARBY_URL).mock(return_value=httpx.Response(200, json=PLACE_RESULTS))
    respx.post(TEXT_URL).mock(return_value=httpx.Response(200, json=PLACE_RESULTS))
    respx.post(MATRIX_URL).mock(
        side_effect=lambda request: httpx.Response(
            200,
            json=[
                {
                    "originIndex": 0, "destinationIndex": i,
                    "duration": f"{180 + i * 60}s", "distanceMeters": 200 + i * 90,
                    "condition": "ROUTE_EXISTS",
                }
                for i in range(20)
            ],
        )
    )
    respx.post(ROUTES_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "routes": [
                    {
                        "duration": "1680s",
                        "legs": [
                            {
                                "steps": [
                                    {"travelMode": "WALK", "staticDuration": "300s"},
                                    {"travelMode": "TRANSIT",
                                     "transitDetails": {"transitLine": {"nameShort": "1"}}},
                                ]
                            }
                        ],
                    }
                ]
            },
        )
    )


def mock_llm(fake: llm.FakeLLM) -> None:
    def parse(user: str) -> AlertDraft:
        rows = CORCORAN_ROWS if "1 Wall St" in user else STREETEASY_ROWS
        return AlertDraft(
            listings=[
                ListingDraft(street_address=addr, unit=unit, rent_usd=rent, beds=beds)
                for addr, unit, rent, beds in rows
            ]
        )

    fake.put("parse_alert", "default", parse)
    fake.put(
        "environment_agent",
        "default",
        AgentPlaces(
            places=[
                AgentPlace(category=category, place_id=f"p-{i}", name="x", why_kept="y")
                for i, category in enumerate(["grocery", "deli", "coffee", "park", "library"])
            ]
        ),
    )
    fake.tool_scripts[("environment_agent", "default")] = [
        {"name": "search_nearby",
         "input": {"category": "grocery", "included_types": ["supermarket"], "radius_m": 800}}
    ]
    fake.put(
        "neighborhood_match",
        "default",
        NeighborhoodMatch(westegg_name="Upper West Side", confidence="high"),
    )
    fake.put("summarize", "default", ReportDraft(verdict="A fine place.", pros=["near the 1"], cons=[]))


@pytest.fixture
def static_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real workspace root whose data/static holds the test fixtures.

    The tool modules bind `paths` at import time, so patching config.paths would not
    reach them. Giving them a genuine root exercises the real lookup path instead.
    """
    from rentsearch import config

    root = tmp_path / "root"
    static = root / "data" / "static"
    static.mkdir(parents=True)
    (root / "config.yaml").write_text((config.repo_root() / "config.yaml").read_text())
    for fixture in STATIC.iterdir():
        if fixture.suffix in (".csv", ".geojson"):
            (static / fixture.name).write_text(fixture.read_text())

    monkeypatch.setenv("RENTSEARCH_ROOT", str(root))
    monkeypatch.setenv("RENTSEARCH_DB", str(root / "data" / "rentsearch.db"))
    config.paths.cache_clear()
    config.load_config.cache_clear()
    yield root
    config.paths.cache_clear()
    config.load_config.cache_clear()


@pytest.fixture
def pipeline(fake_llm: llm.FakeLLM, static_root: Path):
    """Everything mocked, with the static datasets in place."""
    mock_llm(fake_llm)
    return fake_llm


# ---------- the end-to-end run ----------


@respx.mock
async def test_five_listings_become_four_over_three_buildings(
    store: Store, mailbox: FakeIMAP, pipeline
):
    mock_http()
    summary = await run(store=store, connect=lambda: mailbox)

    assert summary.counts["alerts"] == 2
    assert summary.counts["parsed_listings"] == 5
    assert summary.counts["geocoded"] == 5
    assert summary.counts["listings"] == 4, "the cross-site duplicate merged"
    assert summary.counts["scanned"] == 4

    listings = store.all_listings()
    assert len(listings) == 4
    assert len({l.building_key for l in listings}) == 3, "two units share a building"


@respx.mock
async def test_the_duplicate_carries_both_sightings(
    store: Store, mailbox: FakeIMAP, pipeline
):
    mock_http()
    await run(store=store, connect=lambda: mailbox)

    duplicated = [l for l in store.all_listings() if len(l.sightings) > 1]
    assert len(duplicated) == 1
    assert {s.source.key for s in duplicated[0].sightings} == {"streeteasy", "corcoran.com"}


@respx.mock
async def test_one_building_scan_per_building_not_per_listing(
    store: Store, mailbox: FakeIMAP, pipeline
):
    mock_http()
    await run(store=store, connect=lambda: mailbox)

    scans = store.db.execute("SELECT COUNT(*) AS n FROM building_scans").fetchone()["n"]
    assert scans == 3, "the second unit in a building must reuse the first unit's scan"


@respx.mock
async def test_a_second_run_adds_nothing(store: Store, mailbox: FakeIMAP, pipeline):
    mock_http()
    first = await run(store=store, connect=lambda: mailbox)
    second = await run(store=store, connect=lambda: mailbox)

    assert first.counts["listings"] == 4
    assert second.counts["alerts"] == 0, "both alerts were already processed"
    assert second.counts["listings"] == 0
    assert second.counts["scanned"] == 0
    assert len(store.all_listings()) == 4


@respx.mock
async def test_every_listing_is_enriched_with_all_four_scans(
    store: Store, mailbox: FakeIMAP, pipeline
):
    mock_http()
    store.save_destination(sample_destination())
    await run(store=store, connect=lambda: mailbox)

    for enriched in store.all_enriched():
        assert enriched.building is not None
        assert enriched.environment is not None
        assert enriched.comparison is not None
        assert enriched.report is not None
        assert enriched.report.verdict
        assert len(enriched.commutes) == 1
        assert enriched.commutes[0].transit_min == 28


@respx.mock
async def test_the_run_is_recorded_with_its_cost(store: Store, mailbox: FakeIMAP, pipeline):
    mock_http()
    summary = await run(store=store, connect=lambda: mailbox)
    assert store.latest_run().run_id == summary.run_id
    assert summary.status in ("ok", "partial")


# ---------- destinations added later ----------


@respx.mock
async def test_a_destination_added_after_a_run_is_backfilled(
    store: Store, mailbox: FakeIMAP, pipeline
):
    """# SPEC: the backfill must also refresh the reports, or the dashboard keeps the
    old figures -- EnrichedListing.commutes is frozen into the enriched blob."""
    mock_http()
    await run(store=store, connect=lambda: mailbox)
    assert all(e.commutes == [] for e in store.all_enriched())

    store.save_destination(sample_destination(name="Campus"))
    second = await run(store=store, connect=lambda: mailbox)

    assert second.counts["commutes_backfilled"] == 4
    assert second.counts["reports_refreshed"] == 4
    for enriched in store.all_enriched():
        assert [c.destination_name for c in enriched.commutes] == ["Campus"]
        assert enriched.commutes[0].transit_min == 28


# ---------- failure containment ----------


@respx.mock
async def test_an_imap_failure_ends_the_run_without_writing(store: Store, pipeline):
    def explode():
        raise RuntimeError("IMAP authentication failed")

    mock_http()
    summary = await run(store=store, connect=explode)
    assert summary.status == "failed"
    assert any("imap" in e for e in summary.errors)
    assert store.all_listings() == []


@respx.mock
async def test_one_failed_parse_does_not_lose_the_other_alert(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, static_root: Path
):
    """# SPEC: the spec's gather would abort the whole run on this."""
    mock_llm(fake_llm)
    mock_http()

    def parse(user: str):
        if "1 Wall St" in user:
            raise RuntimeError("the model is confused")
        return AlertDraft(
            listings=[
                ListingDraft(street_address=addr, unit=unit, rent_usd=rent, beds=beds)
                for addr, unit, rent, beds in STREETEASY_ROWS
            ]
        )

    fake_llm.put("parse_alert", "default", parse)
    summary = await run(store=store, connect=lambda: mailbox)

    assert summary.status == "partial"
    assert summary.counts["parsed_listings"] == 3, "the good alert still produced listings"
    assert any("parse failed" in e for e in summary.errors)


@respx.mock
async def test_a_failed_parse_is_retried_on_the_next_run(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, static_root: Path
):
    """# SPEC: unimplementable as specced -- the body had nowhere to live."""
    mock_llm(fake_llm)
    mock_http()
    attempts: list[str] = []

    def flaky(user: str):
        rows = CORCORAN_ROWS if "1 Wall St" in user else STREETEASY_ROWS
        if "1 Wall St" in user and "corcoran" not in str(attempts):
            attempts.append("corcoran")
            raise RuntimeError("transient")
        return AlertDraft(
            listings=[
                ListingDraft(street_address=addr, unit=unit, rent_usd=rent, beds=beds)
                for addr, unit, rent, beds in rows
            ]
        )

    fake_llm.put("parse_alert", "default", flaky)

    first = await run(store=store, connect=lambda: mailbox)
    assert first.counts["parsed_listings"] == 3

    second = await run(store=store, connect=lambda: mailbox)
    assert second.counts["alerts"] == 1, "the failed alert came back for another try"
    assert second.counts["parsed_listings"] == 2
    assert len(store.all_listings()) == 4


@respx.mock
async def test_an_unusable_address_is_counted_not_silently_dropped(
    store: Store, fake_llm: llm.FakeLLM, static_root: Path
):
    mock_llm(fake_llm)
    mock_http()
    fake_llm.put(
        "parse_alert",
        "default",
        AlertDraft(
            listings=[
                ListingDraft(street_address="305 W 98th St", unit="4B", rent_usd=3400, beds=1),
                ListingDraft(street_address="99 Nowhere Rd", unit="1", rent_usd=1000, beds=1),
            ]
        ),
    )
    mailbox = FakeIMAP(
        {"INBOX": [alert_bytes("<x@streeteasy.com>", "S <a@streeteasy.com>", STREETEASY_ROWS)]}
    )
    summary = await run(store=store, connect=lambda: mailbox)

    assert summary.counts["parsed_listings"] == 2
    assert summary.counts["geocoded"] == 1
    assert summary.counts["dropped_addresses"] == 1
    assert any("not a usable NYC address" in e for e in summary.errors)


@respx.mock
async def test_the_listing_cap_defers_the_rest(
    store: Store, mailbox: FakeIMAP, pipeline, monkeypatch: pytest.MonkeyPatch
):
    from rentsearch import config

    mock_http()
    cfg = config.load_config()
    monkeypatch.setattr(cfg.scan, "max_listings_per_run", 2)
    summary = await run(store=store, connect=lambda: mailbox)

    assert summary.counts["scanned"] == 2
    assert any("deferred to the next run" in e for e in summary.errors)
