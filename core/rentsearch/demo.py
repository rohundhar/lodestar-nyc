"""Seed data/demo.db, so the dashboard can be built and changed with no API keys.

Deliberately includes both ends of the range:
  * listings with every scan filled in, and
  * listings where scans failed or the static datasets were missing.

The second kind matters as much as the first. Until phase 2 lands, the real database
looks like those rows, and a UI that only ever saw complete data would fall over on
them.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

from .config import paths
from .models import (
    NYC_TZ,
    BuildingScan,
    CommuteTime,
    ComparisonResult,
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
    ScanError,
    Sighting,
    SourceInfo,
    Violation,
    ViolationsResult,
)
from .report.flags import compute_flags
from .store import Store, open_store

NOW = datetime(2026, 12, 4, 7, 12, tzinfo=NYC_TZ)

STREETEASY = SourceInfo(
    key="streeteasy", label="StreetEasy", known=True, sender="alerts@streeteasy.com"
)
ZILLOW = SourceInfo(key="zillow", label="Zillow", known=True, sender="no-reply@zillow.com")
CORCORAN = SourceInfo(
    key="corcoran.com", label="Corcoran Alerts", known=False, sender="alerts@corcoran.com"
)


def _place(category: str, name: str, walk: int, lines: list[str] | None = None, why: str = ""):
    return NearbyPlace(
        category=category,
        name=name,
        place_id=None if category == "subway" else f"p-{name.lower().replace(' ', '-')}",
        lat=40.79,
        lng=-73.97,
        walk_min=walk,
        walk_m=walk * 78,
        lines=lines or [],
        why_kept=why or None,
    )


def _violation(vid: str, hazard: str, is_open: bool, apartment: str | None, text: str):
    return Violation(
        violation_id=vid,
        hazard_class=hazard,
        issued_on=date(2025, 6, 14),
        inspected_on=date(2025, 6, 11),
        is_open=is_open,
        status="NOT COMPLIED WITH" if is_open else "VIOLATION CLOSED",
        description=text,
        apartment=apartment,
    )


def _listing(
    listing_id: str,
    building_key: str,
    address: str,
    unit: str | None,
    rent: int,
    beds: float,
    neighborhood: str,
    lat: float,
    lng: float,
    borough: str = "1",
    sources: tuple[SourceInfo, ...] = (STREETEASY,),
    bbl: str | None = None,
    days_ago: int = 0,
    baths: float = 1,
    sqft: int | None = None,
    photo: bool = True,
) -> Listing:
    seen = NOW - timedelta(days=days_ago)
    return Listing(
        listing_id=listing_id,
        building_key=building_key,
        details=ParsedListing(
            listing_url=f"https://streeteasy.com/building/{listing_id}",
            street_address=address,
            unit=unit,
            city_or_borough="Manhattan" if borough == "1" else "Brooklyn",
            rent_usd=rent,
            beds=beds,
            baths=baths,
            sqft=sqft,
            no_fee=beds >= 2,
            available_on=date(2027, 1, 15),
            # A placeholder host, so the dashboard's photo slot has something to show
            # without real alert mail. Real photo_urls point at the listing site's CDN.
            photo_url=f"https://picsum.photos/seed/{listing_id}/576/384" if photo else None,
        ),
        location=Location(
            lat=lat,
            lng=lng,
            formatted_address=f"{address}, New York, NY, USA",
            borough=borough,
            zip="10025",
            neighborhood=neighborhood,
            bbl=bbl,
            bin=None,
        ),
        sightings=[
            Sighting(source=source, url=None, rent_usd=rent, seen_at=seen)
            for source in sources
        ],
        first_seen=seen,
        last_seen=NOW,
    )


def _full_building(building_key: str, **over) -> BuildingScan:
    base = dict(
        flood=FloodResult(
            status="neither",
            distance_to_nearest_m=1850.0,
            effective_2007=FloodMapHit(
                in_sfha=False, distance_to_nearest_m=1850.0, nearest_zone="AE"
            ),
            preliminary_2015=FloodMapHit(
                in_sfha=False, distance_to_nearest_m=1920.0, nearest_zone="AE"
            ),
        ),
        rent_stab=RentStabResult(building_on_list=None, list_year=2026, match_method="none"),
        violations=ViolationsResult(
            window_years=5, open_count=0, counts_by_class={}, in_listing_unit=[], items=[]
        ),
        errors=[],
    )
    return BuildingScan(building_key=building_key, scanned_at=NOW, **(base | over))


def _environment(building_key: str, places: dict, method: str = "agent", errors=()):
    return EnvironmentScan(
        building_key=building_key,
        scanned_at=NOW,
        places=places,
        method=method,
        errors=list(errors),
    )


FULL_PLACES = {
    "grocery": [
        _place("grocery", "Westside Market", 4, why="full grocery store"),
        _place("grocery", "Key Food", 7, why="supermarket"),
    ],
    "subway": [
        _place("subway", "96 St", 5, ["1", "2", "3"]),
        _place("subway", "96 St", 11, ["B", "C"]),
    ],
    "coffee": [_place("coffee", "Joe Coffee", 3, why="independent cafe")],
    "deli": [_place("deli", "Broadway Gourmet Deli", 2, why="independent bodega")],
    "park": [_place("park", "Riverside Park", 6, why="public park")],
    "library": [_place("library", "NYPL Bloomingdale Branch", 9, why="NYPL branch")],
}


def _commute(
    destination_id: int,
    name: str,
    minutes: int | None,
    lines: list[str],
    transfers=0,
    mode: str = "transit",
    distance_m: int | None = None,
):
    driving = mode == "drive"
    return CommuteTime(
        destination_id=destination_id,
        destination_name=name,
        depart_at=datetime(2026, 12, 7, 8, 30, tzinfo=NYC_TZ),
        mode=mode,
        transit_min=minutes,
        walk_min=None if driving or minutes is None else 9,
        transfers=None if driving or minutes is None else transfers,
        lines=[] if driving else lines,
        distance_m=distance_m if driving else None,
        computed_at=NOW,
    )


def _comparison(neighborhood: str, bucket: str, area: int, rent: int, **over):
    diff = rent - area
    base = dict(
        westegg_neighborhood=neighborhood,
        match_method="alias",
        bed_bucket=bucket,
        area_rent_usd=area,
        statistic="median",
        period="Q3 2026",
        diff_usd=diff,
        diff_pct=round(diff / area * 100, 1),
        note="West Egg Development heatmap, Q3 2026",
    )
    return ComparisonResult(**(base | over))


def build(path: Path | None = None) -> tuple[Path, int]:
    """(Re)build the demo database. Returns its path and the number of listings."""
    target = path or paths().demo_db
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    for sidecar in (".db-wal", ".db-shm"):
        Path(str(target).replace(".db", sidecar)).unlink(missing_ok=True)

    with open_store(target) as store:
        work = store.save_destination(
            Destination(
                destination_id=0, name="Work", address="350 Fifth Ave, New York, NY 10118",
                lat=40.7484, lng=-73.9857, updated_at=NOW - timedelta(days=9),
            )
        )
        gym = store.save_destination(
            Destination(
                destination_id=0, name="Gym", address="Chelsea Piers, New York, NY",
                lat=40.7466, lng=-74.0089, updated_at=NOW - timedelta(days=2),
            )
        )
        run = store.start_run()
        _seed_listings(store, run.run_id, work, gym)
        run.counts = {
            "alerts": 9, "parsed_listings": 9, "geocoded": 9, "listings": 8,
            "scanned": 8, "scan_errors": 4,
        }
        run.errors = [
            "flood_effective_2007.geojson is missing; run the setup_flood job",
            "westegg_rents.csv is missing; run the capture_westegg job",
        ]
        run.status = "partial"
        store.finish_run(run)

        store.record_llm_call(run.run_id, "parse_alert", "claude-haiku-5-5",
                              1936, 247, 2100, True, 0.000317)
        store.record_llm_call(run.run_id, "environment_agent", "claude-sonnet-5-5",
                              14210, 1723, 12265, True, 0.045650)
        store.record_llm_call(run.run_id, "summarize", "claude-haiku-5-5",
                              900, 120, 800, True, 0.000150)

        store.save_neighborhood_alias("Clinton", "Hell's Kitchen", "high", "claude")
        store.save_neighborhood_alias("Upper West Side", "Upper West Side", "high", "exact")
        store.save_neighborhood_alias("Manhattan Valley", "Upper West Side", "medium", "claude")

        # A finished job and one that failed, so the Admin page has history.
        done = store.queue_job("run_now", {})
        store.claim_next_job()
        store.log_job(done.job_id, "info", "starting the pipeline")
        store.log_job(done.job_id, "info", "listings: 8")
        store.log_job(done.job_id, "warn", "westegg_rents.csv is missing")
        store.finish_job(done.job_id, "succeeded",
                         summary="partial: 8 listing(s), 8 scanned, 2 problem(s)")
        failed = store.queue_job("setup_flood", {})
        store.claim_next_job()
        store.log_job(failed.job_id, "error", "setup_flood is not built yet")
        store.finish_job(failed.job_id, "failed",
                         summary="setup_flood arrives in phase 2", error="not built yet")

        count = len(store.all_enriched())
    return target, count


def _save(store: Store, enriched: EnrichedListing) -> None:
    """Compute the flags and a verdict the way the pipeline would, then save."""
    flags = compute_flags(enriched)
    enriched.report = ListingReport(
        verdict=enriched.report.verdict if enriched.report else "No flags raised.",
        pros=enriched.report.pros if enriched.report else [],
        cons=enriched.report.cons if enriched.report else [],
        flags=flags,
    )
    store.save_enriched(enriched)


def _seed_listings(store: Store, run_id: str, work: Destination, gym: Destination) -> None:
    def commutes(a: int | None, b: int | None):
        return [
            _commute(work.destination_id, "Work", a, ["1", "F"], 1),
            _commute(gym.destination_id, "Gym", b, ["1"], 0),
        ]

    # 1. The good one: below market, stabilized, everything filled in.
    listing = _listing("uws-4b", "1018670042", "305 W 98th St", "4B", 3400, 1,
                       "Upper West Side", 40.7963, -73.9714, bbl="1018670042",
                       sources=(STREETEASY, CORCORAN), days_ago=1, sqft=700)
    _save(store, EnrichedListing(
        listing=listing,
        building=_full_building(
            listing.building_key,
            rent_stab=RentStabResult(building_on_list=True, list_year=2026, match_method="bbl"),
            violations=ViolationsResult(
                window_years=5, open_count=1, counts_by_class={"A": 2, "B": 1},
                in_listing_unit=[],
                items=[_violation("v1", "A", True, "2C", "Repair the broken window.")],
            ),
        ),
        environment=_environment(listing.building_key, FULL_PLACES),
        commutes=commutes(31, 24),
        comparison=_comparison("Upper West Side", "1BR", 3800, 3400),
        report=ListingReport(
            verdict="Below-market 1BR in a stabilized building, 5 min to the 1/2/3.",
            pros=["10.5% under the area median", "Rent-stabilized building",
                  "4 min to Westside Market"],
            cons=["One open class A violation"],
        ),
        run_id=run_id,
    ))

    # 2. A second unit in the same building: shares the building scan.
    listing = _listing("uws-7c", "1018670042", "305 W 98th St", "7C", 4950, 2,
                       "Upper West Side", 40.7963, -73.9714, bbl="1018670042",
                       sources=(STREETEASY,), days_ago=1, baths=2, sqft=1100)
    _save(store, EnrichedListing(
        listing=listing,
        building=_full_building(
            listing.building_key,
            rent_stab=RentStabResult(building_on_list=True, list_year=2026, match_method="bbl"),
        ),
        environment=_environment(listing.building_key, FULL_PLACES),
        commutes=commutes(31, 24),
        comparison=_comparison("Upper West Side", "2BR", 5400, 4950),
        report=ListingReport(
            verdict="Larger 2BR in the same stabilized building, a little under market.",
            pros=["8.3% under the area median", "Two baths"],
            cons=[],
        ),
        run_id=run_id,
    ))

    # 3. In a flood zone on both maps, with an open class C.
    listing = _listing("rh-2a", "3011560033", "160 Imlay St", "2A", 3100, 1,
                       "Red Hook", 40.6750, -74.0125, borough="3", bbl="3011560033",
                       sources=(ZILLOW,), days_ago=2)
    _save(store, EnrichedListing(
        listing=listing,
        building=BuildingScan(
            building_key=listing.building_key, scanned_at=NOW,
            flood=FloodResult(
                status="both_maps", distance_to_nearest_m=0.0,
                effective_2007=FloodMapHit(in_sfha=True, zone_at_point="AE",
                                           distance_to_nearest_m=0.0, nearest_zone="AE"),
                preliminary_2015=FloodMapHit(in_sfha=True, zone_at_point="AE",
                                             distance_to_nearest_m=0.0, nearest_zone="AE"),
            ),
            rent_stab=RentStabResult(building_on_list=None, list_year=2026,
                                     match_method="none"),
            violations=ViolationsResult(
                window_years=5, open_count=3, counts_by_class={"C": 2, "B": 3},
                in_listing_unit=[_violation("v9", "C", True, "2A",
                                            "Roaches in the entire apartment.")],
                items=[
                    _violation("v9", "C", True, "2A", "Roaches in the entire apartment."),
                    _violation("v10", "C", True, None, "No heat in the public hallway."),
                ],
            ),
        ),
        environment=_environment(listing.building_key, {
            "grocery": [_place("grocery", "Fairway Market", 16, why="supermarket")],
            "subway": [_place("subway", "Smith-9 Sts", 19, ["F", "G"])],
            "coffee": [_place("coffee", "Rocky Sullivan's", 5)],
            "deli": [_place("deli", "Imlay Deli", 3, why="independent bodega")],
            "park": [_place("park", "Valentino Pier", 4)],
            "library": [_place("library", "Red Hook Library", 12, why="BPL branch")],
        }),
        commutes=commutes(58, 41),
        comparison=_comparison("Red Hook", "1BR", 3000, 3100,
                               match_method="claude", match_confidence="medium"),
        report=ListingReport(
            verdict="Cheap for the space, but in a flood zone on both maps.",
            pros=["3 min to a deli"],
            cons=["In a flood zone on both maps", "Two open class C violations",
                  "19 min walk to the subway"],
        ),
        run_id=run_id,
    ))

    # 4. THE EMPTY STATE: every static dataset missing, as the real database looks today.
    listing = _listing("wh-5f", "1021800021", "601 W 174th St", "5F", 2250, 1,
                       "Washington Heights", 40.8450, -73.9390, bbl="1021800021",
                       sources=(CORCORAN,), days_ago=3, photo=False)
    _save(store, EnrichedListing(
        listing=listing,
        building=BuildingScan(
            building_key=listing.building_key, scanned_at=NOW,
            flood=FloodResult(status="neither", distance_to_nearest_m=None),
            rent_stab=None,
            violations=ViolationsResult(
                window_years=5, open_count=0, counts_by_class={}, in_listing_unit=[], items=[]
            ),
            errors=[
                ScanError(part="flood:2007",
                          message="flood_effective_2007.geojson is missing; run the setup_flood job",
                          retryable=False),
                ScanError(part="flood:2015",
                          message="flood_prelim_2015.geojson is missing; run the setup_flood job",
                          retryable=False),
                ScanError(part="rent_stab",
                          message="rent_stabilized.csv is missing; run setup_rent_stab",
                          retryable=False),
            ],
        ),
        environment=_environment(listing.building_key, {
            "grocery": [_place("grocery", "Associated Supermarket", 5)],
            "coffee": [_place("coffee", "Cafe Buunni", 7)],
            "deli": [_place("deli", "La Rosa Deli", 2)],
            "park": [_place("park", "Highbridge Park", 8)],
            "library": [_place("library", "Fort Washington Library", 11)],
        }, errors=[
            ScanError(part="places:subway",
                      message="subway_stations.csv is missing; run setup_subway",
                      retryable=False),
        ]),
        commutes=commutes(44, 52),
        comparison=ComparisonResult(
            match_method="none", bed_bucket="1BR",
            note="westegg_rents.csv is missing; run the capture_westegg job",
        ),
        report=ListingReport(
            verdict="Cheapest on the list; building and price checks are unavailable.",
            pros=["2 min to a deli", "5 min to a supermarket"],
            cons=["44 min to Work"],
        ),
        run_id=run_id,
    ))

    # 5. A studio: no comparison exists for it at all.
    listing = _listing("fidi-30a", "1000470001", "1 Wall St", "30A", 3250, 0,
                       "Financial District", 40.7074, -74.0113, bbl="1000470001",
                       sources=(ZILLOW,), days_ago=4, sqft=480)
    _save(store, EnrichedListing(
        listing=listing,
        building=_full_building(listing.building_key),
        environment=_environment(listing.building_key, {
            "grocery": [_place("grocery", "Whole Foods Market", 6, why="supermarket")],
            "subway": [_place("subway", "Wall St", 2, ["4", "5"])],
            "coffee": [_place("coffee", "Blue Bottle", 3)],
            "deli": [_place("deli", "Zeytuna", 4, why="independent market")],
            "park": [_place("park", "Battery Park", 9)],
            "library": [_place("library", "New Amsterdam Library", 7, why="NYPL branch")],
        }),
        commutes=commutes(19, 22),
        comparison=ComparisonResult(
            match_method="none", bed_bucket=None, statistic="median", period="Q3 2026",
            note="West Egg Development heatmap, Q3 2026: no studio figures on the map",
        ),
        report=ListingReport(
            verdict="Well-connected studio; the rent map has no studio figures to compare.",
            pros=["2 min to the 4/5", "19 min to Work"],
            cons=["No price comparison available"],
        ),
        run_id=run_id,
    ))

    # 6. Well over market, and the environment agent fell back to raw results.
    listing = _listing("wb-6r", "3023450012", "80 Bayard St", "6R", 5400, 1,
                       "Williamsburg", 40.7180, -73.9550, borough="3", bbl="3023450012",
                       sources=(STREETEASY, ZILLOW), days_ago=5)
    _save(store, EnrichedListing(
        listing=listing,
        building=_full_building(listing.building_key),
        environment=_environment(listing.building_key, {
            "grocery": [_place("grocery", "C-Town Supermarket", 8)],
            "subway": [_place("subway", "Nassau Av", 7, ["G"])],
            "coffee": [_place("coffee", "Variety Coffee", 4)],
            "deli": [_place("deli", "Bayard Deli", 3)],
            "park": [_place("park", "McCarren Park", 5)],
            "library": [_place("library", "Leonard Library", 10)],
        }, method="fallback", errors=[
            ScanError(part="places:agent", message="environment_agent: hit max_turns=12",
                      retryable=False),
        ]),
        commutes=commutes(38, 46),
        comparison=_comparison("Williamsburg", "1BR", 4200, 5400),
        report=ListingReport(
            verdict="28.6% above the Williamsburg median for a 1BR.",
            pros=["5 min to McCarren Park"],
            cons=["28.6% over the area median", "46 min to Gym",
                  "Nearby places were not vetted"],
        ),
        run_id=run_id,
    ))

    # 7. No transit route to one destination: must never show a walking time instead.
    listing = _listing("si-1a", "5000120007", "25 Bay St", "1A", 1950, 1,
                       "St. George", 40.6430, -74.0760, borough="5", bbl="5000120007",
                       sources=(ZILLOW,), days_ago=6)
    _save(store, EnrichedListing(
        listing=listing,
        building=_full_building(listing.building_key),
        environment=_environment(listing.building_key, {
            "grocery": [_place("grocery", "Key Food", 11)],
            "coffee": [_place("coffee", "Beans & Leaves", 6)],
            "deli": [_place("deli", "Bay St Deli", 4)],
            "park": [_place("park", "Tompkinsville Park", 7)],
            "library": [_place("library", "St. George Library Center", 9, why="NYPL branch")],
        }, errors=[
            ScanError(part="places:subway", message="no subway station within 4000 m",
                      retryable=False),
        ]),
        commutes=[
            # No transit route to Work, so this is a drive -- and says so.
            _commute(work.destination_id, "Work", 58, [], mode="drive", distance_m=34_200),
            # And neither mode found a route to Gym.
            _commute(gym.destination_id, "Gym", None, []),
        ],
        comparison=_comparison("St. George", "1BR", 2100, 1950),
        report=ListingReport(
            verdict="Much cheaper, but Work is a 58-minute drive and Gym has no route.",
            pros=["7.1% under the area median"],
            cons=["58 min drive to Work", "No route to Gym", "No subway nearby"],
        ),
        run_id=run_id,
    ))

    # 8. In the 2015 preliminary map only -- the status renters most often miss.
    listing = _listing("gow-3b", "3009870045", "365 Bond St", "3B", 4300, 2,
                       "Gowanus", 40.6750, -73.9900, borough="3", bbl="3009870045",
                       sources=(STREETEASY,), days_ago=7, baths=2)
    _save(store, EnrichedListing(
        listing=listing,
        building=BuildingScan(
            building_key=listing.building_key, scanned_at=NOW,
            flood=FloodResult(
                status="preliminary_only", distance_to_nearest_m=0.0,
                effective_2007=FloodMapHit(in_sfha=False, zone_at_point="X",
                                           distance_to_nearest_m=120.0, nearest_zone="AE"),
                preliminary_2015=FloodMapHit(in_sfha=True, zone_at_point="AE",
                                             distance_to_nearest_m=0.0, nearest_zone="AE"),
            ),
            rent_stab=RentStabResult(building_on_list=None, list_year=2026,
                                     match_method="none"),
            violations=ViolationsResult(
                window_years=5, open_count=0, counts_by_class={"B": 1},
                in_listing_unit=[],
                items=[_violation("v20", "B", False, None, "Paint peeling in the lobby.")],
            ),
        ),
        environment=_environment(listing.building_key, {
            "grocery": [_place("grocery", "Whole Foods Market", 9, why="supermarket")],
            "subway": [_place("subway", "Carroll St", 8, ["F", "G"])],
            "coffee": [_place("coffee", "Four & Twenty Blackbirds", 6)],
            "deli": [_place("deli", "Bond St Deli", 3, why="independent bodega")],
            "park": [_place("park", "Thomas Greene Park", 4)],
            "library": [_place("library", "Carroll Gardens Library", 13, why="BPL branch")],
        }),
        commutes=commutes(29, 33),
        comparison=_comparison("Gowanus", "2BR", 4600, 4300),
        report=ListingReport(
            verdict="Under market, but the 2015 preliminary map puts it in a flood zone.",
            pros=["6.5% under the area median", "8 min to the F/G"],
            cons=["In a flood zone on the 2015 preliminary map"],
        ),
        run_id=run_id,
    ))
