"""The contract between the dashboard and everything else.

The dashboard may import this module and api_models, and nothing else from core. Reads
go through a read-only connection; the only writes it can cause are saving or deleting
a destination, queueing or cancelling a job, and a validated static-file upload.

Nothing heavy happens here. Admin actions queue a job; the separate `rentsearch worker`
process runs it, so a reloading page can never stop or corrupt a pipeline run.
"""

from __future__ import annotations

import csv
import io
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, exports, jobs
from .api_models import (
    BadgeThresholds,
    ExportName,
    FilterOptions,
    ListingMap,
    MapPin,
    ListingDetail,
    ListingFilters,
    ListingRow,
    RunStatus,
    StaticFile,
    StaticFileStatus,
    UiConfig,
    UploadResult,
)
from .jobs import JobLogLine, JobRun, JobSpecView
from .models import Destination, EnrichedListing, now_nyc
from .store import Store, open_store

log = logging.getLogger(__name__)

# Bumped only when a view-model field is removed or renamed. Adding an optional field
# is not a breaking change. See tests/test_api_contract.py.
API_VERSION = "1.0"

STATIC_FILES = (
    "flood_effective_2007.geojson",
    "flood_prelim_2015.geojson",
    "rent_stabilized.csv",
    "subway_stations.csv",
    "westegg_rents.csv",
    "neighborhood_aliases.csv",
)


class ApiError(RuntimeError):
    """Something the dashboard should show the user, not a bug."""


def _ro() -> Store:
    """A read-only store. `open_store` creates the schema first if the file is absent."""
    return open_store(readonly=True)


def _rw() -> Store:
    return open_store()


# ---------------------------------------------------------------- reads


def ui_config() -> UiConfig:
    """Display thresholds. The dashboard may not import config.py itself."""
    cfg = config.load_config()
    return UiConfig(
        badges={
            name: BadgeThresholds(near_max=bounds[0], ok_max=bounds[1])
            for name, bounds in cfg.badges.items()
        },
        max_destinations=cfg.commute.max_destinations,
        places_per_category=cfg.scan.places_per_category,
        violations_window_years=cfg.scan.violations_window_years,
        near_flood_m=cfg.scan.near_flood_m,
    )


def _to_row(enriched: EnrichedListing) -> ListingRow:
    listing = enriched.listing
    places = enriched.environment.places if enriched.environment else {}
    subway = (places.get("subway") or [None])[0]
    grocery = (places.get("grocery") or [None])[0]
    building = enriched.building
    comparison = enriched.comparison
    report = enriched.report

    labels: list[str] = []
    for sighting in listing.sightings:
        if sighting.source.label not in labels:
            labels.append(sighting.source.label)

    return ListingRow(
        listing_id=listing.listing_id,
        source_label=labels[0] if labels else "unknown",
        source_labels=labels,
        address=listing.location.formatted_address,
        unit=listing.details.unit,
        neighborhood=listing.location.neighborhood,
        lat=listing.location.lat,
        lng=listing.location.lng,
        rent_usd=listing.details.rent_usd,
        beds=listing.details.beds,
        baths=listing.details.baths,
        sqft=listing.details.sqft,
        no_fee=listing.details.no_fee,
        listing_url=str(listing.details.listing_url) if listing.details.listing_url else None,
        photo_url=str(listing.details.photo_url) if listing.details.photo_url else None,
        diff_pct=comparison.diff_pct if comparison else None,
        diff_usd=comparison.diff_usd if comparison else None,
        area_rent_usd=comparison.area_rent_usd if comparison else None,
        comparison_uncertain=bool(comparison and comparison.match_confidence == "low"),
        flood_status=building.flood.status if building and building.flood else None,
        flood_distance_m=(
            building.flood.distance_to_nearest_m if building and building.flood else None
        ),
        building_on_list=(
            building.rent_stab.building_on_list if building and building.rent_stab else None
        ),
        open_violations=(
            building.violations.open_count if building and building.violations else None
        ),
        nearest_subway=subway.name if subway else None,
        subway_lines=subway.lines if subway else [],
        subway_walk_min=subway.walk_min if subway else None,
        grocery_walk_min=grocery.walk_min if grocery else None,
        commute_min={c.destination_id: c.transit_min for c in enriched.commutes},
        commute_mode={c.destination_id: c.mode for c in enriched.commutes},
        flags=report.flags if report else [],
        verdict=report.verdict if report else None,
        first_seen=listing.first_seen,
        last_seen=listing.last_seen,
    )


def _keep(row: ListingRow, filters: ListingFilters) -> bool:
    if filters.beds and row.beds not in filters.beds:
        return False
    if filters.rent_min is not None and row.rent_usd < filters.rent_min:
        return False
    if filters.rent_max is not None and row.rent_usd > filters.rent_max:
        return False
    if filters.max_subway_min is not None:
        if row.subway_walk_min is None or row.subway_walk_min > filters.max_subway_min:
            return False
    if filters.max_commute_min is not None:
        known = [m for m in row.commute_min.values() if m is not None]
        if not known or max(known) > filters.max_commute_min:
            return False
    if filters.hide_flood_zone and row.flood_status in (
        "both_maps",
        "effective_only",
        "preliminary_only",
    ):
        return False
    if filters.stabilized_only and not row.building_on_list:
        return False
    if filters.source_keys and not (set(filters.source_keys) & set(row.source_labels)):
        return False
    if filters.neighborhoods and row.neighborhood not in filters.neighborhoods:
        return False
    return True


def _sort_key(row: ListingRow, sort_by: str) -> tuple[int, float]:
    """(is_missing, value) so rows with no value always sort last, either direction."""
    if sort_by == "rent":
        return (0, float(row.rent_usd))
    if sort_by == "diff_pct":
        return (1, 0.0) if row.diff_pct is None else (0, row.diff_pct)
    if sort_by == "subway_walk":
        return (1, 0.0) if row.subway_walk_min is None else (0, float(row.subway_walk_min))
    if sort_by == "commute":
        known = [m for m in row.commute_min.values() if m is not None]
        return (1, 0.0) if not known else (0, float(max(known)))
    return (0, row.first_seen.timestamp())


def list_listings(filters: ListingFilters | None = None) -> list[ListingRow]:
    """Rows for the listings table.

    Filtering and sorting happen in Python because an EnrichedListing is stored as one
    JSON blob. For a single-user tool with hundreds of listings that is cheaper than the
    JSON extraction SQL it would take to do otherwise.
    """
    filters = filters or ListingFilters()
    with _ro() as store:
        rows = [_to_row(e) for e in store.all_enriched()]

    kept = [row for row in rows if _keep(row, filters)]
    kept.sort(key=lambda r: _sort_key(r, filters.sort_by), reverse=filters.descending)
    # A missing value sorts last regardless of direction.
    missing = [r for r in kept if _sort_key(r, filters.sort_by)[0] == 1]
    present = [r for r in kept if _sort_key(r, filters.sort_by)[0] == 0]
    ordered = present + missing
    return ordered[filters.offset : filters.offset + filters.limit]


def get_listing(listing_id: str) -> ListingDetail | None:
    with _ro() as store:
        enriched = store.get_enriched(listing_id)
    if enriched is None:
        return None
    return ListingDetail(row=_to_row(enriched), enriched=enriched)


WALK_CATEGORIES = ("grocery", "subway", "coffee", "deli", "park", "library")


def listing_map(listing_id: str) -> ListingMap | None:
    """The listing, everything walkable around it, and each saved destination.

    One call, so the map does not have to reach through the scan models itself.
    """
    with _ro() as store:
        enriched = store.get_enriched(listing_id)
        destinations = {d.destination_id: d for d in store.destinations()}
    if enriched is None:
        return None

    listing = enriched.listing
    unit = f" {listing.details.unit}" if listing.details.unit else ""
    pins = [
        MapPin(
            kind="listing",
            name=listing.location.formatted_address.split(",")[0] + unit,
            lat=listing.location.lat,
            lng=listing.location.lng,
            detail=f"${listing.details.rent_usd:,} · "
            + ("studio" if listing.details.beds == 0 else f"{listing.details.beds:g} bed"),
        )
    ]

    places = enriched.environment.places if enriched.environment else {}
    for category in WALK_CATEGORIES:
        for place in places.get(category) or []:
            pins.append(
                MapPin(
                    kind=category,
                    name=place.name,
                    lat=place.lat,
                    lng=place.lng,
                    detail=f"{place.walk_min} min walk",
                    walk_min=place.walk_min,
                    lines=place.lines,
                    why_kept=place.why_kept,
                )
            )

    for commute in enriched.commutes:
        destination = destinations.get(commute.destination_id)
        if destination is None:
            continue
        if commute.transit_min is None:
            detail = "no route found"
        else:
            how = "driving" if commute.mode == "drive" else "by transit"
            detail = f"{commute.transit_min} min {how}"
            if commute.lines:
                detail += " · " + " → ".join(commute.lines)
        pins.append(
            MapPin(
                kind="destination",
                name=commute.destination_name,
                lat=destination.lat,
                lng=destination.lng,
                detail=detail,
            )
        )

    return ListingMap(
        listing_id=listing_id,
        center_lat=listing.location.lat,
        center_lng=listing.location.lng,
        pins=pins,
    )


def filter_options() -> FilterOptions:
    """The values present in the data, so the filter widgets offer real choices."""
    with _ro() as store:
        rows = [_to_row(e) for e in store.all_enriched()]
    if not rows:
        return FilterOptions()

    sources: dict[str, str] = {}
    for row in rows:
        for label in row.source_labels:
            sources[label] = label
    rents = [row.rent_usd for row in rows]
    return FilterOptions(
        beds=sorted({row.beds for row in rows}),
        sources=sorted(sources.items()),
        neighborhoods=sorted({row.neighborhood for row in rows if row.neighborhood}),
        rent_min=min(rents),
        rent_max=max(rents),
        total_listings=len(rows),
    )


def list_destinations() -> list[Destination]:
    with _ro() as store:
        return store.destinations()


def latest_run() -> RunStatus | None:
    with _ro() as store:
        run = store.latest_run()
        if run is None:
            return None
        cost = store.run_cost_usd(run.run_id)
    return RunStatus(
        run_id=run.run_id,
        status=run.status,
        started_at=run.started_at,
        finished_at=run.finished_at,
        new_listings=run.counts.get("listings", 0),
        counts=run.counts,
        errors=run.errors,
        claude_cost_usd=cost,
    )


def recent_runs(limit: int = 20) -> list[RunStatus]:
    with _ro() as store:
        return [
            RunStatus(
                run_id=run.run_id,
                status=run.status,
                started_at=run.started_at,
                finished_at=run.finished_at,
                new_listings=run.counts.get("listings", 0),
                counts=run.counts,
                errors=run.errors,
                claude_cost_usd=store.run_cost_usd(run.run_id),
            )
            for run in store.runs(limit)
        ]


def job_specs() -> list[JobSpecView]:
    """What the Admin page can run. A new job appears here with no UI change."""
    jobs.ensure_registered()
    return jobs.job_specs()


def list_jobs(limit: int = 50) -> list[JobRun]:
    with _ro() as store:
        return store.jobs(limit)


def get_job(job_id: str) -> JobRun | None:
    with _ro() as store:
        return store.get_job(job_id)


def job_log(job_id: str, after_seq: int = 0) -> list[JobLogLine]:
    with _ro() as store:
        return store.job_log(job_id, after_seq)


def export_csv(name: ExportName) -> bytes:
    with _ro() as store:
        return exports.export(name, store)


def static_files() -> list[StaticFileStatus]:
    """What exists in data/static/, so the Admin page can show what is missing."""
    static = config.paths().static
    out: list[StaticFileStatus] = []
    for name in STATIC_FILES:
        path = static / name
        if not path.exists():
            out.append(StaticFileStatus(name=name, exists=False))
            continue
        stat = path.stat()
        rows: int | None = None
        if path.suffix == ".csv":
            try:
                with path.open(newline="") as handle:
                    rows = max(0, sum(1 for _ in handle) - 1)
            except OSError:
                rows = None
        out.append(
            StaticFileStatus(
                name=name,
                exists=True,
                rows=rows,
                bytes=stat.st_size,
                built_at=datetime.fromtimestamp(stat.st_mtime).astimezone(),
            )
        )
    return out


def read_static(name: str) -> bytes:
    """Download a static dataset. The Admin page offers this beside each upload box."""
    if name not in STATIC_FILES:
        raise ApiError(f"{name!r} is not a static dataset")
    path = config.paths().static / name
    if not path.exists():
        raise ApiError(f"{name} has not been built yet")
    return path.read_bytes()


def read_artifact(job_id: str, filename: str) -> bytes:
    """A file a job produced, such as capture_westegg's screenshot."""
    directory = (config.paths().jobs / job_id).resolve()
    target = (directory / filename).resolve()
    # Keep the dashboard inside the job's own directory.
    if not str(target).startswith(str(directory)) or not target.is_file():
        raise ApiError(f"no artifact {filename!r} for job {job_id}")
    return target.read_bytes()


# ---------------------------------------------------------------- commands


def save_destination(
    name: str, address: str, destination_id: int | None = None
) -> Destination:
    """Geocode and save a commute destination. Refused if the address cannot be found."""
    import asyncio

    from .geo.geocode import geocode_address

    name = (name or "").strip()
    address = (address or "").strip()
    if not name or not address:
        raise ApiError("a destination needs both a name and an address")

    limit = config.load_config().commute.max_destinations
    with _rw() as store:
        existing = store.destinations()
        if destination_id is None and len(existing) >= limit:
            raise ApiError(f"at most {limit} destinations; remove one first")

        try:
            where = asyncio.run(geocode_address(address, store=store))
        except Exception as exc:  # noqa: BLE001
            raise ApiError(f"could not look up that address: {exc}") from exc
        if where is None:
            raise ApiError(
                f"could not find {address!r} in New York City. Try a fuller address."
            )

        return store.save_destination(
            Destination(
                destination_id=destination_id or 0,
                name=name,
                address=address,
                lat=where.lat,
                lng=where.lng,
                updated_at=now_nyc(),
            )
        )


def delete_destination(destination_id: int) -> None:
    with _rw() as store:
        store.delete_destination(destination_id)


def start_job(name: str, params: dict[str, Any] | None = None) -> JobRun:
    """Queue a job. The worker runs it; this only writes a row."""
    jobs.ensure_registered()
    spec = jobs.JOBS.get(name)
    if spec is None:
        raise ApiError(f"no such job {name!r}")
    try:
        validated = spec.params_model.model_validate(params or {})
    except Exception as exc:  # noqa: BLE001 - a form error, not a bug
        raise ApiError(f"{name}: {exc}") from exc

    with _rw() as store:
        return store.queue_job(name, validated.model_dump(mode="json"))


def cancel_job(job_id: str) -> None:
    with _rw() as store:
        store.request_cancel(job_id)


def upload_static(name: StaticFile, content: bytes) -> UploadResult:
    """Replace a static file, keeping the old one as a backup.

    The file is checked against its contract first: a failed check leaves the old file
    untouched.
    """
    if name not in ("westegg_rents.csv", "neighborhood_aliases.csv"):
        return UploadResult(ok=False, rows=0, problems=[f"{name!r} cannot be uploaded"])

    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return UploadResult(ok=False, rows=0, problems=[f"not UTF-8 text: {exc}"])

    rows = list(csv.DictReader(io.StringIO(text)))
    problems = _check_upload(name, rows)
    if problems:
        return UploadResult(ok=False, rows=len(rows), problems=problems)

    static = config.paths().static
    static.mkdir(parents=True, exist_ok=True)
    target = static / name
    backup_path: str | None = None
    if target.exists():
        stamp = now_nyc().strftime("%Y%m%d-%H%M%S")
        backup = static / f"{name}.bak-{stamp}"
        backup.write_bytes(target.read_bytes())
        backup_path = str(backup)
        _prune_backups(static, name)

    # Write beside the target, then swap, so a crash never leaves a half file in place.
    temporary = static / f".{name}.incoming"
    temporary.write_text(text)
    temporary.replace(target)

    if name == "neighborhood_aliases.csv":
        _import_aliases(rows)

    return UploadResult(ok=True, rows=len(rows), problems=[], backup_path=backup_path)


def _check_upload(name: str, rows: list[dict[str, Any]]) -> list[str]:
    if not rows:
        return ["the file has no data rows"]

    if name == "westegg_rents.csv":
        from .tools.westegg import AreaRent, validate_rows

        required = {"neighborhood", "bed_bucket", "rent_usd"}
        missing = required - set(rows[0])
        if missing:
            return [f"missing column(s): {', '.join(sorted(missing))}"]
        parsed: list[AreaRent] = []
        problems: list[str] = []
        for index, row in enumerate(rows, start=2):
            try:
                parsed.append(
                    AreaRent(
                        neighborhood=str(row["neighborhood"]).strip(),
                        area=str(row.get("area", "")).strip(),
                        bed_bucket=str(row["bed_bucket"]).strip(),
                        rent_usd=int(float(row["rent_usd"])),
                        statistic=str(row.get("statistic", "median")).strip(),
                        period=str(row.get("period", "")).strip(),
                    )
                )
            except Exception as exc:  # noqa: BLE001
                problems.append(f"row {index}: {exc}")
        return problems + validate_rows(parsed)

    # neighborhood_aliases.csv
    required = {"google_name", "westegg_name"}
    missing = required - set(rows[0])
    if missing:
        return [f"missing column(s): {', '.join(sorted(missing))}"]
    problems = []
    seen: set[str] = set()
    for index, row in enumerate(rows, start=2):
        key = str(row.get("google_name", "")).strip().lower()
        if not key:
            problems.append(f"row {index}: empty google_name")
        elif key in seen:
            problems.append(f"row {index}: duplicate google_name {key!r}")
        seen.add(key)
    return problems


def _import_aliases(rows: list[dict[str, Any]]) -> None:
    """Aliases live in SQLite; the CSV is an import/export format, not the store."""
    with _rw() as store:
        for row in rows:
            google_name = str(row.get("google_name", "")).strip()
            if not google_name:
                continue
            westegg_name = str(row.get("westegg_name", "")).strip() or None
            store.save_neighborhood_alias(
                google_name,
                westegg_name,
                str(row.get("confidence", "") or "").strip() or None,
                "upload",
            )


def _prune_backups(static: Path, name: str) -> None:
    keep = config.load_config().admin.keep_static_backups
    backups = sorted(static.glob(f"{name}.bak-*"), reverse=True)
    for stale in backups[keep:]:
        stale.unlink(missing_ok=True)
