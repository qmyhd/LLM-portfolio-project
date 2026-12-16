"""Position snapshots carry the date of the trading session they describe."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from scripts import nightly_pipeline
from src.market_session import is_trading_day, session_date

ET = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    "now, expected",
    [
        (datetime(2026, 12, 15, 1, 0, tzinfo=ET), date(2026, 12, 14)),  # Tuesday 1 AM: Monday
        (datetime(2026, 12, 15, 9, 29, tzinfo=ET), date(2026, 12, 14)),
        (datetime(2026, 12, 15, 9, 30, tzinfo=ET), date(2026, 12, 15)),
        (datetime(2026, 12, 15, 22, 0, tzinfo=ET), date(2026, 12, 15)),  # already Wednesday in UTC
        (datetime(2026, 12, 12, 1, 0, tzinfo=ET), date(2026, 12, 11)),  # Saturday: Friday
        (datetime(2026, 12, 14, 1, 0, tzinfo=ET), date(2026, 12, 11)),  # Monday 1 AM: Friday
        (datetime(2026, 11, 27, 1, 0, tzinfo=ET), date(2026, 11, 25)),  # day after Thanksgiving
        (datetime(2026, 7, 4, 1, 0, tzinfo=ET), date(2026, 7, 2)),  # July 4 on a Saturday: Friday is closed
        (datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc), date(2026, 12, 14)),  # the server's clock
    ],
)
def test_session_date(now, expected):
    assert session_date(now) == expected


def test_new_year_on_a_saturday_is_not_observed_on_friday():
    assert is_trading_day(date(2021, 12, 31))
    assert not is_trading_day(date(2023, 1, 2))  # Sunday, observed Monday
    assert not is_trading_day(date(2026, 4, 3))  # Good Friday


def _run(now, synced, saved=False):
    calls = []

    def sql(query, params=None, fetch_results=False):
        calls.append((" ".join(query.split()), params))
        return [SimpleNamespace(_mapping={"synced": synced, "saved": saved})] if fetch_results else None

    with patch("src.db.execute_sql", sql):
        ok = nightly_pipeline.snapshot_positions(now)
    return ok, [c for c in calls if "INSERT INTO position_snapshots" in c[0]]


NIGHT = datetime(2026, 12, 15, 1, 3, tzinfo=ET)


def test_the_1am_run_is_filed_under_the_session_that_closed():
    ok, writes = _run(NIGHT, NIGHT - timedelta(minutes=1))
    assert ok and len(writes) == 1
    assert "CURRENT_DATE" not in writes[0][0]
    # repair_snapshot_dates.py tells new rows from old ones by it
    assert "created_at = NOW()" in writes[0][0].split("DO UPDATE SET")[1]
    assert writes[0][1] == {"session": date(2026, 12, 14)}


def test_values_from_before_the_session_are_not_filed_under_it():
    ok, writes = _run(NIGHT, datetime(2026, 12, 12, 1, 0, tzinfo=ET))  # last sync was Saturday
    assert ok is False and writes == []


def test_weekend_reruns_leave_friday_alone():
    sunday = datetime(2026, 12, 13, 1, 0, tzinfo=ET)
    assert _run(sunday, sunday, saved=True) == (True, [])
    saturday = datetime(2026, 12, 12, 1, 0, tzinfo=ET)
    assert len(_run(saturday, saturday, saved=True)[1]) == 1
    assert len(_run(sunday, sunday, saved=False)[1]) == 1  # Saturday's run failed
