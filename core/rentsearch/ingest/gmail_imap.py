"""Pull new alert emails from Gmail over IMAP. Read-only, never marks mail read.

Two passes, merged by Message-ID:
  1. INBOX, filtered to each known site's sender domain -- those sites need no Gmail
     filter set up at all.
  2. The Gmail label from alerts.label, with any sender -- how every other site's
     alerts arrive, via a Gmail filter or a hand-applied label.

A message found in both places is processed once, with fetched_from="both".
"""

from __future__ import annotations

import email
import imaplib
import logging
from collections.abc import Callable, Iterable
from datetime import datetime
from email.message import Message
from email.utils import parsedate_to_datetime
from typing import Any, Literal

from ..config import load_config, load_secrets
from ..models import RawAlert, now_nyc, to_nyc
from .sources import resolve_source

log = logging.getLogger(__name__)

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
Connect = Callable[[], Any]


def connect_gmail() -> imaplib.IMAP4_SSL:
    """A logged-in IMAP connection. Needs an app password, not the account password."""
    secrets = load_secrets()
    if not secrets.gmail_address or not secrets.gmail_app_password:
        raise RuntimeError("GMAIL_ADDRESS and GMAIL_APP_PASSWORD must both be set")
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    conn.login(secrets.gmail_address, secrets.gmail_app_password)
    return conn


def imap_date(value: datetime) -> str:
    """IMAP SINCE wants 01-Dec-2026. It is a date, so the window is inclusive by day."""
    return to_nyc(value).strftime("%d-%b-%Y")


def _ids(response: tuple[str, list[Any]]) -> list[bytes]:
    typ, data = response
    if typ != "OK" or not data or not data[0]:
        return []
    return data[0].split()


def _raw_message(payload: Any) -> bytes | None:
    """Pull the RFC 822 bytes out of an imaplib FETCH response."""
    if not payload:
        return None
    for part in payload:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
            return bytes(part[1])
    return None


def _bodies(message: Message) -> tuple[str | None, str | None]:
    """(html, text) from a message, decoding each part's own charset."""
    html: str | None = None
    text: str | None = None

    def decode(part: Message) -> str | None:
        payload = part.get_payload(decode=True)
        if payload is None:
            return None
        charset = part.get_content_charset() or "utf-8"
        try:
            return payload.decode(charset, errors="replace")
        except LookupError:
            return payload.decode("utf-8", errors="replace")

    if message.is_multipart():
        for part in message.walk():
            if part.get_content_maintype() == "multipart":
                continue
            if part.get_content_disposition() == "attachment":
                continue
            content_type = part.get_content_type()
            if content_type == "text/html" and html is None:
                html = decode(part)
            elif content_type == "text/plain" and text is None:
                text = decode(part)
    else:
        body = decode(message)
        if message.get_content_type() == "text/html":
            html = body
        else:
            text = body
    return html, text


def _received_at(message: Message) -> datetime:
    raw = message.get("Date")
    if raw:
        try:
            return to_nyc(parsedate_to_datetime(raw))
        except (TypeError, ValueError):
            pass
    return now_nyc()


def _to_alert(raw: bytes, fetched_from: Literal["inbox", "label"]) -> RawAlert | None:
    message = email.message_from_bytes(raw)
    message_id = (message.get("Message-ID") or "").strip()
    if not message_id:
        log.warning("skipped a message with no Message-ID (subject=%r)", message.get("Subject"))
        return None
    html, text = _bodies(message)
    return RawAlert(
        message_id=message_id,
        source=resolve_source(message.get("From") or ""),
        fetched_from=fetched_from,
        received_at=_received_at(message),
        subject=str(message.get("Subject") or ""),
        html=html,
        text=text,
    )


def _search_and_fetch(
    conn: Any,
    folder: str,
    criteria: list[str],
    fetched_from: Literal["inbox", "label"],
    skip: Callable[[str], bool],
) -> list[RawAlert]:
    typ, _ = conn.select(folder, readonly=True)
    if typ != "OK":
        log.warning("could not select IMAP folder %r; skipping it", folder)
        return []

    alerts: list[RawAlert] = []
    for num in _ids(conn.search(None, *criteria)):
        # BODY.PEEK[] leaves \Seen alone, so reading alerts does not touch the mailbox.
        raw = _raw_message(conn.fetch(num, "(BODY.PEEK[])")[1])
        if raw is None:
            continue
        alert = _to_alert(raw, fetched_from)
        if alert is None or skip(alert.message_id):
            continue
        alerts.append(alert)
    return alerts


def fetch_alerts(
    since: datetime,
    store=None,
    connect: Connect | None = None,
) -> list[RawAlert]:
    """Every alert received since `since` that is not already recorded."""
    config = load_config()
    seen_already = store.has_alert if store is not None else (lambda _id: False)
    date = imap_date(since)

    conn = (connect or connect_gmail)()
    try:
        found: dict[str, RawAlert] = {}

        # Pass 1: the known sites, straight from the inbox.
        domains: Iterable[str] = [
            domain
            for entry in config.alerts.known_sources.values()
            for domain in entry.domains
        ]
        for domain in domains:
            for alert in _search_and_fetch(
                conn, "INBOX", ["SINCE", date, "FROM", domain], "inbox", seen_already
            ):
                found[alert.message_id] = alert

        # Pass 2: the label, for any sender.
        label_alerts = _search_and_fetch(
            conn, f'"{config.alerts.label}"', ["SINCE", date], "label", seen_already
        )
        for alert in label_alerts:
            existing = found.get(alert.message_id)
            if existing is None:
                found[alert.message_id] = alert
            else:
                found[alert.message_id] = existing.model_copy(
                    update={"fetched_from": "both"}
                )
    finally:
        _logout(conn)

    return sorted(found.values(), key=lambda a: a.received_at)


def _logout(conn: Any) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001 - no folder selected, or already closed
        pass
    try:
        conn.logout()
    except Exception:  # noqa: BLE001
        pass
