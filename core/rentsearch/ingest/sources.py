"""Name the site an alert came from.

Hybrid by design: a known site gets its configured label, and anything else is
identified by its sender, so a new site's alerts need no code change. Nothing
downstream depends on the source, so every site's alerts are processed the same way.
"""

from __future__ import annotations

import re
from email.utils import parseaddr

from ..config import load_config
from ..models import SourceInfo

_DISPLAY_QUOTES = re.compile(r'^["\']|["\']$')


def _split(from_header: str) -> tuple[str, str]:
    """(display name, email address) from a raw From: header."""
    display, address = parseaddr(from_header or "")
    display = _DISPLAY_QUOTES.sub("", (display or "").strip())
    return display, (address or "").strip()


def sender_domain(from_header: str) -> str:
    """The domain part of the From: address, or "" if there isn't one."""
    _, address = _split(from_header)
    local, at, domain = address.rpartition("@")
    if not at or not local:
        return ""
    return domain.lower()


def resolve_source(from_header: str) -> SourceInfo:
    """A known site's name if the domain matches alerts.known_sources, else the sender.

    A known domain matches on exact equality or as a parent of the sender's domain, so
    `mail.zillow.com` resolves to zillow while `notzillow.com` does not.
    """
    config = load_config()
    display, address = _split(from_header)
    domain = sender_domain(from_header)

    match = config.source_for_domain(domain) if domain else None
    if match:
        key, entry = match
        return SourceInfo(key=key, label=entry.label, known=True, sender=address)

    # Unknown site: key off the sender's domain, label with its display name.
    return SourceInfo(
        key=domain or (address or "unknown"),
        label=display or domain or (address or "Unknown sender"),
        known=False,
        sender=address,
    )
