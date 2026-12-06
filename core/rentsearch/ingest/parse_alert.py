"""Read any site's alert email and extract every listing in it.

This is the one job rules cannot do: each site formats its alerts differently and
redesigns them without notice. Claude reads the text; code validates every field.

# SPEC: Claude's output is a lenient draft rather than ParsedAlert directly. ParsedAlert
# nests ParsedListing, whose `rent_usd` is gt=0 and whose `street_address` is required,
# so a single malformed row would raise and lose the whole email -- including the good
# rows beside it. The spec's own rule is "rows missing an address or rent are dropped and
# logged", which is only possible if the rows arrive in a shape that permits a bad one.

Each listing's cover photo is found afterwards, by code, from the HTML: see photos.py
for why Claude never sees the images.
"""

from __future__ import annotations

import html as html_module
import logging
import re
from datetime import date, datetime

from pydantic import BaseModel, HttpUrl, TypeAdapter, ValidationError

from ..config import load_config
from ..llm import structured
from ..models import ParsedAlert, ParsedListing, RawAlert
from .photos import cover_photo

log = logging.getLogger(__name__)

MAX_CHARS = 30_000
_HTTP_URL = TypeAdapter(HttpUrl)

SYSTEM = """\
You read apartment-listing alert emails from NYC rental sites and extract the listings.

Extract every apartment the email is advertising as a search result. Each one becomes a
row with its street address, unit, rent, bedrooms and link.

Rules:
- Include only listings the email presents as matches for the recipient's saved search.
- Ignore advertisements, sponsored placements, mortgage or moving offers, and
  recommendation blocks such as "you might also like", "similar listings",
  "nearby buildings" or "recently sold".
- street_address is the building address with no unit: "305 W 98th St", not
  "305 W 98th St Apt 4B". Put the unit in `unit` ("4B"), or leave it null.
- rent_usd is the monthly asking rent as an integer, with no currency symbol or commas.
- beds is a number: 0 for a studio, 1 for a one-bedroom, 2.5 if the email says so.
- listing_url is the link to that specific listing, taken from the URLs in parentheses
  after each link's text.
- available_on is an ISO date (YYYY-MM-DD) when the email gives one, else null.
- Copy values from the email. Never estimate, infer or invent a rent, address or bed
  count. If the email does not state a field, leave it null.
- If the email advertises no listings at all, return an empty list.
"""


class ListingDraft(BaseModel):
    """What Claude returns per row. Every field is optional so one bad row is droppable."""

    listing_url: str | None = None
    street_address: str | None = None
    unit: str | None = None
    city_or_borough: str | None = None
    zip: str | None = None
    rent_usd: int | None = None
    beds: float | None = None
    baths: float | None = None
    sqft: int | None = None
    no_fee: bool | None = None
    available_on: str | None = None
    # No photo field: the photo comes from the HTML by code (photos.py). Claude reads the
    # text, which has no image URLs, so anything it put here would be invented.


class AlertDraft(BaseModel):
    listings: list[ListingDraft] = []


# ---------- HTML to text, keeping each link's URL ----------

_SCRIPT_STYLE = re.compile(r"(?is)<(script|style|head)\b.*?</\1>")
_ANCHOR = re.compile(r"(?is)<a\b[^>]*?href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>")
_BREAKS = re.compile(r"(?i)<(br|/p|/div|/tr|/h[1-6]|/li|/table)\b[^>]*>")
_TAG = re.compile(r"(?s)<[^>]+>")
_BLANK_LINES = re.compile(r"\n{2,}")
_SPACES = re.compile(r"[ \t ]+")


def html_to_text(html: str) -> str:
    """Flatten HTML to text with each link's URL kept inline, as `text (url)`."""
    text = _SCRIPT_STYLE.sub(" ", html)

    def _anchor(match: re.Match[str]) -> str:
        url = match.group(1).strip()
        label = _TAG.sub(" ", match.group(2)).strip()
        label = _SPACES.sub(" ", html_module.unescape(label))
        if not label:
            return f" {url} "
        return f" {label} ({url}) "

    text = _ANCHOR.sub(_anchor, text)
    text = _BREAKS.sub("\n", text)
    text = _TAG.sub(" ", text)
    text = html_module.unescape(text)
    text = _SPACES.sub(" ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    return _BLANK_LINES.sub("\n", text).strip()


def alert_text(alert: RawAlert) -> str:
    """The email as text, truncated to the parser's input budget."""
    body = html_to_text(alert.html) if alert.html else (alert.text or "")
    if alert.subject:
        body = f"Subject: {alert.subject}\n\n{body}"
    return body[:MAX_CHARS]


# ---------- draft to validated listing ----------


def _coerce_date(value: str | None) -> date | None:
    if not value:
        return None
    for pattern in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(value.strip(), pattern).date()
        except ValueError:
            continue
    return None


def _clean_url(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    return value if value.startswith(("http://", "https://")) else None


def to_listing(draft: ListingDraft, context: str = "") -> ParsedListing | None:
    """Validate one row. None means the row was dropped; the reason is logged."""
    missing = [
        name
        for name, value in (
            ("address", (draft.street_address or "").strip()),
            ("rent", draft.rent_usd),
            ("beds", draft.beds),
        )
        if not value and value != 0
    ]
    if missing:
        log.warning(
            "dropped a parsed row from %s: missing %s (%r)",
            context or "an alert",
            " and ".join(missing),
            draft.model_dump(exclude_none=True),
        )
        return None

    try:
        return ParsedListing(
            listing_url=_clean_url(draft.listing_url),
            street_address=draft.street_address.strip(),
            unit=(draft.unit or "").strip() or None,
            city_or_borough=(draft.city_or_borough or "").strip() or None,
            zip=(draft.zip or "").strip() or None,
            rent_usd=int(draft.rent_usd),
            beds=float(draft.beds),
            baths=draft.baths,
            sqft=draft.sqft,
            no_fee=draft.no_fee,
            available_on=_coerce_date(draft.available_on),
        )
    except (ValidationError, TypeError, ValueError) as exc:
        log.warning("dropped an invalid parsed row from %s: %s", context or "an alert", exc)
        return None


async def parse_alert(alert: RawAlert) -> ParsedAlert:
    """Every listing the email advertises. An email with none returns an empty list."""
    text = alert_text(alert)
    if not text.strip():
        return ParsedAlert(listings=[])

    draft = await structured(
        model=load_config().models.parser,
        system=SYSTEM,
        user=text,
        output=AlertDraft,
        module="parse_alert",
        effort="low",
    )

    context = f"{alert.source.label} <{alert.message_id}>"
    listings = [row for row in (to_listing(d, context) for d in draft.listings) if row]
    for listing in listings:
        _attach_photo(listing, alert.html, context)
    return ParsedAlert(listings=listings)


def _attach_photo(listing: ParsedListing, html: str | None, context: str) -> None:
    """Set the cover photo when the email has one. A bad one costs the photo, never the row."""
    photo = cover_photo(
        html,
        listing_urls=[str(listing.listing_url) if listing.listing_url else None],
        street_address=listing.street_address,
        unit=listing.unit,
    )
    if not photo:
        return
    try:
        listing.photo_url = _HTTP_URL.validate_python(photo)
    except ValidationError:
        log.info("ignored an unusable photo URL from %s: %r", context, photo)
