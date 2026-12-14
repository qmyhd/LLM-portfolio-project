"""Pullback "dots": a pullback to the 10 or 20 SMA inside an uptrend, graded A/B/C, with the
share of past events that were followed by a gain.

Definitions (all on the symbol's own stored daily bars):

Uptrend at bar i : SMA10 > SMA20 > SMA50 and SMA50[i] > SMA50[i-5].
Event at bar i   : uptrend at i, and the bar's low reached the average and its close held
                   at or above it. Level is the SMA20 if low <= SMA20 (and close >= SMA20),
                   else the SMA10 if low <= SMA10 (and close >= SMA10). A cooldown of
                   COOLDOWN bars after an event suppresses repeats from the same dip.
Grade            : points = [level is SMA20] + [close > open] + [volume <= mean volume of the
                   prior 20 bars]. 3 -> A, 2 -> B, 0 or 1 -> C. (An SMA10 touch can reach B at most.)
Win              : close[i+HORIZON] / close[i] - 1 > 0. Events with fewer than HORIZON bars
                   after them are "pending" and excluded from win rates.
"""

from __future__ import annotations

from dataclasses import dataclass

from .bars import MBar
from .indicators import sma_series

HORIZON = 5
COOLDOWN = 3
MIN_SAMPLE = 20  # below this many resolved events the rate is flagged low-confidence


@dataclass(frozen=True)
class Dot:
    i: int
    d: str
    level: int  # 10 or 20
    grade: str  # A, B, C
    win: bool | None  # None = pending


def find_dots(bars: list[MBar], horizon: int = HORIZON) -> list[Dot]:
    closes = [b.c for b in bars]
    s10, s20, s50 = sma_series(closes, 10), sma_series(closes, 20), sma_series(closes, 50)
    dots: list[Dot] = []
    last = -10**9
    for i in range(55, len(bars)):
        a, b_, c = s10[i], s20[i], s50[i]
        prev50 = s50[i - 5]
        if None in (a, b_, c, prev50):
            continue
        if not (a > b_ > c and c > prev50):
            continue
        if i - last <= COOLDOWN:
            continue
        bar = bars[i]
        if bar.l <= b_ and bar.c >= b_:
            level = 20
        elif bar.l <= a and bar.c >= a:
            level = 10
        else:
            continue
        avg_v = sum(x.v for x in bars[i - 20 : i]) / 20
        pts = (level == 20) + (bar.c > bar.o) + (bar.v <= avg_v)
        grade = "A" if pts == 3 else "B" if pts == 2 else "C"
        win = None if i + horizon >= len(bars) else bars[i + horizon].c > bar.c
        dots.append(Dot(i, bar.d.isoformat(), level, grade, win))
        last = i
    return dots


@dataclass(frozen=True)
class DotStats:
    count: int  # resolved events
    win_rate: float | None
    by_grade: dict[str, float | None]
    by_grade_count: dict[str, int]
    pending: int
    low_sample: bool
    today: Dot | None  # a dot on the last bar, if any


def dot_stats(bars: list[MBar], horizon: int = HORIZON) -> DotStats:
    dots = find_dots(bars, horizon)
    done = [d for d in dots if d.win is not None]
    by: dict[str, float | None] = {}
    cnt: dict[str, int] = {}
    for g in "ABC":
        gs = [d for d in done if d.grade == g]
        cnt[g] = len(gs)
        by[g] = sum(d.win for d in gs) / len(gs) if gs else None
    rate = sum(d.win for d in done) / len(done) if done else None
    today = dots[-1] if dots and dots[-1].i == len(bars) - 1 else None
    return DotStats(len(done), rate, by, cnt, len(dots) - len(done), len(done) < MIN_SAMPLE, today)
