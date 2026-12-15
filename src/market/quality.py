"""Can these bars support a number? Jumps that look like unrecorded splits, holes, and staleness.

Everything here takes split-adjusted data, so a jump it reports is one that no recorded
split explains (or that a wrongly dated one caused).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from src.trade_story.prices import MAX_REF_GAP_DAYS

from .bars import MBar

YEAR = timedelta(days=365)

# Ratios a one-day price change is compared with. A split-day close is the ratio times that
# day's ordinary move, so +-6% covers about two standard deviations for a typical stock and
# still leaves x2.54, x2.77 and x0.36 (moves that can be real) outside the 2 and 3 bands.
WHOLE_RATIOS = (2, 3, 4, 5, 6, 7, 8)
SPLIT_TOLERANCE = 0.06
# 3-for-2 gets a tighter band: a real one-day move of a third is far more common than that split.
THREE_FOR_TWO_TOLERANCE = 0.03
# From here up every jump is treated as a split: splits get this big, one-day moves almost never do.
ALWAYS_SPLIT = 9.0
# -29% / +40%. Low enough that a 3-for-2 split on a +-7% day still gets a caution.
BIG_JUMP = 1.4

# A symbol one session behind SPY is ordinary feed lag; two is stale.
STALE_SESSIONS = 2


def split_guess(factor: float) -> str | None:
    """'10-for-1 split' / '1-for-20 reverse split' when close / previous close sits near a
    common split ratio (or its inverse), else None."""
    if factor <= 0:
        return None
    size = max(factor, 1 / factor)
    n, per = None, 1
    if size >= ALWAYS_SPLIT:
        n = round(size)
    elif abs(size / 1.5 - 1) <= THREE_FOR_TWO_TOLERANCE:
        n, per = 3, 2
    else:
        n = next((r for r in WHOLE_RATIOS if abs(size / r - 1) <= SPLIT_TOLERANCE), None)
    if n is None:
        return None
    return f"{n}-for-{per} split" if factor < 1 else f"{per}-for-{n} reverse split"


@dataclass(frozen=True)
class Jump:
    i: int  # index of the first bar after the jump
    before: date
    on: date
    factor: float  # close / previous close
    split: str | None  # the split it looks like, or None for a move that may be real
    hole: bool  # days are missing between the two bars (over MAX_REF_GAP_DAYS)


def find_jumps(series: list[tuple[date, float]]) -> list[Jump]:
    """Every close-to-close change near a split ratio, plus other changes of BIG_JUMP or more.
    Across a hole only the split-like ones count: a big move over months is ordinary."""
    out = []
    for i in range(1, len(series)):
        (d0, c0), (d1, c1) = series[i - 1], series[i]
        f = c1 / c0
        guess = split_guess(f)
        hole = (d1 - d0).days > MAX_REF_GAP_DAYS
        if guess or (not hole and max(f, 1 / f) >= BIG_JUMP):
            out.append(Jump(i, d0, d1, f, guess, hole))
    return out


def usable_from(series: list[tuple[date, float]]) -> tuple[int, Jump | None]:
    """(index of the first usable bar, the jump that blocks the numbers).

    Bars after the last split-like one-day jump are on one price basis. If that jump is more
    than a year old (plus the anchor tolerance), every number can be computed from the bars
    after it, so they are used alone. If it is more recent, the jump is returned and the
    caller must withhold. Holes are `comparable_from`'s business: no moving number crosses one."""
    last = next((j for j in reversed(find_jumps(series)) if j.split and not j.hole), None)
    if last is None:
        return 0, None
    if last.on > series[-1][0] - YEAR - timedelta(days=MAX_REF_GAP_DAYS):
        return last.i, last
    return last.i, None


def comparable_from(series: list[tuple[date, float]]) -> int:
    """First bar the last close may be compared with directly: the one after the last
    split-like change, including one across a hole (a split may hide in there)."""
    return next((j.i for j in reversed(find_jumps(series)) if j.split), 0)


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

