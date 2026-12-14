"""
Stock vitals: GET /stocks/{ticker}/vitals.

Public numbers only: every field is a per-share level, a percentage, a ratio or a count
computed from stored daily market bars. Nothing here reads orders, positions or notes, so
there is nothing to redact; the fields are still registered in app/privacy.py PUBLIC so the
registry sweep covers them. The payload is identical for every viewer, so the cache key is
the symbol alone.
"""

import threading
import time
from typing import Any

from fastapi import APIRouter, Path, Request
from pydantic import BaseModel

from app.routes.stocks import _validate_ticker
from src.market.data import load_bars, load_universe_scores
from src.market.vitals import compute_vitals

router = APIRouter()
VITALS_TTL = 300.0
_CACHE_MAX = 256
_cache: dict[str, tuple[float, "Vitals"]] = {}
_lock = threading.Lock()


class VTrend(BaseModel):
    state: str
    strength: int | None = None
    strengthLabel: str | None = None
    ageBars: int


class VMarket(BaseModel):
    state: str
    symbol: str


class VSma(BaseModel):
    n: int
    value: float | None = None
    pctAbove: float | None = None


class VAtr(BaseModel):
    value: float | None = None
    pct: float | None = None


class VStretch(BaseModel):
    atrMultiple: float | None = None
    label: str | None = None


class VRange(BaseModel):
    avgPct: float | None = None
    todayPct: float | None = None
    ratio: float | None = None
    label: str | None = None


class VVolume(BaseModel):
    relative: float | None = None
    label: str | None = None
    today: float | None = None
    avg: float | None = None
    dollarToday: float | None = None
    dollarAvg: float | None = None
    buyPressure: float | None = None


class VPastYear(BaseModel):
    ret: float | None = None
    spyRet: float | None = None
    vsMarket: float | None = None


class VRs(BaseModel):
    rating: int | None = None
    score: float | None = None
    universe: int


class VGrade(BaseModel):
    grade: str
    count: int
    winRate: float | None = None


class VDotToday(BaseModel):
    grade: str
    level: int


class VPullbacks(BaseModel):
    horizonBars: int
    count: int
    pending: int
    winRate: float | None = None
    lowSample: bool
    byGrade: list[VGrade]
    today: VDotToday | None = None


class VStratTf(BaseModel):
    tf: str
    type: str
    sequence: list[str]
    color: str | None = None


class VStrike(BaseModel):
    kind: str
    barsAgo: int
    date: str


class VPatterns(BaseModel):
    timeframes: list[VStratTf]
    ftfc: str | None = None
    threeLineStrike: VStrike | None = None


class VEarnings(BaseModel):
    days: int
    date: str


class Vitals(BaseModel):
    ticker: str
    enough: bool
    bars: int
    asOf: str | None = None
    close: float | None = None
    trend: VTrend | None = None
    market: VMarket | None = None
    sma: list[VSma] = []
    atr: VAtr | None = None
    stretch20: VStretch | None = None
    stretch50: VStretch | None = None
    range: VRange | None = None
    volume: VVolume | None = None
    pctFromHigh52w: float | None = None
    pastYear: VPastYear | None = None
    rs: VRs | None = None
    pullbacks: VPullbacks | None = None
    patterns: VPatterns | None = None
    earnings: VEarnings | None = None


def build_vitals(symbol: str) -> Vitals:
    bars = load_bars(symbol)
    spy = load_bars("SPY") if symbol != "SPY" else bars
    raw: dict[str, Any] = compute_vitals(bars, spy, load_universe_scores() if len(bars) >= 253 else [])
    return Vitals(ticker=symbol, **raw)


def cached_vitals(symbol: str) -> Vitals:
    with _lock:
        hit = _cache.get(symbol)
        if hit and time.monotonic() - hit[0] < VITALS_TTL:
            return hit[1]
    v = build_vitals(symbol)
    with _lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.pop(min(_cache, key=lambda k: _cache[k][0]), None)
        _cache[symbol] = (time.monotonic(), v)
    return v


def clear_vitals_cache() -> None:
    with _lock:
        _cache.clear()


@router.get("/{ticker}/vitals", response_model=Vitals)
def get_vitals(request: Request, ticker: str = Path(..., description="Ticker symbol, with or without a leading $")) -> Vitals:
    """Technical vitals from stored daily bars. A plain `def` (blocking SQL runs in the
    threadpool). An unknown symbol is a 200 with `enough: false`."""
    return cached_vitals(_validate_ticker(ticker.strip().lstrip("$")))
