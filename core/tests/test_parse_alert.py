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
from pydantic import ValidationError

from rentsearch import llm
from rentsearch.ingest.parse_alert import (
    MAX_CHARS,
    SYSTEM,
    AlertDraft,
    ListingDraft,
    alert_text,
    html_to_text,
    parse_alert,
    to_listing,
)
from rentsearch.models import NYC_TZ, ParsedAlert, ParsedListing, RawAlert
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


async def test_the_one_listing_the_email_is_about_is_returned(fake_llm: llm.FakeLLM):
    fake_llm.put(
        "parse_alert",
        "default",
        AlertDraft(
            listing=ListingDraft(
                listing_url="https://streeteasy.com/building/305-w-98/4b",
                street_address="305 W 98th St", unit="4B", rent_usd=3400, beds=1, baths=1,
            )
        ),
    )
    parsed = await parse_alert(raw_alert())
    assert [(l.street_address, l.unit, l.rent_usd, l.beds) for l in parsed.listings] == [
        ("305 W 98th St", "4B", 3400, 1.0),
    ]


def test_claude_cannot_return_more_than_one_listing():
    """The limit is in the output schema, so no email layout can produce a second row."""
    assert set(AlertDraft.model_fields) == {"listing"}
    with pytest.raises(ValidationError):
        AlertDraft.model_validate({"listing": [{"street_address": "a"}, {"street_address": "b"}]})


def test_a_parsed_alert_refuses_a_second_listing():
    one = ParsedListing(street_address="305 W 98th St", rent_usd=3400, beds=1)
    two = ParsedListing(street_address="1 Wall St", rent_usd=9500, beds=1)
    with pytest.raises(ValidationError):
        ParsedAlert(listings=[one, two])


def test_the_prompt_names_the_subject_and_rejects_recommendation_blocks():
    assert "subject" in SYSTEM.lower()
    assert "never more" in SYSTEM
    assert "you should also look at" in SYSTEM


async def test_a_non_alert_email_returns_no_listings(fake_llm: llm.FakeLLM):
    fake_llm.put("parse_alert", "default", AlertDraft(listing=None))
    parsed = await parse_alert(raw_alert(html="<p>Your receipt from the laundromat</p>"))
    assert parsed.listings == []


async def test_an_incomplete_listing_is_dropped_and_logged(fake_llm: llm.FakeLLM, caplog):
    """# SPEC: with ParsedAlert as the output type, this email would raise mid-validation."""
    fake_llm.put(
        "parse_alert", "default", AlertDraft(listing=ListingDraft(street_address="X", beds=1))
    )
    with caplog.at_level(logging.WARNING):
        parsed = await parse_alert(raw_alert())
    assert parsed.listings == []
    assert "missing rent" in caplog.text


async def test_an_empty_body_never_reaches_claude(fake_llm: llm.FakeLLM):
    parsed = await parse_alert(raw_alert(html=None, text=None, subject=""))
    assert parsed.listings == []
    assert fake_llm.calls == [], "no point paying for an empty email"


async def test_the_parser_runs_on_the_configured_model(fake_llm: llm.FakeLLM):
    fake_llm.put("parse_alert", "default", AlertDraft())
    await parse_alert(raw_alert())
    assert fake_llm.calls[0]["module"] == "parse_alert"


# ---------- the cover photo ----------

PHOTO = "https://photos.zillowstatic.com/fp/38695eded80753f684d0304b8f1290f7-sc_576_384.png"
CARD_HTML = (
    '<img src="https://cdn.test/hero.jpg" width="600" alt="Spring moving sale">'
    '<a href="https://streeteasy.com/x"><img src="' + PHOTO + '" width="320">'
    "<p>Rental Unit in Greenpoint 79 Quay Street #W608 $6,500 2 Beds</p></a>"
)


async def test_the_parser_attaches_the_photo_from_the_html(fake_llm: llm.FakeLLM):
    seen: list[str] = []

    def answer(user: str) -> AlertDraft:
        seen.append(user)
        return AlertDraft(listing=ListingDraft(
            listing_url="https://streeteasy.com/x",
            street_address="79 Quay Street", unit="W608", rent_usd=6500, beds=2,
        ))

    fake_llm.put("parse_alert", "default", answer)
    parsed = await parse_alert(raw_alert(html=CARD_HTML))
    assert str(parsed.listings[0].photo_url) == PHOTO
    # Claude reads exactly what it read before photos existed: no image URLs at all.
    assert "zillowstatic" not in seen[0] and "hero.jpg" not in seen[0]


def test_claude_is_not_asked_for_a_photo():
    """Its input has no image URLs, so a photo field could only be filled by inventing."""
    assert "photo_url" not in ListingDraft.model_fields
