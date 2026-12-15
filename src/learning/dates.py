"""Read the dates and timestamps that come out of a CSV export or a database row."""

from __future__ import annotations

from datetime import UTC, date, datetime


def to_date(v) -> date | None:
    """The calendar date as written, or None when there is none to read."""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def to_instant(v) -> datetime | None:
    """A UTC instant that sorts correctly across time zones (no zone given = UTC), or None."""
    if isinstance(v, date) and not isinstance(v, datetime):
        v = datetime(v.year, v.month, v.day)
    if not isinstance(v, datetime):
        try:
            v = datetime.fromisoformat(str(v).strip())
        except ValueError:
            return None
    return v.replace(tzinfo=UTC) if v.tzinfo is None else v.astimezone(UTC)
