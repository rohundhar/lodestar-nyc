"""Alert parsing: HTML flattening, row validation, and the Claude call.

# NOTE: the spec's pass bar calls for at least 3 real .eml files per known site plus 2
# from other senders, with personal details removed. Those need real mail in the inbox,
# so the fixtures here are representative of each site's structure (search results next
# to ads and a "you might also like" block) rather than captured from it. Replace them
# with real .eml captures once the inbox has them -- that is also how the spec expects
# email-format drift to be caught.
"""

from __future__ import annotations

import logging
from datetime import date, datetime

import pytest

from rentsearch import llm
from rentsearch.ingest.parse_alert import (
    MAX_CHARS,
    AlertDraft,
    ListingDraft,
    alert_text,
    html_to_text,
    parse_alert,
    to_listing,
)
from rentsearch.models import NYC_TZ, RawAlert
from tests.conftest import sample_source

STREETEASY_HTML = """
<html><head><style>.ad { color: red }</style></head><body>
  <h1>3 new listings match "Upper West Side 1BR"</h1>
  <table>
    <tr><td><a href="https://streeteasy.com/building/305-w-98/4b">305 W 98th St #4B</a></td>
        <td>$3,400/mo</td><td>1 bed, 1 bath</td></tr>
    <tr><td><a href="https://streeteasy.com/building/120-w-97/12c">120 W 97th St #12C</a></td>
        <td>$4,100/mo</td><td>2 beds, 1 bath</td></tr>
  </table>
  <div class="ad"><a href="https://ad.example.com/mortgage">Get pre-approved today!</a></div>
  <h2>You might also like</h2>
  <table><tr><td><a href="https://streeteasy.com/building/1-wall/30a">1 Wall St #30A</a></td>
    <td>$9,500/mo</td></tr></table>
</body></html>
"""


def raw_alert(html: str = STREETEASY_HTML, text: str | None = None, **over) -> RawAlert:
    base = dict(
        message_id="<a@streeteasy.com>",
        source=sample_source(),
        fetched_from="inbox",
        received_at=datetime(2026, 12, 1, 6, 0, tzinfo=NYC_TZ),
        subject='3 new listings match "Upper West Side 1BR"',
        html=html,
        text=text,
    )
    return RawAlert(**(base | over))


# ---------- HTML to text ----------


def test_each_links_url_is_kept_inline():
    text = html_to_text('<a href="https://streeteasy.com/x">305 W 98th St #4B</a>')
    assert text == "305 W 98th St #4B (https://streeteasy.com/x)"


def test_script_and_style_blocks_are_dropped():
    text = html_to_text(
        "<style>.a{color:red}</style><script>var x=1;</script><p>Real content</p>"
    )
    assert "color" not in text and "var x" not in text
    assert "Real content" in text


def test_entities_are_unescaped():
    assert "—" in html_to_text("<p>305 W 98th St &mdash; $3,400</p>")
    assert "&" in html_to_text("<p>Smith &amp; Co</p>")


def test_block_tags_become_line_breaks():
    text = html_to_text("<p>One</p><p>Two</p><br>Three")
    assert text.splitlines() == ["One", "Two", "Three"]


def test_a_link_with_no_label_keeps_its_url():
    assert "https://x.test/l" in html_to_text('<a href="https://x.test/l"><img src="i"></a>')


def test_whitespace_is_collapsed_without_losing_structure():
    text = html_to_text("<p>A    lot     of   space</p>\n\n\n<p>Next</p>")
    assert text == "A lot of space\nNext"


def test_the_full_alert_text_includes_the_subject_and_every_listing():
    text = alert_text(raw_alert())
    assert text.startswith("Subject: 3 new listings")
    assert "305 W 98th St #4B (https://streeteasy.com/building/305-w-98/4b)" in text
    assert "You might also like" in text, "the model must see it in order to skip it"


def test_text_is_used_when_there_is_no_html():
    assert "plain body" in alert_text(raw_alert(html=None, text="plain body"))


def test_input_is_truncated_to_the_parser_budget():
    text = alert_text(raw_alert(html="<p>" + "x" * 50_000 + "</p>"))
    assert len(text) == MAX_CHARS


# ---------- photos ----------

PHOTO = "https://photos.zillowstatic.com/fp/38695eded80753f684d0304b8f1290f7-sc_576_384.png"


def test_images_are_dropped_unless_photos_are_wanted():
    assert html_to_text(f'<p>Home</p><img src="{PHOTO}" width="320">') == "Home"


def test_a_listing_photo_becomes_a_numbered_marker():
    photos: list[str] = []
    text = html_to_text(
        f'<a href="https://streeteasy.com/x"><img src="{PHOTO}" width="320"></a>'
        "<p>79 Quay St #W608 $6,500</p>",
        photos,
    )
    assert photos == [PHOTO]
    assert text.startswith("[photo 1] (https://streeteasy.com/x)"), "tied to its link"
    assert PHOTO not in text, "Claude answers with the number, never the URL"


def test_a_photo_keeps_its_alt_text_and_its_entities_are_decoded():
    photos: list[str] = []
    text = html_to_text(
        '<img alt="A House in West Midwood" src="https://x.test/hero?key=1&amp;id=2">', photos
    )
    assert photos == ["https://x.test/hero?key=1&id=2"]
    assert "[photo 1: A House in West Midwood]" in text


@pytest.mark.parametrize(
    "tag",
    [
        '<img src="https://t.test/open.gif" width="1" height="1">',      # tracking pixel
        '<img src="https://cdn.test/bed.png" width="18" height="12">',   # an icon
        '<img src="https://cdn.test/x.png" height="40">',                # an app badge
        '<img src="https://ads.test/stripe?cs_email=me@example.com">',  # per-recipient ad
        '<img src="https://ads.test/stripe?u=me%40example.com">',
        '<img src="cid:logo@inline">',                                   # not a web URL
        # Compass's logo: no size attributes, only a CSS cap.
        '<img src="https://www.compass.com/ucfe-assets/compass_light.png" alt="Compass"'
        ' style="max-width:224px; max-height:80px; display:block">',
        '<img src="https://cdn.test/badge.png" style="height:40px">',
        '<img src="https://library.iterable.com/1555/abc-Logo_1.png" width="142">',
        '<img src="https://media.test/491e5b05.png" alt="logo" width="238">',
        "<img>",
    ],
)
def test_things_that_are_never_listing_photos_are_skipped(tag: str):
    photos: list[str] = []
    html_to_text(tag, photos)
    assert photos == []


def test_a_listing_photo_with_a_css_size_is_kept():
    """Compass sizes its real listing photo in CSS too -- and well above the cut-off."""
    photos: list[str] = []
    html_to_text(
        '<img class="listingComponentV2-thumbnail" src="https://www.compass.com/m/0/x/640x480.jpg"'
        ' style="display:block; width:345px; min-width:99%; min-height:269px">',
        photos,
    )
    assert photos == ["https://www.compass.com/m/0/x/640x480.jpg"]


def test_the_same_photo_twice_keeps_one_number():
    photos: list[str] = []
    text = html_to_text(f'<img src="{PHOTO}"><img src="{PHOTO}">', photos)
    assert photos == [PHOTO]
    assert text.count("[photo 1]") == 2


def test_photo_ref_resolves_to_the_url_the_email_had():
    draft = ListingDraft(street_address="79 Quay St", rent_usd=6500, beds=2, photo_ref=2)
    listing = to_listing(draft, photos=["https://x.test/logo.png", PHOTO])
    assert str(listing.photo_url) == PHOTO


@pytest.mark.parametrize("ref", [None, 0, 3, -1])
def test_a_photo_number_the_email_never_had_is_no_photo(ref):
    draft = ListingDraft(street_address="79 Quay St", rent_usd=6500, beds=2, photo_ref=ref)
    listing = to_listing(draft, photos=["https://x.test/a.png", PHOTO])
    assert listing is not None, "a bad photo never costs the listing"
    assert listing.photo_url is None


async def test_the_parser_attaches_each_listings_photo(fake_llm: llm.FakeLLM):
    html = (
        '<img src="https://cdn.test/promo.jpg" alt="Spring moving sale" width="300">'
        f'<a href="https://streeteasy.com/x"><img src="{PHOTO}" width="320"></a>'
        "<p>79 Quay St #W608 $6,500 2 beds</p>"
    )
    seen: list[str] = []

    def answer(user: str) -> AlertDraft:
        seen.append(user)
        return AlertDraft(listings=[ListingDraft(
            street_address="79 Quay St", unit="W608", rent_usd=6500, beds=2, photo_ref=2
        )])

    fake_llm.put("parse_alert", "default", answer)
    parsed = await parse_alert(raw_alert(html=html))
    assert str(parsed.listings[0].photo_url) == PHOTO
    assert "[photo 2]" in seen[0]


# ---------- row validation ----------


def test_a_valid_row_becomes_a_parsed_listing():
    listing = to_listing(
        ListingDraft(
            listing_url="https://streeteasy.com/x",
            street_address="  305 W 98th St ",
            unit=" 4B ",
            rent_usd=3400,
            beds=1,
            baths=1,
            available_on="2027-01-15",
        )
    )
    assert listing.street_address == "305 W 98th St"
    assert listing.unit == "4B"
    assert listing.available_on == date(2027, 1, 15)


@pytest.mark.parametrize(
    "draft,missing",
    [
        (ListingDraft(rent_usd=3400, beds=1), "address"),
        (ListingDraft(street_address="305 W 98th St", beds=1), "rent"),
        (ListingDraft(street_address="305 W 98th St", rent_usd=3400), "beds"),
        (ListingDraft(street_address="   ", rent_usd=3400, beds=1), "address"),
    ],
)
def test_incomplete_rows_are_dropped_and_logged(draft, missing, caplog):
    with caplog.at_level(logging.WARNING):
        assert to_listing(draft, context="test") is None
    assert missing in caplog.text


def test_a_studio_is_kept_because_zero_beds_is_a_real_value():
    listing = to_listing(ListingDraft(street_address="1 Wall St", rent_usd=3000, beds=0))
    assert listing is not None and listing.beds == 0


def test_a_zero_rent_is_dropped():
    assert to_listing(ListingDraft(street_address="1 Wall St", rent_usd=0, beds=1)) is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2027-01-15", date(2027, 1, 15)),
        ("01/15/2027", date(2027, 1, 15)),
        ("January 15, 2027", date(2027, 1, 15)),
        ("Jan 15, 2027", date(2027, 1, 15)),
        ("immediately", None),
        (None, None),
    ],
)
def test_available_on_accepts_the_formats_sites_actually_use(raw, expected):
    listing = to_listing(
        ListingDraft(street_address="1 Wall St", rent_usd=3000, beds=1, available_on=raw)
    )
    assert listing.available_on == expected


@pytest.mark.parametrize("url", ["not-a-url", "javascript:alert(1)", "", None])
def test_a_non_http_url_is_discarded_rather_than_stored(url):
    listing = to_listing(
        ListingDraft(street_address="1 Wall St", rent_usd=3000, beds=1, listing_url=url)
    )
    assert listing.listing_url is None


# ---------- the Claude call ----------


async def test_every_listing_in_the_email_is_returned(fake_llm: llm.FakeLLM):
    fake_llm.put(
        "parse_alert",
        "default",
        AlertDraft(
            listings=[
                ListingDraft(
                    listing_url="https://streeteasy.com/building/305-w-98/4b",
                    street_address="305 W 98th St", unit="4B", rent_usd=3400, beds=1, baths=1,
                ),
                ListingDraft(
                    listing_url="https://streeteasy.com/building/120-w-97/12c",
                    street_address="120 W 97th St", unit="12C", rent_usd=4100, beds=2, baths=1,
                ),
            ]
        ),
    )
    parsed = await parse_alert(raw_alert())
    assert [(l.street_address, l.unit, l.rent_usd, l.beds) for l in parsed.listings] == [
        ("305 W 98th St", "4B", 3400, 1.0),
        ("120 W 97th St", "12C", 4100, 2.0),
    ]


async def test_a_non_alert_email_returns_no_listings(fake_llm: llm.FakeLLM):
    fake_llm.put("parse_alert", "default", AlertDraft(listings=[]))
    parsed = await parse_alert(raw_alert(html="<p>Your receipt from the laundromat</p>"))
    assert parsed.listings == []


async def test_a_bad_row_does_not_lose_the_good_rows_beside_it(fake_llm: llm.FakeLLM, caplog):
    """# SPEC: with ParsedAlert as the output type, this email would raise and be lost."""
    fake_llm.put(
        "parse_alert",
        "default",
        AlertDraft(
            listings=[
                ListingDraft(street_address="305 W 98th St", rent_usd=3400, beds=1),
                ListingDraft(street_address="No rent given", beds=1),
                ListingDraft(street_address="120 W 97th St", rent_usd=4100, beds=2),
            ]
        ),
    )
    with caplog.at_level(logging.WARNING):
        parsed = await parse_alert(raw_alert())
    assert [l.street_address for l in parsed.listings] == ["305 W 98th St", "120 W 97th St"]
    assert "missing rent" in caplog.text


async def test_an_empty_body_never_reaches_claude(fake_llm: llm.FakeLLM):
    parsed = await parse_alert(raw_alert(html=None, text=None, subject=""))
    assert parsed.listings == []
    assert fake_llm.calls == [], "no point paying for an empty email"


async def test_the_parser_runs_on_the_configured_model(fake_llm: llm.FakeLLM):
    fake_llm.put("parse_alert", "default", AlertDraft(listings=[]))
    await parse_alert(raw_alert())
    assert fake_llm.calls[0]["module"] == "parse_alert"
