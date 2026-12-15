"""Synthetic bars for the vitals tests: weekday calendars, random walks, splits and holes."""

import random
from datetime import date, timedelta

from src.market.bars import MBar

END = date(2026, 12, 11)  # a Friday


def weekdays(n, end=END):
    """The n weekdays ending at `end`, oldest first."""
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def walk(n, seed=1, mu=0.0, sigma=0.02, end=END, start=100.0):
    """A random walk with honest intraday ranges (six steps a day) and random volume: no edge by construction."""
    r = random.Random(seed)
    c, out = start, []
    for d in weekdays(n, end):
        path = [c]
        for _ in range(6):
            path.append(path[-1] * (1 + r.gauss(mu / 6, sigma / 6**0.5)))
        out.append(MBar(d, c, max(path), min(path), path[-1], r.uniform(5e5, 15e5)))
        c = path[-1]
    return out


def ramp_bars(n, start=100.0, step=1.0, end=END, vol=1000.0):
    ds = weekdays(n, end)
    cs = [start + step * i for i in range(n)]
    return [MBar(d, c - step, max(c, c - step) + 0.5, min(c, c - step) - 0.5, c, vol) for d, c in zip(ds, cs, strict=True)]


def scale_from(bars, i, factor):
    """Bars from index i on trade at price * factor (an unrecorded split, or a real jump)."""
    return [
        b if k < i else MBar(b.d, b.o * factor, b.h * factor, b.l * factor, b.c * factor, b.v / factor)
        for k, b in enumerate(bars)
    ]


def flat_at(bars, i):
    """Make bar i open and close at the previous close, so a factor applied from i is exact."""
    p = bars[i - 1].c
    out = list(bars)
    shift = p / bars[i].c
    for k in range(i, len(bars)):
        b = bars[k]
        out[k] = MBar(b.d, b.o * shift, b.h * shift, b.l * shift, b.c * shift, b.v)
    return out


def jump_at(bars, i, factor):
    """Close[i] / close[i-1] is exactly `factor`; everything else keeps its shape."""
    return scale_from(flat_at(bars, i), i, factor)


def without(bars, start, end):
    """Drop bars dated in [start, end]: a hole in the stored history."""
    return [b for b in bars if not (start <= b.d <= end)]
