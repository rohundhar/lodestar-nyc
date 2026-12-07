"""How to read the West Egg heatmap page, and the code that follows those directions.

The heatmap ships its whole dataset inside the page: an inline <script> holds every
rented listing behind the map as a literal (`const LISTINGS = [[lat, lng, rent, bed],
...]`), the named neighborhoods with West Egg's own 1BR figure, and the per-bedroom grids
the colours are drawn from; the neighborhood outlines are one same-site JSON file. So a
capture is one GET plus one JSON fetch, never a browser.

What changes between map periods is the *shape*: a variable gets renamed, the bed code
moves, the period label is worded differently. Those details live in a `Recipe` rather
than in code, so that when the page changes, a new recipe -- written by Claude in
setup/westegg_repair.py, and checked here before anything is installed -- is all a fix
takes. The recipe holds directions only; every number comes from the page.

# SPEC: the spec captures the map by recording a headless browser's network responses
# (Playwright), with a browser agent hovering each neighborhood as the fallback. Neither
# is needed: the data is in the HTML itself, which a plain GET returns.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, Literal, NamedTuple
from urllib.parse import urljoin, urlparse

from pydantic import BaseModel, Field

from .js_literal import LiteralError, parse_literal

PAGE_URL = "https://www.westeggdevelopment.com/heatmap/"
RECIPE_JSON = "westegg_recipe.json"   # a repaired recipe, kept beside the data it built

BedBucket = Literal["1BR", "2BR", "3+BR"]
BUCKETS: tuple[BedBucket, ...] = ("1BR", "2BR", "3+BR")

# Rough bounds for the five boroughs (west, south, east, north).
NYC_BOUNDS = (-74.30, 40.47, -73.68, 40.93)

# Structural floors. The real page (Q3 2026) has ~15,100 listings, 295 named
# neighborhoods, 266 outlines and 500-1,100 grid cells per bucket; these are headroom
# for a thinner period, not guesses at the count.
MIN_LISTINGS = 5_000
MIN_LISTINGS_PER_BUCKET = 500
MIN_NEIGHBORHOODS = 150
MIN_BOUNDARIES = 150
MIN_GRID_CELLS = 100
MIN_SHARE_PARSED = 0.95       # of rows that must read cleanly, before we suspect the recipe
MIN_SHARE_WITH_OUTLINE = 0.6  # of named neighborhoods that must match an outline

# A rent outside this range is not a NYC apartment; a recipe that produces many of them
# is pointing at the wrong field.
PLAUSIBLE_RENT = (500, 60_000)

# West Egg's own filter for listings it suspects are rent-stabilized, as stated in the
# page's header comment: under $2,500 and not a multiple of $5. Applied here because
# the listings array is shipped before that filter, and the comparison is with market
# rents. (The same comment lists two further rules too loosely specified to reproduce.)
STABILIZED_BELOW_USD = 2_500


class Recipe(BaseModel):
    """Directions for reading the heatmap page. Every field is text so that Claude can
    write one under structured outputs.

    A *source* is `var:NAME` (a top-level `const|let|var NAME = <literal>` in an inline
    script) or `url:PATH` (a JSON file on the same site, relative to the page), either
    optionally followed by `#a.b.0` to step into the parsed value. An empty source means
    "the page has no such thing".

    A *field* picks a value out of one row: a key for an object row (`rent`), or a
    zero-based position for an array row (`2`).
    """

    notes: str = Field(
        default="", description="What the page looked like when this recipe was written."
    )
    period_regex: str = Field(
        description="A regex with ONE capture group, searched in the raw page HTML, "
        "that captures the period label shown on the map, e.g. 'Q3 2026'."
    )
    listings: str = Field(description="Source of the array of rented listings.")
    listing_lat: str
    listing_lng: str
    listing_rent: str
    listing_bed: str
    bed_code_1br: str = Field(description="The bed field's value for a 1BR, as text.")
    bed_code_2br: str
    bed_code_3br: str = Field(description="The bed field's value for 3+ bedrooms.")
    neighborhoods: str = Field(description="Source of the array of named neighborhoods.")
    neighborhood_name: str
    neighborhood_lat: str
    neighborhood_lng: str
    neighborhood_region: str = Field(
        description="Field holding the map's own area label (e.g. 'North Brooklyn'); "
        "empty if none."
    )
    neighborhood_published_1br: str = Field(
        description="Field holding the page's own 1BR figure per neighborhood (0 when it "
        "has none); empty if the table carries no figure. Used only as a cross-check."
    )
    boundaries: str = Field(description="Source of the neighborhood outlines (GeoJSON).")
    boundary_name: str = Field(description="Feature property holding the name.")
    boundary_borough: str = Field(description="Feature property holding the borough; "
                                  "empty if none.")
    boundary_aliases: str = Field(
        description="Source of an object mapping outline names to table names; empty if "
        "none."
    )
    grid_1br: str = Field(description="Source of the 1BR grid of {lat, lng, rent} "
                          "cells the map is drawn from; empty if none.")
    grid_2br: str
    grid_3br: str


DEFAULT_RECIPE = Recipe(
    notes="Q3 2026 page: inline literals, rows as [lat, lng, rent, bed] with bed 0/1/2.",
    period_regex=r"Median Rents\s*(?:&middot;|·)\s*(Q[1-4]\s+\d{4})",
    listings="var:LISTINGS",
    listing_lat="0", listing_lng="1", listing_rent="2", listing_bed="3",
    bed_code_1br="0", bed_code_2br="1", bed_code_3br="2",
    neighborhoods="var:NEIGHBORHOODS",
    neighborhood_name="name", neighborhood_lat="lat", neighborhood_lng="lng",
    neighborhood_region="borough", neighborhood_published_1br="rent",
    boundaries="url:nta_boundaries.json",
    boundary_name="name", boundary_borough="borough",
    boundary_aliases="var:NAME_ALIASES",
    grid_1br="var:MEDIAN_1BR", grid_2br="var:MEDIAN_2BR", grid_3br="var:MEDIAN_3BR",
)


class RecipeFailed(Exception):
    """The recipe could not read the page, or what it read fails the structural checks."""

    def __init__(self, problems: list[str]):
        self.problems = problems or ["unknown problem"]
        super().__init__("; ".join(self.problems[:5]))


# ---------- the page ----------

_DECLARATION = re.compile(r"(?m)^[ \t]*(?:const|let|var)[ \t]+([A-Za-z_$][\w$]*)[ \t]*=")
_INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)

FetchJson = Callable[[str], Awaitable[Any]]


@dataclass
class Page:
    """One downloaded copy of the heatmap page, with same-site JSON fetched on demand."""

    url: str
    html: str
    fetch_json: FetchJson
    _json_cache: dict[str, Any] = field(default_factory=dict, repr=False)

    @cached_property
    def script(self) -> str:
        """Every inline script, joined. External scripts are libraries, not data."""
        return "\n;\n".join(_INLINE_SCRIPT.findall(self.html))

    @cached_property
    def declarations(self) -> dict[str, int]:
        """Top-level name -> offset where its value starts. First declaration wins."""
        found: dict[str, int] = {}
        for match in _DECLARATION.finditer(self.script):
            found.setdefault(match.group(1), match.end())
        return found

    def literal(self, name: str) -> Any:
        if name not in self.declarations:
            raise RecipeFailed([f"the page declares no variable named {name!r}"])
        try:
            value, _end = parse_literal(self.script, self.declarations[name])
        except LiteralError as exc:
            raise RecipeFailed([f"{name} is not a plain literal: {exc}"]) from exc
        return value

    def same_site(self, path: str) -> str:
        """`path` resolved against the page. Anything off the page's host is refused:
        a recipe may come from Claude, and it only ever needs this site's files."""
        resolved = urljoin(self.url, path)
        if urlparse(resolved).netloc != urlparse(self.url).netloc or not resolved.startswith(
            ("https://", "http://")
        ):
            raise RecipeFailed([f"{path!r} is not on {urlparse(self.url).netloc}"])
        return resolved

    async def json(self, path: str) -> Any:
        url = self.same_site(path)
        if url not in self._json_cache:
            try:
                self._json_cache[url] = await self.fetch_json(url)
            except Exception as exc:  # noqa: BLE001 - reported as a recipe problem
                raise RecipeFailed([f"could not fetch {url}: {exc}"]) from exc
        return self._json_cache[url]

    async def resolve(self, source: str) -> Any:
        """The value a `var:` / `url:` source names, or None for an empty source."""
        source = (source or "").strip()
        if not source:
            return None
        kind, _, rest = source.partition(":")
        target, _, path = rest.partition("#")
        if kind == "var":
            value = self.literal(target.strip())
        elif kind == "url":
            value = await self.json(target.strip())
        else:
            raise RecipeFailed([f"source {source!r} must start with 'var:' or 'url:'"])
        for step in filter(None, path.split(".")):
            try:
                value = value[int(step)] if isinstance(value, list) else value[step]
            except (KeyError, IndexError, ValueError, TypeError) as exc:
                raise RecipeFailed([f"source {source!r}: no {step!r} at that point"]) from exc
        return value


# ---------- what a recipe extracts ----------


class Comp(NamedTuple):
    """One rented listing behind the map."""

    lat: float
    lng: float
    rent: int
    bucket: BedBucket


class Hood(BaseModel):
    name: str
    lat: float
    lng: float
    region: str = ""          # the map's own area label, e.g. "North Brooklyn"
    published_1br: int = 0    # the page's own 1BR figure; 0 when it shows none


class GridCell(NamedTuple):
    lat: float
    lng: float
    rent: float


class Extraction(BaseModel, arbitrary_types_allowed=True):
    period: str
    comps: list[Comp]
    hoods: list[Hood]
    # GeoJSON features, each with properties rewritten to {name, borough}, `name` being
    # the neighborhood table's name for it (after the page's own alias table).
    boundaries: list[dict[str, Any]]
    grids: dict[str, list[GridCell]]
    dropped: dict[str, int] = {}


def _pick(row: Any, key: str) -> Any:
    if isinstance(row, (list, tuple)):
        return row[int(key)]
    return row[key]


def _in_nyc(lat: float, lng: float) -> bool:
    west, south, east, north = NYC_BOUNDS
    return west <= lng <= east and south <= lat <= north


def _code(value: Any) -> str:
    """Bed codes compare as text: 0, 0.0 and "0" are the same code."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _comps(rows: Any, recipe: Recipe, problems: list[str]) -> tuple[list[Comp], dict]:
    if not isinstance(rows, list):
        problems.append(f"listings is a {type(rows).__name__}, not an array")
        return [], {}
    buckets = {
        _code(recipe.bed_code_1br): "1BR",
        _code(recipe.bed_code_2br): "2BR",
        _code(recipe.bed_code_3br): "3+BR",
    }
    if len(buckets) != 3:
        problems.append("the three bed codes must differ")
    comps: list[Comp] = []
    dropped = {"unreadable": 0, "outside_nyc": 0, "implausible_rent": 0,
               "unknown_bed_code": 0, "likely_stabilized": 0}
    for row in rows:
        try:
            lat = float(_pick(row, recipe.listing_lat))
            lng = float(_pick(row, recipe.listing_lng))
            rent = float(_pick(row, recipe.listing_rent))
            code = _code(_pick(row, recipe.listing_bed))
        except (KeyError, IndexError, TypeError, ValueError):
            dropped["unreadable"] += 1
            continue
        if not _in_nyc(lat, lng):
            dropped["outside_nyc"] += 1
            continue
        if not PLAUSIBLE_RENT[0] <= rent <= PLAUSIBLE_RENT[1]:
            dropped["implausible_rent"] += 1
            continue
        if code not in buckets:
            dropped["unknown_bed_code"] += 1
            continue
        if rent < STABILIZED_BELOW_USD and rent % 5:
            dropped["likely_stabilized"] += 1
            continue
        comps.append(Comp(lat, lng, int(round(rent)), buckets[code]))  # type: ignore[arg-type]

    total = len(rows)
    bad = total - len(comps) - dropped["likely_stabilized"]
    if total and bad / total > 1 - MIN_SHARE_PARSED:
        detail = ", ".join(f"{k} {v}" for k, v in dropped.items() if v and k != "likely_stabilized")
        problems.append(
            f"{bad} of {total} listings could not be used ({detail}); "
            "the listing fields or bed codes are probably wrong"
        )
    if len(comps) < MIN_LISTINGS:
        problems.append(f"only {len(comps)} usable listings, expected at least {MIN_LISTINGS}")
    for bucket in BUCKETS:
        count = sum(1 for c in comps if c.bucket == bucket)
        if count < MIN_LISTINGS_PER_BUCKET:
            problems.append(f"only {count} {bucket} listings, expected at least "
                            f"{MIN_LISTINGS_PER_BUCKET}")
    return comps, dropped


def _hoods(rows: Any, recipe: Recipe, problems: list[str]) -> list[Hood]:
    if not isinstance(rows, list):
        problems.append(f"neighborhoods is a {type(rows).__name__}, not an array")
        return []
    hoods: dict[str, Hood] = {}
    unreadable = 0
    for row in rows:
        try:
            name = str(_pick(row, recipe.neighborhood_name)).strip()
            lat = float(_pick(row, recipe.neighborhood_lat))
            lng = float(_pick(row, recipe.neighborhood_lng))
            region = (
                str(_pick(row, recipe.neighborhood_region) or "").strip()
                if recipe.neighborhood_region else ""
            )
            published = (
                int(float(_pick(row, recipe.neighborhood_published_1br) or 0))
                if recipe.neighborhood_published_1br else 0
            )
        except (KeyError, IndexError, TypeError, ValueError):
            unreadable += 1
            continue
        if not name or not _in_nyc(lat, lng):
            unreadable += 1
            continue
        hoods.setdefault(name, Hood(name=name, lat=lat, lng=lng, region=region,
                                    published_1br=max(0, published)))
    if len(hoods) < MIN_NEIGHBORHOODS:
        problems.append(
            f"only {len(hoods)} usable neighborhoods ({unreadable} unreadable), expected "
            f"at least {MIN_NEIGHBORHOODS}; the neighborhood fields are probably wrong"
        )
    return list(hoods.values())


def _boundaries(
    collection: Any, aliases: Any, hoods: list[Hood], recipe: Recipe, problems: list[str]
) -> list[dict[str, Any]]:
    features = collection.get("features") if isinstance(collection, dict) else None
    if not isinstance(features, list):
        problems.append("the outlines are not a GeoJSON FeatureCollection")
        return []
    if aliases is not None and not isinstance(aliases, dict):
        problems.append("boundary_aliases is not an object")
        aliases = None
    aliases = aliases or {}

    out: list[dict[str, Any]] = []
    for feature in features:
        geometry = (feature or {}).get("geometry") or {}
        properties = (feature or {}).get("properties") or {}
        name = str(properties.get(recipe.boundary_name) or "").strip()
        if not name or geometry.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        borough = (
            str(properties.get(recipe.boundary_borough) or "").strip()
            if recipe.boundary_borough else ""
        )
        out.append({
            "type": "Feature",
            "properties": {"name": str(aliases.get(name, name)), "borough": borough},
            "geometry": geometry,
        })
    if len(out) < MIN_BOUNDARIES:
        problems.append(f"only {len(out)} named polygon outlines, expected at least "
                        f"{MIN_BOUNDARIES}")
    elif hoods:
        names = {f["properties"]["name"] for f in out}
        matched = sum(1 for h in hoods if h.name in names)
        if matched / len(hoods) < MIN_SHARE_WITH_OUTLINE:
            problems.append(
                f"only {matched} of {len(hoods)} neighborhoods match an outline by name; "
                "boundary_name or boundary_aliases is probably wrong"
            )
    return out


def _grid(cells: Any, label: str, problems: list[str]) -> list[GridCell]:
    if cells is None:
        return []
    if not isinstance(cells, list):
        problems.append(f"{label} grid is a {type(cells).__name__}, not an array")
        return []
    out: list[GridCell] = []
    for cell in cells:
        try:
            out.append(GridCell(float(cell["lat"]), float(cell["lng"]), float(cell["rent"])))
        except (KeyError, TypeError, ValueError):
            continue
    if len(out) < MIN_GRID_CELLS:
        problems.append(f"{label} grid has only {len(out)} readable cells "
                        "(want {lat, lng, rent} objects)")
    return out


async def extract(page: Page, recipe: Recipe) -> Extraction:
    """Follow `recipe` on `page`. Raises RecipeFailed with every problem found."""
    problems: list[str] = []

    period = ""
    try:
        match = re.search(recipe.period_regex, page.html)
        period = re.sub(r"\s+", " ", match.group(1)).strip() if match else ""
    except (re.error, IndexError) as exc:
        problems.append(f"period_regex is unusable: {exc}")
    if not period and not problems:
        problems.append("period_regex found no period label in the page")

    async def resolve(source: str, what: str) -> Any:
        try:
            return await page.resolve(source)
        except RecipeFailed as exc:
            problems.extend(f"{what}: {p}" for p in exc.problems)
            return None

    comps, dropped = _comps(await resolve(recipe.listings, "listings"), recipe, problems)
    hoods = _hoods(await resolve(recipe.neighborhoods, "neighborhoods"), recipe, problems)
    aliases = await resolve(recipe.boundary_aliases, "boundary_aliases")
    boundaries = _boundaries(
        await resolve(recipe.boundaries, "boundaries"), aliases, hoods, recipe, problems
    )
    grids = {
        "1BR": _grid(await resolve(recipe.grid_1br, "grid_1br"), "1BR", problems),
        "2BR": _grid(await resolve(recipe.grid_2br, "grid_2br"), "2BR", problems),
        "3+BR": _grid(await resolve(recipe.grid_3br, "grid_3br"), "3+BR", problems),
    }

    if problems:
        raise RecipeFailed(problems)
    return Extraction(
        period=period, comps=comps, hoods=hoods, boundaries=boundaries, grids=grids,
        dropped=dropped,
    )


# ---------- the saved recipe ----------


def load_saved(static_dir: Path) -> Recipe | None:
    """A recipe saved by an earlier repair, if there is one and it still parses."""
    path = static_dir / RECIPE_JSON
    try:
        return Recipe.model_validate_json(path.read_text())
    except (OSError, ValueError):
        return None


def save(recipe: Recipe, static_dir: Path) -> Path:
    path = static_dir / RECIPE_JSON
    path.write_text(json.dumps(recipe.model_dump(), indent=2) + "\n")
    return path
