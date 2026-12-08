"""The whole pipeline against fakes -- the spec's phase-7 pass bar.

Five alerts -- one listing each, three from one site and two from another -- of which
one is the same apartment advertised on two sites and two are different units in one
building, give four listings over three buildings. A second run must add nothing.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import httpx
import pytest
import respx

from rentsearch import llm
from rentsearch.geo.geocode import GEOSEARCH_URL, GOOGLE_GEOCODE_URL
from rentsearch.ingest.parse_alert import AlertDraft, ListingDraft
from rentsearch.models import NYC_TZ, NearbyPlace, ReportDraft
from rentsearch.orchestrator import MAX_IDS_PER_CAUSE, _cause_line, run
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

# ---- the five listings, one alert each, across two sites ----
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


def _row_line(row: tuple) -> str:
    addr, unit, rent, beds = row
    return f"{addr} #{unit} ${rent:,} {beds} bed"


def alert_bytes(message_id: str, sender: str, row: tuple) -> bytes:
    """An alert about one apartment, as every alert is (see parse_alert.py)."""
    addr, unit, _, _ = row
    msg = EmailMessage()
    msg["Message-ID"] = message_id
    msg["From"] = sender
    msg["Subject"] = f"New listing: {addr} #{unit}"
    msg["Date"] = "Tue, 01 Dec 2026 06:00:00 -0500"
    msg.set_content(_row_line(row))
    return msg.as_bytes()


def site_alerts(site: str, sender: str, rows: list[tuple]) -> list[bytes]:
    return [alert_bytes(f"<{site}-{i}@{site}.com>", sender, row) for i, row in enumerate(rows)]


def draft_for(user: str, rows: list[tuple] | None = None) -> AlertDraft:
    """The FakeLLM's answer: the one row whose line is in the email."""
    for addr, unit, rent, beds in rows or STREETEASY_ROWS + CORCORAN_ROWS:
        if _row_line((addr, unit, rent, beds)) in user:
            return AlertDraft(
                listing=ListingDraft(street_address=addr, unit=unit, rent_usd=rent, beds=beds)
            )
    return AlertDraft()


@pytest.fixture
def mailbox() -> FakeIMAP:
    return FakeIMAP(
        {
            "INBOX": site_alerts("streeteasy", "StreetEasy <a@streeteasy.com>", STREETEASY_ROWS),
            "RentSearch": site_alerts("corcoran", "Corcoran <a@corcoran.com>", CORCORAN_ROWS),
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
    fake.put("parse_alert", "default", draft_for)
    fake.put(
        "environment_agent",
        "default",
        AgentPlaces(
            # PLACE_RESULTS returns these in this order, and the tools number
            # candidates 1..n as they are returned, so ref == position.
            places=[
                AgentPlace(category=category, ref=i + 1, name="x", why_kept="y")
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

    assert summary.counts["alerts"] == 5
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
    assert second.counts["alerts"] == 0, "every alert was already processed"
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
        return draft_for(user)

    fake_llm.put("parse_alert", "default", parse)
    summary = await run(store=store, connect=lambda: mailbox)

    assert summary.status == "partial"
    assert summary.counts["parsed_listings"] == 4, "the good alerts still produced listings"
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
        if "1 Wall St" in user and "corcoran" not in str(attempts):
            attempts.append("corcoran")
            raise RuntimeError("transient")
        return draft_for(user)

    fake_llm.put("parse_alert", "default", flaky)

    first = await run(store=store, connect=lambda: mailbox)
    assert first.counts["parsed_listings"] == 4

    second = await run(store=store, connect=lambda: mailbox)
    assert second.counts["alerts"] == 1, "the failed alert came back for another try"
    assert second.counts["parsed_listings"] == 1
    assert len(store.all_listings()) == 4


@respx.mock
async def test_an_unusable_address_is_counted_not_silently_dropped(
    store: Store, fake_llm: llm.FakeLLM, static_root: Path
):
    mock_llm(fake_llm)
    mock_http()
    rows = [("305 W 98th St", "4B", 3400, 1.0), ("99 Nowhere Rd", "1", 1000, 1.0)]
    fake_llm.put("parse_alert", "default", lambda user: draft_for(user, rows))
    mailbox = FakeIMAP({"INBOX": site_alerts("streeteasy", "S <a@streeteasy.com>", rows)})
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


# ---------- the state the project is really in: no datasets built ----------


@pytest.fixture
def bare_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workspace with NO static datasets, exactly as a real install is before phase 2."""
    from rentsearch import config

    root = tmp_path / "bare"
    (root / "data" / "static").mkdir(parents=True)
    (root / "config.yaml").write_text((config.repo_root() / "config.yaml").read_text())
    monkeypatch.setenv("RENTSEARCH_ROOT", str(root))
    monkeypatch.setenv("RENTSEARCH_DB", str(root / "data" / "rentsearch.db"))
    config.paths.cache_clear()
    config.load_config.cache_clear()
    yield root
    config.paths.cache_clear()
    config.load_config.cache_clear()


@respx.mock
async def test_a_run_with_no_datasets_still_saves_every_listing(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, bare_root: Path
):
    """Regression for the real run that lost 70 of 74 listings.

    With the flood maps absent the flood distance is None, and a round(None) in the
    summarizer escaped and killed the whole enrich step. Every listing was scanned,
    paid for, and then thrown away. This test runs the pipeline the way a real install
    runs today -- with nothing in data/static -- and insists the listings survive.
    """
    mock_llm(fake_llm)
    mock_http()
    summary = await run(store=store, connect=lambda: mailbox)

    assert summary.counts["listings"] == 4
    assert summary.counts["scanned"] == 4
    assert len(store.all_enriched()) == 4, "the scans must be saved, not discarded"
    assert not any("enrich failed" in e for e in summary.errors)

    for enriched in store.all_enriched():
        assert enriched.report is not None, "a report, even with no datasets"
        # The real verdict, not the flag-derived fallback: a silent downgrade to the
        # fallback is how the round(None) bug would hide if only truthiness were checked.
        assert enriched.report.verdict == "A fine place.", (
            "the model's verdict was replaced by the fallback, so something inside "
            "summarize() failed"
        )
        assert enriched.building.flood.status == "neither"
        assert enriched.building.flood.distance_to_nearest_m is None
        # And it round-trips, which the inf bug also broke.
        assert store.get_enriched(enriched.listing.listing_id) == enriched


@respx.mock
async def test_the_missing_datasets_are_reported_but_do_not_fail_the_run(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, bare_root: Path
):
    mock_llm(fake_llm)
    mock_http()
    summary = await run(store=store, connect=lambda: mailbox)

    assert summary.status == "partial", "incomplete, but it finished"
    assert summary.counts["scan_errors"] > 0

    # Reported once per cause with a count, not once per listing.
    causes = [e for e in summary.errors if e.startswith(("flood:", "rent_stab", "places:"))]
    assert any(e.startswith("flood:2007") for e in causes)
    assert any("4 listing(s)" in e for e in causes), causes
    assert len(causes) <= 6, f"one line per cause, got {len(causes)}: {causes}"

    # Each line names its listings, so they can be pasted into the re-scan job.
    ids = [enriched.listing.listing_id for enriched in store.all_enriched()]
    flood_line = next(e for e in causes if e.startswith("flood:2007"))
    assert all(listing_id in flood_line for listing_id in ids), flood_line


def test_a_cause_line_names_its_listings_up_to_a_cap():
    assert _cause_line("hpd", ["abc"]) == "hpd: 1 listing (abc)"

    many = [f"id{n}" for n in range(MAX_IDS_PER_CAUSE + 3)]
    line = _cause_line("flood:2007", many)
    assert line.startswith(f"flood:2007: {len(many)} listing(s) (")
    assert all(listing_id in line for listing_id in many[:MAX_IDS_PER_CAUSE])
    assert many[MAX_IDS_PER_CAUSE] not in line
    assert line.endswith(", +3 more)")


@respx.mock
async def test_a_summary_failure_does_not_cost_the_scans(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, static_root: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Defence in depth: even if report-building breaks outright, the listing is kept."""
    mock_llm(fake_llm)
    mock_http()

    async def explode(*_args, **_kwargs):
        raise RuntimeError("the summarizer is broken")

    monkeypatch.setattr("rentsearch.orchestrator.summarize", explode)
    summary = await run(store=store, connect=lambda: mailbox)

    assert len(store.all_enriched()) == 4, "scans kept despite no report"
    assert summary.counts["scanned"] == 4
    for enriched in store.all_enriched():
        assert enriched.building is not None
        assert any(e.part == "report" for e in enriched.building.errors)


# ---------- the backlog: nothing paid for is left stranded ----------


@respx.mock
async def test_listings_deferred_by_the_cap_are_picked_up_next_run(
    store: Store, mailbox: FakeIMAP, pipeline, monkeypatch: pytest.MonkeyPatch
):
    """# SPEC: "max_listings_per_run caps the scans in one run; extra listings wait for
    the next run". They only wait if the next run can still see them -- `merged` holds
    just this run's alerts, and those alerts are never re-parsed."""
    from rentsearch import config

    mock_http()
    cfg = config.load_config()
    monkeypatch.setattr(cfg.scan, "max_listings_per_run", 2)

    first = await run(store=store, connect=lambda: mailbox)
    assert first.counts["scanned"] == 2
    assert len(store.all_enriched()) == 2

    # The same mailbox: no new alerts at all, so only the backlog can drive this.
    second = await run(store=store, connect=lambda: mailbox)
    assert second.counts["alerts"] == 0
    assert second.counts["backlog"] == 2
    assert second.counts["scanned"] == 2
    assert len(store.all_enriched()) == 4, "the whole batch eventually gets researched"


@respx.mock
async def test_a_listing_whose_enrichment_failed_is_retried(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, static_root: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """The real failure: 74 listings were stored, every enrichment died, and nothing
    would ever have gone back for them."""
    mock_llm(fake_llm)
    mock_http()

    async def explode(*_args, **_kwargs):
        raise RuntimeError("summarizer down")

    monkeypatch.setattr("rentsearch.orchestrator.summarize", explode)
    monkeypatch.setattr(
        "rentsearch.orchestrator.enrich_listing",
        _raise_enrich,
    )
    first = await run(store=store, connect=lambda: mailbox)
    assert first.counts["listings"] == 4
    assert len(store.all_enriched()) == 0, "all four were lost"

    # Put the real enrichment back; the next run must go and get them.
    monkeypatch.undo()
    mock_llm(fake_llm)
    second = await run(store=store, connect=lambda: mailbox)

    assert second.counts["alerts"] == 0, "no new mail"
    assert second.counts["backlog"] == 4
    assert len(store.all_enriched()) == 4, "the stranded listings were recovered"


@respx.mock
async def test_new_listings_are_researched_before_refreshes(
    store: Store, mailbox: FakeIMAP, pipeline, monkeypatch: pytest.MonkeyPatch
):
    """When the cap is tight, a listing with no report beats one whose cache expired.

    The refreshes are the older listings, so ordering by first_seen alone would spend
    the whole cap on them and leave the new ones waiting another run.
    """
    from rentsearch import config

    mock_http()
    cfg = config.load_config()
    monkeypatch.setattr(cfg.scan, "max_listings_per_run", 2)

    await run(store=store, connect=lambda: mailbox)
    researched = store.enriched_listing_ids()
    assert len(researched) == 2

    # Every building's research is now past its TTL, so the two researched listings
    # want a refresh while the two deferred ones have never been researched.
    store._write("UPDATE building_scans SET scanned_at=?", ("2000-01-01T00:00:00-05:00",))
    # One merge gives all four the same first_seen; make the unresearched pair the
    # newer arrivals, as they would be in real use.
    for listing in store.all_listings():
        if listing.listing_id not in researched:
            listing.first_seen += timedelta(days=1)
            store.save_listing(listing)

    second = await run(store=store, connect=lambda: mailbox)
    assert second.counts["scanned"] == 2
    assert len(store.enriched_listing_ids()) == 4, "the cap went to the new listings"
    assert any("deferred to the next run" in e for e in second.errors), "refreshes wait"


@respx.mock
async def test_a_run_that_crashes_is_recorded_as_failed_not_left_running(
    store: Store, mailbox: FakeIMAP, pipeline, monkeypatch: pytest.MonkeyPatch
):
    """A bug mid-run used to leave the run `running` for ever, with no reason kept."""
    mock_http()

    def broken_merge(*_args, **_kwargs):
        raise AttributeError("'Store' object has no attribute 'something_new'")

    monkeypatch.setattr("rentsearch.orchestrator.merge", broken_merge)
    with pytest.raises(AttributeError):
        await run(store=store, connect=lambda: mailbox)

    latest = store.latest_run()
    assert latest.status == "failed"
    assert latest.finished_at is not None
    assert latest.errors[0].startswith("crashed: AttributeError")
    assert latest.counts["alerts"] == 5, "how far it got is kept"


async def _raise_enrich(*_args, **_kwargs):
    raise RuntimeError("enrich failed")


@respx.mock
async def test_an_already_enriched_listing_is_not_re_scanned(
    store: Store, mailbox: FakeIMAP, pipeline
):
    """The backlog sweep must not turn every run into a full re-scan."""
    mock_http()
    await run(store=store, connect=lambda: mailbox)
    second = await run(store=store, connect=lambda: mailbox)

    assert second.counts.get("backlog", 0) == 0
    assert second.counts["scanned"] == 0


# ---------- filling in a dataset that arrives later ----------


@respx.mock
async def test_refresh_rebuilds_every_part_from_the_live_tables(
    store: Store, mailbox: FakeIMAP, pipeline
):
    """Regression: refresh_reports only re-read the commutes, so filling in a dataset
    updated the cache and changed nothing a person could see. The building and
    environment scans are equally authoritative; `enriched` holds frozen copies."""
    from rentsearch.orchestrator import refresh_reports

    mock_http()
    await run(store=store, connect=lambda: mailbox)
    enriched = store.all_enriched()[0]
    key = enriched.listing.building_key

    # Change the cached environment scan behind the enriched blob's back.
    scan = store.get_environment_scan(key)
    scan.places = dict(scan.places) | {
        "subway": [
            NearbyPlace(category="subway", name="Later St", lat=40.79, lng=-73.97,
                        walk_min=6, walk_m=480, lines=["1", "2"])
        ]
    }
    store.save_environment_scan(scan)
    # The enriched blob still holds the frozen copy, which is the bug's whole shape.
    frozen = store.get_enriched(enriched.listing.listing_id)
    assert [p.name for p in frozen.environment.places.get("subway", [])] != ["Later St"]

    await refresh_reports(
        [e.listing.listing_id for e in store.all_enriched()], store.destinations(), store
    )

    updated = store.get_enriched(enriched.listing.listing_id)
    assert updated.environment.places["subway"][0].name == "Later St"


def _install_station_list(static: Path) -> Path:
    """Put the station list into a workspace that did not have one."""
    from rentsearch.tools import subway

    source = Path(__file__).parent / "fixtures" / "static" / "subway_stations.csv"
    (static / "subway_stations.csv").write_text(source.read_text())
    subway._load.cache_clear()
    return static


@respx.mock
async def test_backfill_subway_fills_only_what_is_missing(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, bare_root: Path
):
    """The real sequence: listings researched before the dataset existed, then it lands."""
    from rentsearch.orchestrator import backfill_subway

    mock_llm(fake_llm)
    mock_http()
    await run(store=store, connect=lambda: mailbox)
    assert all(not e.environment.places.get("subway") for e in store.all_enriched())

    static = _install_station_list(bare_root / "data" / "static")
    filled, refreshed = await backfill_subway(store, static_dir=static)

    assert filled == 3, "one per building, not one per listing"
    assert refreshed == 4, "every listing in those buildings"
    for e in store.all_enriched():
        assert e.environment.places.get("subway"), e.listing.listing_id
        assert e.environment.places["subway"][0].walk_min > 0


def _install_rent_map(static: Path) -> Path:
    """A rent map whose one outline covers the whole city, so every listing is in it."""
    import json

    rows = ["neighborhood,area,bed_bucket,rent_usd,comps,method,statistic,period"]
    rows += [f"Everywhere,Manhattan,{bucket},{rent},40,in_boundary,median,Q3 2026"
             for bucket, rent in (("1BR", 3000), ("2BR", 4000), ("3+BR", 5000))]
    (static / westegg.WESTEGG_RENTS_CSV).write_text("\n".join(rows) + "\n")
    ring = [[-74.3, 40.45], [-73.65, 40.45], [-73.65, 40.95], [-74.3, 40.95], [-74.3, 40.45]]
    (static / westegg.WESTEGG_BOUNDARIES).write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "properties": {"name": "Everywhere"},
                      "geometry": {"type": "Polygon", "coordinates": [ring]}}],
    }))
    westegg._load.cache_clear()
    westegg._load_outlines.cache_clear()
    return static


@respx.mock
async def test_backfill_comparisons_after_the_rent_map_lands(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, bare_root: Path
):
    """Listings researched before the map existed get compared once it arrives -- by
    coordinates, with no Claude call for the match -- and a second pass changes nothing."""
    from rentsearch.orchestrator import backfill_comparisons

    mock_llm(fake_llm)
    mock_http()
    await run(store=store, connect=lambda: mailbox)
    before = store.all_enriched()
    assert all(e.comparison.area_rent_usd is None for e in before)

    static = _install_rent_map(bare_root / "data" / "static")
    matcher_calls = sum(1 for c in fake_llm.calls if c["module"] == "neighborhood_match")
    changed, refreshed = await backfill_comparisons(store, static_dir=static)

    assert changed == len(before), "the map arriving changes every listing's comparison"
    assert refreshed == changed
    for e in store.all_enriched():
        if e.comparison.bed_bucket is None:   # a studio: still no figure, but a new note
            assert "no studio figures" in (e.comparison.note or "")
            continue
        assert e.comparison.match_method == "boundary"
        assert e.comparison.westegg_neighborhood == "Everywhere"
        assert e.comparison.diff_pct is not None
    assert sum(1 for c in fake_llm.calls if c["module"] == "neighborhood_match") == matcher_calls

    assert await backfill_comparisons(store, static_dir=static) == (0, 0)


@respx.mock
async def test_backfill_subway_leaves_the_agents_places_alone(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, bare_root: Path
):
    """This is why it exists: a re-scan would pay the agent again for the same answers."""
    from rentsearch.orchestrator import backfill_subway

    mock_llm(fake_llm)
    mock_http()
    await run(store=store, connect=lambda: mailbox)
    before = {
        e.listing.listing_id: [p.name for p in e.environment.places.get("grocery", [])]
        for e in store.all_enriched()
    }

    await backfill_subway(store, static_dir=_install_station_list(bare_root / "data" / "static"))

    after = {
        e.listing.listing_id: [p.name for p in e.environment.places.get("grocery", [])]
        for e in store.all_enriched()
    }
    assert after == before, "the agent's choices must survive untouched"


@respx.mock
async def test_backfill_subway_clears_the_no_station_list_error(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, bare_root: Path
):
    """With no station list, the scan records places:subway. Once it exists, that
    error is no longer true and must not keep showing on the dashboard."""
    from rentsearch.orchestrator import backfill_subway

    mock_llm(fake_llm)
    mock_http()
    await run(store=store, connect=lambda: mailbox)
    assert any(
        e.part == "places:subway"
        for enriched in store.all_enriched()
        for e in enriched.environment.errors
    )

    # Now the dataset arrives.
    static = bare_root / "data" / "static"
    source = Path(__file__).parent / "fixtures" / "static" / "subway_stations.csv"
    (static / "subway_stations.csv").write_text(source.read_text())
    from rentsearch.tools import subway

    subway._load.cache_clear()

    await backfill_subway(store, static_dir=static)
    assert not any(
        e.part == "places:subway"
        for enriched in store.all_enriched()
        for e in enriched.environment.errors
    )


@respx.mock
async def test_backfill_subway_is_a_no_op_when_everything_has_it(
    store: Store, mailbox: FakeIMAP, fake_llm: llm.FakeLLM, bare_root: Path
):
    from rentsearch.orchestrator import backfill_subway

    mock_llm(fake_llm)
    mock_http()
    await run(store=store, connect=lambda: mailbox)
    static = _install_station_list(bare_root / "data" / "static")
    await backfill_subway(store, static_dir=static)

    filled, refreshed = await backfill_subway(store, static_dir=static)
    assert (filled, refreshed) == (0, 0), "a second pass has nothing left to do"


# ---------- photo backfill ----------

BACKFILL_PHOTO = "https://photos.zillowstatic.com/fp/cover-sc_576_384.png"
CARD = (
    '<a href="https://streeteasy.com/building/305-w-98/4b">'
    f'<img src="{BACKFILL_PHOTO}" width="320"> Rental Unit 305 W 98th St #4B $3,400</a>'
)


def _stored_alert(store: Store, html: str, message_id: str = "<old@streeteasy.com>") -> None:
    from rentsearch.models import RawAlert
    from tests.conftest import sample_source

    store.save_alert(RawAlert(
        message_id=message_id, source=sample_source(), fetched_from="inbox",
        received_at=datetime(2026, 11, 30, 6, 0, tzinfo=NYC_TZ), subject="1 new listing",
        html=html,
    ))
    store.mark_alert_parsed(message_id, 1)


async def test_backfill_photos_fills_the_listing_and_its_enriched_copy(
    store: Store, fake_llm: llm.FakeLLM
):
    from rentsearch.orchestrator import backfill_photos
    from tests.conftest import sample_enriched

    store.save_enriched(sample_enriched())       # 305 W 98th St #4B, linked as in CARD
    before = store.get_listing("l-0001")
    _stored_alert(store, CARD)

    assert await backfill_photos(store) == (1, 1)
    listing = store.get_listing("l-0001")
    assert str(listing.details.photo_url) == BACKFILL_PHOTO
    assert str(store.get_enriched("l-0001").listing.details.photo_url) == BACKFILL_PHOTO
    # A backfill is not a sighting, and it costs nothing.
    assert listing.last_seen == before.last_seen
    assert listing.sightings == before.sightings
    assert fake_llm.calls == []


async def test_backfill_photos_leaves_other_apartments_alone(store: Store):
    from rentsearch.orchestrator import backfill_photos
    from tests.conftest import sample_enriched

    store.save_enriched(sample_enriched())
    _stored_alert(store, CARD.replace("305-w-98/4b", "305-w-98/7c").replace("#4B", "#7C"))

    assert await backfill_photos(store) == (1, 0)
    assert store.get_listing("l-0001").details.photo_url is None


async def test_backfill_photos_keeps_a_photo_unless_asked_to_refresh(store: Store):
    from rentsearch.orchestrator import backfill_photos
    from tests.conftest import sample_enriched, sample_listing

    listing = sample_listing()
    listing.details = type(listing.details)(
        **listing.details.model_dump(exclude={"photo_url"}),
        photo_url="https://www.compass.com/ucfe-assets/compass_light.png",
    )
    store.save_enriched(sample_enriched(listing=listing))
    _stored_alert(store, CARD)

    assert await backfill_photos(store) == (0, 0), "nothing missing, nothing to do"
    assert await backfill_photos(store, refresh=True) == (1, 1)
    assert str(store.get_listing("l-0001").details.photo_url) == BACKFILL_PHOTO
