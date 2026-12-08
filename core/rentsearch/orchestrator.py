"""One daily run, end to end.

Fetch alerts -> parse -> geocode -> de-duplicate -> scan -> flag -> summarize -> save.

Nothing in here may let one bad listing, one failed parse or one dead API end the run.
A run with any scan errors finishes `partial`; only an authentication failure, which
means nothing can work, finishes `failed`.

# SPEC: four corrections to the spec's pseudocode, all about not losing work:
#   * parses run with return_exceptions, so one failed parse cannot abort the gather and
#     contradict "scans never raise"; the spec's zip(alerts, parsed) also required
#     order preservation that gather_limited did not promise.
#   * geocoding runs concurrently instead of sequentially inside a comprehension, and a
#     listing dropped for a bad address is logged and counted instead of vanishing.
#   * cached() locks on (cache_name, building_key) rather than building_key alone --
#     with one lock per building the spec's own asyncio.gather of building_scan and
#     environment_scan would run serially, since both share the key.
#   * a scan carrying a retryable error is not cached, so one 503 cannot hide a
#     building's data for the full TTL.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from pydantic import HttpUrl, TypeAdapter

from . import llm
from .config import load_config
from .geo.geocode import geocode
from .ingest.dedupe import merge
from .ingest.gmail_imap import Connect, fetch_alerts
from .ingest.parse_alert import parse_alert
from .ingest.photos import cover_photo
from .models import (
    Destination,
    EnrichedListing,
    Listing,
    Location,
    ParsedListing,
    RawAlert,
    RunSummary,
    ScanError,
    SourceInfo,
    now_nyc,
)
from .report.flags import compute_flags
from .report.summarize import summarize
from .scans import building as building_scan_module
from .scans import environment as environment_scan_module
from .scans.building import _flood_part, _rent_stab_part, building_scan
from .scans.commute import backfill_commutes, commutes
from .scans.comparison import compare
from .scans.environment import environment_scan, subway_places
from .store import Store, open_store

log = logging.getLogger(__name__)
_HTTP_URL = TypeAdapter(HttpUrl)

T = TypeVar("T")


@dataclass
class Progress:
    """Where a run has got to.

    Reported through a callback rather than printed, because core does not own the
    terminal -- the CLI renders these, and the worker ignores them.
    """

    phase: str
    done: int = 0
    total: int | None = None
    note: str = ""

    @property
    def fraction(self) -> float | None:
        if not self.total:
            return None
        return min(1.0, self.done / self.total)


ProgressHook = Callable[[Progress], None]


def _noop(_progress: Progress) -> None:
    pass


# How many listing IDs one cause line names before it says "+N more".
MAX_IDS_PER_CAUSE = 5


def _cause_line(cause: str, listing_ids: list[str]) -> str:
    """'hpd: 1 listing (abc)', or 'flood:2007: 14 listing(s) (a, b, c, d, e, +9 more)'."""
    count = len(listing_ids)
    shown = ", ".join(listing_ids[:MAX_IDS_PER_CAUSE])
    if count > MAX_IDS_PER_CAUSE:
        shown += f", +{count - MAX_IDS_PER_CAUSE} more"
    noun = "1 listing" if count == 1 else f"{count} listing(s)"
    return f"{cause}: {noun} ({shown})"


async def gather_limited(
    factories: list[Callable[[], Awaitable[T]]],
    limit: int,
    on_item: Callable[[], None] | None = None,
) -> list[T | BaseException]:
    """Run at most `limit` coroutines at a time, preserving order.

    Exceptions are returned in place, never raised: the caller decides what one
    failure costs. `on_item` fires as each one finishes, in completion order, which is
    what lets a concurrent phase report progress at all.
    """
    semaphore = asyncio.Semaphore(max(1, limit))

    async def run(factory: Callable[[], Awaitable[T]]) -> T:
        async with semaphore:
            try:
                return await factory()
            finally:
                if on_item is not None:
                    on_item()

    return await asyncio.gather(
        *(run(factory) for factory in factories), return_exceptions=True
    )


class ScanCache:
    """Per-key locks plus TTL reads, so two units in one building scan it once."""

    def __init__(self, store: Store, bypass: set[str] | None = None):
        self.store = store
        self.bypass = bypass or set()
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _lock(self, cache: str, key: str) -> asyncio.Lock:
        # Keyed by (cache, building_key): locking on the building alone would serialise
        # the building and environment scans, which are meant to run together.
        return self._locks.setdefault((cache, key), asyncio.Lock())

    async def building(self, listing: Listing):
        async with self._lock("building", listing.building_key):
            if "building" not in self.bypass:
                cached = self.store.get_building_scan(listing.building_key)
                if cached is not None:
                    return cached
            scan = await building_scan(listing)
            if building_scan_module.is_cacheable(scan):
                self.store.save_building_scan(scan)
            return scan

    async def environment(self, listing: Listing):
        async with self._lock("environment", listing.building_key):
            if "environment" not in self.bypass:
                cached = self.store.get_environment_scan(listing.building_key)
                if cached is not None:
                    return cached
            scan = await environment_scan(listing)
            if environment_scan_module.is_cacheable(scan):
                self.store.save_environment_scan(scan)
            return scan


# ---------- the stages ----------


async def _parse_alerts(
    alerts: list[RawAlert], limit: int, on_item: Callable[[], None] | None = None
) -> tuple[list[tuple[RawAlert, list[ParsedListing]]], list[str], list[str]]:
    """(alert, listings) per alert that parsed, plus the ids that parsed and failed."""
    parsed = await gather_limited(
        [lambda a=a: parse_alert(a) for a in alerts], limit, on_item=on_item
    )

    ok: list[tuple[RawAlert, list[ParsedListing]]] = []
    parsed_ids: list[str] = []
    failed_ids: list[str] = []
    for alert, result in zip(alerts, parsed, strict=True):
        if isinstance(result, BaseException):
            log.warning("parse failed for %s: %s", alert.message_id, result)
            failed_ids.append(alert.message_id)
            continue
        ok.append((alert, result.listings))
        parsed_ids.append(alert.message_id)
    return ok, parsed_ids, failed_ids


async def _geocode_all(
    rows: list[tuple[ParsedListing, SourceInfo]], store: Store, limit: int,
    on_item: Callable[[], None] | None = None,
) -> tuple[list[tuple[ParsedListing, Location, SourceInfo]], list[str]]:
    """Geocode concurrently. Listings with an unusable address are logged, not dropped silently."""
    located = await gather_limited(
        [lambda d=details: geocode(d, store=store) for details, _source in rows], limit,
        on_item=on_item,
    )

    kept: list[tuple[ParsedListing, Location, SourceInfo]] = []
    problems: list[str] = []
    for (details, source), result in zip(rows, located, strict=True):
        if isinstance(result, BaseException):
            message = f"geocode failed for {details.street_address!r}: {result}"
            log.warning(message)
            problems.append(message)
            continue
        if result is None:
            message = f"{details.street_address!r} is not a usable NYC address; skipped"
            log.info(message)
            problems.append(message)
            continue
        kept.append((details, result, source))
    return kept, problems


async def enrich_listing(
    listing: Listing,
    destinations: list[Destination],
    cache: ScanCache,
    store: Store,
    run_id: str,
) -> EnrichedListing:
    """Run all four scans for one listing, then flag and summarize it."""
    bypass_commute = "commute" in cache.bypass
    building, environment, (commute_times, commute_errors), comparison = await asyncio.gather(
        cache.building(listing),
        cache.environment(listing),
        commutes(listing, destinations, store=store, bypass_cache=bypass_commute),
        compare(listing, store=store),
    )

    enriched = EnrichedListing(
        listing=listing,
        building=building,
        environment=environment,
        commutes=commute_times,
        comparison=comparison,
        report=None,
        run_id=run_id,
    )
    if commute_errors:
        enriched.building.errors.extend(commute_errors)

    # The four scans above are the expensive part and they have already succeeded. A
    # failure while flagging or writing the verdict must not throw them away, so the
    # listing is saved either way and the report is best-effort.
    try:
        flags = compute_flags(enriched)
        enriched.report = await summarize(enriched, flags)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "could not build a report for %s (%s); saving the scans anyway",
            listing.listing_id,
            exc,
        )
        enriched.building.errors.append(
            ScanError(part="report", message=str(exc), retryable=True)
        )

    store.save_enriched(enriched)
    return enriched


async def refresh_reports(
    listing_ids: list[str],
    destinations: list[Destination],
    store: Store,
    on_progress: ProgressHook | None = None,
) -> int:
    """Rebuild each listing's enriched view from the authoritative tables.

    # SPEC: the spec's backfill_commutes writes the `commutes` table, but
    # EnrichedListing.commutes is frozen into `enriched.data_json`, so the dashboard
    # would keep showing the old figures and COMMUTE_LONG would stay stale.

    The same is true of the building and environment scans: `enriched` holds a frozen
    copy of each, and `building_scans` / `environment_scans` are the live ones. So every
    part is re-read here, not just the commutes -- otherwise filling a dataset in (the
    subway list arriving, say) updates the cache and changes nothing a person can see.

    A scan whose TTL has expired reads as absent; the frozen copy is kept in that case,
    because stale data still beats blanking a listing.
    """
    report = on_progress or _noop
    wanted = {d.destination_id for d in destinations}
    refreshed = 0

    for index, listing_id in enumerate(listing_ids, start=1):
        report(Progress(phase="Rewriting reports", done=index, total=len(listing_ids)))
        enriched = store.get_enriched(listing_id)
        if enriched is None:
            continue

        building_key = enriched.listing.building_key
        building = store.get_building_scan(building_key)
        if building is not None:
            enriched.building = building
        environment = store.get_environment_scan(building_key)
        if environment is not None:
            enriched.environment = environment
        enriched.commutes = [
            c for c in store.commutes_for(building_key) if c.destination_id in wanted
        ]

        enriched.report = await summarize(enriched, compute_flags(enriched))
        store.save_enriched(enriched)
        refreshed += 1
    return refreshed


async def backfill_subway(
    store: Store, static_dir: Path | None = None, on_progress: ProgressHook | None = None
) -> tuple[int, int]:
    """Fill in subway data for buildings whose environment scan has none.

    Why this exists rather than a re-scan: a cached EnvironmentScan holds both the
    agent's chosen places and the subway complexes, but the subway half is plain code
    reading subway_stations.csv. When that dataset arrives, re-scanning would re-run the
    agent for every building -- paying again for judgements that are already correct and
    still cached. This recomputes only the missing half and merges it in.

    Returns (buildings filled, reports refreshed).
    """
    report = on_progress or _noop
    keys = [
        key
        for key in store.building_keys_with_environment()
        if not (scan := store.get_environment_scan(key)) or not scan.places.get("subway")
    ]
    if not keys:
        return 0, 0

    report(Progress(phase="Filling in subway data", done=0, total=len(keys)))
    filled: list[str] = []
    for index, key in enumerate(keys, start=1):
        listings = store.listings_in_building(key)
        scan = store.get_environment_scan(key)
        if not listings or scan is None:
            report(Progress("Filling in subway data", index, len(keys)))
            continue

        found, errors = await subway_places(listings[0], static_dir=static_dir)
        if found:
            places = dict(scan.places)
            places["subway"] = found
            scan.places = places
            # The "no station list" error is no longer true.
            scan.errors = [e for e in scan.errors if e.part != "places:subway"]
            scan.errors.extend(errors)
            store.save_environment_scan(scan)
            filled.append(key)
        report(Progress("Filling in subway data", index, len(keys)))

    # A filled-in walk changes the SUBWAY_FAR flag and the table, both of which are
    # frozen into the enriched blob, so those listings need their reports rebuilt.
    affected = [
        listing.listing_id for key in filled for listing in store.listings_in_building(key)
    ]
    destinations = store.destinations()
    refreshed = await refresh_reports(affected, destinations, store, on_progress=on_progress)
    return len(filled), refreshed


async def backfill_comparisons(
    store: Store, static_dir: Path | None = None, on_progress: ProgressHook | None = None
) -> tuple[int, int]:
    """Bring every listing's rent comparison up to date with the current rent map.

    Why this exists rather than a re-scan: the comparison is the one scan that reads
    westegg_rents.csv, and it is cheap -- a point-in-outline lookup, or a name match
    already remembered. When the map arrives after the listings, or a new period
    replaces it, only this part is stale; a re-scan would pay the environment agent again
    for answers that have not changed.

    Returns (comparisons changed, reports refreshed).
    """
    report = on_progress or _noop
    everything = store.all_enriched()
    changed: list[str] = []
    for index, enriched in enumerate(everything, start=1):
        report(Progress("Updating rent comparisons", index, len(everything)))
        fresh = await compare(enriched.listing, store=store, static_dir=static_dir)
        if fresh == enriched.comparison:
            continue
        enriched.comparison = fresh
        store.save_enriched(enriched)
        changed.append(enriched.listing.listing_id)

    # The comparison feeds the BELOW_AREA / ABOVE_AREA flags and the verdict, both
    # frozen into the enriched blob, so the changed listings get their reports rebuilt.
    if not changed:
        return 0, 0
    refreshed = await refresh_reports(changed, store.destinations(), store, on_progress=on_progress)
    return len(changed), refreshed


async def backfill_photos(
    store: Store, refresh: bool = False, on_progress: ProgressHook | None = None
) -> tuple[int, int]:
    """Give listings stored before photos were kept the cover photo from their alert.

    Free and deterministic: alert bodies are stored, and each listing's sightings hold
    the link the parser took for it, so photos.cover_photo can find the photo without
    calling Claude. Nothing is re-scanned, no sighting is added and last_seen does not
    move -- those would misreport when the apartment was actually seen.

    `refresh` recomputes every listing's photo rather than only the missing ones, for
    after the matching rule changes.

    Returns (listings checked, listings whose photo changed).
    """
    report = on_progress or _noop
    listings = [l for l in store.all_listings() if refresh or l.details.photo_url is None]
    if not listings:
        return 0, 0
    alerts = store.parsed_alerts()
    report(Progress("Finding photos in stored alerts", 0, len(alerts)))

    # Alerts outer and newest first: the freshest photo wins, and each email's HTML is
    # parsed once rather than once per listing.
    found: dict[str, str] = {}
    for index, alert in enumerate(reversed(alerts), start=1):
        for listing in listings:
            if listing.listing_id in found:
                continue
            photo = cover_photo(
                alert.get("html"),
                listing_urls=[
                    str(url)
                    for url in (listing.details.listing_url, *(s.url for s in listing.sightings))
                    if url
                ],
                street_address=listing.details.street_address,
                unit=listing.details.unit,
            )
            if photo:
                found[listing.listing_id] = photo
        report(Progress("Finding photos in stored alerts", index, len(alerts)))

    changed = 0
    for listing in listings:
        photo = found.get(listing.listing_id)
        current = str(listing.details.photo_url) if listing.details.photo_url else None
        if photo == current or (photo is None and not refresh):
            continue
        url = _HTTP_URL.validate_python(photo) if photo else None
        enriched = store.get_enriched(listing.listing_id)
        if enriched is not None:
            # The enriched blob holds its own copy of the listing, which the dashboard
            # reads. save_enriched also rewrites the listings row from that copy, so the
            # live listing is saved after it, not before.
            enriched.listing.details.photo_url = url
            store.save_enriched(enriched)
        listing.details.photo_url = url
        store.save_listing(listing)
        changed += 1
    return len(listings), changed


async def backfill_building_data(
    store: Store, static_dir: Path | None = None, on_progress: ProgressHook | None = None
) -> tuple[int, int]:
    """Recompute the parts of the building scan that come from local datasets.

    Flood zones and rent stabilization are read from files in data/static/, not fetched
    from an API, so recomputing them costs nothing but CPU. When one of those datasets
    is built for the first time, this is how the listings already in the database get
    it -- a full re-scan would re-query HPD and re-run the environment agent for data
    that has not changed.

    Returns (buildings updated, reports refreshed).
    """
    report = on_progress or _noop
    keys = store.building_keys_with_scans()
    if not keys:
        return 0, 0

    report(Progress(phase="Filling in building data", done=0, total=len(keys)))
    updated: list[str] = []

    for index, key in enumerate(keys, start=1):
        listings = store.listings_in_building(key)
        scan = store.get_building_scan(key)
        if not listings or scan is None:
            report(Progress("Filling in building data", index, len(keys)))
            continue

        listing = listings[0]
        changed = False
        errors = list(scan.errors)

        flood_result, flood_errors = _flood_part(listing, static_dir)
        if flood_result is not None:
            scan.flood = flood_result
            errors = [e for e in errors if not e.part.startswith("flood")]
            errors.extend(flood_errors)
            changed = True

        stab_result, stab_errors = _rent_stab_part(listing, static_dir)
        if stab_result is not None:
            scan.rent_stab = stab_result
            errors = [e for e in errors if e.part != "rent_stab"]
            errors.extend(stab_errors)
            changed = True

        if changed:
            scan.errors = errors
            store.save_building_scan(scan)
            updated.append(key)
        report(Progress("Filling in building data", index, len(keys)))

    # FLOOD_ZONE, NEAR_FLOOD and RENT_STAB_BUILDING are frozen into the enriched blob,
    # so the listings in those buildings need their flags and verdicts rebuilt.
    affected = [
        listing.listing_id for key in updated for listing in store.listings_in_building(key)
    ]
    refreshed = await refresh_reports(
        affected, store.destinations(), store, on_progress=on_progress
    )
    return len(updated), refreshed


# ---------- the run ----------


async def run(
    store: Store | None = None,
    connect: Connect | None = None,
    bypass: set[str] | None = None,
    only_listing_ids: list[str] | None = None,
    on_progress: ProgressHook | None = None,
) -> RunSummary:
    """One pipeline run. Returns the run summary; never raises for a per-listing problem."""
    config = load_config()
    report = on_progress or _noop

    def counter(phase: str, total: int, note: str = "") -> Callable[[], None]:
        """A callback that reports each completion within a concurrent phase."""
        state = {"done": 0}

        def tick() -> None:
            state["done"] += 1
            report(Progress(phase=phase, done=state["done"], total=total, note=note))

        report(Progress(phase=phase, done=0, total=total, note=note))
        return tick
    owns_store = store is None
    store = store or open_store()

    run_summary = store.start_run()
    token = llm.current_run_id.set(run_summary.run_id)
    counts: dict[str, int] = {}
    errors: list[str] = []

    try:
        destinations = store.destinations()
        since = store.last_successful_run_at() or (
            now_nyc() - timedelta(days=config.alerts.lookback_days)
        )

        # ---- ingest ----
        report(Progress(phase="Checking for new mail", note="connecting to Gmail"))
        try:
            fetched = fetch_alerts(since, store=store, connect=connect)
        except Exception as exc:  # noqa: BLE001
            # No mail means no run. This is the one failure that ends it.
            log.error("could not fetch alerts: %s", exc)
            run_summary.status = "failed"
            run_summary.errors = [f"imap: {exc}"]
            return store.finish_run(run_summary)

        for alert in fetched:
            store.save_alert(alert, run_id=run_summary.run_id)

        pending = store.alerts_needing_parse()
        by_id = {alert.message_id: alert for alert in fetched}
        to_parse = [
            by_id.get(row["message_id"]) or _alert_from_row(row) for row in pending
        ]
        to_parse = [alert for alert in to_parse if alert is not None]
        counts["alerts"] = len(to_parse)

        parsed, parsed_ids, failed_ids = await _parse_alerts(
            to_parse, limit=4, on_item=counter("Reading alerts", len(to_parse))
        )
        for message_id in failed_ids:
            store.mark_alert_failed(message_id)
        errors.extend(f"parse failed: {mid}" for mid in failed_ids)

        rows = [
            (details, alert.source)
            for alert, listings in parsed
            for details in listings
        ]
        counts["parsed_listings"] = len(rows)

        located, geo_problems = await _geocode_all(
            rows, store, limit=config.scan.listing_concurrency,
            on_item=counter("Finding addresses", len(rows)),
        )
        counts["geocoded"] = len(located)
        counts["dropped_addresses"] = len(geo_problems)
        errors.extend(geo_problems)

        listing_counts = {
            alert.message_id: len(listings) for alert, listings in parsed
        }
        store.mark_alerts_processed(parsed_ids, listing_counts)

        # ---- de-duplicate ----
        report(Progress(phase="Merging duplicates", note=f"{len(located)} listing(s)"))
        merged = merge(located, store)
        counts["listings"] = len(merged)

        if only_listing_ids is not None:
            wanted = set(only_listing_ids)
            to_scan = [l for l in merged if l.listing_id in wanted]
            to_scan += [
                l
                for lid in wanted
                if (l := store.get_listing(lid)) is not None
                and l.listing_id not in {x.listing_id for x in to_scan}
            ]
        else:
            to_scan = [l for l in merged if store.needs_scan(l)]
            # Also take up any listing from an earlier run that still has no enriched
            # row. Two ways that happens, and the spec requires recovering from both:
            # max_listings_per_run defers the tail of a big batch ("extra listings wait
            # for the next run"), and a listing whose enrichment failed is stored but
            # unusable. Without this they are stranded, because `merged` only ever holds
            # the listings from this run's alerts, and those alerts are not re-parsed.
            seen = {l.listing_id for l in to_scan}
            backlog = [
                listing
                for listing in store.all_listings()
                if listing.listing_id not in seen and store.needs_scan(listing)
            ]
            if backlog:
                log.info("picking up %d listing(s) left over from earlier runs", len(backlog))
                counts["backlog"] = len(backlog)
            to_scan += backlog

        # Listings never researched go ahead of refreshes of expired caches: a new
        # apartment has no report at all, while a refresh only updates one. Within each
        # group, oldest first, so a backlog drains in a predictable order rather than
        # starving the same listings every run.
        researched = store.enriched_listing_ids()
        to_scan.sort(key=lambda l: (l.listing_id in researched, l.first_seen))
        capped = to_scan[: config.scan.max_listings_per_run]
        if len(to_scan) > len(capped):
            message = (
                f"{len(to_scan) - len(capped)} listing(s) deferred to the next run "
                f"(max_listings_per_run={config.scan.max_listings_per_run})"
            )
            log.info(message)
            errors.append(message)
        counts["scanned"] = len(capped)

        # ---- enrich ----
        cache = ScanCache(store, bypass=bypass)
        results = await gather_limited(
            [
                lambda l=listing: enrich_listing(
                    l, destinations, cache, store, run_summary.run_id
                )
                for listing in capped
            ],
            limit=config.scan.listing_concurrency,
            on_item=counter(
                "Researching listings", len(capped), "flood, violations, places, commute"
            ),
        )

        # Scan errors are counted per listing but reported per cause. With the static
        # datasets unbuilt, every listing raises the same four, and listing them one by
        # one buried the run summary under hundreds of identical lines.
        # The line names the listings too, comma-separated, so they can be pasted
        # straight into the "Re-scan listings" job. Capped, because a missing dataset
        # fails every listing and the IDs would then say nothing the count doesn't.
        scan_errors = 0
        by_cause: dict[str, list[str]] = {}
        for listing, result in zip(capped, results, strict=True):
            if isinstance(result, BaseException):
                message = f"enrich failed for {listing.listing_id}: {result}"
                log.warning(message)
                errors.append(message)
                continue
            parts = list(result.building.errors) + list(result.environment.errors)
            scan_errors += len(parts)
            for part in parts:
                ids = by_cause.setdefault(part.part, [])
                if listing.listing_id not in ids:
                    ids.append(listing.listing_id)
        counts["scan_errors"] = scan_errors

        for cause, ids in sorted(by_cause.items(), key=lambda kv: -len(kv[1])):
            errors.append(_cause_line(cause, ids))

        # ---- backfill new or edited destinations ----
        stale = store.listings_missing_commutes(destinations)
        stale = [l for l in stale if l.listing_id not in {c.listing_id for c in capped}]
        if stale:
            report(Progress(phase="Filling in commutes", total=len(stale),
                            note=f"{len(destinations)} destination(s)"))
            filled = await backfill_commutes(stale, destinations, store)
            counts["commutes_backfilled"] = len(filled)
            counts["reports_refreshed"] = await refresh_reports(
                list(filled), destinations, store
            )

        report(Progress(phase="Saving", note="writing the results"))
        run_summary.counts = counts
        run_summary.errors = errors[:50]
        run_summary.status = "partial" if errors else "ok"
        return store.finish_run(run_summary)
    except BaseException as exc:
        # Per-listing problems never reach here; this is a bug or a Ctrl-C. Close the
        # run anyway, so it is not left `running` for ever and the reason is on record.
        interrupted = isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError))
        reason = "interrupted" if interrupted else f"crashed: {type(exc).__name__}: {exc}"
        run_summary.status = "failed"
        run_summary.counts = counts
        run_summary.errors = [reason, *errors][:50]
        try:
            store.finish_run(run_summary)
        except Exception:  # noqa: BLE001 - the original exception is the one to raise
            log.exception("could not record the failed run %s", run_summary.run_id)
        raise
    finally:
        llm.current_run_id.reset(token)
        if owns_store:
            store.close()


def _alert_from_row(row: dict[str, Any]) -> RawAlert | None:
    """Rebuild a stored alert so a failed parse can be retried without re-fetching."""
    try:
        return RawAlert(
            message_id=row["message_id"],
            source=SourceInfo(
                key=row["source_key"] or "unknown",
                label=row["source_label"] or "Unknown",
                known=bool(row["source_known"]),
                sender=row["sender"] or "",
            ),
            fetched_from=row["fetched_from"] or "inbox",
            received_at=datetime.fromisoformat(row["received_at"]),
            subject=row["subject"] or "",
            html=row["html"],
            text=row["text"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        log.warning("could not rebuild stored alert %r: %s", row.get("message_id"), exc)
        return None
