"""The summarizer: what Claude is shown, and what happens when it is unavailable."""

from __future__ import annotations

import json

import pytest

from rentsearch import llm
from rentsearch.models import ComparisonResult, FloodResult, ReportDraft, ScanError
from rentsearch.report.flags import compute_flags
from rentsearch.report.summarize import SYSTEM, _compact, summarize
from tests.conftest import sample_enriched


def payload(enriched=None) -> dict:
    enriched = enriched or sample_enriched()
    return _compact(enriched, compute_flags(enriched))


# ---------- what Claude is shown ----------


def test_the_payload_carries_the_facts_a_verdict_needs():
    data = payload()
    assert data["rent_usd"] == 3400
    assert data["beds"] == 1.0
    assert data["address"].startswith("305 W 98th St")
    assert data["flood"]["status"] == "effective_only"
    assert data["rent_stabilized_building"] is True
    assert data["violations"]["open_count"] == 2
    assert data["area_comparison"]["diff_pct"] == -10.5
    assert data["commutes"][0]["transit_min"] == 28
    assert data["nearby"]["grocery"][0]["walk_min"] == 4
    assert data["nearby"]["subway"][0]["lines"] == ["1", "2", "3"]


def test_the_flags_code_computed_are_part_of_the_input():
    data = payload()
    assert [f["code"] for f in data["flags"]]
    assert all({"kind", "code", "text"} <= set(f) for f in data["flags"])


def test_both_sites_a_listing_was_seen_on_are_named():
    assert payload()["seen_on"] == ["StreetEasy"]


def test_the_payload_is_compact_enough_to_be_cheap():
    """# SPEC: a full EnrichedListing dump is mostly identifiers and repeated text."""
    enriched = sample_enriched()
    compact = len(json.dumps(payload(enriched), separators=(",", ":"), default=str))
    full = len(enriched.model_dump_json())
    assert compact < full / 2, f"compact={compact} full={full}"


def test_unvetted_places_are_labelled_as_such():
    enriched = sample_enriched()
    enriched.environment.method = "fallback"
    assert "not vetted" in payload(enriched)["nearby_note"]


def test_missing_parts_are_reported_as_data_gaps():
    """Claude must know a figure is absent rather than zero."""
    enriched = sample_enriched()
    enriched.building.errors.append(
        ScanError(part="hpd", message="503 from Socrata", retryable=True)
    )
    enriched.environment.errors.append(
        ScanError(part="places:subway", message="no station list", retryable=False)
    )
    assert payload(enriched)["data_gaps"] == ["hpd", "places:subway"]


def test_an_uncertain_neighborhood_match_is_marked():
    enriched = sample_enriched()
    enriched.comparison = enriched.comparison.model_copy(
        update={"match_method": "claude", "match_confidence": "low"}
    )
    assert payload(enriched)["area_comparison"]["uncertain_match"] is True


def test_absent_data_is_omitted_rather_than_nulled():
    enriched = sample_enriched()
    enriched.building.flood = None
    enriched.building.violations = None
    enriched.commutes = []
    enriched.comparison = ComparisonResult(match_method="none")
    data = payload(enriched)
    assert "flood" not in data
    assert "violations" not in data
    assert "commutes" not in data
    assert "area_comparison" not in data


@pytest.mark.parametrize(
    "rule",
    [
        "ONLY facts present in the input",
        "120 characters",
        "Never estimate, infer or invent",
        "Do not recommend applying",
    ],
)
def test_the_system_prompt_states_each_rule(rule: str):
    assert rule in SYSTEM


# ---------- composing the report ----------


async def test_claudes_draft_becomes_a_report_with_the_computed_flags(
    fake_llm: llm.FakeLLM,
):
    fake_llm.put(
        "summarize",
        "default",
        ReportDraft(
            verdict="Below-market 1BR, but in a flood zone.",
            pros=["10.5% under the median", "5 min to the 1/2/3"],
            cons=["In the 2007 flood zone"],
        ),
    )
    enriched = sample_enriched()
    flags = compute_flags(enriched)
    report = await summarize(enriched, flags)

    assert report.verdict == "Below-market 1BR, but in a flood zone."
    assert len(report.pros) == 2
    assert report.flags == flags, "flags come from code, unchanged"


async def test_an_over_long_verdict_is_truncated_not_rejected(fake_llm: llm.FakeLLM):
    fake_llm.put("summarize", "default", ReportDraft(verdict="x" * 300, pros=[], cons=[]))
    report = await summarize(sample_enriched(), [])
    assert len(report.verdict) == 120


async def test_too_many_bullets_are_trimmed(fake_llm: llm.FakeLLM):
    fake_llm.put(
        "summarize",
        "default",
        ReportDraft(verdict="ok", pros=["a", "b", "c", "d", "e"], cons=["f", "g", "h", "i"]),
    )
    report = await summarize(sample_enriched(), [])
    assert len(report.pros) == 3
    assert len(report.cons) == 3


# ---------- when Claude is unavailable ----------


async def test_a_claude_failure_still_produces_a_report_from_the_flags(
    fake_llm: llm.FakeLLM,
):
    """A listing is still worth showing without a verdict from the model."""
    fake_llm.put("summarize", "default", RuntimeError("anthropic is down"))
    enriched = sample_enriched()
    flags = compute_flags(enriched)
    report = await summarize(enriched, flags)

    assert report.flags == flags
    assert report.verdict
    bad = [f.text for f in flags if f.kind == "bad"]
    assert report.verdict == bad[0], "the worst flag leads"


async def test_the_fallback_report_with_no_flags_at_all(fake_llm: llm.FakeLLM):
    fake_llm.put("summarize", "default", RuntimeError("down"))
    report = await summarize(sample_enriched(), [])
    assert report.verdict == "No flags raised."
    assert report.pros == [] and report.cons == []


# ---------- the state the project is actually in ----------


def test_the_payload_survives_a_missing_flood_distance():
    """Regression: with the flood maps unbuilt the distance is None, and `round(None)`
    raised here -- outside summarize()'s try -- which discarded every scan the listing
    had already paid for. 70 of 74 listings were lost to this on a real run."""
    enriched = sample_enriched()
    enriched.building.flood = FloodResult(status="neither", distance_to_nearest_m=None)

    data = payload(enriched)
    assert data["flood"]["status"] == "neither"
    assert "metres_to_nearest_zone" not in data["flood"]
    assert "unavailable" in data["flood"]["note"]


async def test_a_listing_with_no_static_data_at_all_still_gets_a_report(
    fake_llm: llm.FakeLLM,
):
    fake_llm.put("summarize", "default", ReportDraft(verdict="Checks unavailable."))
    enriched = sample_enriched()
    enriched.building.flood = FloodResult(status="neither", distance_to_nearest_m=None)
    enriched.building.rent_stab = None
    enriched.comparison = ComparisonResult(match_method="none")

    report = await summarize(enriched, compute_flags(enriched))
    assert report.verdict == "Checks unavailable."


async def test_a_failure_building_the_payload_falls_back_instead_of_raising(
    fake_llm: llm.FakeLLM, monkeypatch: pytest.MonkeyPatch
):
    """The contract is that summarize never raises, whatever goes wrong inside it --
    including while assembling the payload, which is where the round(None) bug lived."""
    fake_llm.put("summarize", "default", ReportDraft(verdict="unused"))

    def explode(*_args, **_kwargs):
        raise TypeError("type NoneType doesn't define __round__ method")

    monkeypatch.setattr("rentsearch.report.summarize._compact", explode)

    enriched = sample_enriched()
    report = await summarize(enriched, compute_flags(enriched))
    assert report.verdict, "a verdict from the flags, not an exception"
    assert report.flags == compute_flags(enriched)
