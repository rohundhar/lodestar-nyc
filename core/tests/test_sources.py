"""Source resolution: known sites by domain, everything else by sender."""

from __future__ import annotations

import pytest

from rentsearch.ingest.sources import resolve_source, sender_domain


@pytest.mark.parametrize(
    "from_header,key,label,known",
    [
        # Known domains.
        ("StreetEasy <alerts@streeteasy.com>", "streeteasy", "StreetEasy", True),
        ("Zillow <no-reply@zillow.com>", "zillow", "Zillow", True),
        ("<deals@apartments.com>", "apartments_com", "Apartments.com", True),
        # A known subdomain still resolves to its site.
        ("Zillow Alerts <mail@mail.zillow.com>", "zillow", "Zillow", True),
        ("<a@e.mail.streeteasy.com>", "streeteasy", "StreetEasy", True),
        # Unknown sender with a display name: keyed by domain, labelled by name.
        ("Corcoran Alerts <alerts@corcoran.com>", "corcoran.com", "Corcoran Alerts", False),
        # Unknown sender without a display name: labelled by domain.
        ("<listings@brownharrisstevens.com>", "brownharrisstevens.com",
         "brownharrisstevens.com", False),
        ("plain@elliman.com", "elliman.com", "elliman.com", False),
        # A domain that merely ends with a known one is NOT that site.
        ("<x@notzillow.com>", "notzillow.com", "notzillow.com", False),
        ("<x@streeteasy.com.evil.net>", "streeteasy.com.evil.net",
         "streeteasy.com.evil.net", False),
    ],
)
def test_resolve_source(from_header: str, key: str, label: str, known: bool):
    source = resolve_source(from_header)
    assert (source.key, source.label, source.known) == (key, label, known)


def test_sender_is_kept_verbatim():
    assert resolve_source("Zillow <No-Reply@Zillow.com>").sender == "No-Reply@Zillow.com"


def test_quoted_display_name_is_unwrapped():
    source = resolve_source('"Corcoran, Alerts" <a@corcoran.com>')
    assert source.label == "Corcoran, Alerts"


@pytest.mark.parametrize(
    "header,expected",
    [
        ("A <a@b.com>", "b.com"),
        ("a@B.COM", "b.com"),
        ("garbage", ""),
        ("", ""),
    ],
)
def test_sender_domain(header: str, expected: str):
    assert sender_domain(header) == expected


def test_an_unparseable_header_still_yields_a_source():
    """Never raise on a malformed From:; the alert is still worth parsing."""
    source = resolve_source("not an address at all")
    assert source.known is False
    assert source.key
