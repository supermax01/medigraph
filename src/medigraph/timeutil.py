"""FHIR date/dateTime/instant handling.

FHIR allows partial dates (``2022``, ``2022-03``), dates, and dateTimes with or without
a timezone. medigraph keeps the original string for display and compares on a UTC datetime,
treating a missing part as the earliest possible value and a missing timezone as UTC.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

# The FHIR date / dateTime / instant grammar (the same shape gold/raw.py checks, written out here so the
# two modules stay independent). Anything else, such as "2022/03", "+202" or "20220305", is not a time.
_FHIR_TIME = re.compile(r"\d{4}(-\d{2}(-\d{2}(T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})?)?)?)?")


def parse(value: str | None) -> datetime | None:
    """A FHIR date, dateTime or instant as an aware UTC datetime; None when empty or not of that form."""
    if not value:
        return None
    v = value.strip()
    if not _FHIR_TIME.fullmatch(v):
        return None
    try:
        if len(v) == 4:  # YYYY
            return datetime(int(v), 1, 1, tzinfo=UTC)
        if len(v) == 7:  # YYYY-MM
            return datetime(int(v[:4]), int(v[5:7]), 1, tzinfo=UTC)
        if len(v) == 10:  # YYYY-MM-DD
            return datetime(int(v[:4]), int(v[5:7]), int(v[8:10]), tzinfo=UTC)
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_iso(value: str | None) -> str | None:
    """Keep FHIR's original string; drop it only if it does not parse."""
    return value if parse(value) is not None else None
