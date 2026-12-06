"""Read any site's alert email and extract the one listing it is about.

This is the one job rules cannot do: each site formats its alerts differently and
redesigns them without notice. Claude reads the text; code validates every field.

# SPEC: Claude's output is a lenient draft rather than ParsedAlert directly. ParsedAlert
# nests ParsedListing, whose `rent_usd` is gt=0 and whose `street_address` is required,
# so a single malformed row would raise and lose the whole email -- including the good
# rows beside it. The spec's own rule is "rows missing an address or rent are dropped and
# logged", which is only possible if the rows arrive in a shape that permits a bad one.

# SPEC: the spec extracts every listing in an email. We extract exactly one -- the
# listing the subject names, or failing that the one the email is chiefly about -- and
# ignore "you should also look at" blocks. Every extracted listing is geocoded, scanned
# and summarised, so each extra row multiplies the run's paid calls. The limit is in
# the output schema (AlertDraft holds one optional listing, not a list), so Claude
# cannot return a second row however the email is laid out; ParsedAlert enforces it
# again at the module boundary.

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
You read an apartment-listing alert email from an NYC rental site and extract the ONE
apartment the email is about.

Choosing the listing:
- The email is about exactly one apartment. Return that one listing, never more.
- If the subject line names an address, building or unit, the listing is that one.
- If the subject names none, take the apartment that is the email's main focus: the
  first and most prominent listing, presented as the match for the recipient's search.
- Everything else is not the listing, even if it shows an address, rent and beds:
  "you should also look at", "you might also like", "similar listings", "more homes
  like this", "nearby buildings", "recently rented", "recently sold", advertisements,
  sponsored placements, and mortgage or moving offers. Ignore them completely.
- If the email advertises no apartment at all, return a null listing.

Filling the fields:
- street_address is the building address with no unit: "305 W 98th St", not
  "305 W 98th St Apt 4B". Put the unit in `unit` ("4B"), or leave it null.
- rent_usd is the monthly asking rent as an integer, with no currency symbol or commas.
- beds is a number: 0 for a studio, 1 for a one-bedroom, 2.5 if the email says so.
- listing_url is the link to that specific listing, taken from the URLs in parentheses
  after each link's text.
- available_on is an ISO date (YYYY-MM-DD) when the email gives one, else null.
- Copy values from the email, and only from the part about the chosen listing. Never
  estimate, infer or invent a rent, address or bed count, and never borrow a value from
  another listing in the email. If the email does not state a field, leave it null.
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
    """What Claude returns per email: one listing at most, by construction."""

    listing: ListingDraft | None = None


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
    """The one listing the email is about. An email with none returns an empty list."""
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
    listing = to_listing(draft.listing, context) if draft.listing else None
    if listing is None:
        return ParsedAlert(listings=[])
    _attach_photo(listing, alert.html, context)
    return ParsedAlert(listings=[listing])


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
