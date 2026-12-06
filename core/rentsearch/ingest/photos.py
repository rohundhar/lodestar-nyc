"""Find a listing's cover photo in the alert email it came from.

Done by code, not by the parser. Asking Claude to pick photos meant showing it every
image in the email, and on real alerts that extra noise occasionally cost whole
listings: one run in nine dropped three of an email's eight rows. Listings matter more
than photos, so the parser's input is left exactly as it was, and this module works
from the HTML instead.

Every alert seen so far puts a listing's photo in the listing's own card, and links it.
The cover is found, in order of confidence, as:

  1. the first photo inside a link whose text names the listing's address and unit --
     StreetEasy wraps the whole card, photos and address, in one link;
  2. the first photo in a photo-only link to the listing's own URL -- Compass;
  3. the first photo in the smallest block around the address link that holds any
     photo, provided that block links to nothing else with words in it -- StreetEasy's
     "Homes You May Have Missed", whose photo link and address link differ.

Anything else gets no photo: a wrong photo is worse than none. Rule 2 insists on a
photo-only link because the parser has been seen to give a listing its neighbour's link.

The URL stored is the image's own src, untouched: the photo exactly as it was received.
"""

from __future__ import annotations

import html as html_module
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from html.parser import HTMLParser

from pydantic import HttpUrl, TypeAdapter, ValidationError

from ..models import normalize_address, normalize_unit

_ATTR = r"""(?is)\b{name}\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))"""
_STYLE_SIZE = re.compile(r"(?i)(?:^|[;\s])(?:max-)?(?:width|height)\s*:\s*(\d+)px")
_HTTP_URL = TypeAdapter(HttpUrl)
_VOID = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)
_SKIP = frozenset({"script", "style", "head", "title"})
_CELL_SCOPE = frozenset({"td", "th", "table", "caption"})

# Below this on any declared side it is a tracking pixel, an icon, a badge or a logo.
MIN_PHOTO_PX = 100
MAX_PHOTO_URL = 1000


def _attr(tag: str, name: str) -> str | None:
    match = re.search(_ATTR.format(name=name), tag)
    if not match:
        return None
    return html_module.unescape(next(g for g in match.groups() if g is not None)).strip()


def _photo_src(tag: str) -> str | None:
    """The <img> tag's src if it could be a listing photo, else None."""
    src = _attr(tag, "src") or ""
    if not src.startswith(("http://", "https://")) or len(src) > MAX_PHOTO_URL:
        return None
    # A URL carrying an email address is a per-recipient tracker or ad, never a photo of
    # the apartment -- and it must not end up stored or shown.
    if "@" in src or "%40" in src.lower():
        return None
    # Size, from the attributes or from inline CSS: logos are typically capped with
    # `max-height:80px` in a style rather than given a height attribute.
    sizes = [_attr(tag, side) or "" for side in ("width", "height")]
    sizes += _STYLE_SIZE.findall(_attr(tag, "style") or "")
    for value in sizes:
        digits = re.match(r"\d+", value)
        if digits and int(digits.group()) < MIN_PHOTO_PX:
            return None
    filename = src.split("?", 1)[0].rsplit("/", 1)[-1]
    if "logo" in filename.lower() or "logo" in (_attr(tag, "alt") or "").lower():
        return None
    return src


def _url_forms(url: str) -> set[str]:
    """A URL as written and as HttpUrl prints it, so either spelling matches."""
    forms = {url}
    try:
        forms.add(str(_HTTP_URL.validate_python(url)))
    except ValidationError:
        pass
    return forms


# ---------- the email as a tree of blocks ----------


@dataclass
class _Link:
    hrefs: frozenset[str]
    ancestors: tuple[int, ...]           # enclosing element ids, innermost first
    words: list[str] = field(default_factory=list)
    photos: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return normalize_address(" ".join(self.words))


@dataclass
class _Photo:
    src: str
    ancestors: tuple[int, ...]


class _Reader(HTMLParser):
    """Links and photos, each with the chain of elements around it.

    Email HTML is table soup with unclosed and nested tags, so this is lenient the way a
    browser is: an end tag closes back to its matching open tag, a stray one is ignored,
    and a new <a> closes an open <a> -- unless a table cell lies between them, which is
    how StreetEasy nests a photo link inside a card that is itself one big link.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, int]] = []
        self.next_id = 0
        self.links: list[_Link] = []
        self.link_by_id: dict[int, _Link] = {}
        self.photos: list[_Photo] = []
        self.skipping = 0

    def _ancestors(self) -> tuple[int, ...]:
        return tuple(node for _tag, node in reversed(self.stack))

    def _innermost_link(self) -> _Link | None:
        for tag, node in reversed(self.stack):
            if tag == "a":
                return self.link_by_id[node]
        return None

    def _close(self, tag: str) -> None:
        if any(open_tag == tag for open_tag, _ in self.stack):
            while self.stack and self.stack.pop()[0] != tag:
                pass

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self.skipping += 1
            return
        if tag == "img":
            src = _photo_src(self.get_starttag_text() or "")
            if src:
                self.photos.append(_Photo(src, self._ancestors()))
                link = self._innermost_link()
                if link is not None:
                    link.photos.append(src)
            return
        if tag in _VOID:
            return
        if tag == "a":
            for open_tag, _ in reversed(self.stack):
                if open_tag in _CELL_SCOPE:
                    break
                if open_tag == "a":
                    self._close("a")
                    break
        self.next_id += 1
        self.stack.append((tag, self.next_id))
        if tag == "a":
            href = dict(attrs).get("href") or ""
            link = _Link(frozenset(_url_forms(href.strip())), self._ancestors())
            self.links.append(link)
            self.link_by_id[self.next_id] = link

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self.skipping = max(0, self.skipping - 1)
            return
        self._close(tag)

    def handle_data(self, data):
        link = self._innermost_link()
        if link is not None and not self.skipping and data.strip():
            link.words.append(data)


@lru_cache(maxsize=16)
def _read(html: str) -> _Reader:
    reader = _Reader()
    reader.feed(html)
    reader.close()
    return reader


def _names(text: str, street_address: str, unit: str | None) -> bool:
    """Whether a link's text names this address -- and this unit, when there is one."""
    padded = f" {text} "
    if f" {normalize_address(street_address)} " not in padded:
        return False
    wanted = normalize_unit(unit)
    return wanted is None or f" {wanted.lower()} " in padded


def _one(photos: Iterable[str]) -> str | None:
    """The photo when every candidate agrees on one; None when they disagree."""
    distinct = list(dict.fromkeys(photos))
    return distinct[0] if len(distinct) == 1 else None


def cover_photo(
    html: str | None,
    *,
    listing_urls: Iterable[str | None],
    street_address: str,
    unit: str | None = None,
) -> str | None:
    """The src of the listing's cover photo in this alert's HTML, or None.

    `listing_urls` are the links the parser took for the listing. See the module
    docstring for the rules, which run in order of confidence.
    """
    if not html:
        return None
    reader = _read(html)
    naming = [link for link in reader.links if _names(link.text, street_address, unit)]

    # 1. The card is one link: the listing's own address and its photos together.
    card = [link.photos[0] for link in naming if link.photos]
    if card:
        return _one(card)

    # 2. A photo-only link to the listing's own URL.
    wanted: set[str] = set()
    for url in listing_urls:
        if url:
            wanted |= _url_forms(url.strip())
    linked = [l.photos[0] for l in reader.links if l.photos and not l.text and l.hrefs & wanted]
    if linked:
        return _one(linked)

    # 3. The smallest block around the address link that holds a photo, as long as that
    #    block links nowhere else with words: then it is this listing's card.
    if not naming:
        return None
    address_link = naming[0]
    for block in address_link.ancestors:
        inside = [p.src for p in reader.photos if block in p.ancestors]
        if not inside:
            continue
        others = [
            l for l in reader.links
            if block in l.ancestors
            # A link around the address link is the card itself, not another listing.
            and l.ancestors[0] not in address_link.ancestors
            and l.text and not _names(l.text, street_address, unit)
        ]
        return None if others else inside[0]
    return None
