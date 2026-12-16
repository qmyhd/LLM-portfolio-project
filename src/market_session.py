"""Which US trading session a moment belongs to."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from pandas.tseries.holiday import (
    AbstractHolidayCalendar,
    GoodFriday,
    Holiday,
    USLaborDay,
    USMartinLutherKingJr,
    USMemorialDay,
    USPresidentsDay,
    USThanksgivingDay,
    nearest_workday,
    sunday_to_monday,
)

ET = ZoneInfo("America/New_York")
MARKET_OPEN = time(9, 30)


class _NYSE(AbstractHolidayCalendar):
    """Regular full-day closures. One-off closures (a day of mourning) are not known here."""

    rules = [
        Holiday("New Year's Day", month=1, day=1, observance=sunday_to_monday),
        USMartinLutherKingJr,
        USPresidentsDay,
        GoodFriday,
        USMemorialDay,
        Holiday("Juneteenth", month=6, day=19, start_date="2022-06-19", observance=nearest_workday),
        Holiday("Independence Day", month=7, day=4, observance=nearest_workday),
        USLaborDay,
        USThanksgivingDay,
        Holiday("Christmas", month=12, day=25, observance=nearest_workday),
    ]


@lru_cache(maxsize=8)
def _holidays(year: int) -> frozenset[date]:
    return frozenset(d.date() for d in _NYSE().holidays(f"{year}-01-01", f"{year}-12-31"))


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in _holidays(d.year)


def session_date(now: datetime) -> date:
    """The latest session that had opened by `now` (timezone-aware): 1 AM Tuesday is Monday's
    session, and any time from Saturday to Monday's 9:30 AM open is Friday's."""
    local = now.astimezone(ET)
    d = local.date()
    if local.time() < MARKET_OPEN:
        d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def session_open(d: date) -> datetime:
    return datetime.combine(d, MARKET_OPEN, ET)
