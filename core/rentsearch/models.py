"""Every type that crosses a module boundary.

Technical Spec, "Data model": every module takes and returns these, and the store
persists them as JSON. Datetimes are timezone-aware America/New_York and serialize to
ISO-8601 *with offset* so that comparisons survive DST.

Two keys drive de-duplication and caching:
  listing_id    one apartment, wherever it was advertised
  building_key  one building, shared by all its units
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, HttpUrl

NYC_TZ = ZoneInfo("America/New_York")


def now_nyc() -> datetime:
    """The current time, timezone-aware in America/New_York."""
    return datetime.now(NYC_TZ)


def to_nyc(value: datetime) -> datetime:
    """Coerce a datetime into America/New_York, assuming NYC for a naive input."""
    if value.tzinfo is None:
        return value.replace(tzinfo=NYC_TZ)
    return value.astimezone(NYC_TZ)


_UNIT_JUNK = re.compile(r"(?i)\b(apt|apartment|unit|no|number|ste|suite|#)\b|[#.\s_-]+")


def normalize_unit(unit: str | None) -> str | None:
    """"Apt 4B", "#4b", "Unit 4-B" -> "4B".  None and blanks -> None."""
    if unit is None:
        return None
    cleaned = _UNIT_JUNK.sub("", unit).upper()
    return cleaned or None


def normalize_address(address: str) -> str:
    """Casefold and squeeze an address so the same building hashes the same way."""
    return re.sub(r"[^a-z0-9]+", " ", address.lower()).strip()


def sha1_key(*parts: str | None) -> str:
    raw = "|".join("" if p is None else p for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class Borough(StrEnum):
    """Values are BBL borough codes."""

    MANHATTAN = "1"
    BRONX = "2"
    BROOKLYN = "3"
    QUEENS = "4"
    STATEN_ISLAND = "5"


# ---------- ingest ----------


class SourceInfo(BaseModel):
    """Hybrid: a known site's name if recognized, else the sender."""

    key: str          # "streeteasy" | "zillow" | "apartments_com" | sender domain
    label: str        # "StreetEasy", or the From: display name, e.g. "Corcoran Alerts"
    known: bool       # True when the domain matched alerts.known_sources
    sender: str       # raw From: address


class RawAlert(BaseModel):
    message_id: str   # RFC 822 Message-ID; primary key of `alerts`
    source: SourceInfo
    fetched_from: Literal["inbox", "label", "both"]
    received_at: datetime
    subject: str
    html: str | None = None
    text: str | None = None


class ParsedListing(BaseModel):
    """Claude's output: the one listing an alert is about."""

    listing_url: HttpUrl | None = None
    street_address: str                  # "305 W 98th St" (no unit)
    unit: str | None = None              # "4B"
    city_or_borough: str | None = None
    zip: str | None = None
    rent_usd: int = Field(gt=0)          # monthly asking rent
    beds: float = Field(ge=0)            # 0 = studio
    baths: float | None = None
    sqft: int | None = None
    no_fee: bool | None = None
    available_on: date | None = None
    photo_url: HttpUrl | None = None


class ParsedAlert(BaseModel):
    # One listing per email at most: the one the email is about, never its "you might
    # also like" extras. Each listing costs a full scan, so a second row is refused.
    listings: list[ParsedListing] = Field(default_factory=list, max_length=1)


class Location(BaseModel):
    lat: float
    lng: float
    formatted_address: str
    borough: Borough | None = None
    zip: str | None = None
    neighborhood: str | None = None      # Google address component "neighborhood"
    bbl: str | None = None               # 10-digit tax lot, from NYC GeoSearch
    bin: str | None = None


class Sighting(BaseModel):
    source: SourceInfo
    url: HttpUrl | None = None
    rent_usd: int
    seen_at: datetime


class Listing(BaseModel):
    listing_id: str      # assigned from the canonical record by ingest.dedupe
    building_key: str    # resolved by store.resolve_building_key
    details: ParsedListing               # latest sighting wins
    location: Location
    sightings: list[Sighting] = []       # one per site/price seen
    first_seen: datetime
    last_seen: datetime


# ---------- settings (written by the dashboard) ----------


class Destination(BaseModel):
    destination_id: int
    name: str                            # "Campus"
    address: str                         # as typed by the user
    lat: float                           # geocoded when saved; save is refused
    lng: float                           # if geocoding fails
    updated_at: datetime


# ---------- scans ----------


class ScanError(BaseModel):
    part: str            # "flood:2015", "hpd", "places:deli", "commute:2", ...
    message: str
    retryable: bool


class FloodMapHit(BaseModel):
    """Result against one map."""

    in_sfha: bool                        # inside a Special Flood Hazard Area (A*/V*)
    zone_at_point: str | None = None     # FLD_ZONE at the address, e.g. "AE", "X"
    # 0.0 when inside; None when the map holds no zones to measure against.
    # Never infinity: JSON has no infinity, so it serializes to null and then fails to
    # load back into a required float -- which is exactly what happens when a flood map
    # file is missing. See FloodResult below.
    distance_to_nearest_m: float | None = None
    nearest_zone: str | None = None


FloodStatus = Literal["both_maps", "effective_only", "preliminary_only", "neither"]


class FloodResult(BaseModel):
    """The combined field the dashboard shows."""

    status: FloodStatus
    # Smaller of the two maps' distances, or None when neither map could be read.
    # This is nullable rather than infinite on purpose: `float("inf")` dumps to JSON
    # `null`, so a required float here made every listing unreadable as soon as the
    # flood files were absent -- the project's own state until the datasets are built.
    distance_to_nearest_m: float | None = None
    effective_2007: FloodMapHit | None = None    # FEMA NFHL; sets insurance requirements
    preliminary_2015: FloodMapHit | None = None  # NYC building code; None if lookup failed


class RentStabResult(BaseModel):
    building_on_list: bool | None = None  # >= 1 registered stabilized unit; None = no match
    list_year: int
    match_method: Literal["bbl", "address", "none"]


class Violation(BaseModel):
    violation_id: str
    hazard_class: Literal["A", "B", "C", "I"]
    issued_on: date | None = None
    inspected_on: date | None = None
    is_open: bool
    status: str                          # HPD current status text
    description: str
    apartment: str | None = None


class ViolationsResult(BaseModel):
    window_years: int
    open_count: int
    counts_by_class: dict[str, int] = {}  # within window, open + closed
    in_listing_unit: list[Violation] = []
    items: list[Violation] = []           # newest first, capped at 200


class BuildingScan(BaseModel):
    building_key: str
    scanned_at: datetime
    flood: FloodResult | None = None
    rent_stab: RentStabResult | None = None
    violations: ViolationsResult | None = None
    errors: list[ScanError] = []


PlaceCategory = Literal["grocery", "subway", "coffee", "deli", "park", "library"]
PLACE_CATEGORIES: tuple[PlaceCategory, ...] = (
    "grocery",
    "subway",
    "coffee",
    "deli",
    "park",
    "library",
)
AGENT_CATEGORIES: tuple[PlaceCategory, ...] = (
    "grocery",
    "coffee",
    "deli",
    "park",
    "library",
)


class NearbyPlace(BaseModel):
    category: PlaceCategory
    name: str
    place_id: str | None = None          # Google place id; None for subway stations
    lat: float
    lng: float
    walk_min: int
    walk_m: int
    lines: list[str] = []                # subway only, e.g. ["1", "2", "3"]
    why_kept: str | None = None          # agent's reason, e.g. "independent bodega"


class EnvironmentScan(BaseModel):
    building_key: str
    scanned_at: datetime
    places: dict[PlaceCategory, list[NearbyPlace]] = {}  # nearest first, up to 3 each
    method: Literal["agent", "fallback"]
    errors: list[ScanError] = []


CommuteMode = Literal["transit", "drive"]


class CommuteTime(BaseModel):
    """A door-to-door trip to a saved destination. Never a walking time.

    Transit first; driving when Google finds no transit route at all, which happens in
    parts of Staten Island and eastern Queens. `mode` says which you are looking at, so
    a 40-minute drive is never mistaken for a 40-minute train.
    """

    destination_id: int
    destination_name: str
    depart_at: datetime                  # next weekday at commute.depart_local_time
    mode: CommuteMode = "transit"
    # Door to door, in `mode`. None = neither transit nor driving found a route.
    # The name predates the driving fallback; it is kept because renaming a field inside
    # EnrichedListing is a contract break and would strand every stored listing.
    transit_min: int | None = None
    walk_min: int | None = None          # walking inside a transit trip
    transfers: int | None = None
    lines: list[str] = []                # in order, e.g. ["1", "M60-SBS"]
    distance_m: int | None = None        # driving only
    computed_at: datetime

    @property
    def minutes(self) -> int | None:
        """A clearer name for the same number."""
        return self.transit_min

    @property
    def is_driving(self) -> bool:
        return self.mode == "drive"


class ComparisonResult(BaseModel):
    westegg_neighborhood: str | None = None
    # "boundary": the listing's coordinates fall inside the map's own outline for the
    # neighborhood -- no name matching needed. "alias"/"claude": matched by name.
    match_method: Literal["boundary", "alias", "claude", "none"]
    match_confidence: Literal["high", "medium", "low"] | None = None  # Claude matches only
    bed_bucket: Literal["1BR", "2BR", "3+BR"] | None = None  # studios -> None
    area_rent_usd: int | None = None
    statistic: str = ""                  # as labeled on the map, e.g. "median"
    period: str = ""                     # e.g. "Q3 2026"
    diff_usd: int | None = None          # listing minus area
    diff_pct: float | None = None        # (listing - area) / area * 100, 1 decimal
    note: str | None = None
    # How solid the area figure is: the rented listings it is the median of (0 for the
    # map's own estimate), and how they were gathered -- in_boundary, within_<r>m,
    # borough_median or map_estimate. Empty for a rent table uploaded by hand.
    area_comps: int | None = None
    area_method: str = ""


# ---------- report ----------


class Flag(BaseModel):
    kind: Literal["good", "warn", "bad"]
    code: str                            # see report/flags.py rules
    text: str


class ReportDraft(BaseModel):
    """What Claude returns from report/summarize.py.

    # SPEC: the spec makes `ListingReport` the summarizer's output type, but that type
    # carries `flags`, which the spec also says are "computed by code, passed to Claude
    # as input". Under structured outputs Claude would have to invent them. So Claude
    # returns this narrower draft and code composes the ListingReport.

    Every bound here is a *schema hint* rather than a validation rule. Structured outputs
    constrain generation to the schema, so Claude is steered to a short verdict and three
    bullets; but enforcing the same bound in Pydantic would raise during parsing and lose
    a whole listing's report over one long sentence. Code trims in `compose` instead.
    """

    verdict: str = Field(json_schema_extra={"maxLength": 120})
    pros: list[str] = Field(default=[], json_schema_extra={"maxItems": 3})
    cons: list[str] = Field(default=[], json_schema_extra={"maxItems": 3})


class ListingReport(BaseModel):
    verdict: str = Field(max_length=120)
    pros: list[str] = Field(default=[], max_length=3)
    cons: list[str] = Field(default=[], max_length=3)
    flags: list[Flag] = []               # computed by code, passed to Claude as input

    @classmethod
    def compose(cls, draft: ReportDraft, flags: list[Flag]) -> ListingReport:
        """Attach code-computed flags to Claude's draft, truncating an over-long verdict."""
        verdict = draft.verdict.strip()
        if len(verdict) > 120:
            verdict = verdict[:119].rstrip() + "…"
        return cls(
            verdict=verdict,
            pros=draft.pros[:3],
            cons=draft.cons[:3],
            flags=flags,
        )


class EnrichedListing(BaseModel):
    listing: Listing
    building: BuildingScan
    environment: EnvironmentScan
    commutes: list[CommuteTime] = []     # one per saved destination
    comparison: ComparisonResult
    report: ListingReport | None = None
    run_id: str


class RunSummary(BaseModel):
    run_id: str
    status: Literal["running", "ok", "partial", "failed"]
    started_at: datetime
    finished_at: datetime | None = None
    counts: dict[str, int] = {}
    errors: list[str] = []


# ---------- moving the database between machines ----------


class DatabaseCopy(BaseModel):
    """What `export-db` wrote or `import-db` installed."""

    path: str
    listings: int
    size_bytes: int
    backup: str | None = None  # import only: where the replaced database was moved
