"""Every page renders, works, and handles the empty states.

Spec pass bar: "Listings, Map and Settings pages render and work; Admin lists jobs,
builds forms, queues a job, shows its log, asks confirmation for destructive jobs, and
serves each CSV."
"""

from __future__ import annotations

from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[2]
APP = PROJECT / "dashboard" / "app.py"
PAGES = PROJECT / "dashboard" / "pages"

LISTINGS = PAGES / "1_Listings.py"
MAP = PAGES / "2_Map.py"
SETTINGS = PAGES / "3_Settings.py"
ADMIN = PAGES / "9_Admin.py"
EVERY_PAGE = [APP, LISTINGS, MAP, SETTINGS, ADMIN]


# ---------- helpers ----------


def run_page(script: Path, timeout: float = 60.0):
    """Render one page. streamlit is imported lazily: it is slow to load."""
    from streamlit.testing.v1 import AppTest

    test = AppTest.from_file(str(script), default_timeout=timeout)
    test.run()
    return test


def all_text(test) -> str:
    """Every bit of rendered text on the page, for asserting against."""
    parts: list[str] = []
    for collection in (
        test.markdown, test.caption, test.title, test.header, test.subheader,
        test.info, test.warning, test.error, test.success, test.code, test.text,
    ):
        for element in collection:
            value = getattr(element, "value", None)
            if isinstance(value, str):
                parts.append(value)
    for metric in test.metric:
        parts.extend(str(v) for v in (metric.label, metric.value) if isinstance(v, str))
    return "\n".join(parts)


def widget(test, kind: str, label: str):
    """Find a widget by its label.

    AppTest orders main-body widgets before sidebar ones, so positional indexing is
    brittle; a label is what the test actually means.
    """
    for element in getattr(test, kind):
        if getattr(element, "label", None) == label:
            return element
    found = [getattr(e, "label", None) for e in getattr(test, kind)]
    raise AssertionError(f"no {kind} labelled {label!r}; found {found}")



# ---------- they all render ----------


@pytest.mark.parametrize("script", EVERY_PAGE, ids=lambda p: p.stem)
def test_the_page_renders_without_an_exception(demo_root: Path, script: Path):
    test = run_page(script)
    assert not test.exception, f"{script.name}: {test.exception}"


@pytest.mark.parametrize("script", EVERY_PAGE, ids=lambda p: p.stem)
def test_the_page_renders_with_no_listings_at_all(empty_root: Path, script: Path):
    """The state the project is in before the first run -- and after a failed one."""
    test = run_page(script)
    assert not test.exception, f"{script.name}: {test.exception}"


@pytest.mark.parametrize("script", EVERY_PAGE, ids=lambda p: p.stem)
def test_the_page_renders_with_no_database_file(fresh_root: Path, script: Path):
    """A fresh clone: nothing has ever run, so there is not even a database file."""
    test = run_page(script)
    assert not test.exception, f"{script.name}: {test.exception}"


# ---------- home ----------


def test_home_summarises_the_run(demo_root: Path):
    test = run_page(APP)
    text = all_text(test)
    assert "Last run" in text
    assert any(m.label == "Listings" and m.value == "8" for m in test.metric)


def test_home_tells_you_what_to_do_when_there_is_nothing(empty_root: Path):
    text = all_text(run_page(APP))
    assert "no researched listings yet" in text
    assert "rentsearch demo-db" in text, "it should offer the no-keys route"


# ---------- listings ----------


def test_the_listings_table_shows_every_listing(demo_root: Path):
    test = run_page(LISTINGS)
    assert len(test.dataframe) >= 1
    assert "8 listing(s)" in all_text(test)


def test_the_table_has_a_column_per_destination(demo_root: Path):
    test = run_page(LISTINGS)
    columns = set(test.dataframe[0].value.columns)
    assert {"Address", "Rent", "Flood", "Stabilized", "Subway"} <= columns
    assert {"Work", "Gym"} <= columns, "one column per saved destination"


def test_flood_status_is_spelled_out_for_a_renter(demo_root: Path):
    """# SPEC: the exact wording the spec asks for."""
    table = run_page(LISTINGS).dataframe[0].value
    flood = set(table["Flood"])
    assert "In zone (both maps)" in flood
    assert "In zone (2015 preliminary map only)" in flood
    assert any(value.startswith("Not in a zone") for value in flood)
    # The listing whose maps were never built reads Unknown, not "Not in a zone".
    assert "Unknown" in flood


def test_the_bedroom_filter_narrows_the_table(demo_root: Path):
    test = run_page(LISTINGS)
    before = len(test.dataframe[0].value)

    test.multiselect[0].select("Studio" if 0.0 in test.multiselect[0].options else 1.0).run()
    assert not test.exception
    assert len(test.dataframe[0].value) < before


def test_hiding_flood_zones_removes_them(demo_root: Path):
    test = run_page(LISTINGS)
    test.checkbox(key=None) if False else None
    flood_checkbox = test.checkbox[0]
    flood_checkbox.check().run()

    assert not test.exception
    flood = set(test.dataframe[0].value["Flood"])
    assert "In zone (both maps)" not in flood


def test_sorting_by_rent_reorders_the_table(demo_root: Path):
    test = run_page(LISTINGS)
    # AppTest applies the widget's format_func to this value, so it takes the raw key.
    widget(test, "selectbox", "Sort by").select("rent").run()
    assert not test.exception

    rents = [int(v.replace("$", "").replace(",", "")) for v in test.dataframe[0].value["Rent"]]
    assert rents == sorted(rents, reverse=True)


def test_the_detail_view_shows_the_four_panels(demo_root: Path):
    test = run_page(LISTINGS)
    assert len(test.tabs) >= 4
    labels = [tab.label for tab in test.tabs][:4]
    assert labels == ["Building", "Environment", "Commute", "Comparison"]


def test_the_detail_view_names_the_rent_stabilization_wording(demo_root: Path):
    """# SPEC: "Building has registered rent-stabilized units"."""
    test = run_page(LISTINGS)
    # The first listing in the default order is the stabilized one.
    assert "rent-stabilized units" in all_text(test)


def test_a_listing_with_no_comparison_says_why(demo_root: Path):
    test = run_page(LISTINGS)
    picker = widget(test, "selectbox", "Listing")
    labels = [o for o in picker.options if "3,250" in o]
    assert labels, f"the studio should be selectable; options were {picker.options}"
    picker.select(labels[0]).run()
    assert not test.exception
    assert "studio" in all_text(test).lower()


# ---------- map ----------


def test_the_map_draws_a_layer(demo_root: Path):
    test = run_page(MAP)
    assert not test.exception
    assert "Dot size follows the rent" in all_text(test)


def test_the_map_legend_counts_the_bands(demo_root: Path):
    text = all_text(run_page(MAP))
    assert "below the area" in text
    assert "No comparison" in text


def test_the_map_handles_filtering_everything_out(demo_root: Path):
    test = run_page(MAP)
    test.checkbox[0].check().run()   # hide flood zones
    test.checkbox[1].check().run()   # only flood zones -- so nothing is left
    assert not test.exception
    assert "No listings to map" in all_text(test)


# ---------- settings ----------


def test_settings_lists_the_destinations(demo_root: Path):
    text = all_text(run_page(SETTINGS))
    assert "Work" in text
    assert "Gym" in text
    assert "350 Fifth Ave" in text


def test_settings_refuses_an_empty_form(demo_root: Path):
    """Two destinations exist and the limit is three, so the form is shown."""
    test = run_page(SETTINGS)
    test.button[len(test.button) - 1].click().run()
    assert not test.exception
    assert "Both a name and an address are needed." in all_text(test)


def test_removing_a_destination_works(demo_root: Path):
    test = run_page(SETTINGS)
    test.button[0].click().run()
    assert not test.exception

    text = all_text(test)
    assert "Removed Work." in text, "the confirmation has to survive the rerun"
    assert "Gym" in text, "only the one was removed"
    assert "350 Fifth Ave" not in text, "Work is gone"


def test_settings_shows_the_badge_thresholds(demo_root: Path):
    test = run_page(SETTINGS)
    assert "Display thresholds" in all_text(test)
    assert any("near" in str(df.value.columns).lower() for df in test.dataframe)


def test_settings_explains_the_empty_case(empty_root: Path):
    assert "No destinations yet" in all_text(run_page(SETTINGS))


# ---------- admin ----------


def test_admin_is_open_when_no_passcode_is_set(demo_root: Path):
    test = run_page(ADMIN)
    assert "ADMIN_PASSCODE` is not set" in all_text(test)
    assert len(test.tabs) >= 8, "a tab per registered job"


def test_admin_asks_for_the_passcode_when_one_is_set(demo_root: Path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSCODE", "let-me-in")
    test = run_page(ADMIN)
    assert "Enter the admin passcode" in all_text(test)
    assert not test.dataframe, "nothing is shown before unlocking"


def test_the_wrong_passcode_is_rejected(demo_root: Path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSCODE", "let-me-in")
    test = run_page(ADMIN)
    test.text_input[0].input("wrong").run()
    assert "does not match" in all_text(test)


def test_the_right_passcode_unlocks_the_page(demo_root: Path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSCODE", "let-me-in")
    test = run_page(ADMIN)
    test.text_input[0].input("let-me-in").run()
    assert not test.exception
    assert len(test.tabs) >= 8


def test_admin_builds_a_form_from_each_jobs_schema(demo_root: Path):
    test = run_page(ADMIN)
    labels = [tab.label for tab in test.tabs]
    assert "Run now" in labels
    assert "Re-scan listings" in labels
    assert "Export a CSV" in labels
    # The rescan job has boolean params, so it must have rendered checkboxes.
    assert len(test.checkbox) >= 4


def test_queueing_a_job_does_not_run_it(demo_root: Path):
    from rentsearch import api

    test = run_page(ADMIN)
    run_now = next(b for b in test.button if b.label == "Run")
    run_now.click().run()

    assert not test.exception
    assert "Queued" in all_text(test)
    queued = [j for j in api.list_jobs() if j.status == "queued"]
    assert queued, "the worker runs it, not the page"


def test_a_destructive_job_asks_for_typed_confirmation(demo_root: Path):
    """# SPEC: "jobs marked destructive ask for typed confirmation"."""
    test = run_page(ADMIN)
    text = all_text(test)
    assert "This changes data. Type" in text
    assert "clear_cache" in text


def test_admin_lists_the_datasets_and_what_is_missing(demo_root: Path):
    test = run_page(ADMIN)
    text = all_text(test)
    assert "datasets have not been built" in text
    files = [df.value for df in test.dataframe if "File" in getattr(df.value, "columns", [])]
    assert files and len(files[0]) == 6


def test_admin_serves_every_export(demo_root: Path):
    test = run_page(ADMIN)
    labels = {b.label.split(" (")[0] for b in test.download_button}
    assert {
        "listings", "violations", "places", "commutes", "runs", "llm_costs", "aliases"
    } <= labels


def test_admin_shows_the_job_history_and_a_log(demo_root: Path):
    test = run_page(ADMIN)
    assert "Job history" in all_text(test)

    # It defaults to the newest job; pick the pipeline run to see a fuller log.
    picker = widget(test, "selectbox", "Show the log for")
    run_now = next(o for o in picker.options if "run_now" in o)
    picker.select(run_now).run()

    assert not test.exception
    assert "starting the pipeline" in all_text(test)


def test_admin_explains_the_manual_heatmap_capture(demo_root: Path):
    """The fallback for when capture_westegg cannot find the data."""
    assert "Est. rent at cursor" in all_text(run_page(ADMIN))
