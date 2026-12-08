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

# app.py is the router: it opens on Home, which links to the rest.
MAP = PAGES / "map_view.py"
LISTINGS = PAGES / "list_view.py"
SETTINGS = PAGES / "settings.py"
HOME = PAGES / "home.py"
ADMIN = PAGES / "admin.py"
EVERY_PAGE = [APP, MAP, LISTINGS, SETTINGS, HOME, ADMIN]


# ---------- helpers ----------


def app_test(script: Path, timeout: float = 60.0):
    """A page, built but not yet run -- so session_state can be set first."""
    from streamlit.testing.v1 import AppTest

    return AppTest.from_file(str(script), default_timeout=timeout)


def run_page(script: Path, timeout: float = 60.0):
    """Render one page. streamlit is imported lazily: it is slow to load."""
    test = app_test(script, timeout)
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


# ---------- navigation ----------


def page_links(test) -> list[tuple[str, str]]:
    """(label, url path) of every page link on the page."""
    return [(link.proto.label, link.proto.page) for link in test.get("page_link")]


def logo(test) -> str:
    """The RentSearch logo's markup: there is exactly one, at the top of every page."""
    logos = [m.value for m in test.markdown if "rs-brand" in m.value and "<svg" in m.value]
    assert len(logos) == 1, f"expected one logo, found {len(logos)}"
    return logos[0]


def test_the_dashboard_opens_on_home(demo_root: Path):
    test = run_page(APP)
    assert not test.exception
    assert [s.value for s in test.subheader][:2] == ["Explore", "Customize"]


def test_home_shows_the_logo_but_does_not_link_it(demo_root: Path):
    assert "href" not in logo(run_page(HOME)), "Home is where the logo would go"


@pytest.mark.parametrize("script", [SETTINGS, ADMIN], ids=lambda p: p.stem)
def test_settings_and_admin_have_the_logo_linking_home(demo_root: Path, script: Path):
    """The sidebar menu is hidden, so the logo is the way home."""
    test = run_page(script)
    assert 'href="/"' in logo(test)
    assert not page_links(test), "no other way home is needed"


@pytest.mark.parametrize("script", [MAP, LISTINGS], ids=lambda p: p.stem)
def test_the_two_views_carry_the_logo_in_the_sidebar(demo_root: Path, script: Path):
    """Logo in the sidebar's top-left corner, so Filters and the title start level."""
    test = run_page(script)
    words = [m.value for m in test.sidebar.markdown if "rs-sidebar-word" in m.value]
    assert len(words) == 1 and 'href="/"' in words[0], "the wordmark links home"
    sidebar_text = [m.value for m in test.sidebar.markdown] + [h.value for h in test.sidebar.header]
    assert sidebar_text.index(words[0]) == 0, "the logo comes first in the sidebar"
    assert not [m for m in test.main.markdown if "rs-brand" in m.value and "<svg" in m.value]


def test_home_is_ordered_explore_customize_best_worst_tool_update(demo_root: Path):
    headings = [s.value for s in run_page(HOME).subheader]
    assert headings == ["Explore", "Customize", "Best value", "Worst value", "Tool Update"]


def test_home_has_a_tile_for_every_other_page(demo_root: Path):
    test = run_page(HOME)
    assert page_links(test) == [
        ("Map View", "map_view"), ("List View", "list_view"),
        ("Settings", "settings"), ("Admin", "admin"),
    ]
    icons = [link.proto.icon for link in test.get("page_link")]
    assert all(icon.startswith(":material/") for icon in icons), "vector icons, not emoji"


def test_home_links_even_before_the_first_run(empty_root: Path):
    """With nothing to explore yet, Customize is how to get started."""
    labels = [label for label, _ in page_links(run_page(HOME))]
    assert {"Settings", "Admin"} <= set(labels)


def test_best_and_worst_value_show_photo_cards_linking_to_the_listing(demo_root: Path):
    from rentsearch import api

    rows = api.list_listings()
    best = min((r for r in rows if r.diff_pct is not None), key=lambda r: r.diff_pct)
    worst = max((r for r in rows if r.diff_pct is not None), key=lambda r: r.diff_pct)
    test = run_page(HOME)
    markup = "\n".join(m.value for m in test.markdown)
    for row in (best, worst):
        assert row.photo_url in markup, "the cover photo from the alert"
        assert f"]({row.listing_url})" in markup, "the address links to the listing"


def test_value_cards_use_the_same_cut_offs_as_the_map(demo_root: Path):
    from rentsearch_dashboard import home

    assert (home.BEST_MAX_PCT, home.WORST_MIN_PCT) == (-10.0, 15.0)


def test_the_logo_is_the_brand_file_and_follows_the_theme(demo_root: Path):
    markup = logo(run_page(HOME))
    assert 'fill="#C01F7B"' in markup, "the magenta mark and 'Search'"
    assert 'fill="currentColor"' in markup, "'Rent' takes the text colour, light or dark"
    assert "<metadata>" not in markup, "provenance stays in the file, not every page"


@pytest.mark.parametrize("script", EVERY_PAGE, ids=lambda p: p.stem)
def test_every_page_offers_light_and_dark(demo_root: Path, script: Path):
    test = run_page(script)
    toggle = next(g for g in test.button_group if g.label == "Theme")
    assert len(toggle.options) == 2
    assert toggle.value == "light", "light until the browser says otherwise"
    assert not test.get("html"), "no theme switch unless asked for"


def test_choosing_dark_switches_every_page_and_reloads(demo_root: Path):
    test = run_page(HOME)
    next(g for g in test.button_group if g.label == "Theme").set_value("dark").run()
    assert not test.exception
    script = test.get("html")[0].proto.body
    for path in ("/", "/map_view", "/list_view", "/settings", "/admin"):
        assert f"stActiveTheme-{path}-v2" in script, path
    assert r'"\"Dark\""' in script, "Streamlit stores the choice as a JSON string"
    assert "location.reload()" in script


@pytest.mark.parametrize("script", [MAP, LISTINGS], ids=lambda p: p.stem)
def test_the_two_views_leave_the_run_summary_to_home(demo_root: Path, script: Path):
    assert "Last run" not in all_text(run_page(script))


@pytest.mark.parametrize("script", EVERY_PAGE, ids=lambda p: p.stem)
def test_every_page_pins_its_header(demo_root: Path, script: Path):
    """The title (and logo, where it is in the page) stays put as the page scrolls."""
    from rentsearch_dashboard import brand

    test = run_page(script)
    styles = " ".join(m.value for m in test.markdown if "<style>" in m.value)
    assert f".st-key-{brand.STICKY_KEY}" in styles and "position:sticky" in styles


@pytest.mark.parametrize("script", [MAP, LISTINGS, SETTINGS], ids=lambda p: p.stem)
def test_no_coloured_dots_anywhere(demo_root: Path, script: Path):
    """Flags and near/ok/far are words now, including in the detail view."""
    from rentsearch import api
    from rentsearch_dashboard.map_view import SELECTED_KEY

    test = app_test(script)
    test.session_state[SELECTED_KEY] = api.list_listings()[0].listing_id
    test.run()
    text = all_text(test) + " ".join(
        str(v) for df in test.dataframe for v in [*df.value.columns, *df.value.to_numpy().ravel()]
    )
    for dot in ("🟢", "🟡", "🟠", "🔴"):
        assert dot not in text, dot


def test_the_detail_groups_flags_under_words(demo_root: Path):
    test = run_page(LISTINGS)
    picker = widget(test, "selectbox", "Listing")
    picker.select(next(o for o in picker.options if "Imlay" in o)).run()
    flags = next(m.value for m in test.markdown if m.value.startswith("**Serious**"))
    assert "- In a flood zone" in flags
    assert any(m.value.startswith("**Worth checking**") for m in test.markdown)


def test_the_two_views_carry_their_new_names(demo_root: Path):
    assert [t.value for t in run_page(MAP).title] == ["Map View"]
    assert [t.value for t in run_page(LISTINGS).title] == ["List View"]


# ---------- home ----------


def test_tool_update_summarises_the_last_run(demo_root: Path):
    test = run_page(HOME)
    labels = {m.label for m in test.metric}
    assert {"Last run", "Listings gathered", "Scanned", "Claude cost"} <= labels
    assert any(m.label == "Listings gathered" and m.value == "8" for m in test.metric)


def test_home_tells_you_what_to_do_when_there_is_nothing(empty_root: Path):
    text = all_text(run_page(HOME))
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


def test_the_table_has_no_coloured_dots(demo_root: Path):
    table = run_page(LISTINGS).dataframe[0].value
    cells = " ".join(str(v) for v in table.to_numpy().ravel()) + " ".join(table.columns)
    for dot in ("🟢", "🟡", "🟠", "🔴"):
        assert dot not in cells, dot
    assert "" not in table.columns, "the unnamed flag column is gone"


def test_the_flag_column_follows_the_destinations_and_reads_in_words(demo_root: Path):
    table = run_page(LISTINGS).dataframe[0].value
    columns = list(table.columns)
    assert columns.index("Flag") == columns.index("Gym") + 1
    flags = " ".join(table["Flag"])
    assert "2 open class C (immediately hazardous) violations" in flags
    # Serious first: the flood zone leads the listing that has one.
    imlay = next(f for f in table["Flag"] if "class C" in f)
    assert imlay.startswith("In a flood zone")


def test_time_cells_are_shaded_near_ok_far(demo_root: Path):
    from rentsearch_dashboard import brand

    test = run_page(LISTINGS)
    # Styler CSS travels inside the element's serialized data.
    payload = test.dataframe[0].proto.SerializeToString().decode("utf-8", "ignore").lower()
    for fill, _text in brand.HEAT["light"].values():
        assert fill.lower() in payload, fill
    assert "Near" in " ".join(m.value for m in test.markdown), "with a legend"


def test_each_address_links_to_its_posting(demo_root: Path):
    from rentsearch import api
    from rentsearch_dashboard.listings import ADDRESS_MARK

    urls = {r.listing_url for r in api.list_listings()}
    for cell in run_page(LISTINGS).dataframe[0].value["Address"]:
        url, _, address = cell.partition(ADDRESS_MARK)
        assert url in urls, "the link is the posting itself"
        assert address and "http" not in address, "the address is what the cell shows"


def test_the_list_detail_shows_the_cover_photo_beside_the_facts(demo_root: Path):
    from rentsearch import api

    test = run_page(LISTINGS)
    first = api.list_listings()[0]
    assert first.photo_url, "the demo's first listing has a photo"
    photos = [m.value for m in test.markdown if "<img" in m.value]
    assert photos and first.photo_url in photos[0]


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


def test_the_map_invites_a_click(demo_root: Path):
    text = all_text(run_page(MAP))
    assert "Click an apartment" in text


def test_the_map_explains_its_colours_when_nothing_is_selected(demo_root: Path):
    text = all_text(run_page(MAP))
    assert "below the area" in text
    assert "No comparison" in text


def test_the_map_shows_the_headline_counts(demo_root: Path):
    test = run_page(MAP)
    labels = {m.label for m in test.metric}
    assert {"Listings", "Below the area", "With a red flag", "Destinations"} <= labels


def test_selecting_a_listing_draws_its_surroundings(demo_root: Path):
    """What a click does, driven through the state a click sets."""
    from rentsearch import api
    from rentsearch_dashboard.map_view import SELECTED_KEY

    listing_id = api.list_listings()[0].listing_id
    test = app_test(MAP)
    test.session_state[SELECTED_KEY] = listing_id
    test.run()

    assert not test.exception
    text = all_text(test)
    assert "Around the selected apartment" in text
    # The legend names every category, by its emoji.
    for label in ("Grocery", "Subway", "Coffee", "Deli", "Park", "Library"):
        assert label in text, label
    # And the full research for that listing is open underneath.
    assert [tab.label for tab in test.tabs][:4] == [
        "Building", "Environment", "Commute", "Comparison"
    ]


def test_every_map_tooltip_field_exists_on_every_layer(demo_root: Path):
    """The tooltip template is shared by all layers, and Streamlit prints a `{field}` the
    hovered object lacks as literal braces -- so a pin must carry every field the template
    names, and must not borrow the apartment's wording."""
    import re

    from rentsearch import api
    from rentsearch_dashboard import map_view

    rows = api.list_listings()
    listing_map = api.listing_map(rows[0].listing_id)
    apartments = map_view._apartment_points(rows, rows[0].listing_id)
    pins = map_view._pin_points(listing_map)
    assert pins, "the demo listing should have places around it"

    deck = map_view._deck(apartments, pins, (40.7, -74.0), 14.0)
    fields = set(re.findall(r"{(\w+)}", deck._tooltip["html"]))
    for point in apartments + pins:
        assert fields <= point.keys(), fields - point.keys()

    pin_text = " ".join(pin[key] for pin in pins for key in map_view.TOOLTIP_KEYS)
    assert "vs. area" not in pin_text
    assert "Flood:" not in pin_text
    subway = next(p for p in pins if p["glyph"] == "🚇")
    assert subway["tip_sub"] == "Subway"


def test_the_selected_apartment_is_the_logo_blue(demo_root: Path):
    from rentsearch import api
    from rentsearch_dashboard import map_view

    rows = api.list_listings()
    points = map_view._apartment_points(rows, rows[0].listing_id)
    selected = next(p for p in points if p["listing_id"] == rows[0].listing_id)
    assert selected["colour"] == [44, 74, 204, 255], "#2C4ACC, the address-link colour"


def test_places_are_emoji_pictures_not_coloured_dots(demo_root: Path):
    """Each place is its emoji drawn as a picture. A TextLayer would stencil a colour
    emoji into a flat blob, which is what showed as plain circles."""
    from urllib.parse import unquote

    from rentsearch import api
    from rentsearch_dashboard import components as ui
    from rentsearch_dashboard import map_view

    rows = api.list_listings()
    pins = map_view._pin_points(api.listing_map(rows[0].listing_id))
    deck = map_view._deck(map_view._apartment_points(rows, rows[0].listing_id), pins,
                          (40.7, -74.0), 14.0)
    layer_types = {layer.id: layer.type for layer in deck.layers}
    assert layer_types.get("place_pins") == "IconLayer"
    assert "TextLayer" not in layer_types.values()
    for pin in pins:
        assert pin["glyph"] in ui.CATEGORY_GLYPH.values()
        url = pin["icon"]["url"]
        assert url.startswith("data:image/svg+xml") and pin["glyph"] in unquote(url)


def test_the_map_legend_uses_the_emoji_and_the_blue_dot(demo_root: Path):
    from rentsearch import api
    from rentsearch_dashboard.map_view import SELECTED_KEY

    test = app_test(MAP)
    test.session_state[SELECTED_KEY] = api.list_listings()[0].listing_id
    test.run()
    legend = next(m.value for m in test.markdown if "This apartment" in m.value)
    assert "rgb(44,74,204)" in legend
    assert "🛒" in legend and "🚇" in legend


def test_tooltip_values_are_plain_text():
    """Streamlit HTML-escapes each value itself; escaping here too would show "&amp;"."""
    from rentsearch_dashboard.map_view import _tooltip

    assert _tooltip("Smith & Co <Deli>")["tip_title"] == "Smith & Co <Deli>"


def test_an_apartment_tooltip_leads_with_its_cover_photo(demo_root: Path):
    from rentsearch import api
    from rentsearch_dashboard import map_view

    rows = api.list_listings()
    points = {p["listing_id"]: p for p in map_view._apartment_points(rows, None)}
    with_photo = next(r for r in rows if r.photo_url)
    without = next(r for r in rows if not r.photo_url)

    assert points[with_photo.listing_id]["tip_photo"] == with_photo.photo_url
    assert points[with_photo.listing_id]["tip_img"] == "block"
    # No photo in the alert: the same shape, with the slot saying so.
    assert points[without.listing_id]["tip_photo_box"] == "block"
    assert points[without.listing_id]["tip_img"] == "none"

    # The photo comes first in the template: the top of the tooltip.
    html = map_view.TOOLTIP_HTML
    assert html.index("{tip_photo}") < html.index("{tip_title}")


def test_a_place_pin_has_no_photo_slot(demo_root: Path):
    from rentsearch import api
    from rentsearch_dashboard import map_view

    pins = map_view._pin_points(api.listing_map(api.list_listings()[0].listing_id))
    assert all(p["tip_photo_box"] == "none" and p["tip_img"] == "none" for p in pins)


def _side_by_side(test):
    """The (map, detail) column pair, or None."""
    columns = list(test.columns)
    for left, right in zip(columns, columns[1:]):
        if (round(left.weight, 2), round(right.weight, 2)) == (0.6, 0.4):
            return left, right
    return None


def test_a_selection_puts_the_detail_beside_the_map(demo_root: Path):
    from rentsearch import api
    from rentsearch_dashboard.map_view import SELECTED_KEY

    test = app_test(MAP)
    test.session_state[SELECTED_KEY] = api.list_listings()[0].listing_id
    test.run()

    pair = _side_by_side(test)
    assert pair is not None, "the map and the detail should share a row"
    left, right = pair
    assert left.get("deck_gl_json_chart"), "the map is on the left"
    assert any(tab.label == "Building" for tab in right.tabs), "the research on the right"


def test_nothing_selected_keeps_the_map_full_width(demo_root: Path):
    assert _side_by_side(run_page(MAP)) is None


def test_the_listing_link_is_the_title_and_a_button(demo_root: Path):
    from rentsearch import api
    from rentsearch_dashboard.map_view import SELECTED_KEY

    row = api.list_listings()[0]
    test = app_test(MAP)
    test.session_state[SELECTED_KEY] = row.listing_id
    test.run()

    titles = [m.value for m in test.markdown if m.value.startswith("### [")]
    assert titles and titles[0].endswith(f"]({row.listing_url})"), "the address is the link"
    buttons = test.get("link_button")
    assert [b.proto.url for b in buttons] == [row.listing_url]
    assert buttons[0].proto.type == "primary", "prominent, not a footnote"


def test_the_side_panel_leads_with_the_cover_photo(demo_root: Path):
    from rentsearch import api
    from rentsearch_dashboard.map_view import SELECTED_KEY

    row = next(r for r in api.list_listings() if r.photo_url)
    test = app_test(MAP)
    test.session_state[SELECTED_KEY] = row.listing_id
    test.run()

    _left, right = _side_by_side(test)
    covers = [m.value for m in right.markdown if "<img" in m.value]
    assert covers and row.photo_url in covers[0]
    assert "Pros" not in all_text(test), "pros and cons are hidden for now"


def test_a_listing_without_a_photo_has_no_empty_frame(demo_root: Path):
    from rentsearch import api
    from rentsearch_dashboard.map_view import SELECTED_KEY

    row = next(r for r in api.list_listings() if not r.photo_url)
    test = app_test(MAP)
    test.session_state[SELECTED_KEY] = row.listing_id
    test.run()

    assert not test.exception
    assert not [m for m in test.markdown if "<img" in m.value]


def test_a_selected_listing_can_be_cleared(demo_root: Path):
    from rentsearch import api
    from rentsearch_dashboard.map_view import MAP_GENERATION_KEY, SELECTED_KEY

    test = app_test(MAP)
    test.session_state[SELECTED_KEY] = api.list_listings()[0].listing_id
    test.run()

    clear = next(b for b in test.button if b.label == "Clear selection")
    clear.click().run()
    assert not test.exception
    assert test.session_state[SELECTED_KEY] is None
    assert "Click an apartment" in all_text(test)
    # The map widget remembers its last click; without a fresh key that stale click
    # re-selects the apartment on the very next rerun (AppTest cannot click a deck).
    assert test.session_state[MAP_GENERATION_KEY] == 1


def test_a_selection_the_filters_exclude_is_dropped(demo_root: Path):
    """Otherwise the detail panel shows a listing that is no longer on the map."""
    from rentsearch import api
    from rentsearch_dashboard.map_view import SELECTED_KEY

    # The studio, then filter to 2-bed only.
    studio = next(r for r in api.list_listings() if r.beds == 0)
    test = app_test(MAP)
    test.session_state[SELECTED_KEY] = studio.listing_id
    test.run()
    widget(test, "multiselect", "Bedrooms").select(2.0).run()

    assert not test.exception
    assert test.session_state[SELECTED_KEY] is None


def test_the_map_handles_filtering_everything_out(demo_root: Path):
    test = run_page(MAP)
    widget(test, "checkbox", "Rent-stabilized buildings only").check().run()
    widget(test, "multiselect", "Neighborhood").select("Financial District").run()
    assert not test.exception
    assert "No listings match these filters" in all_text(test)


# ---------- settings ----------


def test_settings_lists_the_destinations(demo_root: Path):
    text = all_text(run_page(SETTINGS))
    assert "Work" in text
    assert "Gym" in text
    assert "350 Fifth Ave" in text


def test_settings_refuses_an_empty_form(demo_root: Path):
    """Two destinations exist and the limit is three, so the form is shown."""
    test = run_page(SETTINGS)
    next(b for b in test.button if b.label == "Save").click().run()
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
