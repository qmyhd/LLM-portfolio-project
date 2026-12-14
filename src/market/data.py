"""Database loaders (the only module here that touches SQL). Reuses the trade-story split helpers."""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from datetime import date, timedelta

from src.db import execute_sql
from src.market_data_service import _CRYPTO_SYMBOLS
from src.trade_story.prices import adjust_factor, load_splits
from src.yahoo_history import Split

from .bars import MBar
from .rs import rs_score

UNIVERSE_TTL = 6 * 3600.0
UNIVERSE_DAYS = 420  # calendar days of history: covers 253 trading days
MIN_RECENT_DAYS = 10  # a symbol whose last bar is older than this (vs the newest bar) is stale

_uni_lock = threading.Lock()
_uni: tuple[float, list[float]] | None = None


def load_bars(symbol: str) -> list[MBar]:
    """Split-adjusted OHLCV, oldest first. Prices * factor, volume / factor (a 10:1 split
    multiplies pre-split share volume by 10). Crypto symbols get none (see trade_story.prices)."""
    if symbol.upper() in _CRYPTO_SYMBOLS:
        return []
    rows = execute_sql(
        "SELECT date, open, high, low, close, volume FROM ohlcv_daily "
        "WHERE symbol = :symbol AND close IS NOT NULL AND open IS NOT NULL "
        "AND high IS NOT NULL AND low IS NOT NULL ORDER BY date ASC",
        {"symbol": symbol},
        fetch_results=True,
    )
    splits = load_splits(symbol)
    out = []
    for r in rows:
        m = r._mapping
        f = adjust_factor(splits, m["date"])
        out.append(
            MBar(m["date"], float(m["open"]) * f, float(m["high"]) * f, float(m["low"]) * f,
                 float(m["close"]) * f, float(m["volume"] or 0) / f)
        )
    return out


def universe_scores_from(closes: dict[str, list[tuple[date, float]]], splits: dict[str, list[Split]]) -> list[float]:
    """RS scores for every symbol with >= 253 adjusted closes whose last bar is within
    MIN_RECENT_DAYS of the newest bar in the data. Pure; `load_universe_scores` feeds it."""
    newest = max((s[-1][0] for s in closes.values() if s), default=None)
    scores = []
    for sym, series in closes.items():
        if not series or (newest - series[-1][0]).days > MIN_RECENT_DAYS:
            continue
        sp = splits.get(sym, [])
        sc = rs_score([c * adjust_factor(sp, d) for d, c in series])
        if sc is not None:
            scores.append(sc)
    return scores


def load_universe_scores(force: bool = False) -> list[float]:
    """Cached (6 h) RS scores of every stored symbol. One close query + one splits query."""
    global _uni
    with _uni_lock:
        if not force and _uni and time.monotonic() - _uni[0] < UNIVERSE_TTL:
            return _uni[1]
    since = date.today() - timedelta(days=UNIVERSE_DAYS)
    rows = execute_sql(
        "SELECT symbol, date, close FROM ohlcv_daily WHERE date >= :since AND close IS NOT NULL "
        "ORDER BY symbol, date",
        {"since": since},
        fetch_results=True,
    )
    closes: dict[str, list[tuple[date, float]]] = defaultdict(list)
    for r in rows:
        m = r._mapping
        closes[m["symbol"]].append((m["date"], float(m["close"])))
    sp_rows = execute_sql("SELECT symbol, ex_date, ratio FROM stock_splits ORDER BY ex_date", {}, fetch_results=True)
    splits: dict[str, list[Split]] = defaultdict(list)
    for r in sp_rows:
        m = r._mapping
        splits[m["symbol"]].append(Split(m["ex_date"], float(m["ratio"])))
    scores = universe_scores_from(closes, splits)
    with _uni_lock:
        _uni = (time.monotonic(), scores)
    return scores
