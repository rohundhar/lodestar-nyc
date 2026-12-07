"""The West Egg heatmap capture: recipe, aggregation, checks, repair and install.

Offline, against a synthetic page built here in the real page's shape: inline JS
literals (bare keys, trailing commas, a variable that is a reference rather than data)
and a same-site GeoJSON of outlines. Five borough blocks of 6x6 square neighborhoods,
with sparse corners placed so that each step of the fallback ladder is reached.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path

import httpx
import pytest
import respx

from rentsearch import config, llm
from rentsearch.jobs import NoParams, _capture_westegg
from rentsearch.setup import westegg_repair
from rentsearch.setup.install import install
from rentsearch.setup.westegg import (
    BOUNDARIES_GEOJSON,
    RENTS_CSV,
    NeedsManual,
    attempt,
    build,
)
from rentsearch.setup.westegg_recipe import (
    DEFAULT_RECIPE,
    PAGE_URL,
    RECIPE_JSON,
    Page,
    RecipeFailed,
    extract,
)
from rentsearch.tools import http, westegg

OUTLINES_URL = PAGE_URL + "nta_boundaries.json"
SIDE, CELL = 6, 0.01
MULT = {0: 1.0, 1: 1.3, 2: 1.6}          # bed code -> rent multiple of the 1BR level
PER_HOOD = {0: 15, 1: 13, 2: 11}         # comps per neighborhood per bed code
BLOCKS = {  # borough: (south, west, 1BR level, the map's region label)
    "Manhattan": (40.74, -74.000, 4600, "Lower Manhattan"),
    "Queens": (40.74, -73.940, 3000, "W. Queens"),   # touching Manhattan's east side
    "Brooklyn": (40.62, -74.000, 3400, "North Brooklyn"),
    "Bronx": (40.83, -73.920, 2600, "Bronx"),
    "Staten Island": (40.55, -74.200, 2200, "Staten Island"),
}
EMPTY_QUEENS_COLS = (0, 1)                # Queens' two columns beside Manhattan: no comps
NO_REGION = "Bronx 5-5"                   # neither a region label nor an outline borough
LABEL_ONLY = "Label Only"                 # a named neighborhood with no outline at all
ALIASED = ("Manhattan Zero", "Manhattan 0-0")  # outline name -> table name


def _js(value) -> str:
    """JSON, then bare keys -- the way the real page writes its literals."""
    if isinstance(value, dict):
        return "{" + ",".join(f"{k}:{_js(v)}" for k, v in value.items()) + ",}"
    if isinstance(value, list):
        return "[" + ",".join(_js(v) for v in value) + ",]"
    return json.dumps(value)


def make_page(renamed: bool = False) -> tuple[str, dict]:
    """(html, outlines). `renamed`: the page after a redesign -- new variable name,
    object rows, different bed codes."""
    hoods, listings, features = [], [], []
    grids: dict[int, list] = {0: [], 1: [], 2: []}
    for borough, (south, west, level, region) in BLOCKS.items():
        for row in range(SIDE):
            for col in range(SIDE):
                name = f"{borough} {row}-{col}"
                lat0, lng0 = south + row * CELL, west + col * CELL
                center = (lat0 + CELL / 2, lng0 + CELL / 2)
                if borough == "Staten Island":
                    counts = {b: 12 if (row, col) == (0, 0) else 0 for b in PER_HOOD}
                elif borough == "Queens" and col in EMPTY_QUEENS_COLS:
                    counts = {b: 0 for b in PER_HOOD}
                else:
                    counts = PER_HOOD
                ones = []
                for bed, count in counts.items():
                    for k in range(count):
                        rent = level * MULT[bed] * (0.9 + 0.2 * k / max(1, count - 1))
                        rent = int(round(rent / 5) * 5)
                        lat = lat0 + CELL * (0.05 + 0.9 * ((k * 7) % count) / max(1, count))
                        lng = lng0 + CELL * (0.05 + 0.9 * k / max(1, count))
                        listings.append([round(lat, 6), round(lng, 6), rent, bed])
                        if bed == 0:
                            ones.append(rent)
                if borough == "Bronx":    # one likely-stabilized rental per neighborhood
                    listings.append([round(center[0], 6), round(center[1], 6), 1999, 0])
                for bed in grids:
                    grids[bed].append({"lat": center[0], "lng": center[1],
                                       "rent": level * MULT[bed], "n": 5})
                hoods.append({
                    "name": name, "lat": round(center[0], 4), "lng": round(center[1], 4),
                    "rent": int(statistics.median(ones)) if len(ones) >= 10 else 0,
                    "count": len(ones), "borough": "" if name == NO_REGION else region,
                })
                outline_name = ALIASED[0] if name == ALIASED[1] else name
                ring = [[lng0, lat0], [lng0 + CELL, lat0], [lng0 + CELL, lat0 + CELL],
                        [lng0, lat0 + CELL], [lng0, lat0]]
                features.append({
                    "type": "Feature",
                    "properties": {"name": outline_name,
                                   "borough": "" if name == NO_REGION else borough},
                    "geometry": {"type": "Polygon", "coordinates": [ring]},
                })
    lat, lng = BLOCKS["Brooklyn"][0] + 2.5 * CELL, BLOCKS["Brooklyn"][1] + 2.5 * CELL
    hoods.append({"name": LABEL_ONLY, "lat": lat, "lng": lng, "rent": 0, "count": 0,
                  "borough": ""})

    if renamed:
        rows = [{"la": a, "lo": b, "r": c, "b": str(d + 1)} for a, b, c, d in listings]
        listings_js = f"const RENTALS = {_js(rows)};"
    else:
        listings_js = f"const LISTINGS = {_js(listings)};"
    html = f"""<!DOCTYPE html><html><head>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script></head><body>
<script>
// DATA: rented listings, adaptive grid
const NEIGHBORHOODS = {_js(hoods)};
const MEDIAN_1BR = {_js(grids[0])};
const MEDIAN_2BR = {_js(grids[1])};
const MEDIAN_3BR = {_js(grids[2])};
const DATA = {{ '1br': {{ median: MEDIAN_1BR }} }};
const NAME_ALIASES = {{ '{ALIASED[0]}': '{ALIASED[1]}' }};
{listings_js}
function applyScenario() {{
  setSubtitle(count + ' Rented Market-Rate ' + bedText + ' Median Rents &middot; Q3 2026',
              count + ' Market-Rate ' + bedText + ' &middot; Q3 2026');
}}
fetch('nta_boundaries.json').then(r => r.json());
</script></body></html>"""
    return html, {"type": "FeatureCollection", "features": features}


FIXED = DEFAULT_RECIPE.model_copy(update={
    "notes": "redesign: RENTALS rows are objects, bed codes 1/2/3",
    "listings": "var:RENTALS", "listing_lat": "la", "listing_lng": "lo",
    "listing_rent": "r", "listing_bed": "b",
    "bed_code_1br": "1", "bed_code_2br": "2", "bed_code_3br": "3",
})
SWAPPED = DEFAULT_RECIPE.model_copy(update={"bed_code_1br": "1", "bed_code_2br": "0"})


class Ctx:
    job_id = "test"

    def __init__(self, root: Path):
        self.root = root
        self.lines: list[tuple[str, str]] = []

    def log(self, message: str, level: str = "info") -> None:
        self.lines.append((level, message))

    def cancelled(self) -> bool:
        return False

    def artifact_dir(self) -> Path:
        path = self.root / "artifacts"
        path.mkdir(exist_ok=True)
        return path


@pytest.fixture(autouse=True)
def static(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway root, so even the job (which takes no static_dir) cannot touch the
    real data/static."""
    workspace = tmp_path / "root"
    (workspace / "data" / "static").mkdir(parents=True)
    (workspace / "config.yaml").write_text((config.repo_root() / "config.yaml").read_text())
    monkeypatch.setenv("RENTSEARCH_ROOT", str(workspace))
    monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)
    config.paths.cache_clear()
    config.load_config.cache_clear()
    westegg._load.cache_clear()
    westegg._load_outlines.cache_clear()
    yield workspace / "data" / "static"
    config.paths.cache_clear()
    config.load_config.cache_clear()
    westegg._load.cache_clear()
    westegg._load_outlines.cache_clear()


def serve(html: str, outlines: dict) -> None:
    respx.get(PAGE_URL).mock(return_value=httpx.Response(200, text=html))
    respx.get(OUTLINES_URL).mock(return_value=httpx.Response(200, json=outlines))


def page_of(html: str, outlines: dict) -> Page:
    async def fetch(url: str):
        assert url == OUTLINES_URL
        return outlines

    return Page(PAGE_URL, html, fetch)


def rows_by(static: Path) -> dict[tuple[str, str], westegg.AreaRent]:
    rent_map = westegg.load_map(static)
    return {(r.neighborhood, r.bed_bucket): r for r in rent_map.rows}


# ---------- reading the page ----------


async def test_the_default_recipe_reads_the_page():
    ex = await extract(page_of(*make_page()), DEFAULT_RECIPE)
    assert ex.period == "Q3 2026"
    assert len(ex.hoods) == 5 * SIDE * SIDE + 1
    assert ex.dropped["likely_stabilized"] == SIDE * SIDE, "the Bronx $1,999 rentals"
    names = {f["properties"]["name"] for f in ex.boundaries}
    assert ALIASED[1] in names and ALIASED[0] not in names, "outline renamed via the alias"
    assert {c.bucket for c in ex.comps} == {"1BR", "2BR", "3+BR"}


async def test_swapped_bed_codes_fail_the_cross_checks():
    """Every rent still looks plausible -- only checking against the page catches it."""
    outcome = await attempt(page_of(*make_page()), SWAPPED)
    assert not outcome.ok
    assert any("bed codes" in p for p in outcome.problems)


async def test_a_recipe_cannot_reach_off_site():
    page = page_of(*make_page())
    with pytest.raises(RecipeFailed, match="not on"):
        await page.resolve("url:https://elsewhere.example/data.json")
    with pytest.raises(RecipeFailed, match="no variable"):
        await page.resolve("var:NOT_THERE")
    with pytest.raises(RecipeFailed, match="not a plain literal"):
        await page.resolve("var:DATA")


# ---------- building the table ----------


@respx.mock
async def test_build_installs_a_figure_for_every_neighborhood_and_bucket(
    static: Path, fake_llm: llm.FakeLLM
):
    serve(*make_page())
    result = await build(static_dir=static)

    assert result.recipe == "default"
    assert result.period == "Q3 2026"
    assert result.rows == (5 * SIDE * SIDE + 1) * 3
    assert set(result.boroughs) == set(BLOCKS)
    assert fake_llm.calls == [], "a page that matches the recipe needs no Claude"
    assert (static / BOUNDARIES_GEOJSON).exists()
    assert not (static / RECIPE_JSON).exists(), "only a repaired recipe is saved"

    rows = rows_by(static)
    dense = rows[("Manhattan 1-1", "1BR")]
    assert (dense.method, dense.comps, dense.area) == ("in_boundary", 15, "Manhattan")
    assert dense.region == "Lower Manhattan"
    assert abs(dense.rent_usd - 4600) / 4600 < 0.02
    assert rows[("Manhattan 1-1", "3+BR")].rent_usd > rows[("Manhattan 1-1", "2BR")].rent_usd

    lat, lng = BLOCKS["Queens"][0] + 4.5 * CELL, BLOCKS["Queens"][1] + 3.5 * CELL
    assert westegg.locate(lat, lng, static) == "Queens 4-3"
    lat, lng = BLOCKS["Manhattan"][0] + CELL / 2, BLOCKS["Manhattan"][1] + CELL / 2
    assert westegg.locate(lat, lng, static) == ALIASED[1]
    assert westegg.locate(40.0, -75.0, static) is None


@respx.mock
async def test_thin_neighborhoods_fall_back_in_order(static: Path, fake_llm: llm.FakeLLM):
    serve(*make_page())
    await build(static_dir=static)
    rows = rows_by(static)

    assert rows[("Staten Island 0-0", "1BR")].method == "in_boundary"
    assert rows[("Staten Island 0-1", "1BR")].method.startswith("within_")
    far = rows[("Staten Island 5-5", "1BR")]
    assert (far.method, far.comps) == ("borough_median", 12), "the borough's only rentals"

    label_only = rows[(LABEL_ONLY, "1BR")]
    assert label_only.method.startswith("within_")
    assert label_only.area == "Brooklyn", "the borough of the nearest neighborhoods"
    assert rows[(NO_REGION, "1BR")].area == "Bronx"


@respx.mock
async def test_pools_never_reach_into_another_borough(static: Path, fake_llm: llm.FakeLLM):
    """An empty Queens square on Manhattan's edge has dozens of Manhattan rentals within
    400 m and no Queens ones nearer than ~850 m. It must wait for the Queens ones."""
    serve(*make_page())
    await build(static_dir=static)
    pooled = rows_by(static)[("Queens 3-0", "1BR")]
    assert pooled.method == "within_1200m"
    # Queens rentals here run $2,700-$3,300; Manhattan's start at $4,140.
    assert pooled.rent_usd <= 3300, "a Queens figure, not a Manhattan one"


# ---------- when the page changes ----------


@respx.mock
async def test_a_changed_page_is_repaired_by_claude_then_reused(
    static: Path, fake_llm: llm.FakeLLM
):
    serve(*make_page(renamed=True))
    fake_llm.put(westegg_repair.MODULE, "default", FIXED.model_dump())
    fake_llm.tool_scripts[(westegg_repair.MODULE, "default")] = [
        {"name": "list_declarations", "input": {}},
        {"name": "try_recipe", "input": {"recipe_json": FIXED.model_dump_json()}},
    ]
    ctx = Ctx(static)

    first = await build(ctx, static_dir=static)
    assert first.recipe == "repaired"
    assert len(fake_llm.calls) == 1
    assert (static / RECIPE_JSON).exists()
    assert any("asking Claude" in message for _level, message in ctx.lines)

    second = await build(static_dir=static)
    assert second.recipe == "saved"
    assert len(fake_llm.calls) == 1, "the saved recipe needs no second repair"


@respx.mock
async def test_a_wrong_repair_is_never_installed(static: Path, fake_llm: llm.FakeLLM):
    old = "neighborhood,area,bed_bucket,rent_usd,statistic,period\nX,Queens,1BR,3000,median,Q1 2026\n"
    install(RENTS_CSV, old, static_dir=static)
    serve(*make_page(renamed=True))
    # Claude finds the new variable but gets the bed codes backwards.
    fake_llm.put(westegg_repair.MODULE, "default",
                 FIXED.model_copy(update={"bed_code_1br": "2", "bed_code_2br": "1"}).model_dump())
    ctx = Ctx(static)

    with pytest.raises(NeedsManual) as caught:
        await build(ctx, static_dir=static)

    assert "does not pass" in caught.value.problems[0]
    assert (static / RENTS_CSV).read_text() == old, "the previous table is untouched"
    assert not (static / RECIPE_JSON).exists()
    assert set(caught.value.artifacts) == {"heatmap.html", "attempts.json"}
    attempts = json.loads((ctx.artifact_dir() / "attempts.json").read_text())
    assert [a["recipe"] for a in attempts] == ["default", "repaired"]


@respx.mock
def test_the_job_ends_needs_manual_with_the_evidence(static: Path, fake_llm: llm.FakeLLM):
    respx.get(PAGE_URL).mock(return_value=httpx.Response(200, text="<html>redesigned</html>"))
    fake_llm.put(westegg_repair.MODULE, "default", RuntimeError("no idea"))
    ctx = Ctx(static)

    result = _capture_westegg(NoParams(), ctx)

    assert result.status == "needs_manual"
    assert "heatmap.html" in result.artifacts
    assert not (static / RENTS_CSV).exists()
    assert any(level == "error" for level, _message in ctx.lines)


# ---------- the repair agent's tools ----------


async def test_the_repair_tools_read_the_page_and_test_recipes():
    page = page_of(*make_page(renamed=True))

    async def check(recipe):
        return (await attempt(page, recipe)).problems

    tools = {t.name: t for t in westegg_repair._tools(page, check)}
    declared = {d["name"]: d for d in await tools["list_declarations"].run({})}
    assert declared["RENTALS"]["kind"].startswith("array[")
    assert declared["DATA"]["kind"] == "expression"

    peeked = await tools["peek"].run({"name": "RENTALS", "start": 0, "count": 2})
    assert '"la"' in peeked["items"]
    described = await tools["describe_json"].run({"path": "nta_boundaries.json"})
    assert described["features"] == 5 * SIDE * SIDE
    assert await tools["search_page"].run({"pattern": r"Q\d \d{4}"})

    broken = await tools["try_recipe"].run({"recipe_json": DEFAULT_RECIPE.model_dump_json()})
    assert broken["ok"] is False and broken["problems"]
    fixed = await tools["try_recipe"].run({"recipe_json": FIXED.model_dump_json()})
    assert fixed == {"ok": True, "problems": []}
    assert (await tools["try_recipe"].run({"recipe_json": "{}"}))["ok"] is False


# ---------- the real page ----------


@pytest.mark.live
async def test_live_capture_reads_the_real_page_and_agrees_with_it(static: Path):
    """The canary for a page change: the built-in recipe still reads the live page, and
    the result agrees with the page's own published 1BR figures (checked inside build)."""
    result = await build(static_dir=static, repair=False)
    assert result.recipe == "default"
    assert result.neighborhoods >= 250
    assert set(result.boroughs) == set(BLOCKS)
    assert result.methods.get("in_boundary", 0) >= 200
    rows = rows_by(static)
    assert rows[("Astoria", "1BR")].method == "in_boundary"
