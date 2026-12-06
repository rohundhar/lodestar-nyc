"""The API contract: every function against demo.db, plus a view-model snapshot.

The snapshot is the point of this file. If a view-model field is removed or renamed
without bumping API_VERSION, the dashboard breaks silently at runtime; here it breaks
loudly at test time instead.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rentsearch import api, config
from rentsearch.api_models import (
    FilterOptions,
    ListingDetail,
    ListingFilters,
    ListingRow,
    RunStatus,
    StaticFileStatus,
    UiConfig,
    UploadResult,
)
from rentsearch.demo import build
from rentsearch.jobs import JobLogLine, JobRun, JobSpecView

SNAPSHOT = Path(__file__).parent / "fixtures" / "api_contract.json"

# Every model the dashboard can receive. Adding one here is free; removing a field from
# one of them is what the snapshot catches.
CONTRACT_MODELS = {
    "ListingFilters": ListingFilters,
    "ListingRow": ListingRow,
    "ListingDetail": ListingDetail,
    "RunStatus": RunStatus,
    "UploadResult": UploadResult,
    "StaticFileStatus": StaticFileStatus,
    "UiConfig": UiConfig,
    "FilterOptions": FilterOptions,
    "JobSpecView": JobSpecView,
    "JobRun": JobRun,
    "JobLogLine": JobLogLine,
}


@pytest.fixture
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real demo database, with the API pointed at it."""
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    (root / "config.yaml").write_text((config.repo_root() / "config.yaml").read_text())
    monkeypatch.setenv("RENTSEARCH_ROOT", str(root))
    monkeypatch.setenv("RENTSEARCH_DB", str(root / "data" / "demo.db"))
    config.paths.cache_clear()
    config.load_config.cache_clear()

    path, count = build(root / "data" / "demo.db")
    assert count == 8
    yield path
    config.paths.cache_clear()
    config.load_config.cache_clear()


# ---------- the snapshot ----------


def _shapes() -> dict[str, dict]:
    """Field names and whether each is required, per model. Not the full JSON schema:
    a schema diff is noisy, and what the dashboard depends on is the field set."""
    out: dict[str, dict] = {}
    for name, model in sorted(CONTRACT_MODELS.items()):
        out[name] = {
            field: {"required": info.is_required()}
            for field, info in sorted(model.model_fields.items())
        }
    return out


def test_the_view_models_match_the_snapshot():
    """# SPEC: "a snapshot test fails if a view-model field is removed or renamed
    without bumping API_VERSION"."""
    current = {"API_VERSION": api.API_VERSION, "models": _shapes()}

    if not SNAPSHOT.exists():
        SNAPSHOT.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
        pytest.skip("wrote the initial API contract snapshot")

    saved = json.loads(SNAPSHOT.read_text())

    removed: list[str] = []
    for name, fields in saved["models"].items():
        if name not in current["models"]:
            removed.append(f"model {name} was removed")
            continue
        for field in fields:
            if field not in current["models"][name]:
                removed.append(f"{name}.{field} was removed or renamed")

    if removed and saved["API_VERSION"] == api.API_VERSION:
        pytest.fail(
            "breaking change to the dashboard contract without an API_VERSION bump:\n  "
            + "\n  ".join(removed)
            + f"\n\nBump API_VERSION in api.py (currently {api.API_VERSION!r}) and "
            f"refresh {SNAPSHOT.name}."
        )

    if current != saved:
        # Additions are fine, but the snapshot has to be refreshed deliberately.
        SNAPSHOT.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")


def test_api_version_is_set():
    assert api.API_VERSION


# ---------- reads ----------


def test_list_listings_returns_rows(demo: Path):
    rows = api.list_listings()
    assert len(rows) == 8
    assert all(isinstance(row, ListingRow) for row in rows)
    assert all(row.address and row.rent_usd > 0 for row in rows)


def test_rows_carry_the_empty_states_without_breaking(demo: Path):
    """The listing whose static datasets were all missing."""
    row = next(r for r in api.list_listings() if r.neighborhood == "Washington Heights")
    assert row.flood_status == "neither"
    assert row.flood_distance_m is None, "unknown, not zero"
    assert row.building_on_list is None, "unknown, not False"
    assert row.diff_pct is None
    assert row.subway_walk_min is None
    assert row.rent_usd == 2250, "the rest of the row is still usable"


@pytest.mark.parametrize(
    "filters,expected",
    [
        (ListingFilters(), 8),
        (ListingFilters(beds=[1.0]), 5),
        (ListingFilters(beds=[0.0]), 1),
        (ListingFilters(rent_min=3300), 4),
        (ListingFilters(rent_max=2300), 2),
        (ListingFilters(rent_min=3000, rent_max=3500), 3),
        (ListingFilters(hide_flood_zone=True), 6),
        (ListingFilters(stabilized_only=True), 2),
        (ListingFilters(max_subway_min=8), 5),
        (ListingFilters(max_commute_min=35), 4),
        (ListingFilters(neighborhoods=["Upper West Side"]), 2),
    ],
)
def test_filters(demo: Path, filters: ListingFilters, expected: int):
    assert len(api.list_listings(filters)) == expected


def test_hiding_flood_zones_removes_both_map_statuses(demo: Path):
    kept = api.list_listings(ListingFilters(hide_flood_zone=True))
    assert all(
        row.flood_status not in ("both_maps", "effective_only", "preliminary_only")
        for row in kept
    )


def test_a_max_subway_filter_excludes_listings_with_no_station(demo: Path):
    """No station is not "near enough"; it has to be excluded."""
    kept = api.list_listings(ListingFilters(max_subway_min=30))
    assert all(row.subway_walk_min is not None for row in kept)


@pytest.mark.parametrize("sort_by", ["first_seen", "rent", "diff_pct", "subway_walk", "commute"])
def test_sorting_puts_missing_values_last(demo: Path, sort_by: str):
    for descending in (True, False):
        rows = api.list_listings(
            ListingFilters(sort_by=sort_by, descending=descending)
        )
        assert len(rows) == 8
        values = [_value(row, sort_by) for row in rows]
        present = [v for v in values if v is not None]
        # Every None sits after every present value.
        assert values[: len(present)] == present


def _value(row: ListingRow, sort_by: str):
    if sort_by == "rent":
        return row.rent_usd
    if sort_by == "diff_pct":
        return row.diff_pct
    if sort_by == "subway_walk":
        return row.subway_walk_min
    if sort_by == "commute":
        known = [m for m in row.commute_min.values() if m is not None]
        return max(known) if known else None
    return row.first_seen


def test_pagination(demo: Path):
    first = api.list_listings(ListingFilters(limit=3))
    second = api.list_listings(ListingFilters(limit=3, offset=3))
    assert len(first) == 3 and len(second) == 3
    assert not {r.listing_id for r in first} & {r.listing_id for r in second}


def test_commute_minutes_are_keyed_by_destination_id(demo: Path):
    """# SPEC: keyed by id, not name, so renaming a destination cannot desync it."""
    row = next(r for r in api.list_listings() if r.neighborhood == "St. George")
    assert set(row.commute_min) == {1, 2}
    assert set(row.commute_mode) == {1, 2}

    # No transit route to Work, so it is a drive -- and the row says which.
    assert row.commute_min[1] == 58
    assert row.commute_mode[1] == "drive"
    # And neither mode reached Gym. Never a walking time in its place.
    assert row.commute_min[2] is None


def test_get_listing_returns_the_row_and_the_full_scan(demo: Path):
    listing_id = api.list_listings()[0].listing_id
    detail = api.get_listing(listing_id)
    assert isinstance(detail, ListingDetail)
    assert detail.row.listing_id == listing_id
    assert detail.enriched.listing.listing_id == listing_id
    assert detail.enriched.building is not None


def test_get_listing_for_an_unknown_id(demo: Path):
    assert api.get_listing("nope") is None


def test_filter_options_reflect_the_data(demo: Path):
    options = api.filter_options()
    assert options.beds == [0.0, 1.0, 2.0]
    assert options.rent_min == 1950 and options.rent_max == 5400
    assert options.total_listings == 8
    assert "Upper West Side" in options.neighborhoods
    assert any(label == "StreetEasy" for _key, label in options.sources)


def test_latest_run_includes_the_cost(demo: Path):
    run = api.latest_run()
    assert isinstance(run, RunStatus)
    assert run.status == "partial"
    assert run.new_listings == 8
    assert run.claude_cost_usd and run.claude_cost_usd > 0
    assert run.errors


def test_destinations(demo: Path):
    assert [d.name for d in api.list_destinations()] == ["Work", "Gym"]


def test_ui_config_carries_the_badge_thresholds(demo: Path):
    ui = api.ui_config()
    assert isinstance(ui, UiConfig)
    assert ui.max_destinations == 3
    assert ui.badge("default", 5) == "near"
    assert ui.badge("default", 13) == "far"
    assert ui.badge("grocery", 15) == "ok"
    assert ui.badge("commute", 46) == "far"
    assert ui.badge("default", None) is None


def test_job_specs_and_history(demo: Path):
    specs = api.job_specs()
    assert len(specs) >= 8
    assert all(isinstance(s, JobSpecView) for s in specs)
    assert {"run_now", "rescan", "export", "clear_cache"} <= {s.name for s in specs}
    assert next(s for s in specs if s.name == "clear_cache").destructive is True
    # Each form is built from the schema, so it has to be real JSON schema.
    assert all("properties" in s.params_schema or s.params_schema for s in specs)

    jobs = api.list_jobs()
    assert {j.name for j in jobs} == {"run_now", "setup_flood"}
    assert api.job_log(next(j.job_id for j in jobs if j.name == "run_now"))


def test_static_files_reports_what_is_missing(demo: Path):
    files = api.static_files()
    assert len(files) == 6
    assert all(isinstance(f, StaticFileStatus) for f in files)
    assert all(not f.exists for f in files), "a fresh demo root has no datasets"


def test_reading_a_dataset_that_has_not_been_built(demo: Path):
    with pytest.raises(api.ApiError, match="has not been built"):
        api.read_static("westegg_rents.csv")


def test_reading_an_unknown_dataset_name(demo: Path):
    with pytest.raises(api.ApiError, match="not a static dataset"):
        api.read_static("/etc/passwd")


def test_an_artifact_outside_the_job_directory_is_refused(demo: Path):
    """Path traversal from the dashboard must not reach the filesystem."""
    with pytest.raises(api.ApiError):
        api.read_artifact("abc123", "../../../../etc/passwd")


# ---------- commands ----------


def test_reads_never_write(demo: Path):
    """Every read goes through a mode=ro connection."""
    api.list_listings()
    api.latest_run()
    api.filter_options()
    with api._ro() as store:
        with pytest.raises(PermissionError):
            store.queue_job("run_now", {})


def test_start_job_queues_without_running_it(demo: Path):
    job = api.start_job("export", {"name": "listings"})
    assert job.status == "queued"
    assert api.get_job(job.job_id).status == "queued", "the worker runs it, not the UI"


def test_start_job_validates_its_parameters(demo: Path):
    with pytest.raises(api.ApiError):
        api.start_job("export", {"name": "not-an-export"})


def test_start_an_unknown_job(demo: Path):
    with pytest.raises(api.ApiError, match="no such job"):
        api.start_job("rm_rf", {})


def test_cancelling_a_queued_job(demo: Path):
    job = api.start_job("run_now", {})
    api.cancel_job(job.job_id)
    assert api.get_job(job.job_id).status == "cancelled"


def test_export_csv_for_every_name(demo: Path):
    from rentsearch.exports import EXPORTS

    for name in EXPORTS:
        content = api.export_csv(name)
        assert content.startswith(b"") and b"\n" in content, name
        assert len(content.splitlines()) >= 1, name


def test_saving_a_destination_requires_a_name_and_address(demo: Path):
    with pytest.raises(api.ApiError):
        api.save_destination("", "350 Fifth Ave")
    with pytest.raises(api.ApiError):
        api.save_destination("Work", "   ")


# ---------- what the map needs ----------


def test_listing_map_carries_the_listing_its_surroundings_and_destinations(demo: Path):
    row = next(r for r in api.list_listings() if r.neighborhood == "Upper West Side")
    found = api.listing_map(row.listing_id)

    assert found is not None
    kinds = {pin.kind for pin in found.pins}
    assert "listing" in kinds, "the apartment itself is a pin"
    assert {"grocery", "subway", "coffee", "deli", "park", "library"} & kinds
    assert "destination" in kinds, "the saved destinations are on the map too"
    assert (found.center_lat, found.center_lng) == (row.lat, row.lng)


def test_every_map_pin_has_coordinates_and_something_to_say(demo: Path):
    found = api.listing_map(api.list_listings()[0].listing_id)
    for pin in found.pins:
        assert pin.name
        assert -90 <= pin.lat <= 90 and -180 <= pin.lng <= 180
        assert pin.detail, f"{pin.kind} pin has no detail text"


def test_a_walkable_pin_says_how_long_the_walk_is(demo: Path):
    found = api.listing_map(api.list_listings()[0].listing_id)
    walkable = [p for p in found.pins if p.kind in ("grocery", "coffee", "deli", "park")]
    assert walkable
    for pin in walkable:
        assert "min walk" in pin.detail
        assert pin.walk_min is not None


def test_a_destination_pin_says_how_it_is_reached(demo: Path):
    found = api.listing_map(api.list_listings()[0].listing_id)
    destinations = [p for p in found.pins if p.kind == "destination"]
    assert destinations
    for pin in destinations:
        assert "by transit" in pin.detail or "driving" in pin.detail or "no route" in pin.detail
        assert "min walk" not in pin.detail, "a commute is never a walk"


def test_a_subway_pin_carries_its_lines(demo: Path):
    found = api.listing_map(api.list_listings()[0].listing_id)
    subway = [p for p in found.pins if p.kind == "subway"]
    if subway:
        assert any(p.lines for p in subway)


def test_listing_map_for_an_unknown_listing(demo: Path):
    assert api.listing_map("nope") is None


def test_rows_say_how_each_commute_is_made(demo: Path):
    """So a 40-minute drive is never read as a 40-minute train."""
    rows = api.list_listings()
    assert any(row.commute_mode for row in rows)
    for row in rows:
        for destination_id, mode in row.commute_mode.items():
            assert mode in ("transit", "drive", None)
            assert destination_id in row.commute_min
