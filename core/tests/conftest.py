"""Shared fixtures. The default suite runs offline: no network, no API keys."""

from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path

import pytest

from rentsearch import config, llm
from rentsearch.models import (
    NYC_TZ,
    BuildingScan,
    ComparisonResult,
    CommuteTime,
    Destination,
    EnrichedListing,
    EnvironmentScan,
    Flag,
    FloodMapHit,
    FloodResult,
    Listing,
    ListingReport,
    Location,
    NearbyPlace,
    ParsedListing,
    RentStabResult,
    Sighting,
    SourceInfo,
    Violation,
    ViolationsResult,
)
from rentsearch.store import Store

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _isolate_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point every test at its own database, never the real one."""
    monkeypatch.setenv("RENTSEARCH_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("RENTSEARCH_ROOT", str(config.repo_root()))
    config.paths.cache_clear()
    config.load_config.cache_clear()
    yield
    config.paths.cache_clear()
    config.load_config.cache_clear()


@pytest.fixture(autouse=True)
def _no_real_llm():
    """Any test that reaches Claude without installing a fake is a bug."""
    yield
    llm.use_fake(None)


@pytest.fixture
def store(tmp_path: Path) -> Store:
    with Store(tmp_path / "store.db") as s:
        yield s


@pytest.fixture
def fake_llm() -> llm.FakeLLM:
    fake = llm.FakeLLM()
    llm.use_fake(fake)
    return fake


# ---------- sample data ----------


def sample_source(key: str = "streeteasy") -> SourceInfo:
    return SourceInfo(
        key=key,
        label="StreetEasy",
        known=True,
        sender=f"alerts@{key}.com",
    )


def sample_location(**over) -> Location:
    base = dict(
        lat=40.7963,
        lng=-73.9714,
        formatted_address="305 W 98th St, New York, NY 10025, USA",
        borough="1",
        zip="10025",
        neighborhood="Upper West Side",
        bbl="1018670042",
        bin="1055123",
    )
    return Location(**(base | over))


def sample_listing(**over) -> Listing:
    seen = datetime(2026, 12, 1, 7, 30, tzinfo=NYC_TZ)
    base = dict(
        listing_id="l-0001",
        building_key="1018670042",
        details=ParsedListing(
            listing_url="https://streeteasy.com/building/305-w-98/4b",
            street_address="305 W 98th St",
            unit="4B",
            city_or_borough="Manhattan",
            zip="10025",
            rent_usd=3400,
            beds=1,
            baths=1,
            sqft=700,
            no_fee=True,
            available_on=date(2027, 1, 15),
        ),
        location=sample_location(),
        sightings=[
            Sighting(source=sample_source(), url=None, rent_usd=3400, seen_at=seen)
        ],
        first_seen=seen,
        last_seen=seen,
    )
    return Listing(**(base | over))


def sample_enriched(**over) -> EnrichedListing:
    scanned = datetime(2026, 12, 1, 7, 35, tzinfo=NYC_TZ)
    listing = over.pop("listing", sample_listing())
    base = dict(
        listing=listing,
        building=BuildingScan(
            building_key=listing.building_key,
            scanned_at=scanned,
            flood=FloodResult(
                status="effective_only",
                distance_to_nearest_m=0.0,
                effective_2007=FloodMapHit(
                    in_sfha=True, zone_at_point="AE", distance_to_nearest_m=0.0, nearest_zone="AE"
                ),
                preliminary_2015=FloodMapHit(
                    in_sfha=False, zone_at_point="X", distance_to_nearest_m=142.5, nearest_zone="AE"
                ),
            ),
            rent_stab=RentStabResult(building_on_list=True, list_year=2026, match_method="bbl"),
            violations=ViolationsResult(
                window_years=5,
                open_count=2,
                counts_by_class={"A": 1, "B": 2, "C": 1},
                in_listing_unit=[],
                items=[
                    Violation(
                        violation_id="v1",
                        hazard_class="C",
                        issued_on=date(2025, 6, 1),
                        inspected_on=date(2025, 6, 3),
                        is_open=True,
                        status="NOV SENT",
                        description="Roaches in the entire apartment.",
                        apartment="2A",
                    )
                ],
            ),
        ),
        environment=EnvironmentScan(
            building_key=listing.building_key,
            scanned_at=scanned,
            method="agent",
            places={
                "grocery": [
                    NearbyPlace(
                        category="grocery",
                        name="Westside Market",
                        place_id="p-1",
                        lat=40.7955,
                        lng=-73.9725,
                        walk_min=4,
                        walk_m=320,
                        why_kept="full grocery store",
                    )
                ],
                "subway": [
                    NearbyPlace(
                        category="subway",
                        name="96 St",
                        lat=40.7939,
                        lng=-73.9723,
                        walk_min=5,
                        walk_m=400,
                        lines=["1", "2", "3"],
                    )
                ],
            },
        ),
        commutes=[
            CommuteTime(
                destination_id=1,
                destination_name="Campus",
                depart_at=datetime(2026, 12, 2, 8, 30, tzinfo=NYC_TZ),
                transit_min=28,
                walk_min=9,
                transfers=1,
                lines=["1", "M60-SBS"],
                computed_at=scanned,
            )
        ],
        comparison=ComparisonResult(
            westegg_neighborhood="Upper West Side",
            match_method="alias",
            bed_bucket="1BR",
            area_rent_usd=3800,
            statistic="median",
            period="Q3 2026",
            diff_usd=-400,
            diff_pct=-10.5,
        ),
        report=ListingReport(
            verdict="Below-market 1BR on a quiet block, but the building is in a flood zone.",
            pros=["10.5% under the area median", "5 min to the 1/2/3"],
            cons=["In the 2007 flood zone", "One open class C violation"],
            flags=[Flag(kind="bad", code="FLOOD_ZONE", text="In a flood zone on the 2007 map")],
        ),
        run_id="run-0001",
    )
    return EnrichedListing(**(base | over))


def sample_destination(destination_id: int = 1, **over) -> Destination:
    base = dict(
        destination_id=destination_id,
        name="Campus",
        address="2960 Broadway, New York, NY 10027",
        lat=40.8075,
        lng=-73.9626,
        updated_at=datetime(2026, 11, 30, 12, 0, tzinfo=NYC_TZ),
    )
    return Destination(**(base | over))
