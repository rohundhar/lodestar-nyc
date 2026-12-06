"""The subway dataset builder, and the install step every builder shares."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from rentsearch import config
from rentsearch.setup.install import ContractFailed, install, prune_backups, to_csv
from rentsearch.setup.subway import (
    DATASET_URL,
    HEADERS,
    MIN_EXPECTED_STATIONS,
    STATIONS_CSV,
    build,
    fetch_stations,
)
from rentsearch.tools import http, subway

# The real dataset's field names and formats, from data.ny.gov/resource/39hk-dx4f.
REAL_ROWS = [
    {"stop_name": "Times Sq-42 St", "complex_id": "611", "daytime_routes": "1 2 3",
     "gtfs_latitude": "40.75529", "gtfs_longitude": "-73.987495"},
    {"stop_name": "Times Sq-42 St", "complex_id": "611", "daytime_routes": "N Q R W",
     "gtfs_latitude": "40.754672", "gtfs_longitude": "-73.986754"},
    {"stop_name": "Annadale", "complex_id": "515", "daytime_routes": "SIR",
     "gtfs_latitude": "40.54046", "gtfs_longitude": "-74.178217"},
    {"stop_name": "Junius St", "complex_id": "349", "daytime_routes": "3",
     "gtfs_latitude": "40.663515", "gtfs_longitude": "-73.902447"},
]


@pytest.fixture(autouse=True)
def _root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workspace = tmp_path / "root"
    (workspace / "data" / "static").mkdir(parents=True)
    (workspace / "config.yaml").write_text((config.repo_root() / "config.yaml").read_text())
    monkeypatch.setenv("RENTSEARCH_ROOT", str(workspace))
    monkeypatch.setenv("RENTSEARCH_DB", str(workspace / "data" / "test.db"))
    monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)
    config.paths.cache_clear()
    config.load_config.cache_clear()
    subway._load.cache_clear()
    yield workspace
    config.paths.cache_clear()
    config.load_config.cache_clear()
    subway._load.cache_clear()


def enough_rows(count: int = MIN_EXPECTED_STATIONS) -> list[dict]:
    """A response long enough to pass the truncation guard."""
    rows = list(REAL_ROWS)
    while len(rows) < count:
        index = len(rows)
        rows.append({
            "stop_name": f"Station {index}", "complex_id": str(index),
            "daytime_routes": "A", "gtfs_latitude": f"{40.70 + index / 10000:.6f}",
            "gtfs_longitude": f"{-73.95 + index / 10000:.6f}",
        })
    return rows


def valid_csv(rows: int = 2) -> str:
    return to_csv(
        HEADERS,
        [
            {"stop_name": f"S{i}", "complex_id": str(i), "daytime_routes": "A",
             "latitude": "40.750000", "longitude": "-73.980000"}
            for i in range(rows)
        ],
    )


# ---------- fetching ----------


@respx.mock
async def test_the_datasets_own_field_names_are_mapped():
    """gtfs_latitude/gtfs_longitude on the wire; latitude/longitude in our contract."""
    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=REAL_ROWS))
    rows = await fetch_stations()

    assert [r["stop_name"] for r in rows][:2] == ["Times Sq-42 St", "Times Sq-42 St"]
    assert rows[0]["latitude"] == "40.755290"
    assert rows[0]["longitude"] == "-73.987495"
    assert set(rows[0]) == set(HEADERS)


@respx.mock
async def test_space_separated_routes_are_kept_verbatim():
    """tools/subway.py splits these; the builder must not reformat them."""
    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=REAL_ROWS))
    rows = await fetch_stations()
    assert rows[0]["daytime_routes"] == "1 2 3"
    assert any(r["daytime_routes"] == "SIR" for r in rows), "Staten Island Railway"


@respx.mock
async def test_a_row_with_no_coordinates_is_skipped_not_fatal():
    respx.get(DATASET_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                *REAL_ROWS,
                {"stop_name": "Nowhere", "complex_id": "9"},
                {"stop_name": "", "gtfs_latitude": "40.7", "gtfs_longitude": "-73.9"},
                {"stop_name": "Bad", "gtfs_latitude": "abc", "gtfs_longitude": "-73.9"},
            ],
        )
    )
    rows = await fetch_stations()
    assert len(rows) == len(REAL_ROWS)


@respx.mock
async def test_the_request_asks_only_for_the_columns_we_keep():
    route = respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=REAL_ROWS))
    await fetch_stations()
    params = dict(route.calls[0].request.url.params)
    assert "gtfs_latitude" in params["$select"]
    assert "entrance_type" not in params["$select"], "22 columns exist; we want 5"


# ---------- building ----------


@respx.mock
async def test_a_full_build_installs_the_file(_root: Path):
    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=enough_rows()))
    result = await build()

    path = config.paths().static / STATIONS_CSV
    assert path.exists()
    assert result.rows == MIN_EXPECTED_STATIONS
    assert result.backup_path is None, "nothing to back up on a first build"

    # And the reader can use what the builder wrote -- the real contract between them.
    stations = subway.stations()
    assert len(stations) == MIN_EXPECTED_STATIONS
    complexes = subway.merge_complexes(stations)
    times_square = next(c for c in complexes if c.stop_name == "Times Sq-42 St")
    assert set(times_square.daytime_routes) == {"1", "2", "3", "N", "Q", "R", "W"}


@respx.mock
async def test_a_truncated_download_is_refused(_root: Path):
    """A short answer means a broken download, not a city that lost its subway."""
    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=REAL_ROWS))
    with pytest.raises(RuntimeError, match="refusing to install a partial list"):
        await build()
    assert not (config.paths().static / STATIONS_CSV).exists()


@respx.mock
async def test_a_failed_build_leaves_a_working_file_alone(_root: Path):
    """The whole point of staging: a bad download must not destroy good data."""
    target = config.paths().static / STATIONS_CSV
    install(STATIONS_CSV, valid_csv(3))
    before = target.read_text()

    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=REAL_ROWS))
    with pytest.raises(RuntimeError):
        await build()
    assert target.read_text() == before


@respx.mock
async def test_a_rebuild_keeps_the_previous_file(_root: Path):
    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=enough_rows()))
    await build()
    result = await build()

    assert result.backup_path is not None
    assert Path(result.backup_path).exists()


@respx.mock
def test_the_job_reports_what_to_do_next(_root: Path):
    """The dataset on disk changes nothing a person sees until the backfill runs.

    Synchronous on purpose: a JobSpec.run is sync and drives its own event loop, which
    is how the worker calls it.
    """
    from rentsearch.jobs import JOBS, NoParams, ensure_registered
    from rentsearch.worker import StoreJobContext
    from rentsearch.store import open_store

    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=enough_rows()))
    JOBS.clear()
    ensure_registered()

    with open_store() as store:
        job = store.queue_job("setup_subway", {})
        result = JOBS["setup_subway"].run(NoParams(), StoreJobContext(store, job.job_id))
        logged = " ".join(line.message for line in store.job_log(job.job_id))

    assert result.status == "succeeded"
    assert "Fill in subway data" in result.summary
    assert "Fill in subway data" in logged


# ---------- install: validate, then swap ----------


def test_content_that_fails_its_contract_is_not_installed(_root: Path):
    with pytest.raises(ContractFailed) as exc:
        install(STATIONS_CSV, "wrong,columns\n1,2\n")
    assert "missing column" in str(exc.value)
    assert not (config.paths().static / STATIONS_CSV).exists()


def test_a_staged_file_gets_the_per_file_checks_too(_root: Path):
    """The staged file is named .subway_stations.csv.incoming, so the contract has to be
    chosen by logical name rather than by what is on disk."""
    bad = to_csv(
        HEADERS,
        [{"stop_name": "Nowhere", "complex_id": "1", "daytime_routes": "A",
          "latitude": "51.5", "longitude": "-0.12"}],  # London
    )
    with pytest.raises(ContractFailed, match="outside NYC"):
        install(STATIONS_CSV, bad)


def test_nothing_is_left_behind_when_a_build_fails(_root: Path):
    with pytest.raises(ContractFailed):
        install(STATIONS_CSV, "wrong,columns\n1,2\n")
    leftovers = list(config.paths().static.glob(".*incoming"))
    assert leftovers == [], f"staging file not cleaned up: {leftovers}"


def test_backups_are_pruned_to_the_configured_number(_root: Path):
    import time

    keep = config.load_config().admin.keep_static_backups
    for index in range(keep + 3):
        install(STATIONS_CSV, valid_csv(index + 1))
        time.sleep(0.01)  # the backup name is timestamped to the second
    backups = list(config.paths().static.glob(f"{STATIONS_CSV}.bak-*"))
    assert len(backups) <= keep


def test_prune_is_safe_when_there_is_nothing_to_prune(_root: Path):
    assert prune_backups(STATIONS_CSV) == 0


def test_the_swap_is_atomic_in_the_sense_that_matters(_root: Path):
    """A reader either sees the old file or the new one, never a half-written one."""
    install(STATIONS_CSV, valid_csv(2))
    assert len(subway.stations()) == 2

    install(STATIONS_CSV, valid_csv(5))
    subway._load.cache_clear()
    assert len(subway.stations()) == 5, "and the reader picks the new one up"
