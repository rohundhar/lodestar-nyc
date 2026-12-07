"""Storage, caching and the three schema corrections."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from rentsearch.models import NYC_TZ, RawAlert, now_nyc
from rentsearch.store import Store, open_store
from tests.conftest import (
    sample_destination,
    sample_enriched,
    sample_listing,
    sample_location,
    sample_source,
)


def _alert(message_id: str = "<a@streeteasy.com>", **over) -> RawAlert:
    base = dict(
        message_id=message_id,
        source=sample_source(),
        fetched_from="inbox",
        received_at=datetime(2026, 12, 1, 6, 0, tzinfo=NYC_TZ),
        subject="3 new listings",
        html="<html><body>305 W 98th St $3,400</body></html>",
        text="305 W 98th St $3,400",
    )
    return RawAlert(**(base | over))


# ---------- runs ----------


def test_run_lifecycle_and_last_successful(store: Store):
    assert store.last_successful_run_at() is None
    run = store.start_run()
    assert run.status == "running"
    run.counts = {"new_listings": 4}
    finished = store.finish_run(run)
    assert finished.status == "ok"
    assert store.last_successful_run_at() is not None
    assert store.latest_run().counts == {"new_listings": 4}


def test_a_run_with_errors_finishes_partial(store: Store):
    run = store.start_run()
    run.errors = ["hpd: 503"]
    assert store.finish_run(run).status == "partial"


# ---------- alerts: the retry correction ----------


def test_alert_body_is_stored_so_a_failed_parse_can_be_retried(store: Store):
    store.save_alert(_alert())
    pending = store.alerts_needing_parse()
    assert len(pending) == 1
    assert pending[0]["html"].startswith("<html>")
    assert pending[0]["fetched_from"] == "inbox"


def test_failed_parse_is_retried_three_times_then_retired(store: Store):
    store.save_alert(_alert())
    for attempt in range(3):
        assert len(store.alerts_needing_parse()) == 1, f"attempt {attempt}"
        store.mark_alert_failed("<a@streeteasy.com>")
    assert store.alerts_needing_parse() == []


def test_marking_processed_does_not_retire_a_failure(store: Store):
    """# SPEC: the spec's mark_alerts_processed(alerts) marks every alert in the run,
    which would retire a failure on its first attempt."""
    store.save_alert(_alert("<ok@zillow.com>"))
    store.save_alert(_alert("<bad@zillow.com>"))
    store.mark_alert_failed("<bad@zillow.com>")
    store.mark_alerts_processed(["<ok@zillow.com>"], {"<ok@zillow.com>": 2})

    still_pending = {a["message_id"] for a in store.alerts_needing_parse()}
    assert still_pending == {"<bad@zillow.com>"}


def test_has_alert_and_resave_keeps_attempt_count(store: Store):
    assert not store.has_alert("<a@streeteasy.com>")
    store.save_alert(_alert())
    store.mark_alert_failed("<a@streeteasy.com>")
    store.save_alert(_alert())  # re-fetched next run
    assert store.has_alert("<a@streeteasy.com>")
    assert store.alerts_needing_parse()[0]["attempts"] == 1


# ---------- building_key: the stability correction ----------


def test_same_building_keeps_one_key_when_geosearch_misses_the_bbl(store: Store):
    """# SPEC: "bbl, else sha1(address)" mints a second key on a GeoSearch miss,
    splitting building_scans / environment_scans / commutes."""
    with_bbl = sample_location()
    without_bbl = sample_location(bbl=None)

    first = store.resolve_building_key(with_bbl)
    second = store.resolve_building_key(without_bbl)
    assert first == second == "1018670042"


def test_key_minted_without_a_bbl_stays_stable_once_the_bbl_arrives(store: Store):
    without = store.resolve_building_key(sample_location(bbl=None))
    with_bbl = store.resolve_building_key(sample_location())
    assert without == with_bbl, "the key must not change under a listing's cached scans"


def test_two_spellings_of_one_address_share_a_key_via_bbl(store: Store):
    a = store.resolve_building_key(sample_location())
    b = store.resolve_building_key(
        sample_location(formatted_address="305 West 98th Street, New York, NY 10025")
    )
    assert a == b


def test_different_buildings_get_different_keys(store: Store):
    a = store.resolve_building_key(sample_location(bbl=None))
    b = store.resolve_building_key(
        sample_location(bbl=None, formatted_address="1 Wall St, New York, NY 10005")
    )
    assert a != b


# ---------- caches ----------


def test_building_scan_cache_expires_on_ttl(store: Store):
    enriched = sample_enriched()
    scan = enriched.building
    store.save_building_scan(scan)
    assert store.get_building_scan(scan.building_key) is not None

    stale = scan.model_copy(update={"scanned_at": now_nyc() - timedelta(days=31)})
    store.save_building_scan(stale)
    assert store.get_building_scan(scan.building_key) is None


def test_environment_scan_cache_uses_its_own_ttl(store: Store):
    scan = sample_enriched().environment
    store.save_environment_scan(scan.model_copy(update={"scanned_at": now_nyc() - timedelta(days=120)}))
    assert store.get_environment_scan(scan.building_key) is not None
    store.save_environment_scan(scan.model_copy(update={"scanned_at": now_nyc() - timedelta(days=181)}))
    assert store.get_environment_scan(scan.building_key) is None


def test_needs_scan_is_true_for_a_new_listing_and_false_once_enriched(store: Store):
    enriched = sample_enriched()
    assert store.needs_scan(enriched.listing) is True
    store.save_building_scan(enriched.building.model_copy(update={"scanned_at": now_nyc()}))
    store.save_environment_scan(enriched.environment.model_copy(update={"scanned_at": now_nyc()}))
    store.save_enriched(enriched)
    assert store.needs_scan(enriched.listing) is False


def test_clear_cache_reports_what_it_deleted(store: Store):
    enriched = sample_enriched()
    store.save_building_scan(enriched.building)
    assert store.clear_cache("building") == 1
    assert store.get_building_scan(enriched.building.building_key) is None


# ---------- destinations and commutes ----------


def test_editing_a_destination_invalidates_only_its_commutes(store: Store):
    dest = store.save_destination(sample_destination())
    commute = sample_enriched().commutes[0]
    store.save_commute("bk-1", commute)
    assert store.get_commute("bk-1", dest) is not None

    edited = dest.model_copy(update={"address": "500 W 120th St", "updated_at": now_nyc()})
    store.save_destination(edited)
    assert store.get_commute("bk-1", edited) is None, "an edited address must re-route"


def test_commute_cache_expires_on_ttl(store: Store):
    dest = store.save_destination(sample_destination())
    commute = sample_enriched().commutes[0]
    store.save_commute("bk-1", commute.model_copy(update={"computed_at": now_nyc() - timedelta(days=91)}))
    assert store.get_commute("bk-1", dest) is None


def test_deleting_a_destination_cascades_to_its_commutes(store: Store):
    """Needs PRAGMA foreign_keys=ON, which SQLite leaves off by default."""
    dest = store.save_destination(sample_destination())
    store.save_commute("bk-1", sample_enriched().commutes[0])
    assert store.commutes_for("bk-1")

    store.delete_destination(dest.destination_id)
    assert store.commutes_for("bk-1") == []


def test_listings_missing_commutes_finds_listings_for_a_new_destination(store: Store):
    store.save_listing(sample_listing())
    dest = store.save_destination(sample_destination())
    assert [l.listing_id for l in store.listings_missing_commutes([dest])] == ["l-0001"]

    store.save_commute("1018670042", sample_enriched().commutes[0])
    assert store.listings_missing_commutes([dest]) == []


def test_no_destinations_means_nothing_to_backfill(store: Store):
    store.save_listing(sample_listing())
    assert store.listings_missing_commutes([]) == []


# ---------- enriched, geocode, aliases, llm ----------


def test_enriched_round_trips_and_saves_its_listing(store: Store):
    enriched = sample_enriched()
    store.save_enriched(enriched)
    assert store.get_enriched("l-0001") == enriched
    assert store.get_listing("l-0001") == enriched.listing
    assert len(store.all_enriched()) == 1


def test_geocode_cache_is_permanent(store: Store):
    store.save_geocode("305 w 98th st", sample_location())
    assert store.get_geocode("305 w 98th st").bbl == "1018670042"
    assert store.get_geocode("unknown") is None


def test_neighborhood_aliases_are_asked_once(store: Store):
    assert store.get_neighborhood_alias("Upper West Side") is None
    store.save_neighborhood_alias("Upper West Side", "Upper West Side", "high", "claude")
    assert store.get_neighborhood_alias("upper west side") == ("Upper West Side", "high")
    # A "none" answer is still an answer, so Claude is not asked twice.
    store.save_neighborhood_alias("Nowhere", None, "low", "claude")
    assert store.get_neighborhood_alias("nowhere") == (None, "low")
    assert len(store.all_neighborhood_aliases()) == 2


def test_llm_calls_record_cost_so_a_run_can_report_spend(store: Store):
    store.record_llm_call("run-1", "parse_alert", "claude-haiku-5-5", 1000, 200, 850, True, 0.0002)
    store.record_llm_call("run-1", "summarize", "claude-haiku-5-5", 500, 100, 400, True, 0.0001)
    assert store.run_cost_usd("run-1") == pytest.approx(0.0003)


# ---------- connections ----------


def test_read_only_store_refuses_writes(tmp_path):
    path = tmp_path / "ro.db"
    with Store(path) as writer:
        writer.save_listing(sample_listing())
    with Store(path, readonly=True) as reader:
        assert len(reader.all_listings()) == 1
        with pytest.raises(PermissionError):
            reader.save_listing(sample_listing())


def test_open_store_uses_the_configured_path():
    with open_store() as store:
        assert store.path.name == "test.db"  # set by the _isolate_db fixture


def test_wal_is_enabled_for_writers(tmp_path):
    with Store(tmp_path / "wal.db") as store:
        mode = store.db.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
