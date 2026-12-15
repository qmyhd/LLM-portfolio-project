"""Split-adjusted daily bars and trading-day helpers for trade stories.

Bars are stored raw; splits (new shares per old share) are applied here.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from src.db import execute_sql
from src.market_data_service import _CRYPTO_SYMBOLS
from src.swr_cache import SwrCache
from src.yahoo_history import Split

ET = ZoneInfo("America/New_York")
MARKET_CLOSE_HOUR = 16
MAX_REF_GAP_DAYS = 6


@dataclass(frozen=True)
class Bar:
    d: date
    c: float
    h: float
    l: float


@dataclass(frozen=True)
class Forward:
    ret: float | None
    why: str | None
    j: int | None


def adjust_factor(splits: list[Split], on: date) -> float:
    """1 / product(ratio for splits with ex_date > on)."""
    prod = 1.0
    for s in splits:
        if s.ex_date > on:
            prod *= s.ratio
    return 1.0 / prod


def adjust_price(price: float, on: date, splits: list[Split]) -> float:
    return price * adjust_factor(splits, on)


def adjust_quantity(qty: float, on: date, splits: list[Split]) -> float:
    return qty / adjust_factor(splits, on)


def load_splits(symbol: str) -> list[Split]:
    rows = execute_sql(
        "SELECT ex_date, ratio FROM stock_splits WHERE symbol = :symbol ORDER BY ex_date",
        {"symbol": symbol},
        fetch_results=True,
    )
    return [Split(r._mapping["ex_date"], float(r._mapping["ratio"])) for r in rows]


# Read by several routes of one page; new splits arrive with the nightly run.
_splits_cache = SwrCache(
    "stock splits", lambda syms: _query_splits(syms), fresh=300, fail=0, maxsize=2000, raises=True
)


def load_splits_by_symbol(symbols: list[str]) -> dict[str, list[Split]]:
    """Splits for many symbols in one query, ordered by ex_date: {symbol: [Split, ...]}.
    Remembered for five minutes. Symbols without splits are left out.

    Empty when `stock_splits` does not exist yet (migration 082 not applied), so callers
    fall back to raw closes, as before this table existed.
    """
    return {sym: hit.value for sym, hit in _splits_cache.get_many(symbols).items() if hit.value}


def _query_splits(symbols: list[str]) -> dict[str, list[Split]]:
    exists = execute_sql(
        "SELECT to_regclass('public.stock_splits') IS NOT NULL AS ok", {}, fetch_results=True
    )
    if not exists or not exists[0]._mapping["ok"]:
        return {}  # not "no splits": asked again next time
    rows = execute_sql(
        "SELECT symbol, ex_date, ratio FROM stock_splits WHERE symbol = ANY(:symbols) "
        "ORDER BY symbol, ex_date",
        {"symbols": list(symbols)},
        fetch_results=True,
    )
    out: dict[str, list[Split]] = {sym: [] for sym in symbols}
    for r in rows or []:
        m = r._mapping
        out.setdefault(m["symbol"], []).append(Split(m["ex_date"], float(m["ratio"])))
    return out


def adjust_series(series: dict[str, float], splits: list[Split]) -> dict[str, float]:
    """{iso_date: raw close} -> the same closes on today's share basis.

    Raw closes before a split are on the old share count; holding today's quantity fixed
    against them shows a cliff (-90% on a 10-for-1) on the ex-date. No splits, no change.
    """
    if not splits:
        return series
    return {d: c * adjust_factor(splits, date.fromisoformat(d)) for d, c in series.items()}


def load_bars(symbol: str) -> list[Bar]:
    """Split-adjusted daily bars. Crypto symbols get none: `ohlcv_daily` holds equity bars,
    and Yahoo maps SOL, BTC, LINK... to unrelated stocks, so a crypto story shows "no price data"."""
    if symbol.upper() in _CRYPTO_SYMBOLS:
        return []
    rows = execute_sql(
        "SELECT date, high, low, close FROM ohlcv_daily "
        "WHERE symbol = :symbol AND close IS NOT NULL ORDER BY date ASC",
        {"symbol": symbol},
        fetch_results=True,
    )
    splits = load_splits(symbol)
    bars = []
    for r in rows:
        m = r._mapping
        close = _finite(m["close"])
        if close is None:  # NaN close: no usable bar (NaN is not valid JSON either)
            continue
        # high/low are nullable: fall back to the close rather than fail the whole story
        high = _finite(m["high"]) or close
        low = _finite(m["low"]) or close
        f = adjust_factor(splits, m["date"])
        bars.append(Bar(m["date"], close * f, max(high, close) * f, min(low, close) * f))
    return bars


def _finite(v) -> float | None:
    if v is None:
        return None
    f = float(v)
    return f if math.isfinite(f) and f > 0 else None


def et_parts(ts: datetime) -> tuple[date, int]:
    local = ts.astimezone(ET)
    return local.date(), local.hour


def ref_index(bars: list[Bar], posted_at: datetime) -> int | None:
    """Last close printed before the post. Before 4 PM ET that excludes the
    post's own date; from 4 PM on it includes it. None if before the first
    bar or the bar is more than 6 calendar days before the post (a gap)."""
    d, hour = et_parts(posted_at)
    dates = [b.d for b in bars]
    pos = bisect_right(dates, d) if hour >= MARKET_CLOSE_HOUR else bisect_left(dates, d)
    if pos == 0:
        return None
    i = pos - 1
    if (d - bars[i].d).days > MAX_REF_GAP_DAYS:
        return None
    return i


def fill_index(bars: list[Bar], executed_at: datetime) -> int | None:
    """Last bar on or before the fill's ET date."""
    d, _ = et_parts(executed_at)
    pos = bisect_right([b.d for b in bars], d)
    return pos - 1 if pos else None


def spans_gap(first: date, last: date, sessions: int) -> bool:
    """True when `sessions` trading days took so many calendar days that bars must be missing."""
    return (last - first).days > sessions * 1.6 + 6


def forward(bars: list[Bar], i: int, n: int, base: float) -> Forward:
    j = i + n
    if j >= len(bars):
        return Forward(None, "not yet", None)
    if spans_gap(bars[i].d, bars[j].d, n):
        return Forward(None, "price gap", None)
    return Forward(bars[j].c / base - 1, None, j)


def gaps(bars: list[Bar]) -> list[tuple[date, date]]:
    return [
        (a.d, b.d)
        for a, b in zip(bars, bars[1:])
        if (b.d - a.d).days > MAX_REF_GAP_DAYS
    ]
