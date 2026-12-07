"""Build data/static/westegg_rents.csv (and its outlines) from the West Egg heatmap.

One GET returns the page with every rented listing behind the map inside it (see
setup/westegg_recipe.py). This module turns those listings into one figure per named
neighborhood and bedroom bucket:

1. **in_boundary** -- the median of the rented listings inside the neighborhood's own
   outline, when there are at least MIN_COMPS of them. This is how West Egg's own
   per-neighborhood 1BR figure behaves (they agree to within a few percent), and the
   2BR and 3+BR figures are made the same way.
2. **within_<r>m** -- too few inside: pool the listings within r metres of the outline,
   widening r step by step until there are MIN_COMPS. Only listings in the same
   borough count, so a Long Island City pool never reaches across the East River.
3. **borough_median** -- still too few: every rented listing of that size in the
   borough. This is Staten Island's usual case: the whole borough has a few dozen
   rentals behind the map, too few for any neighborhood of its own.
4. **map_estimate** -- a last resort if even the borough is too thin: the map's own
   "Est. rent at cursor" at the neighborhood's label, i.e. the inverse-distance surface
   the colours are drawn from.

Every row records how it was made (`method`) and from how many listings (`comps`), so
the dashboard can tell a figure from 80 rentals apart from a figure from 10.

Before anything is installed the result is checked against the page itself: our 1BR
medians against West Egg's published 1BR figures, and the buckets against each other.
A recipe pointing at the wrong field passes structural checks easily -- the numbers are
all plausible rents -- and fails these at once.

If the default (or saved) recipe no longer reads the page, Claude writes a new one
(setup/westegg_repair.py); it is installed only if it passes the same checks. If that
fails too, the job ends needs_manual with the page and every attempt saved, and the old
data stays in place.
"""

from __future__ import annotations

import json
import logging
import statistics
from collections import Counter
from pathlib import Path
from typing import Any, Literal

import numpy as np
import shapely
from pydantic import BaseModel
from shapely.geometry import Point, shape
from shapely.strtree import STRtree

from ..config import paths
from ..models import now_nyc
from ..tools import http
from .install import InstallResult, install, to_csv
from .westegg_recipe import (
    BUCKETS,
    DEFAULT_RECIPE,
    PAGE_URL,
    RECIPE_JSON,
    Extraction,
    Hood,
    Page,
    Recipe,
    RecipeFailed,
    extract,
    load_saved,
    save,
)

log = logging.getLogger(__name__)

RENTS_CSV = "westegg_rents.csv"
BOUNDARIES_GEOJSON = "westegg_boundaries.geojson"
HEADERS = [
    "neighborhood", "area", "region", "bed_bucket", "rent_usd", "comps", "method",
    "statistic", "period", "captured_at",
]

MIN_COMPS = 10
RADII_M = (400, 800, 1200, 1600, 2400, 3200)
# A neighborhood with no borough of its own takes the majority of its nearest neighbors'.
BOROUGH_NEIGHBORS = 3

# The map's own interpolation, copied from the page's idwInterpolate(): power 3.5, in
# raw degrees, no answer more than 0.05 degrees (~5 km) from any cell, shown to $25.
IDW_POWER = 3.5
IDW_MAX_DEG = 0.05
IDW_ROUND_USD = 25

# Cross-check against the page's own 1BR figures: most neighborhoods should agree.
CROSS_CHECK_MIN_PAIRS = 25
CROSS_CHECK_TOLERANCE = 0.15
CROSS_CHECK_MIN_SHARE = 0.80

# A local metric projection, plenty for distances inside NYC (error < 1%).
_LAT0, _LNG0 = 40.7, -74.0
_M_PER_DEG_LAT = 111_034.0
_M_PER_DEG_LNG = 84_515.0

BOROUGHS = ("Manhattan", "Brooklyn", "Queens", "Bronx", "Staten Island")
Source = Literal["saved", "default", "repaired"]


class NeedsManual(Exception):
    """No recipe could read the page; a person has to look."""

    def __init__(self, problems: list[str], artifacts: list[str]):
        self.problems = problems
        self.artifacts = artifacts
        super().__init__("; ".join(problems[:3]))


class CaptureResult(BaseModel):
    period: str
    rows: int
    neighborhoods: int
    boundaries: int
    listings_used: int
    recipe: Source
    methods: dict[str, int]
    boroughs: dict[str, int]
    installed: list[InstallResult]


class Outcome(BaseModel, arbitrary_types_allowed=True):
    rows: list[dict[str, Any]] = []
    extraction: Extraction | None = None
    problems: list[str] = []
    notes: list[str] = []

    @property
    def ok(self) -> bool:
        return not self.problems and bool(self.rows)


# ---------- geometry ----------


def _to_metres(coords: np.ndarray) -> np.ndarray:
    out = np.empty_like(coords)
    out[:, 0] = (coords[:, 0] - _LNG0) * _M_PER_DEG_LNG
    out[:, 1] = (coords[:, 1] - _LAT0) * _M_PER_DEG_LAT
    return out


def _outline(feature: dict[str, Any]):
    geometry = shapely.make_valid(shape(feature["geometry"]))
    return shapely.transform(geometry, _to_metres)


def borough_name(*labels: str) -> str:
    """The first of `labels` that names a borough: 'W. Queens' -> 'Queens'."""
    for label in labels:
        text = (label or "").lower()
        for borough in BOROUGHS:
            if borough.lower() in text:
                return borough
    return ""


def _idw(lat: float, lng: float, cells: list) -> float | None:
    if not cells:
        return None
    grid = np.asarray(cells, dtype=float)
    distance = np.hypot(grid[:, 0] - lat, grid[:, 1] - lng)
    nearest = int(distance.argmin())
    if distance[nearest] < 1e-4:
        return float(grid[nearest, 2])
    if distance[nearest] > IDW_MAX_DEG:
        return None
    weights = 1.0 / distance ** IDW_POWER
    return float((grid[:, 2] * weights).sum() / weights.sum())


# ---------- aggregation ----------


def _boroughs(ex: Extraction, outlines: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """(neighborhood -> borough, outline -> borough).

    In order: the outline's own borough property, the map's area label ("W. Queens"),
    and finally the majority of the nearest neighborhoods that do have one -- a few
    hand-drawn outlines carry neither.
    """
    region_of = {hood.name: borough_name(hood.region) for hood in ex.hoods}
    outline_borough: dict[str, str] = {}
    for feature in ex.boundaries:
        name = feature["properties"]["name"]
        found = borough_name(feature["properties"].get("borough", "")) or region_of.get(name, "")
        if found or name not in outline_borough:
            outline_borough[name] = found or outline_borough.get(name, "")

    hood_borough = {
        hood.name: outline_borough.get(hood.name) or region_of[hood.name] for hood in ex.hoods
    }
    known = [(hood, hood_borough[hood.name]) for hood in ex.hoods if hood_borough[hood.name]]
    if known:
        xy = _to_metres(np.array([[h.lng, h.lat] for h, _ in known]))
        for hood in ex.hoods:
            if hood_borough[hood.name]:
                continue
            here = _to_metres(np.array([[hood.lng, hood.lat]]))[0]
            nearest = np.argsort(np.hypot(*(xy - here).T))[:BOROUGH_NEIGHBORS]
            votes = Counter(known[i][1] for i in nearest)
            hood_borough[hood.name] = votes.most_common(1)[0][0]
    for name, borough in outline_borough.items():
        if not borough and hood_borough.get(name):
            outline_borough[name] = hood_borough[name]
    return hood_borough, outline_borough


def _figures(ex: Extraction) -> list[dict[str, Any]]:
    """One row per (neighborhood, bucket) that has any figure at all."""
    outlines: dict[str, Any] = {}
    for feature in ex.boundaries:
        name = feature["properties"]["name"]
        geometry = _outline(feature)
        outlines[name] = outlines[name].union(geometry) if name in outlines else geometry
    hood_borough, outline_borough = _boroughs(ex, outlines)

    # Each listing takes the borough of the outline it sits in, or of the nearest one.
    outline_names = list(outlines)
    outline_tree = STRtree(list(outlines.values()))
    points = shapely.points(_to_metres(np.array([[c.lng, c.lat] for c in ex.comps])))
    comp_borough = np.full(len(ex.comps), "", dtype=object)
    inside_any, outline_index = outline_tree.query(points, predicate="within")
    comp_borough[inside_any] = [outline_borough[outline_names[i]] for i in outline_index]
    loose = np.flatnonzero(comp_borough == "")
    if len(loose):
        nearest = outline_tree.nearest(points[loose])
        comp_borough[loose] = [outline_borough[outline_names[i]] for i in nearest]

    buckets = np.array([c.bucket for c in ex.comps])
    rents = np.array([c.rent for c in ex.comps])

    def pool(mask: np.ndarray) -> tuple[STRtree, np.ndarray]:
        return STRtree(points[mask]), rents[mask]

    everywhere = {b: pool(buckets == b) for b in BUCKETS}
    by_borough = {
        (b, borough): pool((buckets == b) & (comp_borough == borough))
        for b in BUCKETS for borough in BOROUGHS
    }

    captured_at = now_nyc().isoformat()
    rows: list[dict[str, Any]] = []
    for hood in ex.hoods:
        borough = hood_borough.get(hood.name, "")
        base = outlines.get(hood.name)
        anchor = base if base is not None else shapely.transform(
            Point(hood.lng, hood.lat), _to_metres
        )
        buffers: dict[int, Any] = {}

        for bucket in BUCKETS:
            figure: float | None = None
            comps = 0
            method = ""
            if base is not None:
                tree, values = everywhere[bucket]
                inside = values[tree.query(base, predicate="contains")]
                if len(inside) >= MIN_COMPS:
                    figure, comps, method = float(np.median(inside)), len(inside), "in_boundary"
            if figure is None:
                tree, values = by_borough.get((bucket, borough), everywhere[bucket])
                for radius in RADII_M:
                    if radius not in buffers:
                        buffers[radius] = anchor.buffer(radius)
                    near = values[tree.query(buffers[radius], predicate="contains")]
                    if len(near) >= MIN_COMPS:
                        figure, comps = float(np.median(near)), len(near)
                        method = f"within_{radius}m"
                        break
                if figure is None and borough and len(values) >= MIN_COMPS:
                    figure, comps, method = float(np.median(values)), len(values), "borough_median"
            if figure is None:
                estimate = _idw(hood.lat, hood.lng, ex.grids.get(bucket, []))
                if estimate is not None:
                    figure = round(estimate / IDW_ROUND_USD) * IDW_ROUND_USD
                    method = "map_estimate"
            if figure is None:
                continue
            rows.append({
                "neighborhood": hood.name,
                "area": borough,
                "region": hood.region,
                "bed_bucket": bucket,
                "rent_usd": int(round(figure)),
                "comps": comps,
                "method": method,
                "statistic": "median",
                "period": ex.period,
                "captured_at": captured_at,
            })
    return rows


def _checks(ex: Extraction, rows: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """(problems, notes): the result checked against the page's own figures."""
    problems: list[str] = []
    notes: list[str] = []

    # 1. Bigger apartments cost more, citywide. Swapped bed codes fail this at once.
    medians = {
        b: statistics.median(c.rent for c in ex.comps if c.bucket == b) for b in BUCKETS
    }
    if not medians["1BR"] < medians["2BR"] < medians["3+BR"]:
        problems.append(
            "citywide medians do not rise with bedrooms "
            + ", ".join(f"{b} ${m:,.0f}" for b, m in medians.items())
            + "; the bed codes are probably wrong"
        )

    # 2. Our 1BR medians against West Egg's published 1BR figure, neighborhood by
    #    neighborhood -- the independent oracle.
    published = {h.name: h.published_1br for h in ex.hoods if h.published_1br > 0}
    pairs = [
        (row["rent_usd"], published[row["neighborhood"]])
        for row in rows
        if row["bed_bucket"] == "1BR" and row["method"] == "in_boundary"
        and row["neighborhood"] in published
    ]
    if published:
        if len(pairs) < CROSS_CHECK_MIN_PAIRS:
            problems.append(
                f"only {len(pairs)} neighborhoods can be checked against the page's own "
                f"1BR figures, expected at least {CROSS_CHECK_MIN_PAIRS}"
            )
        else:
            gaps = sorted(abs(ours - theirs) / theirs for ours, theirs in pairs)
            close = sum(1 for gap in gaps if gap <= CROSS_CHECK_TOLERANCE) / len(gaps)
            summary = (
                f"1BR medians agree with the page's own figure within "
                f"{CROSS_CHECK_TOLERANCE:.0%} in {close:.0%} of {len(gaps)} neighborhoods "
                f"(median gap {statistics.median(gaps):.1%})"
            )
            if close < CROSS_CHECK_MIN_SHARE:
                problems.append(summary + "; the listing fields or bed codes are probably "
                                "wrong")
            else:
                notes.append(summary)
    else:
        notes.append("the page publishes no per-neighborhood figure to cross-check against")

    # 3. Coverage: every borough has figures.
    seen = Counter(row["area"] for row in rows)
    missing = [b for b in BOROUGHS if not seen.get(b)]
    if missing:
        problems.append(f"no figures for {', '.join(missing)}")
    return problems, notes


async def attempt(page: Page, recipe: Recipe) -> Outcome:
    """Follow `recipe`, aggregate, and check. Never raises for a bad recipe."""
    try:
        ex = await extract(page, recipe)
    except RecipeFailed as exc:
        return Outcome(problems=exc.problems)
    try:
        rows = _figures(ex)
    except Exception as exc:  # noqa: BLE001 - malformed geometry etc. is a recipe problem
        return Outcome(extraction=ex, problems=[f"aggregation failed: {exc}"])
    problems, notes = _checks(ex, rows)
    return Outcome(rows=rows, extraction=ex, problems=problems, notes=notes)


# ---------- the job ----------


def _write_artifacts(ctx, page: Page | None, attempts: list[dict[str, Any]]) -> list[str]:
    if ctx is None:
        return []
    directory: Path = ctx.artifact_dir()
    names: list[str] = []
    if page is not None:
        (directory / "heatmap.html").write_text(page.html)
        names.append("heatmap.html")
    (directory / "attempts.json").write_text(json.dumps(attempts, indent=2, default=str))
    names.append("attempts.json")
    return names


async def build(ctx=None, static_dir: Path | None = None, repair: bool = True) -> CaptureResult:
    """Capture the heatmap and install it. Raises NeedsManual if nothing can read it."""
    from .westegg_repair import repair_recipe

    def log_line(message: str, level: str = "info") -> None:
        log.info(message)
        if ctx is not None:
            ctx.log(message, level)

    directory = static_dir or paths().static
    directory.mkdir(parents=True, exist_ok=True)

    log_line(f"downloading {PAGE_URL}")
    try:
        html = await http.get_text(PAGE_URL)
    except Exception as exc:  # noqa: BLE001
        raise NeedsManual([f"could not download the heatmap page: {exc}"],
                          _write_artifacts(ctx, None, [])) from exc
    page = Page(PAGE_URL, html, http.get_json)
    log_line(f"got {len(html):,} characters; {len(page.declarations)} top-level variables")

    saved = load_saved(directory)
    candidates: list[tuple[Source, Recipe]] = []
    if saved is not None:
        candidates.append(("saved", saved))
    if saved != DEFAULT_RECIPE:
        candidates.append(("default", DEFAULT_RECIPE))

    attempts: list[dict[str, Any]] = []
    chosen: tuple[Source, Recipe, Outcome] | None = None
    for source, recipe in candidates:
        outcome = await attempt(page, recipe)
        if outcome.ok:
            chosen = (source, recipe, outcome)
            break
        attempts.append({"recipe": source, "directions": recipe.model_dump(),
                         "problems": outcome.problems})
        for problem in outcome.problems[:6]:
            log_line(f"{source} recipe: {problem}", "warn")

    if chosen is None:
        if not repair:
            raise NeedsManual(attempts[-1]["problems"], _write_artifacts(ctx, page, attempts))
        log_line("the page no longer matches the recipe; asking Claude to work out a new one")
        last = candidates[-1][1]

        async def check(recipe: Recipe) -> list[str]:
            outcome = await attempt(page, recipe)
            return outcome.problems or ([] if outcome.rows else ["no rows"])

        try:
            repaired = await repair_recipe(page, last, attempts[-1]["problems"], check)
        except Exception as exc:  # noqa: BLE001 - any failure here means a person looks
            attempts.append({"recipe": "repair", "problems": [f"{type(exc).__name__}: {exc}"]})
            raise NeedsManual(
                [f"Claude could not repair the recipe: {exc}"],
                _write_artifacts(ctx, page, attempts),
            ) from exc
        # Claude's own test runs do not count: check its recipe again, here.
        outcome = await attempt(page, repaired)
        if not outcome.ok:
            attempts.append({"recipe": "repaired", "directions": repaired.model_dump(),
                             "problems": outcome.problems})
            raise NeedsManual(
                ["Claude's recipe does not pass the checks: " + "; ".join(outcome.problems[:3])],
                _write_artifacts(ctx, page, attempts),
            )
        chosen = ("repaired", repaired, outcome)

    source, recipe, outcome = chosen
    ex = outcome.extraction
    assert ex is not None
    for note in outcome.notes:
        log_line(note)
    stabilized = ex.dropped.get("likely_stabilized", 0)
    log_line(
        f"{source} recipe read {len(ex.comps):,} rented listings ({stabilized} set aside "
        f"as likely rent-stabilized), {len(ex.hoods)} neighborhoods, "
        f"{len(ex.boundaries)} outlines, period {ex.period}"
    )

    rows = outcome.rows
    installed = [install(RENTS_CSV, to_csv(HEADERS, rows), static_dir=directory)]
    collection = {"type": "FeatureCollection", "features": ex.boundaries}
    installed.append(install(BOUNDARIES_GEOJSON, json.dumps(collection), static_dir=directory))
    log_line(f"installed {RENTS_CSV}: {len(rows)} row(s) for "
             f"{len({row['neighborhood'] for row in rows})} neighborhoods")
    log_line(f"installed {BOUNDARIES_GEOJSON}: {len(ex.boundaries)} outlines")
    for result in installed:
        if result.backup_path:
            log_line(f"the previous {result.name} is kept at {result.backup_path}")

    if source == "repaired":
        log_line(f"saved Claude's recipe to {save(recipe, directory).name}")
    elif source == "default" and saved is not None:
        (directory / RECIPE_JSON).unlink(missing_ok=True)
        log_line("the saved recipe no longer fits the page; back on the built-in one")

    methods = Counter(row["method"] for row in rows)
    return CaptureResult(
        period=ex.period,
        rows=len(rows),
        neighborhoods=len({row["neighborhood"] for row in rows}),
        boundaries=len(ex.boundaries),
        listings_used=len(ex.comps),
        recipe=source,
        methods=dict(sorted(methods.items())),
        boroughs=dict(Counter(row["area"] for row in rows)),
        installed=installed,
    )
