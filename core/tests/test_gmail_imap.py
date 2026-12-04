"""IMAP ingest against a fake server: two passes, merged by Message-ID, nothing read."""

from __future__ import annotations

from datetime import datetime
from email.message import EmailMessage

import pytest

from rentsearch.ingest.gmail_imap import fetch_alerts, imap_date
from rentsearch.models import NYC_TZ
from rentsearch.store import Store

SINCE = datetime(2026, 12, 1, 0, 0, tzinfo=NYC_TZ)


def message(
    message_id: str,
    sender: str,
    subject: str = "New listings",
    html: str | None = "<html><body><p>305 W 98th St &mdash; $3,400</p></body></html>",
    text: str | None = "305 W 98th St - $3,400",
    date: str = "Tue, 01 Dec 2026 06:00:00 -0500",
) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = message_id
    msg["From"] = sender
    msg["Subject"] = subject
    msg["Date"] = date
    if text is not None:
        msg.set_content(text)
    if html is not None:
        if text is None:
            msg.set_content(html, subtype="html")
        else:
            msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


class FakeIMAP:
    """Just enough of imaplib.IMAP4_SSL to exercise the two-pass fetch."""

    def __init__(self, folders: dict[str, list[bytes]]):
        self.folders = folders
        self.selected: str | None = None
        self.selects: list[tuple[str, bool]] = []
        self.fetch_commands: list[str] = []
        self.logged_out = False

    def select(self, folder: str, readonly: bool = False):
        self.selects.append((folder, readonly))
        key = folder.strip('"')
        if key not in self.folders:
            return "NO", [b"no such folder"]
        self.selected = key
        return "OK", [str(len(self.folders[key])).encode()]

    def search(self, charset, *criteria):
        assert charset is None
        args = [c.upper() if isinstance(c, str) else c for c in criteria]
        assert "SINCE" in args, "every search must be windowed"
        wanted_from = None
        if "FROM" in args:
            wanted_from = criteria[args.index("FROM") + 1].lower()

        hits = []
        for index, raw in enumerate(self.folders[self.selected], start=1):
            if wanted_from is None:
                hits.append(str(index).encode())
                continue
            header = raw.decode("utf-8", "replace").lower()
            from_line = next(
                (l for l in header.splitlines() if l.startswith("from:")), ""
            )
            if wanted_from in from_line:
                hits.append(str(index).encode())
        return "OK", [b" ".join(hits)]

    def fetch(self, num: bytes, command: str):
        self.fetch_commands.append(command)
        raw = self.folders[self.selected][int(num) - 1]
        return "OK", [(b"1 (BODY[] {%d}" % len(raw), raw), b")"]

    def close(self):
        self.selected = None

    def logout(self):
        self.logged_out = True
        return "BYE", [b"logged out"]


@pytest.fixture
def mailbox() -> FakeIMAP:
    """A known site in the inbox, another site under the label, one in both.

    Only a known site's mail can be found by both passes: the inbox pass searches by
    sender domain, so an unknown sender is reachable through the label alone.
    """
    in_both = message("<both@streeteasy.com>", "StreetEasy <alerts@streeteasy.com>")
    return FakeIMAP(
        {
            "INBOX": [
                message("<se-1@streeteasy.com>", "StreetEasy <alerts@streeteasy.com>"),
                message("<z-1@zillow.com>", "Zillow <no-reply@mail.zillow.com>"),
                message("<personal@friend.com>", "A Friend <hi@friend.com>"),
                in_both,
            ],
            "RentSearch": [
                message("<corc-1@corcoran.com>", "Corcoran Alerts <alerts@corcoran.com>"),
                in_both,
            ],
        }
    )


def test_both_passes_run_and_each_message_is_returned_once(mailbox: FakeIMAP):
    alerts = fetch_alerts(SINCE, connect=lambda: mailbox)
    by_id = {a.message_id: a for a in alerts}

    assert set(by_id) == {
        "<se-1@streeteasy.com>",
        "<z-1@zillow.com>",
        "<corc-1@corcoran.com>",
        "<both@streeteasy.com>",
    }
    assert len(alerts) == len(by_id), "no message may appear twice"


def test_a_personal_email_in_the_inbox_is_not_picked_up(mailbox: FakeIMAP):
    """The inbox pass is filtered to the known sites' domains."""
    alerts = fetch_alerts(SINCE, connect=lambda: mailbox)
    assert "<personal@friend.com>" not in {a.message_id for a in alerts}


def test_fetched_from_records_where_each_message_came_from(mailbox: FakeIMAP):
    by_id = {a.message_id: a for a in fetch_alerts(SINCE, connect=lambda: mailbox)}
    assert by_id["<se-1@streeteasy.com>"].fetched_from == "inbox"
    assert by_id["<corc-1@corcoran.com>"].fetched_from == "label"
    assert by_id["<both@streeteasy.com>"].fetched_from == "both"


def test_the_source_is_resolved_per_message(mailbox: FakeIMAP):
    by_id = {a.message_id: a for a in fetch_alerts(SINCE, connect=lambda: mailbox)}
    assert by_id["<se-1@streeteasy.com>"].source.key == "streeteasy"
    assert by_id["<se-1@streeteasy.com>"].source.known is True
    assert by_id["<z-1@zillow.com>"].source.key == "zillow", "a known subdomain"
    unknown = by_id["<corc-1@corcoran.com>"].source
    assert (unknown.key, unknown.label, unknown.known) == (
        "corcoran.com",
        "Corcoran Alerts",
        False,
    )


def test_an_already_processed_message_is_skipped(mailbox: FakeIMAP, store: Store):
    alerts = fetch_alerts(SINCE, connect=lambda: mailbox)
    store.save_alert(next(a for a in alerts if a.message_id == "<se-1@streeteasy.com>"))

    again = {a.message_id for a in fetch_alerts(SINCE, store=store, connect=lambda: mailbox)}
    assert "<se-1@streeteasy.com>" not in again
    assert "<z-1@zillow.com>" in again


def test_nothing_is_marked_read(mailbox: FakeIMAP):
    fetch_alerts(SINCE, connect=lambda: mailbox)
    assert all(readonly for _folder, readonly in mailbox.selects), "selects must be readonly"
    assert mailbox.fetch_commands, "nothing was fetched"
    assert all(cmd == "(BODY.PEEK[])" for cmd in mailbox.fetch_commands)


def test_the_connection_is_always_closed(mailbox: FakeIMAP):
    fetch_alerts(SINCE, connect=lambda: mailbox)
    assert mailbox.logged_out is True


def test_a_missing_label_folder_does_not_break_the_inbox_pass():
    mailbox = FakeIMAP(
        {"INBOX": [message("<se-1@streeteasy.com>", "StreetEasy <a@streeteasy.com>")]}
    )
    alerts = fetch_alerts(SINCE, connect=lambda: mailbox)
    assert [a.message_id for a in alerts] == ["<se-1@streeteasy.com>"]


def test_html_and_text_parts_are_both_decoded(mailbox: FakeIMAP):
    alert = next(
        a for a in fetch_alerts(SINCE, connect=lambda: mailbox)
        if a.message_id == "<se-1@streeteasy.com>"
    )
    assert alert.html is not None and "305 W 98th St" in alert.html
    assert alert.text is not None and "305 W 98th St" in alert.text


def test_a_text_only_message_still_yields_text():
    mailbox = FakeIMAP(
        {
            "INBOX": [
                message("<t@streeteasy.com>", "S <a@streeteasy.com>", html=None,
                        text="305 W 98th St $3,400")
            ]
        }
    )
    alert = fetch_alerts(SINCE, connect=lambda: mailbox)[0]
    assert alert.html is None
    assert "305 W 98th St" in alert.text


def test_a_message_without_a_message_id_is_skipped():
    raw = message("<x@streeteasy.com>", "S <a@streeteasy.com>")
    stripped = b"\r\n".join(
        line for line in raw.split(b"\n") if not line.lower().startswith(b"message-id")
    )
    mailbox = FakeIMAP({"INBOX": [stripped]})
    assert fetch_alerts(SINCE, connect=lambda: mailbox) == []


def test_alerts_come_back_oldest_first():
    mailbox = FakeIMAP(
        {
            "INBOX": [
                message("<late@streeteasy.com>", "S <a@streeteasy.com>",
                        date="Wed, 02 Dec 2026 09:00:00 -0500"),
                message("<early@streeteasy.com>", "S <a@streeteasy.com>",
                        date="Tue, 01 Dec 2026 06:00:00 -0500"),
            ]
        }
    )
    assert [a.message_id for a in fetch_alerts(SINCE, connect=lambda: mailbox)] == [
        "<early@streeteasy.com>",
        "<late@streeteasy.com>",
    ]


def test_received_at_keeps_the_senders_timestamp():
    mailbox = FakeIMAP(
        {"INBOX": [message("<a@streeteasy.com>", "S <a@streeteasy.com>",
                           date="Tue, 01 Dec 2026 06:00:00 -0500")]}
    )
    alert = fetch_alerts(SINCE, connect=lambda: mailbox)[0]
    assert alert.received_at.hour == 6
    assert alert.received_at.tzinfo is not None


@pytest.mark.parametrize(
    "when,expected",
    [
        (datetime(2026, 12, 1, tzinfo=NYC_TZ), "01-Dec-2026"),
        (datetime(2026, 1, 9, tzinfo=NYC_TZ), "09-Jan-2026"),
    ],
)
def test_imap_date_format(when: datetime, expected: str):
    assert imap_date(when) == expected
