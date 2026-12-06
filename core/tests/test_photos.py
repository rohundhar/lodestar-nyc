"""Cover photos, found by code in the alert HTML. Shapes are taken from real alerts."""

from __future__ import annotations

import pytest

from rentsearch.ingest.photos import cover_photo

SE_PHOTO = "https://photos.zillowstatic.com/fp/aaa-sc_576_384.png"
SE_THUMB = "https://photos.zillowstatic.com/fp/bbb-sc_576_384.png"
OTHER_PHOTO = "https://photos.zillowstatic.com/fp/ccc-sc_576_384.png"
LOGO = '<img src="https://library.iterable.com/1555/4891/abc-Logo_1.png" width="142" alt="StreetEasy">'


def card(href: str, photo: str, address: str) -> str:
    """StreetEasy's usual card: one link around the photos and the address."""
    return (
        f'<a href="{href}"><table><tr><td><img src="{photo}" width="320">'
        f'<img src="{SE_THUMB}" width="160"></td></tr>'
        f"<tr><td>Rental Unit in Crown Heights {address} $5,100 base rent</td></tr></table></a>"
    )


def find(html: str, address: str = "733 Lincoln Place", unit: str | None = "3509",
         urls: tuple[str, ...] = ()) -> str | None:
    return cover_photo(html, listing_urls=urls, street_address=address, unit=unit)


# ---------- rule 1: the card is one link ----------


def test_a_card_link_gives_its_first_photo():
    html = LOGO + card("https://se.test/1", SE_PHOTO, "733 Lincoln Place #3509")
    assert find(html) == SE_PHOTO


def test_the_unit_picks_the_card_among_one_buildings_listings():
    html = card("https://se.test/1", OTHER_PHOTO, "733 Lincoln Place #8105") + card(
        "https://se.test/2", SE_PHOTO, "733 Lincoln Place #3509"
    )
    assert find(html) == SE_PHOTO


def test_a_wrong_listing_url_does_not_borrow_the_neighbours_photo():
    """Seen for real: the parser gave 733 Lincoln #3509 the 158 Lott St card's link."""
    html = card("https://se.test/lott", OTHER_PHOTO, "158 Lott Street #204A") + card(
        "https://se.test/lincoln", SE_PHOTO, "733 Lincoln Place #3509"
    )
    assert find(html, urls=("https://se.test/lott",)) == SE_PHOTO


# ---------- rule 2: a photo-only link to the listing ----------


def test_a_photo_only_link_to_the_listing_url():
    """Compass: the hero image links to the same page as the address."""
    url = "https://www.compass.com/homedetails/1070-Carroll-St-Unit-1/225_lid/?utm_medium=email"
    hero = "https://www.compass.com/m/0/08bd9283/640x480.jpg"
    html = (
        '<img src="https://www.compass.com/ucfe-assets/compass_light.png" alt="Compass"'
        ' style="max-width:224px; max-height:80px">'
        f'<a href="{url.replace("&", "&amp;")}"><img src="{hero}" style="width:345px"></a>'
        f'<p><a href="{url}">1070 Carroll Street, Unit 1, Brooklyn, NY</a></p>'
    )
    assert find(html, "1070 Carroll Street", "1", urls=(url,)) == hero


# ---------- rule 3: the photo shares a block with the address link ----------

MISSED = (
    # StreetEasy's "Homes You May Have Missed": photo and address are separate links with
    # different tracking tokens, and an empty link is left open around the photo.
    '<table><tr><td><a href="https://se.test/e1"><table><tr><td>'
    '<a href="https://se.test/e2"><img src="{photo}"></a></td></tr></table>'
    '<table><tr><td>CONDO IN HELL\'S KITCHEN</td></tr>'
    '<tr><td><a href="https://se.test/e3"><span>635 West 42nd Street #{unit}</span></a></td></tr>'
    "<tr><td>$6,750 base rent</td></tr></table></td></tr></table>"
)


def test_a_photo_in_the_same_card_block():
    html = MISSED.format(photo=SE_PHOTO, unit="25K") + MISSED.format(photo=OTHER_PHOTO, unit="25D")
    assert find(html, "635 West 42nd Street", "25K") == SE_PHOTO
    assert find(html, "635 West 42nd Street", "25D") == OTHER_PHOTO


def test_a_block_that_also_links_somewhere_else_is_not_a_card():
    """Photos in one row, addresses in another: the photo's owner cannot be told."""
    html = (
        f'<table><tr><td><img src="{SE_PHOTO}"></td><td><img src="{OTHER_PHOTO}"></td></tr>'
        '<tr><td><a href="https://se.test/1">10 Main Street #1A</a></td>'
        '<td><a href="https://se.test/2">20 Oak Street #2B</a></td></tr></table>'
    )
    assert find(html, "10 Main Street", "1A") is None


# ---------- never a photo ----------


@pytest.mark.parametrize(
    "image",
    [
        '<img src="https://t.test/open.gif" width="1" height="1">',
        '<img src="https://cdn.test/bed.png" width="18" height="12" alt="Bed">',
        '<img src="https://cdn.test/badge.png" style="height:40px">',
        '<img src="https://ads.test/stripe?cs_email=me@example.com" width="564">',
        '<img src="https://ads.test/stripe?u=me%40example.com" width="564">',
        '<img src="https://media.test/491e5b05.png" alt="logo" width="238">',
        '<img src="cid:photo@inline">',
    ],
)
def test_things_that_are_never_listing_photos(image: str):
    html = f'<a href="https://se.test/1">{image} 733 Lincoln Place #3509</a>'
    assert find(html) is None


def test_two_cards_with_different_photos_for_one_listing_is_no_photo():
    html = card("https://se.test/1", SE_PHOTO, "733 Lincoln Place #3509") + card(
        "https://se.test/2", OTHER_PHOTO, "733 Lincoln Place #3509"
    )
    assert find(html) is None, "a wrong photo is worse than none"


def test_no_html_or_no_match_is_none():
    assert find(None) is None
    assert find("<p>Nothing here</p>") is None
    assert find(card("https://se.test/1", SE_PHOTO, "1 Other Street #9Z")) is None


def test_entities_in_the_src_are_decoded():
    html = '<a href="https://se.test/1"><img src="https://x.test/h?key=1&amp;id=2"> 733 Lincoln Place #3509</a>'
    assert find(html) == "https://x.test/h?key=1&id=2"
