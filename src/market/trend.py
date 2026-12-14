"""Trend state, strength and age on daily bars."""

from __future__ import annotations

from dataclasses import dataclass

from .bars import MBar
from .indicators import adx_series, sma_series

BULLISH, BEARISH, CHOPPY = "bullish", "bearish", "choppy"


def trend_states(bars: list[MBar]) -> list[str | None]:
    """State per bar (None until SMA50 exists).
    bullish: close > SMA20 and SMA20 > SMA50
    bearish: close < SMA20 and SMA20 < SMA50
    choppy:  anything else."""
    closes = [b.c for b in bars]
    s20, s50 = sma_series(closes, 20), sma_series(closes, 50)
    out: list[str | None] = []
    for b, a, c in zip(bars, s20, s50, strict=False):
        if a is None or c is None:
            out.append(None)
        elif b.c > a and a > c:
            out.append(BULLISH)
        elif b.c < a and a < c:
            out.append(BEARISH)
        else:
            out.append(CHOPPY)
    return out


def strength_label(adx: float) -> str:
    """ADX buckets: <20 weak, <40 moderate, <60 strong, else very strong."""
    if adx < 20:
        return "Weak"
    if adx < 40:
        return "Moderate"
    if adx < 60:
        return "Strong"
    return "Very strong"


@dataclass(frozen=True)
class Trend:
    state: str
    strength: int | None  # ADX(14) clamped to 0..100
    strength_label: str | None
    age: int  # consecutive bars, ending at the last bar, in the same state


def trend(bars: list[MBar]) -> Trend | None:
    st = trend_states(bars)
    if not st or st[-1] is None:
        return None
    age = 0
    for s in reversed(st):
        if s != st[-1]:
            break
        age += 1
    adx = adx_series(bars)[-1]
    strength = None if adx is None else max(0, min(100, round(adx)))
    return Trend(st[-1], strength, None if adx is None else strength_label(adx), age)
