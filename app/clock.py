"""Clock access.

All application code reads the time through this module so that tests can
advance it deterministically with ``monkeypatch``. Timestamps are UTC and
stored in a fixed-width ISO-8601 form, which keeps lexicographic ordering
identical to chronological ordering inside SQLite.
"""

from __future__ import annotations

from datetime import datetime, timezone

TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def now() -> datetime:
    """Return the current time as an aware UTC datetime."""
    return datetime.now(timezone.utc)


def to_iso(value: datetime) -> str:
    """Render a datetime in the fixed-width storage format."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime(TS_FORMAT)


def from_iso(value: str) -> datetime:
    """Parse a timestamp produced by :func:`to_iso`."""
    return datetime.strptime(value, TS_FORMAT).replace(tzinfo=timezone.utc)


def iso_now() -> str:
    return to_iso(now())
