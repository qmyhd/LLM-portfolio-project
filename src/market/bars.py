"""The bar type the market package computes on, plus weekly/monthly aggregation."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date


@dataclass(frozen=True)
class MBar:
    d: date
    o: float
    h: float
    l: float  # noqa: E741
    c: float
    v: float


def clean_bars(bars: list[MBar]) -> list[MBar]:
    """Drop bars with a non-finite or non-positive price (Postgres NaN passes IS NOT NULL);
    an unusable volume becomes 0, which the volume numbers treat as unknown."""
    out = []
    for b in bars:
        if not all(math.isfinite(p) and p > 0 for p in (b.o, b.h, b.l, b.c)):
            continue
        out.append(b if math.isfinite(b.v) and b.v >= 0 else replace(b, v=0.0))
    return out


def aggregate(bars: list[MBar], key) -> list[MBar]:
    """Group consecutive daily bars by `key(date)`: open of the first, close of the last,
    highest high, lowest low, summed volume. The last group may be an incomplete period."""
    out: list[MBar] = []
    cur: list[MBar] = []
    cur_key = None
    for b in bars:
        k = key(b.d)
        if cur and k != cur_key:
            out.append(_merge(cur))
            cur = []
        cur_key = k
        cur.append(b)
    if cur:
        out.append(_merge(cur))
    return out


def _merge(g: list[MBar]) -> MBar:
    return MBar(g[-1].d, g[0].o, max(b.h for b in g), min(b.l for b in g), g[-1].c, sum(b.v for b in g))


def week_key(d: date) -> tuple[int, int]:
    iso = d.isocalendar()
    return (iso[0], iso[1])


def month_key(d: date) -> tuple[int, int]:
    return (d.year, d.month)


def weekly(bars: list[MBar]) -> list[MBar]:
    return aggregate(bars, week_key)


def monthly(bars: list[MBar]) -> list[MBar]:
    return aggregate(bars, month_key)
