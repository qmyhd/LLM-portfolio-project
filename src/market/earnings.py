"""Earnings countdown. We store no earnings dates today (no table, and the OpenBB service
only fetches transcripts), so the route passes None and the panel hides the row.

HOOK: when a source exists (a nightly job writing `earnings_calendar(symbol, report_date)`,
or an OpenBB/FMP calendar call), pass the next report date to `countdown`.
"""

from __future__ import annotations

from datetime import date


def countdown(next_date: date | None, today: date) -> dict | None:
    """{days, date}: whole calendar days until the report (0 = today); None if unknown or past."""
    if next_date is None or next_date < today:
        return None
    return {"days": (next_date - today).days, "date": next_date.isoformat()}
