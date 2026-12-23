"""Pullback "dots": a pullback to the 10 or 20 SMA inside an uptrend, graded A/B/C, with the
share that closed higher HORIZON bars later, next to the same share for any day.

Definitions (all on the symbol's own stored daily bars):

Uptrend at bar i : SMA10 > SMA20 > SMA50 and SMA50[i] > SMA50[i-5].
Event at bar i   : uptrend at i, and the bar's low reached the average and its close held
                   at or above it. Level is the SMA20 if low <= SMA20 (and close >= SMA20),
                   else the SMA10 if low <= SMA10 (and close >= SMA10). A cooldown of
                   COOLDOWN bars after an event suppresses repeats from the same dip.
Grade            : points = [level is SMA20] + [close > open] + [volume <= mean volume of the
                   prior 20 bars]. 3 -> A, 2 -> B, 0 or 1 -> C. (An SMA10 touch can reach B at
                   most.) A missing (0) volume never earns the volume point.
Win              : close[i+HORIZON] > close[i]. Events with fewer than HORIZON bars after them
                   are "pending".
Gap rule         : the LOOKBACK bars before i and the HORIZON bars after it must hold no hole
                   longer than trade_story's MAX_REF_GAP_DAYS. Otherwise there is no event, or
                   an event with no outcome.
Base rate        : the same "closed higher HORIZON bars later" share over EVERY bar that passes
                   the gap rule, dot or not. A rising stock wins often on any day; only the
                   difference says anything about the dots.
Edge             : 'above' / 'below' when the base rate falls outside the 95% Wilson score
                   interval of the dots' win rate, else None (the difference is noise).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .bars import MBar
from .indicators import sma_series
from .quality import run_starts

HORIZON = 5
COOLDOWN = 3
LOOKBACK = 55  # SMA50 five bars ago
MIN_SAMPLE = 20  # below this many resolved events no rate is given
Z95 = 1.96


@dataclass(frozen=True)
class Dot:
    i: int
    d: str
    level: int  # 10 or 20
    grade: str  # A, B, C
    win: bool | None  # None = no outcome
    pending: bool = False  # no outcome yet (None and not pending = the days after it are missing)


def _won(bars: list[MBar], runs: list[int], i: int, horizon: int) -> bool | None:
    j = i + horizon
    if j >= len(bars) or runs[j] != runs[i]:
        return None
    return bars[j].c > bars[i].c


def find_dots(bars: list[MBar], horizon: int = HORIZON) -> list[Dot]:
    closes = [b.c for b in bars]
    runs = run_starts([b.d for b in bars])
    s10, s20, s50 = sma_series(closes, 10), sma_series(closes, 20), sma_series(closes, 50)
    dots: list[Dot] = []
    last = -(10**9)
    for i in range(LOOKBACK, len(bars)):
        if i - runs[i] < LOOKBACK or i - last <= COOLDOWN:
            continue
        a, b_, c, prev50 = s10[i], s20[i], s50[i], s50[i - 5]
        if not (a > b_ > c and c > prev50):
            continue
        bar = bars[i]
        if bar.l <= b_ and bar.c >= b_:
            level = 20
        elif bar.l <= a and bar.c >= a:
            level = 10
        else:
            continue
        avg_v = sum(x.v for x in bars[i - 20 : i]) / 20
        pts = (level == 20) + (bar.c > bar.o) + (0 < bar.v <= avg_v)
        grade = "A" if pts == 3 else "B" if pts == 2 else "C"
        win = _won(bars, runs, i, horizon)
        pending = win is None and i + horizon >= len(bars)
        dots.append(Dot(i, bar.d.isoformat(), level, grade, win, pending))
        last = i
    return dots


def base_rate(bars: list[MBar], horizon: int = HORIZON) -> tuple[float | None, int]:
    """(share of all eligible bars that closed higher `horizon` bars later, how many)."""
    runs = run_starts([b.d for b in bars])
    wins = [_won(bars, runs, i, horizon) for i in range(LOOKBACK, len(bars)) if i - runs[i] >= LOOKBACK]
    done = [w for w in wins if w is not None]
    return (sum(done) / len(done) if done else None), len(done)


def wilson(wins: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval for a proportion."""
    p, zz = wins / n, z * z
    mid = (p + zz / (2 * n)) / (1 + zz / n)
    half = z * math.sqrt(p * (1 - p) / n + zz / (4 * n * n)) / (1 + zz / n)
    return mid - half, mid + half


def edge_against(ci: tuple[float, float], base: float | None) -> str | None:
    if base is None or ci[0] <= base <= ci[1]:
        return None
    return "above" if base < ci[0] else "below"


@dataclass(frozen=True)
class DotStats:
    count: int  # resolved events
    win_rate: float | None  # None under MIN_SAMPLE, like each grade's rate
    ci: tuple[float, float] | None  # 95% Wilson interval of win_rate
    base_rate: float | None
    base_count: int
    edge: str | None  # 'above', 'below' or None (inside noise, or too few events)
    by_grade: dict[str, float | None]
    by_grade_count: dict[str, int]
    pending: int
    low_sample: bool
    today: Dot | None  # a dot on the last bar, if any


def _rate(dots: list[Dot]) -> float | None:
    return sum(bool(d.win) for d in dots) / len(dots) if len(dots) >= MIN_SAMPLE else None


def dot_stats(bars: list[MBar], horizon: int = HORIZON) -> DotStats:
    dots = find_dots(bars, horizon)
    done = [d for d in dots if d.win is not None]
    graded = {g: [d for d in done if d.grade == g] for g in "ABC"}
    base, base_n = base_rate(bars, horizon)
    rate = _rate(done)
    ci = None if rate is None else wilson(sum(bool(d.win) for d in done), len(done))
    return DotStats(
        count=len(done),
        win_rate=rate,
        ci=ci,
        base_rate=base,
        base_count=base_n,
        edge=None if ci is None else edge_against(ci, base),
        by_grade={g: _rate(ds) for g, ds in graded.items()},
        by_grade_count={g: len(ds) for g, ds in graded.items()},
        pending=sum(d.pending for d in dots),
        low_sample=len(done) < MIN_SAMPLE,
        today=dots[-1] if dots and dots[-1].i == len(bars) - 1 else None,
    )
