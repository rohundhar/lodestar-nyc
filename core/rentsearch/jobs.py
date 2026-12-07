"""Job types and the registry the Admin page renders.

# SPEC: these types sit in phase 8 of the spec's build order, but `setup/*.py` are
# JobSpec.run callables built in phase 2, so the types come first or they get written
# twice. The JOBS registry itself is filled in as each job's module lands.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel

JobStatus = Literal["queued", "running", "succeeded", "failed", "needs_manual", "cancelled"]


class JobLogLine(BaseModel):
    seq: int
    ts: datetime
    level: Literal["info", "warn", "error"]
    message: str


class JobRun(BaseModel):
    job_id: str
    name: str
    params: dict[str, Any] = {}
    status: JobStatus
    queued_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    summary: str | None = None          # e.g. "762 rows written to westegg_rents.csv"
    artifacts: list[str] = []           # files under data/jobs/<job_id>/
    error: str | None = None


class JobResult(BaseModel):
    status: JobStatus = "succeeded"
    summary: str = ""
    artifacts: list[str] = []


class JobContext(Protocol):
    """What a running job can do: log, check for cancellation, write artifacts."""

    job_id: str

    def log(self, message: str, level: Literal["info", "warn", "error"] = "info") -> None: ...
    def cancelled(self) -> bool: ...
    def artifact_dir(self) -> Path: ...


class JobSpec(BaseModel, arbitrary_types_allowed=True):
    name: str
    title: str
    description: str
    params_model: type[BaseModel]       # validates start_job params; rendered as a form
    destructive: bool = False
    run: Callable[[BaseModel, JobContext], JobResult]


class JobSpecView(BaseModel):
    """What the dashboard sees."""

    name: str
    title: str
    description: str
    params_schema: dict[str, Any]       # JSON schema of params_model
    destructive: bool


class NoParams(BaseModel):
    """For jobs that take no parameters."""


JOBS: dict[str, JobSpec] = {}


def register(spec: JobSpec) -> JobSpec:
    JOBS[spec.name] = spec
    return spec


# ---------------------------------------------------------------- the registry
#
# Every one-time, maintenance and export task the project needs, so nobody has to use
# the command line. The Admin page builds each form from params_schema, so adding a job
# here makes it appear with no UI change.
#
# Job bodies import the store and orchestrator lazily: store.py imports JobRun from this
# module, so a module-level import here would be circular.


class RescanParams(BaseModel):
    listing_ids: str = ""        # blank or "all" for every listing; else comma-separated
    building: bool = True
    environment: bool = True
    commute: bool = True
    comparison: bool = True


class SetupRentStabParams(BaseModel):
    list_year: int | None = None     # default: the latest published list


class ClearCacheParams(BaseModel):
    cache: Literal["building", "environment", "commute"] = "building"


class ExportParams(BaseModel):
    name: Literal[
        "listings", "violations", "places", "commutes", "runs", "llm_costs", "aliases"
    ] = "listings"


def _run_now(_params: NoParams, ctx: JobContext) -> JobResult:
    import asyncio

    from .orchestrator import run
    from .store import open_store

    with open_store() as store:
        ctx.log("starting the pipeline")
        summary = asyncio.run(
            run(store=store, on_progress=getattr(ctx, "on_progress", None))
        )

    for name, value in summary.counts.items():
        ctx.log(f"{name}: {value}")
    for problem in summary.errors[:20]:
        ctx.log(problem, "warn")

    return JobResult(
        status="succeeded" if summary.status in ("ok", "partial") else "failed",
        summary=(
            f"{summary.status}: {summary.counts.get('listings', 0)} listing(s), "
            f"{summary.counts.get('scanned', 0)} scanned, {len(summary.errors)} problem(s)"
        ),
    )


def _rescan(params: RescanParams, ctx: JobContext) -> JobResult:
    import asyncio

    from .orchestrator import run
    from .store import open_store

    bypass = {
        name
        for name, wanted in (
            ("building", params.building),
            ("environment", params.environment),
            ("commute", params.commute),
        )
        if wanted
    }
    raw = params.listing_ids.strip()
    with open_store() as store:
        if not raw or raw.lower() == "all":
            ids = [listing.listing_id for listing in store.all_listings()]
        else:
            ids = [part.strip() for part in raw.split(",") if part.strip()]
        ctx.log(f"re-scanning {len(ids)} listing(s), ignoring {sorted(bypass) or 'nothing'}")
        summary = asyncio.run(run(store=store, bypass=bypass, only_listing_ids=ids))

    return JobResult(
        status="succeeded",
        summary=f"re-scanned {summary.counts.get('scanned', 0)} listing(s)",
    )


def _reparse_failed(_params: NoParams, ctx: JobContext) -> JobResult:
    """Retry alerts whose parse failed. The next run picks them up anyway; this is the
    button for doing it now."""
    import asyncio

    from .orchestrator import run
    from .store import open_store

    with open_store() as store:
        pending = [row for row in store.alerts_needing_parse() if row["parse_status"] == "failed"]
        ctx.log(f"{len(pending)} alert(s) waiting for another attempt")
        if not pending:
            return JobResult(summary="nothing to retry")
        summary = asyncio.run(run(store=store))

    return JobResult(
        status="succeeded",
        summary=f"{summary.counts.get('parsed_listings', 0)} listing(s) from retried alerts",
    )


def _backfill_commutes(_params: NoParams, ctx: JobContext) -> JobResult:
    import asyncio

    from .orchestrator import refresh_reports
    from .scans.commute import backfill_commutes
    from .store import open_store

    async def work() -> tuple[int, int]:
        with open_store() as store:
            destinations = store.destinations()
            if not destinations:
                return 0, 0
            stale = store.listings_missing_commutes(destinations)
            ctx.log(f"{len(stale)} listing(s) missing a commute")
            filled = await backfill_commutes(stale, destinations, store)
            refreshed = await refresh_reports(list(filled), destinations, store)
            return len(filled), refreshed

    filled, refreshed = asyncio.run(work())
    return JobResult(
        status="succeeded",
        summary=f"{filled} listing(s) backfilled, {refreshed} report(s) refreshed",
    )


def _validate_static(_params: NoParams, ctx: JobContext) -> JobResult:
    """Check every static file against its contract."""
    from .static_checks import validate_all

    results = validate_all()
    for name, problems in results.items():
        if problems:
            for problem in problems:
                ctx.log(f"{name}: {problem}", "warn")
        else:
            ctx.log(f"{name}: ok")

    bad = {name: problems for name, problems in results.items() if problems}
    if bad:
        return JobResult(
            status="failed",
            summary=f"{len(bad)} of {len(results)} file(s) have problems: "
            + ", ".join(sorted(bad)),
        )
    return JobResult(summary=f"all {len(results)} static file(s) pass their contracts")


def _clear_cache(params: ClearCacheParams, ctx: JobContext) -> JobResult:
    from .store import open_store

    with open_store() as store:
        deleted = store.clear_cache(params.cache)
        ctx.log(f"deleted {deleted} cached {params.cache} result(s)")
    return JobResult(summary=f"cleared {deleted} {params.cache} cache row(s)")


def _export(params: ExportParams, ctx: JobContext) -> JobResult:
    from .exports import export
    from .store import open_store

    with open_store() as store:
        content = export(params.name, store)

    directory = ctx.artifact_dir()
    target = directory / f"{params.name}.csv"
    target.write_bytes(content)
    rows = max(0, content.decode().count("\n") - 1)
    ctx.log(f"wrote {rows} row(s) to {target.name}")
    return JobResult(summary=f"{rows} row(s)", artifacts=[target.name])


def _doctor(_params: NoParams, ctx: JobContext) -> JobResult:
    from .doctor import run_checks

    report = run_checks()
    for check in report.checks:
        level = {"ok": "info", "skip": "info", "warn": "warn", "fail": "error"}[check.level]
        detail = f" -- {check.detail}" if check.detail else ""
        ctx.log(f"[{check.group}] {check.name}: {check.level}{detail}", level)

    if report.failures:
        return JobResult(
            status="failed",
            summary=f"{len(report.failures)} problem(s): "
            + ", ".join(c.name for c in report.failures),
        )
    return JobResult(summary=f"all {len(report.checks)} checks passed")


def _setup_subway(_params: NoParams, ctx: JobContext) -> JobResult:
    import asyncio

    from .setup.install import ContractFailed
    from .setup.subway import build

    try:
        result = asyncio.run(build(ctx))
    except ContractFailed as exc:
        for problem in exc.problems[:10]:
            ctx.log(problem, "error")
        return JobResult(
            status="failed",
            summary=f"{exc.name} failed its contract; the previous file was left alone",
        )

    ctx.log("run 'Fill in subway data' next to put it on the listings")
    return JobResult(
        summary=(
            f"{result.rows} station(s) written to {result.name}. "
            f"Run 'Fill in subway data' to add it to the listings you already have."
        ),
    )


def _setup_flood(_params: NoParams, ctx: JobContext) -> JobResult:
    import asyncio

    from .setup.flood import SOURCES, build
    from .setup.install import ContractFailed

    try:
        results = asyncio.run(build(ctx))
    except ContractFailed as exc:
        for problem in exc.problems[:10]:
            ctx.log(problem, "error")
        return JobResult(
            status="failed",
            summary=f"{exc.name} failed its contract; the previous map was left alone",
        )
    except Exception as exc:  # noqa: BLE001
        ctx.log(str(exc), "error")
        return JobResult(status="failed", summary=str(exc)[:200])

    built = ", ".join(r.name for r in results)
    if len(results) < len(SOURCES):
        ctx.log("one map failed; see above", "warn")
        return JobResult(
            status="failed",
            summary=f"only {len(results)} of {len(SOURCES)} maps built ({built})",
        )

    ctx.log("run 'Fill in building data' next to put it on the listings")
    return JobResult(
        summary=(
            f"both flood maps built ({built}). Run 'Fill in building data' to add them "
            f"to the listings you already have."
        ),
    )


def _setup_rent_stab(params: SetupRentStabParams, ctx: JobContext) -> JobResult:
    import asyncio

    from .setup.install import ContractFailed
    from .setup.rent_stab import build

    try:
        result = asyncio.run(build(ctx, list_year=params.list_year))
    except ContractFailed as exc:
        for problem in exc.problems[:10]:
            ctx.log(problem, "error")
        return JobResult(
            status="failed",
            summary=f"{exc.name} failed its contract; the previous list was left alone",
        )
    except Exception as exc:  # noqa: BLE001
        ctx.log(str(exc), "error")
        return JobResult(status="failed", summary=str(exc)[:200])

    ctx.log("run 'Fill in building data' next to put it on the listings")
    return JobResult(
        summary=(
            f"{result.rows} address row(s) written to {result.name}. "
            f"Run 'Fill in building data' to add it to the listings you already have."
        ),
    )


def _backfill_building(_params: NoParams, ctx: JobContext) -> JobResult:
    """Add flood and stabilization data to listings scanned before those files existed."""
    import asyncio

    from .orchestrator import backfill_building_data
    from .store import open_store

    async def work() -> tuple[int, int]:
        with open_store() as store:
            return await backfill_building_data(
                store, on_progress=getattr(ctx, "on_progress", None)
            )

    updated, refreshed = asyncio.run(work())
    if not updated:
        return JobResult(summary="nothing to fill in")
    return JobResult(
        summary=f"{updated} building(s) updated; {refreshed} listing(s) rewritten"
    )


def _backfill_subway(_params: NoParams, ctx: JobContext) -> JobResult:
    """Add subway data to listings that were scanned before the station list existed."""
    import asyncio

    from .orchestrator import backfill_subway
    from .store import open_store

    async def work() -> tuple[int, int]:
        with open_store() as store:
            return await backfill_subway(
                store, on_progress=getattr(ctx, "on_progress", None)
            )

    filled, refreshed = asyncio.run(work())
    if not filled:
        ctx.log("every building already has subway data")
        return JobResult(summary="nothing to fill in")

    ctx.log(f"{filled} building(s) filled, {refreshed} listing(s) rewritten")
    return JobResult(
        summary=f"{filled} building(s) now have subway data; "
        f"{refreshed} listing(s) updated"
    )


def _backfill_comparisons(_params: NoParams, ctx: JobContext) -> JobResult:
    """Compare every listing with the current rent map, e.g. after a new capture."""
    import asyncio

    from .orchestrator import backfill_comparisons
    from .store import open_store

    async def work() -> tuple[int, int]:
        with open_store() as store:
            return await backfill_comparisons(
                store, on_progress=getattr(ctx, "on_progress", None)
            )

    changed, refreshed = asyncio.run(work())
    if not changed:
        ctx.log("every listing's comparison is already up to date")
        return JobResult(summary="nothing to fill in")

    ctx.log(f"{changed} comparison(s) changed, {refreshed} listing(s) rewritten")
    return JobResult(
        summary=f"{changed} listing(s) now compared with the current rent map; "
        f"{refreshed} report(s) updated"
    )


def _capture_westegg(_params: NoParams, ctx: JobContext) -> JobResult:
    import asyncio

    from .setup.install import ContractFailed
    from .setup.westegg import NeedsManual, build

    try:
        result = asyncio.run(build(ctx))
    except NeedsManual as exc:
        for problem in exc.problems[:10]:
            ctx.log(problem, "error")
        ctx.log(
            "the previous rent map is untouched; the page and every attempt are saved "
            "as artifacts. A CSV can also be uploaded on this page.", "warn"
        )
        return JobResult(
            status="needs_manual",
            summary="Could not read the heatmap page automatically; see the log",
            artifacts=exc.artifacts,
        )
    except ContractFailed as exc:
        for problem in exc.problems[:10]:
            ctx.log(problem, "error")
        return JobResult(
            status="failed",
            summary=f"{exc.name} failed its contract; the previous file was left alone",
        )

    methods = ", ".join(f"{count} {method}" for method, count in result.methods.items())
    ctx.log(f"how each figure was made: {methods}")
    ctx.log("run 'Fill in rent comparisons' next to put it on the listings")
    return JobResult(
        summary=(
            f"{result.rows} rows written to westegg_rents.csv: {result.neighborhoods} "
            f"neighborhoods, {result.period}, from {result.listings_used:,} rented "
            f"listings ({result.recipe} recipe). Run 'Fill in rent comparisons' to add "
            f"it to the listings you already have."
        ),
    )


def ensure_registered() -> None:
    """Fill the registry once. Safe to call repeatedly."""
    if JOBS:
        return

    register(JobSpec(
        name="run_now", title="Run now",
        description="The daily pipeline, on demand: read new alerts and research every new listing.",
        params_model=NoParams, run=_run_now,
    ))
    register(JobSpec(
        name="rescan", title="Re-scan listings",
        description="Re-run scans for some or all listings, ignoring the caches.",
        params_model=RescanParams, run=_rescan,
    ))
    register(JobSpec(
        name="reparse_failed", title="Retry failed alerts",
        description="Parse again any alert email whose last parse failed.",
        params_model=NoParams, run=_reparse_failed,
    ))
    register(JobSpec(
        name="backfill_commutes", title="Backfill commutes",
        description="Fill in commute times for new or edited destinations, then refresh those reports.",
        params_model=NoParams, run=_backfill_commutes,
    ))
    register(JobSpec(
        name="backfill_building", title="Fill in building data",
        description=(
            "Recomputes flood zones and rent stabilization for listings researched "
            "before those datasets existed. Reads local files only -- no API calls, so "
            "it costs nothing."
        ),
        params_model=NoParams, run=_backfill_building,
    ))
    register(JobSpec(
        name="backfill_subway", title="Fill in subway data",
        description=(
            "Adds subway stations and walking times to listings that were researched "
            "before the station list existed. Much cheaper than a re-scan: it leaves "
            "the nearby-places results alone instead of paying for them again."
        ),
        params_model=NoParams, run=_backfill_subway,
    ))
    register(JobSpec(
        name="backfill_comparisons", title="Fill in rent comparisons",
        description=(
            "Compares every listing with the current rent map -- after capturing it for "
            "the first time, or for a new period. Leaves the other scans alone."
        ),
        params_model=NoParams, run=_backfill_comparisons,
    ))
    register(JobSpec(
        name="validate_static", title="Check the datasets",
        description="Check every file in data/static/ against its contract. Changes nothing.",
        params_model=NoParams, run=_validate_static,
    ))
    register(JobSpec(
        name="export", title="Export a CSV",
        description="Build a CSV of the data for download.",
        params_model=ExportParams, run=_export,
    ))
    register(JobSpec(
        name="doctor", title="Health check",
        description="Check the credentials, the database and the datasets. Changes nothing.",
        params_model=NoParams, run=_doctor,
    ))
    register(JobSpec(
        name="clear_cache", title="Clear a cache",
        description="Delete cached building, environment or commute results so the next run redoes them.",
        params_model=ClearCacheParams, destructive=True, run=_clear_cache,
    ))

    # Phase 2. Registered so the Admin page is complete; each says so in its description.
    register(JobSpec(
        name="setup_flood", title="Build the flood maps",
        description=(
            "Downloads both FEMA flood maps for NYC -- the effective map that sets "
            "insurance requirements, and the preliminary one the building code follows. "
            "No API key needed. Afterwards, run 'Fill in building data'."
        ),
        params_model=NoParams, run=_setup_flood,
    ))
    register(JobSpec(
        name="setup_rent_stab", title="Build the rent-stabilized list",
        description=(
            "Downloads the Rent Guidelines Board's five borough PDFs and extracts the "
            "~48,000 buildings with registered stabilized units. No API key needed; "
            "takes a minute or two. Afterwards, run 'Fill in building data'."
        ),
        params_model=SetupRentStabParams, run=_setup_rent_stab,
    ))
    register(JobSpec(
        name="setup_subway", title="Build the subway station list",
        description=(
            "Downloads the MTA's ~496 subway platforms from NY Open Data and writes "
            "subway_stations.csv. No API key needed. Afterwards, re-scan to fill in "
            "the walk-to-the-subway column."
        ),
        params_model=NoParams, run=_setup_subway,
    ))
    register(JobSpec(
        name="capture_westegg", title="Capture the rent heatmap",
        description=(
            "Download the West Egg rent heatmap and work out a median rent for every "
            "neighborhood and bedroom count. One page download; Claude is asked only if "
            "the page has changed shape."
        ),
        params_model=NoParams, run=_capture_westegg,
    ))


def job_specs() -> list[JobSpecView]:
    return [
        JobSpecView(
            name=spec.name,
            title=spec.title,
            description=spec.description,
            params_schema=spec.params_model.model_json_schema(),
            destructive=spec.destructive,
        )
        for spec in JOBS.values()
    ]
