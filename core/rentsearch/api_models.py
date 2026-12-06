"""View models: the only data shapes the dashboard sees.

Pages get these, never the internal models, so core can change underneath without
breaking them. Any breaking change -- a field removed or renamed -- bumps API_VERSION in
api.py, and tests/test_api_contract.py fails until the snapshot is updated too.

Adding an optional field is not breaking.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

# Re-exported from models.py so the dashboard still imports only the contract.
from .models import (  # noqa: F401
    Borough,
    BuildingScan,
    CommuteTime,
    ComparisonResult,
    Destination,
    EnrichedListing,
    EnvironmentScan,
    Flag,
    FloodMapHit,
    FloodResult,
    FloodStatus,
    Listing,
    ListingReport,
    Location,
    NearbyPlace,
    ParsedListing,
    PlaceCategory,
    RentStabResult,
    ScanError,
    Sighting,
    SourceInfo,
    Violation,
    ViolationsResult,
)
from .jobs import JobLogLine, JobRun, JobSpecView, JobStatus  # noqa: F401

ExportName = Literal[
    "listings", "violations", "places", "commutes", "runs", "llm_costs", "aliases"
]
StaticFile = Literal["westegg_rents.csv", "neighborhood_aliases.csv"]
SortBy = Literal["first_seen", "rent", "diff_pct", "subway_walk", "commute"]


class ListingFilters(BaseModel):
    beds: list[float] | None = None
    rent_min: int | None = None
    rent_max: int | None = None
    max_subway_min: int | None = None
    max_commute_min: int | None = None
    hide_flood_zone: bool = False          # either map
    stabilized_only: bool = False
    # Not in the spec's filter set, but the table needs them to be useful at all.
    source_keys: list[str] | None = None
    neighborhoods: list[str] | None = None
    sort_by: SortBy = "first_seen"
    descending: bool = True
    limit: int = 500
    offset: int = 0


class ListingRow(BaseModel):
    """One table row, flat for display."""

    listing_id: str
    source_label: str
    source_labels: list[str] = []           # every site it was seen on
    address: str
    unit: str | None = None
    neighborhood: str | None = None
    lat: float
    lng: float
    rent_usd: int
    beds: float
    baths: float | None = None
    sqft: int | None = None
    no_fee: bool | None = None
    listing_url: str | None = None
    # The cover photo exactly as the alert email showed it: a URL on the listing site's
    # own image host, never a copy. None when the email had none, or predates photos.
    photo_url: str | None = None
    diff_pct: float | None = None
    diff_usd: int | None = None
    area_rent_usd: int | None = None
    # True when the neighborhood match was Claude's and low confidence: the dashboard
    # shows a "?" beside the comparison.
    comparison_uncertain: bool = False
    flood_status: FloodStatus | None = None
    flood_distance_m: float | None = None
    building_on_list: bool | None = None
    open_violations: int | None = None
    nearest_subway: str | None = None
    subway_lines: list[str] = []
    subway_walk_min: int | None = None
    grocery_walk_min: int | None = None
    # Keyed by destination_id, not name: renaming a destination must not desync this
    # from the frozen enriched blobs.
    commute_min: dict[int, int | None] = {}
    # "transit" or "drive" per destination, so a 40-minute drive is never shown as if
    # it were a 40-minute train.
    commute_mode: dict[int, str | None] = {}
    flags: list[Flag] = []
    verdict: str | None = None
    first_seen: datetime
    last_seen: datetime


class ListingDetail(BaseModel):
    """Everything the detail view shows."""

    row: ListingRow
    enriched: EnrichedListing              # the one internal type in the contract


class RunStatus(BaseModel):
    run_id: str
    status: str
    started_at: datetime
    finished_at: datetime | None = None
    new_listings: int
    counts: dict[str, int] = {}
    errors: list[str] = []
    claude_cost_usd: float | None = None


class UploadResult(BaseModel):
    ok: bool
    rows: int
    problems: list[str] = []
    backup_path: str | None = None


class StaticFileStatus(BaseModel):
    """What the Admin page shows about each file in data/static/."""

    name: str
    exists: bool
    rows: int | None = None
    bytes: int | None = None
    built_at: datetime | None = None
    problems: list[str] = []


class BadgeThresholds(BaseModel):
    """near <= near_max, ok <= ok_max, else far."""

    near_max: int
    ok_max: int


class UiConfig(BaseModel):
    """Display settings the dashboard needs but may not read from config.yaml itself."""

    badges: dict[str, BadgeThresholds]
    max_destinations: int
    places_per_category: int
    violations_window_years: int
    near_flood_m: int

    def badge(self, category: str, minutes: int | None) -> Literal["near", "ok", "far"] | None:
        if minutes is None:
            return None
        bounds = self.badges.get(category) or self.badges.get("default")
        if bounds is None:
            return None
        if minutes <= bounds.near_max:
            return "near"
        if minutes <= bounds.ok_max:
            return "ok"
        return "far"


PinKind = Literal[
    "listing", "grocery", "subway", "coffee", "deli", "park", "library", "destination"
]


class MapPin(BaseModel):
    """One marker on the map.

    The map needs coordinates for the places around a listing, not just the listing --
    so this is its own view model rather than something a page has to dig out of the
    nested scan data.
    """

    kind: PinKind
    name: str
    lat: float
    lng: float
    detail: str = ""              # "4 min walk", "28 min by transit"
    walk_min: int | None = None
    lines: list[str] = []         # subway only
    why_kept: str | None = None


class ListingMap(BaseModel):
    """Everything the map draws once a listing is selected."""

    listing_id: str
    center_lat: float
    center_lng: float
    pins: list[MapPin] = []


class FilterOptions(BaseModel):
    """The values actually present in the data, so filters offer real choices."""

    beds: list[float] = []
    sources: list[tuple[str, str]] = []     # (key, label)
    neighborhoods: list[str] = []
    rent_min: int | None = None
    rent_max: int | None = None
    total_listings: int = 0
