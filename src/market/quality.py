"""Can these bars support a number? Jumps that look like unrecorded splits, holes, bad prices, staleness.

Everything here takes split-adjusted data, so a jump it reports is one that no recorded
split explains (or that a wrongly dated one caused).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta

from src.trade_story.prices import MAX_REF_GAP_DAYS
from src.yahoo_history import Split

from .bars import MBar

YEAR = timedelta(days=365)

# Ratios a one-day price change is compared with. A split-day close is the ratio times that
# day's ordinary move, so +-6% covers about two standard deviations for a typical stock and
# still leaves x2.54, x2.77 and x0.36 (moves that can be real) outside the 2 and 3 bands.
# 3-for-2 is not here: a real one-day move of a third or a half is far more common than that
# split, so it only ever gets a caution.
WHOLE_RATIOS = (2, 3, 4, 5, 6, 7, 8)
SPLIT_TOLERANCE = 0.06
# From here up every jump is treated as a split: splits get this big, one-day moves almost never do.
ALWAYS_SPLIT = 9.0
# -29% / +40%. Low enough that a 3-for-2 split on a +-7% day still gets a caution. Across a hole,
# a change this big cannot be told from a split plus an ordinary move.
BIG_JUMP = 1.4

# A listed split this close to a jump, and this close in size, is taken to be about that jump
# even though the dates disagree.
NEAR_SPLIT_DAYS = 10
NEAR_SPLIT_SIZE = 1.2

# A bad price: split-sized, and the next close is back within 10% of the one before.
BACK_TO_LEVEL = 1.1

# A symbol one session behind SPY is ordinary feed lag; two is stale.
STALE_SESSIONS = 2


def size_of(factor: float) -> float:
    """How big a change is, whichever way it went: x0.25 and x4 are both 4."""
    return max(factor, 1 / factor)


def split_guess(factor: float) -> str | None:
    """'a 2-for-1 split' / 'a large reverse split (about 1-for-13)' when close / previous close
    sits near a whole split ratio or its inverse, or is too big for a move; else None."""
    if factor <= 0:
        return None
    size, reverse = size_of(factor), factor > 1
    if size >= ALWAYS_SPLIT:
        n = round(size)
        return f"a large reverse split (about 1-for-{n})" if reverse else f"a large split (about {n}-for-1)"
    n = next((r for r in WHOLE_RATIOS if abs(size / r - 1) <= SPLIT_TOLERANCE), None)
    if n is None:
        return None
    return f"a 1-for-{n} reverse split" if reverse else f"{'an' if n == 8 else 'a'} {n}-for-1 split"


@dataclass(frozen=True)
class SplitCheck:
    """What is known about a symbol's splits: the market date of its last successful Yahoo check
    (None = never checked), the splits on record, the dates of the big moves that check also
    found in Yahoo's own split-adjusted prices, the newest stored bar it compared, and whether
    Yahoo had no price history at all the last time it was asked."""

    on: date | None = None
    splits: tuple[Split, ...] = ()
    real_moves: frozenset[date] = frozenset()
    bars_through: date | None = None
    no_data: bool = False

    def clears(self, day: date, factor: float) -> bool:
        """True when Yahoo was asked after `day`, its prices show the same move, and no split on
        record could be it. Yahoo merely listing no split proves nothing: it may be late, or use
        the ticker for another company."""
        if self.on is None or self.on <= day or day not in self.real_moves:
            return False
        return not any(near_split(s, day, factor) for s in self.splits)

    def looked_at(self, day: date) -> bool:
        """True when a check after `day` compared our bar of that day with Yahoo. If the jump is
        still not cleared, another nightly check will hardly do it."""
        return bool(self.on and self.on > day and self.bars_through and self.bars_through >= day)


def near_split(s: Split, day: date, factor: float) -> bool:
    """Is `s` about the change `factor` on `day`, though perhaps dated a little wrong? A wrong
    date also leaves the opposite change behind, so the direction is ignored."""
    ratio = size_of(factor) / size_of(s.ratio)
    return abs((s.ex_date - day).days) <= NEAR_SPLIT_DAYS and size_of(ratio) <= NEAR_SPLIT_SIZE


UNCHECKED = SplitCheck()


@dataclass(frozen=True)
class Jump:
    i: int  # index of the first bar after the jump
    before: date
    on: date
    factor: float  # close / previous close
    split: str | None  # the one-day split it looks like; None for a move that may be, or is, real
    hole: bool  # days are missing between the two bars (over MAX_REF_GAP_DAYS)
    checked: bool  # Yahoo's prices show it too, and no split explains it


def find_jumps(series: list[tuple[date, float]], check: SplitCheck = UNCHECKED) -> list[Jump]:
    """Every close-to-close change of BIG_JUMP or more, one day or across a hole."""
    out = []
    for i in range(1, len(series)):
        (d0, c0), (d1, c1) = series[i - 1], series[i]
        f = c1 / c0
        if size_of(f) < BIG_JUMP:
            continue
        hole = (d1 - d0).days > MAX_REF_GAP_DAYS
        checked = not hole and check.clears(d1, f)
        out.append(Jump(i, d0, d1, f, None if hole or checked else split_guess(f), hole, checked))
    return out


def bad_prices(series: list[tuple[date, float]]) -> list[Jump]:
    """One-day, split-sized jumps that are undone by the next bar: a bad price, not a split."""
    out: list[Jump] = []
    for i in range(1, len(series) - 1):
        (d0, c0), (d1, c1), (d2, c2) = series[i - 1 : i + 2]
        if out and out[-1].i == i - 1:
            continue  # this is the way back
        if max((d1 - d0).days, (d2 - d1).days) > MAX_REF_GAP_DAYS:
            continue
        if split_guess(c1 / c0) and size_of(c2 / c0) <= BACK_TO_LEVEL:
            out.append(Jump(i, d0, d1, c1 / c0, None, False, False))
    return out


def usable_from(series: list[tuple[date, float]], check: SplitCheck = UNCHECKED) -> tuple[int, Jump | None]:
    """(index of the first usable bar, the jump that blocks the numbers).

    Bars after the last split-like one-day jump are on one price basis. If that jump is more
    than a year old (plus the anchor tolerance), every number can be computed from the bars
    after it, so they are used alone. If it is more recent, the jump is returned and the
    caller must withhold. Holes are `comparable_from`'s business: no moving number crosses one."""
    last = next((j for j in reversed(find_jumps(series, check)) if j.split), None)
    if last is None:
        return 0, None
    if last.on > series[-1][0] - YEAR - timedelta(days=MAX_REF_GAP_DAYS):
        return last.i, last
    return last.i, None


def comparable_from(series: list[tuple[date, float]]) -> int:
    """First bar the last close may be compared with directly: the one after the last hole the
    price changed across by BIG_JUMP or more. A split may hide in there, and a Yahoo check only
    looks at one-day moves. (Call it after `usable_from`.)"""
    return next((j.i for j in reversed(find_jumps(series)) if j.hole), 0)


def run_starts(dates: list[date]) -> list[int]:
    """For each bar, the index of the first bar of its unbroken run (no hole over MAX_REF_GAP_DAYS)."""
    out, start = [], 0
    for i, d in enumerate(dates):
        if i and (d - dates[i - 1]).days > MAX_REF_GAP_DAYS:
            start = i
        out.append(start)
    return out


def is_stale(last: date, sessions: list[date], today: date | None = None) -> bool:
    """True when the market has traded STALE_SESSIONS or more days since `last`, or when
    `last` is more than MAX_REF_GAP_DAYS before today (the whole feed has stopped)."""
    if sum(1 for d in sessions if d > last) >= STALE_SESSIONS:
        return True
    return today is not None and (today - last).days > MAX_REF_GAP_DAYS


def closes_of(bars: list[MBar]) -> list[tuple[date, float]]:
    return [(b.d, b.c) for b in bars]

