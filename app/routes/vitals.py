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
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Path, Request
from pydantic import BaseModel

from app.routes.stocks import _validate_ticker
from src.market.data import load_bars, load_split_check, load_universe_scores, splits_loaded
from src.market.rs import rs_score
from src.market.vitals import compute_vitals, unavailable
from src.trade_story.prices import ET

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
    closeLocation: float | None = None  # 0 = closes at the low of the day, 1 = at the high (volume-weighted)


class VPastYear(BaseModel):
    ret: float | None = None
    spyRet: float | None = None
    vsMarket: float | None = None


class VRs(BaseModel):
    rating: int | None = None
    score: float | None = None
    rank: int | None = None  # 1 = strongest of `universe` names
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
    winRate: float | None = None  # None under 20 resolved dots
    ciLow: float | None = None  # 95% Wilson interval of winRate
    ciHigh: float | None = None
    baseRate: float | None = None  # the same share for any day
    baseCount: int
    edge: Literal["above", "below"] | None = None  # None = the difference is noise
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
    enough: bool  # False = no numbers; `status` says why and `reason` is the sentence to show
    status: Literal["ok", "short", "withheld", "unavailable"]
    reason: str | None = None
    stale: bool = False
    cautions: list[str] = []  # plain sentences to show above the numbers; usually empty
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
    highSince: str | None = None  # set when the history is shorter than a year
    pastYear: VPastYear | None = None
    rs: VRs | None = None
    pullbacks: VPullbacks | None = None
    patterns: VPatterns | None = None
    earnings: VEarnings | None = None


def build_vitals(symbol: str) -> Vitals:
    if not splits_loaded():
        return Vitals(ticker=symbol, **unavailable())
    bars = load_bars(symbol)
    spy = load_bars("SPY") if bars and symbol != "SPY" else None
    others: list[float] = []
    if rs_score([b.d for b in bars], [b.c for b in bars]) is not None:
        others = [s for sym, s in load_universe_scores().items() if sym != symbol]
    raw: dict[str, Any] = compute_vitals(
        bars, spy, others, today=datetime.now(ET).date(), check=load_split_check(symbol)
    )
    return Vitals(ticker=symbol, **raw)


def cached_vitals(symbol: str) -> Vitals:
    with _lock:
        hit = _cache.get(symbol)
        if hit and time.monotonic() - hit[0] < VITALS_TTL:
            return hit[1]
    v = build_vitals(symbol)
    if v.status == "unavailable":
        return v  # look again on the next request, so loading the splits takes effect at once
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
