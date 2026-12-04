"""HPD Housing Maintenance Code Violations, from NYC Open Data (Socrata).

Field names verified against the dataset's own columns.json: `violationid`, `class`,
`violationstatus` ("Open"/"Close"), `currentstatus`, `novissueddate`, `inspectiondate`,
`novdescription`, `apartment`, `bbl`. Dates arrive as "2013-10-23T00:00:00.000" and
`violationid` arrives as a JSON string even though Socrata types it as a number.
"""

from __future__ import annotations

import logging
from datetime import date, datetime

from ..config import load_secrets
from ..models import Violation, normalize_unit
from .http import get_json

log = logging.getLogger(__name__)

DATASET_URL = "https://data.cityofnewyork.us/resource/wvxf-dwi5.json"
FETCH_LIMIT = 1000  # enough to count a window accurately; items are capped later
HAZARD_CLASSES = {"A", "B", "C", "I"}


def _headers() -> dict[str, str]:
    token = load_secrets().nyc_opendata_app_token
    return {"X-App-Token": token} if token else {}


def _as_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _to_violation(row: dict) -> Violation | None:
    hazard = str(row.get("class", "")).strip().upper()
    if hazard not in HAZARD_CLASSES:
        log.debug("skipping violation with unexpected class %r", hazard)
        return None
    violation_id = str(row.get("violationid", "")).strip()
    if not violation_id:
        return None
    return Violation(
        violation_id=violation_id,
        hazard_class=hazard,
        issued_on=_as_date(row.get("novissueddate")),
        inspected_on=_as_date(row.get("inspectiondate")),
        is_open=str(row.get("violationstatus", "")).strip().lower() == "open",
        status=str(row.get("currentstatus", "") or "").strip(),
        description=str(row.get("novdescription", "") or "").strip(),
        apartment=(str(row.get("apartment", "") or "").strip() or None),
    )


async def violations(bbl: str, since: date) -> list[Violation]:
    """Open violations for a building, plus anything issued since `since`.

    Newest first. Raises HttpError, which the building scan turns into a ScanError.
    """
    if not bbl:
        return []
    where = (
        f"bbl='{bbl}' AND ("
        f"upper(violationstatus)='OPEN' OR novissueddate >= '{since.isoformat()}T00:00:00.000'"
        f")"
    )
    rows = await get_json(
        DATASET_URL,
        params={
            "$where": where,
            "$order": "novissueddate DESC",
            "$limit": str(FETCH_LIMIT),
        },
        headers=_headers(),
    )
    if not isinstance(rows, list):
        return []

    parsed = [v for v in (_to_violation(row) for row in rows) if v is not None]
    parsed.sort(key=lambda v: (v.issued_on or date.min), reverse=True)
    return parsed


def in_unit(items: list[Violation], unit: str | None) -> list[Violation]:
    """The violations recorded against the listing's own apartment."""
    wanted = normalize_unit(unit)
    if not wanted:
        return []
    return [v for v in items if normalize_unit(v.apartment) == wanted]
