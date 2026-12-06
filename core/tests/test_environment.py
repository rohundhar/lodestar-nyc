"""The environment scan: subway by code, the other five by agent, guards in code.

Which candidates *qualify* is the model's judgement, so "a CVS is not a deli" can only
be proven against the real model -- that assertion lives in the `live` test at the
bottom. Everything offline here tests the guards that make the agent's answer safe:
code supplies every number, an invented place_id is dropped, and a failed agent still
produces a usable scan.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from rentsearch import llm
from rentsearch.scans.environment import (
    SYSTEM,
    AgentPlace,
    AgentPlaces,
    Registry,
    environment_scan,
    is_cacheable,
    subway_places,
)
from rentsearch.tools import http
from rentsearch.tools.places import NEARBY_URL, TEXT_URL, Candidate
from rentsearch.tools.routes import MATRIX_URL
from tests.conftest import sample_listing

STATIC = Path(__file__).parent / "fixtures" / "static"
MODULE = "environment_agent"


@pytest.fixture(autouse=True)
def _keys(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    # A live test needs the real key and the real backoff; everything else gets a
    # placeholder so an un-mocked request fails loudly instead of spending money.
    if request.node.get_closest_marker("live") is None:
        monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-key")
        monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)
    from rentsearch.tools import subway

    subway._load.cache_clear()
    yield
    subway._load.cache_clear()


def place(place_id: str, name: str, primary: str = "grocery_store", lat=40.7955, lng=-73.9725):
    return {
        "id": place_id,
        "displayName": {"text": name},
        "primaryType": primary,
        "types": [primary],
        "location": {"latitude": lat, "longitude": lng},
    }


def element(index: int, seconds: int, metres: int):
    return {
        "originIndex": 0,
        "destinationIndex": index,
        "duration": f"{seconds}s",
        "distanceMeters": metres,
        "condition": "ROUTE_EXISTS",
    }


# The mixture the spec's pass bar calls for.
CANDIDATES = [
    place("cvs", "CVS Pharmacy", "drugstore"),
    place("7e", "7-Eleven", "convenience_store"),
    place("bodega", "Tony's Deli & Grocery", "deli"),
    place("uni-lib", "Columbia Butler Library", "library"),
    place("nypl", "NYPL Bloomingdale Branch", "library"),
    place("market", "Westside Market", "grocery_store"),
    place("coffee", "Joe Coffee", "coffee_shop"),
    place("park", "Riverside Park", "park"),
]


def mock_places(first_search_empty: bool = False):
    """Places + walking matrix. Optionally the agent's first search finds nothing."""
    payloads = []
    if first_search_empty:
        payloads.append(httpx.Response(200, json={"places": []}))
    payloads.append(httpx.Response(200, json={"places": CANDIDATES}))
    respx.post(NEARBY_URL).mock(side_effect=payloads + [payloads[-1]] * 10)
    respx.post(TEXT_URL).mock(return_value=httpx.Response(200, json={"places": CANDIDATES}))
    respx.post(MATRIX_URL).mock(
        side_effect=lambda request: httpx.Response(
            200,
            json=[element(i, 120 + i * 60, 150 + i * 80) for i in range(len(CANDIDATES))],
        )
    )


def ref_of(place_id: str) -> int:
    """The ref a tool would have handed out for this candidate.

    The tools number candidates 1..n in the order they are returned, so the fixture's
    position is its ref. An unknown id becomes an out-of-range ref, which is how an
    invented reference is simulated.
    """
    ids = [candidate["id"] for candidate in CANDIDATES]
    return ids.index(place_id) + 1 if place_id in ids else 999


def agent_answer(*choices: tuple[str, str, str]) -> AgentPlaces:
    return AgentPlaces(
        places=[
            AgentPlace(category=c, ref=ref_of(pid), name=name, why_kept="because")
            for c, pid, name in choices
        ]
    )


def script_one_search(fake: llm.FakeLLM, scenario: str = "default"):
    fake.tool_scripts[(MODULE, scenario)] = [
        {
            "name": "search_nearby",
            "input": {"category": "grocery", "included_types": ["supermarket"], "radius_m": 800},
        }
    ]


# ---------- subway: plain code ----------


@respx.mock
async def test_three_station_complexes_with_lines_merged():
    respx.post(MATRIX_URL).mock(
        return_value=httpx.Response(
            200, json=[element(i, 240 + i * 60, 300 + i * 90) for i in range(6)]
        )
    )
    found, errors = await subway_places(sample_listing(), static_dir=STATIC)

    assert errors == []
    assert len(found) == 3
    assert found[0].name == "96 St"
    assert found[0].lines == ["1", "2", "3"], "platforms in one complex are merged"
    assert found[0].place_id is None, "a station is not a Google place"
    assert [p.walk_min for p in found] == sorted(p.walk_min for p in found)


@respx.mock
async def test_a_missing_station_list_is_an_error_not_a_crash(tmp_path: Path):
    found, errors = await subway_places(sample_listing(), static_dir=tmp_path)
    assert found == []
    assert [e.part for e in errors] == ["places:subway"]
    assert errors[0].retryable is False


@respx.mock
async def test_a_routes_outage_reports_a_retryable_subway_error():
    respx.post(MATRIX_URL).mock(return_value=httpx.Response(503))
    found, errors = await subway_places(sample_listing(), static_dir=STATIC)
    assert found == []
    assert errors[0].retryable is True


# ---------- the agent's guards ----------


@respx.mock
async def test_the_agents_choices_become_places_with_tool_supplied_numbers(
    fake_llm: llm.FakeLLM,
):
    mock_places()
    script_one_search(fake_llm)
    fake_llm.put(
        MODULE,
        "default",
        agent_answer(
            ("grocery", "market", "Westside Market"),
            ("deli", "bodega", "Tony's Deli & Grocery"),
            ("coffee", "coffee", "Joe Coffee"),
            ("park", "park", "Riverside Park"),
            ("library", "nypl", "NYPL Bloomingdale Branch"),
        ),
    )
    scan = await environment_scan(sample_listing(), static_dir=STATIC)

    assert scan.method == "agent"
    assert scan.places["grocery"][0].name == "Westside Market"
    # Every number comes from the tool, not from the model.
    assert scan.places["grocery"][0].walk_min > 0
    assert scan.places["grocery"][0].walk_m > 0
    assert scan.places["library"][0].why_kept == "because"


@respx.mock
async def test_an_invented_reference_is_rejected(fake_llm: llm.FakeLLM):
    """# SPEC: this guard moved here from the forced `submit` tool.

    A real run showed why refs beat place_ids: the model returned ids with the prefix
    doubled, ids with the place name spliced in, and well-formed ids no tool had
    returned. An integer ref is either in range or it is not.
    """
    mock_places()
    script_one_search(fake_llm)
    fake_llm.put(
        MODULE,
        "default",
        agent_answer(
            ("grocery", "market", "Westside Market"),
            ("grocery", "does-not-exist", "Imaginary Grocer"),
        ),
    )
    scan = await environment_scan(sample_listing(), static_dir=STATIC)
    assert [p.place_id for p in scan.places["grocery"]] == ["market"]


@respx.mock
async def test_each_category_is_resorted_by_walk_and_cut_to_three(fake_llm: llm.FakeLLM):
    mock_places()
    script_one_search(fake_llm)
    fake_llm.put(
        MODULE,
        "default",
        agent_answer(
            ("grocery", "park", "far one"),
            ("grocery", "market", "near one"),
            ("grocery", "coffee", "middle one"),
            ("grocery", "nypl", "fourth one"),
        ),
    )
    scan = await environment_scan(sample_listing(), static_dir=STATIC)
    grocery = scan.places["grocery"]
    assert len(grocery) == 3, "capped at places_per_category"
    assert [p.walk_min for p in grocery] == sorted(p.walk_min for p in grocery)


@respx.mock
async def test_the_same_place_twice_is_counted_once(fake_llm: llm.FakeLLM):
    mock_places()
    script_one_search(fake_llm)
    fake_llm.put(
        MODULE,
        "default",
        agent_answer(
            ("grocery", "market", "Westside Market"),
            ("grocery", "market", "Westside Market again"),
        ),
    )
    scan = await environment_scan(sample_listing(), static_dir=STATIC)
    assert len(scan.places["grocery"]) == 1


@respx.mock
async def test_the_agent_may_widen_its_radius(fake_llm: llm.FakeLLM):
    """An empty first search must not end the scan."""
    mock_places(first_search_empty=True)
    fake_llm.tool_scripts[(MODULE, "default")] = [
        {"name": "search_nearby",
         "input": {"category": "grocery", "included_types": ["supermarket"], "radius_m": 800}},
        {"name": "search_nearby",
         "input": {"category": "grocery", "included_types": ["supermarket"], "radius_m": 1600}},
    ]
    fake_llm.put(MODULE, "default", agent_answer(("grocery", "market", "Westside Market")))
    scan = await environment_scan(sample_listing(), static_dir=STATIC)
    assert scan.places["grocery"][0].place_id == "market"


@respx.mock
async def test_a_radius_beyond_the_maximum_is_clamped(fake_llm: llm.FakeLLM):
    import json

    mock_places()
    fake_llm.tool_scripts[(MODULE, "default")] = [
        {"name": "search_nearby",
         "input": {"category": "grocery", "included_types": ["supermarket"],
                   "radius_m": 999_999}},
    ]
    fake_llm.put(MODULE, "default", agent_answer(("grocery", "market", "Westside Market")))
    await environment_scan(sample_listing(), static_dir=STATIC)

    sent = json.loads(respx.calls[0].request.content)
    assert sent["locationRestriction"]["circle"]["radius"] == 4000.0


# ---------- failure modes ----------


@respx.mock
async def test_an_agent_failure_falls_back_to_raw_places(fake_llm: llm.FakeLLM):
    mock_places()
    fake_llm.put(MODULE, "default", llm.AgentTurnLimit("hit the turn limit"))
    scan = await environment_scan(sample_listing(), static_dir=STATIC)

    assert scan.method == "fallback"
    assert any(e.part == "places:agent" for e in scan.errors)
    # Every category still gets something, taken nearest-first with no judgement.
    for category in ("grocery", "deli", "coffee", "park", "library"):
        assert scan.places.get(category), category
    assert scan.places["subway"], "subway is unaffected by the agent"


@respx.mock
async def test_a_category_the_agent_qualified_nothing_for_is_topped_up(
    fake_llm: llm.FakeLLM,
):
    """A mostly-good agent run keeps its choices; only the gaps are filled."""
    mock_places()
    script_one_search(fake_llm)
    fake_llm.put(MODULE, "default", agent_answer(("grocery", "market", "Westside Market")))
    scan = await environment_scan(sample_listing(), static_dir=STATIC)

    assert scan.method == "agent", "the agent did answer"
    assert scan.places["grocery"][0].place_id == "market", "its choice is kept"
    assert scan.places.get("library"), "the empty categories were filled"
    assert any("qualified no place" in e.message for e in scan.errors)


@respx.mock
async def test_a_retryable_failure_is_not_cached(fake_llm: llm.FakeLLM):
    respx.post(NEARBY_URL).mock(return_value=httpx.Response(503))
    respx.post(TEXT_URL).mock(return_value=httpx.Response(503))
    respx.post(MATRIX_URL).mock(return_value=httpx.Response(503))
    fake_llm.put(MODULE, "default", llm.AgentTurnLimit("no tools worked"))
    scan = await environment_scan(sample_listing(), static_dir=STATIC)
    assert is_cacheable(scan) is False


@respx.mock
async def test_the_scan_never_raises_even_with_everything_broken(
    fake_llm: llm.FakeLLM, tmp_path: Path
):
    respx.post(NEARBY_URL).mock(return_value=httpx.Response(500))
    respx.post(TEXT_URL).mock(return_value=httpx.Response(500))
    respx.post(MATRIX_URL).mock(return_value=httpx.Response(500))
    fake_llm.put(MODULE, "default", RuntimeError("anthropic is down"))

    scan = await environment_scan(sample_listing(), static_dir=tmp_path)
    assert scan.method == "fallback"
    assert scan.places == {}
    assert scan.errors


# ---------- the prompt carries the definitions the judgement needs ----------


@pytest.mark.parametrize(
    "phrase",
    [
        "CVS", "Duane Reade", "7-Eleven",          # chains to exclude from delis
        "bodega",                                   # what a deli is
        "New York Public Library",                  # what a library is
        "NOT a university",                         # what it is not
        "Never reject a place for being far away",  # the no-cutoff rule
        "Identify each place by the `ref` number",
        "Never invent a ref",
    ],
)
def test_the_system_prompt_states_each_rule(phrase: str):
    assert phrase in SYSTEM


# ---------- the judgement itself, against the real model ----------


@pytest.mark.live
async def test_the_real_agent_excludes_chains_and_university_libraries():
    """The spec's actual pass bar. Needs ANTHROPIC_API_KEY and GOOGLE_MAPS_API_KEY."""
    scan = await environment_scan(sample_listing(), static_dir=STATIC)

    assert scan.method == "agent"
    for category in ("grocery", "deli", "coffee", "park", "library"):
        assert scan.places.get(category), f"no {category} found"

    deli_names = " ".join(p.name.lower() for p in scan.places["deli"])
    for chain in ("cvs", "duane reade", "walgreens", "7-eleven", "rite aid"):
        assert chain not in deli_names, f"{chain} is not a deli"

    library_names = " ".join(p.name.lower() for p in scan.places["library"])
    assert "columbia" not in library_names, "a university library is not a public branch"


# ---------- the reference mechanism ----------


def candidate(place_id: str, name: str = "Somewhere", walk: int | None = 5) -> Candidate:
    return Candidate(
        place_id=place_id, name=name, primary_type="store", types=["store"],
        lat=40.79, lng=-73.97, walk_min=walk, walk_m=(walk or 0) * 80,
    )


def test_refs_are_short_and_sequential():
    """The whole point: a model can copy "3" reliably; it cannot copy a 27-character id."""
    registry = Registry()
    assert registry.add(candidate("ChIJq0LxzGlcwokRuvYEvDudAq0")) == 1
    assert registry.add(candidate("ChIJCyuFM_9awokRf1s5r1PZ_KY")) == 2
    assert len(registry) == 2


def test_the_same_place_keeps_one_ref_across_searches():
    """Two searches often overlap; the model must not see the same shop twice."""
    registry = Registry()
    first = registry.add(candidate("p-1"))
    again = registry.add(candidate("p-1"))
    assert first == again
    assert len(registry) == 1


def test_a_later_search_can_supply_a_missing_walking_time():
    registry = Registry()
    ref = registry.add(candidate("p-1", walk=None))
    assert registry.get(ref).walk_min is None
    registry.add(candidate("p-1", walk=7))
    assert registry.get(ref).walk_min == 7


@pytest.mark.parametrize("ref", [0, -1, 999, 42])
def test_an_out_of_range_ref_resolves_to_nothing(ref: int):
    registry = Registry()
    registry.add(candidate("p-1"))
    assert registry.get(ref) is None


@respx.mock
async def test_the_tools_never_show_the_model_a_place_id(fake_llm: llm.FakeLLM):
    """A place_id the model never sees is a place_id it cannot mangle."""
    seen: list[dict] = []

    mock_places()
    fake_llm.put(MODULE, "default", agent_answer(("grocery", "market", "Westside Market")))
    fake_llm.tool_scripts[(MODULE, "default")] = [
        {"name": "search_nearby",
         "input": {"category": "grocery", "included_types": ["supermarket"], "radius_m": 800}}
    ]

    from rentsearch.scans import environment as env

    real_tools = env._agent_tools

    def spy(listing, registry, calls):
        tools = real_tools(listing, registry, calls)
        for tool in tools:
            inner = tool.run

            async def wrapped(payload, _inner=inner):
                rows = await _inner(payload)
                seen.extend(rows)
                return rows

            tool.run = wrapped
        return tools

    monkeypatch_target = "rentsearch.scans.environment._agent_tools"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(monkeypatch_target, spy)
        await environment_scan(sample_listing(), static_dir=STATIC)

    assert seen, "the tool returned nothing"
    for row in seen:
        assert "ref" in row and isinstance(row["ref"], int)
        assert "place_id" not in row, f"the model must not see a place_id: {row}"
