"""Phase 1 pass bar: every model round-trips through JSON, datetimes keep their offset."""

from __future__ import annotations

import json
from datetime import datetime

import pytest
from pydantic import BaseModel, ValidationError

from rentsearch import models
from rentsearch.models import (
    NYC_TZ,
    DatabaseCopy,
    EnrichedListing,
    ListingReport,
    ReportDraft,
    normalize_address,
    normalize_unit,
    now_nyc,
    to_nyc,
)
from tests.conftest import sample_destination, sample_enriched, sample_listing, sample_location


def _all_models() -> list[type[BaseModel]]:
    return [
        obj
        for name, obj in vars(models).items()
        if isinstance(obj, type) and issubclass(obj, BaseModel) and obj is not BaseModel
    ]


def test_every_model_in_models_py_is_covered_by_a_sample():
    """A new boundary type must get a sample here, or round-tripping is untested."""
    covered = {
        type(part).__name__
        for part in _walk(sample_enriched())
    } | {"Destination", "RawAlert", "ParsedAlert", "RunSummary", "ScanError", "ReportDraft",
       "DatabaseCopy"}
    missing = {m.__name__ for m in _all_models()} - covered
    assert not missing, f"no sample instance for: {sorted(missing)}"


def _walk(model: BaseModel):
    yield model
    for value in dict(model).values():
        if isinstance(value, BaseModel):
            yield from _walk(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, BaseModel):
                    yield from _walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                if isinstance(item, BaseModel):
                    yield from _walk(item)
                elif isinstance(item, list):
                    for inner in item:
                        if isinstance(inner, BaseModel):
                            yield from _walk(inner)


@pytest.mark.parametrize(
    "sample",
    [
        sample_enriched(), sample_listing(), sample_location(), sample_destination(),
        DatabaseCopy(path="/x/rentsearch.db", listings=75, size_bytes=4_900_000,
                     backup="/x/rentsearch.db.bak-20261206-194500"),
    ],
    ids=["enriched", "listing", "location", "destination", "database-copy"],
)
def test_round_trips_through_json(sample: BaseModel):
    restored = type(sample).model_validate_json(sample.model_dump_json())
    assert restored == sample


def test_every_nested_model_round_trips():
    for part in _walk(sample_enriched()):
        assert type(part).model_validate_json(part.model_dump_json()) == part


def test_datetimes_serialize_as_iso_8601_with_offset():
    payload = json.loads(sample_enriched().model_dump_json())
    stamps = [
        payload["listing"]["first_seen"],
        payload["building"]["scanned_at"],
        payload["commutes"][0]["depart_at"],
    ]
    for stamp in stamps:
        assert stamp.endswith(("-05:00", "-04:00")), stamp
        assert datetime.fromisoformat(stamp).tzinfo is not None


def test_now_nyc_is_timezone_aware():
    assert now_nyc().tzinfo is not None
    naive = datetime(2026, 7, 1, 9, 0)
    assert to_nyc(naive).tzinfo is NYC_TZ
    assert to_nyc(naive).isoformat().endswith("-04:00")  # DST


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Apt 4B", "4B"),
        ("#4b", "4B"),
        ("Unit 4-B", "4B"),
        ("4B", "4B"),
        ("Suite 12C", "12C"),
        ("  ", None),
        (None, None),
    ],
)
def test_normalize_unit(raw, expected):
    assert normalize_unit(raw) == expected


def test_normalize_address_collapses_spelling():
    assert normalize_address("305 W 98th St, New York, NY") == normalize_address(
        "305  w   98TH st , new york ,  ny"
    )


def test_listing_report_truncates_an_over_long_verdict():
    draft = ReportDraft(verdict="x" * 200, pros=["a", "b", "c", "d"], cons=[])
    with pytest.raises(ValidationError):
        ListingReport(verdict="x" * 200)
    report = ListingReport.compose(draft, flags=[])
    assert len(report.verdict) == 120
    assert report.verdict.endswith("…")
    assert len(report.pros) == 3


def test_report_draft_does_not_carry_flags():
    """Claude must not be able to invent flags; code owns them."""
    assert "flags" not in ReportDraft.model_fields
    assert "flags" in ListingReport.model_fields


def test_enriched_listing_json_schema_is_buildable():
    EnrichedListing.model_json_schema()
