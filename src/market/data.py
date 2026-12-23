"""Database loaders (the only module here that touches SQL). Reuses the trade-story split helpers."""

from __future__ import annotations

import math
import threading
import time
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta

from src.db import execute_sql
from src.market_data_service import _CRYPTO_SYMBOLS
from src.trade_story.prices import ET, adjust_factor, load_splits
from src.yahoo_history import Split

from .bars import MBar, clean_bars
from .quality import UNCHECKED, SplitCheck, bad_prices, comparable_from, is_stale, usable_from
from .rs import rs_score

UNIVERSE_TTL = 6 * 3600.0
UNIVERSE_DAYS = 420  # calendar days of history: covers the one-year anchor and its tolerance

_uni_lock = threading.Lock()  # held while loading, so concurrent requests share one load
_uni: tuple[float, dict[str, float]] | None = None


def splits_loaded() -> bool:
    """False until some symbol's splits have been read from Yahoo: stock_splits (migration 082)
    or split_checks (083) is missing, or split_checks holds no check Yahoo answered. Rows in stock_splits alone prove
    nothing, and none of these means "no splits", so no vitals may be computed."""
    exists = execute_sql(
        "SELECT to_regclass('public.stock_splits') IS NOT NULL "
        "AND to_regclass('public.split_checks') IS NOT NULL AS ok",
        {},
        fetch_results=True,
    )
    if not exists or not exists[0]._mapping["ok"]:
        return False
    rows = execute_sql("SELECT EXISTS (SELECT 1 FROM split_checks WHERE checked_at IS NOT NULL) AS ok", {}, fetch_results=True)
    return bool(rows and rows[0]._mapping["ok"])


_CHECK_COLUMNS = "checked_at, real_moves, bars_through, no_data_at"


def _split_check(m) -> SplitCheck:
    """From a split_checks row; the splits on record are added by the caller."""
    at = m["checked_at"]
    return SplitCheck(
        at.astimezone(ET).date() if at else None,
        real_moves=frozenset(m["real_moves"] or ()),
        bars_through=m["bars_through"],
        no_data=m["no_data_at"] is not None,
    )


def load_split_check(symbol: str) -> SplitCheck:
    """The symbol's splits on record and what its last Yahoo check found."""
    rows = execute_sql(
        f"SELECT {_CHECK_COLUMNS} FROM split_checks WHERE symbol = :symbol", {"symbol": symbol}, fetch_results=True
    )
    check = _split_check(rows[0]._mapping) if rows else UNCHECKED
    return replace(check, splits=tuple(load_splits(symbol)))


def load_bars(symbol: str) -> list[MBar]:
    """Split-adjusted OHLCV, oldest first, without unusable rows (see `clean_bars`). Prices *
    factor, volume / factor (a 10:1 split multiplies pre-split share volume by 10). Crypto
    symbols get none (see trade_story.prices)."""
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
    return clean_bars(out)


def universe_scores_from(
    closes: dict[str, list[tuple[date, float]]], splits: dict[str, list[Split]], checks: dict[str, SplitCheck]
) -> dict[str, float]:
    """RS score per symbol. Left out: crypto, symbols that stopped updating, symbols with no bar
    near an anchor date, and symbols whose past year holds a jump that looks like an unrecorded
    split or a big change across a hole. `checks`: each symbol's Yahoo check. Pure; `load_universe_scores` feeds it."""
    series = {}
    for sym, raw in closes.items():
        if sym.upper() in _CRYPTO_SYMBOLS:
            continue
        sp = splits.get(sym, [])
        s = [(d, c * adjust_factor(sp, d)) for d, c in raw if math.isfinite(c) and c > 0]
        bad = {j.i for j in bad_prices(s)}
        s = [x for i, x in enumerate(s) if i not in bad]
        if s:
            series[sym] = s
    sessions = [d for d, _ in series["SPY"]] if "SPY" in series else sorted({d for s in series.values() for d, _ in s})
    scores = {}
    for sym, s in series.items():
        if is_stale(s[-1][0], sessions):
            continue
        start, blocked = usable_from(s, replace(checks.get(sym, UNCHECKED), splits=tuple(splits.get(sym, []))))
        if blocked:
            continue
        s = s[start:]
        s = s[comparable_from(s):]
        sc = rs_score([d for d, _ in s], [c for _, c in s])
        if sc is not None:
            scores[sym] = sc
    return scores


def _query_universe_scores() -> dict[str, float]:
    """One query each for closes, splits and split checks."""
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
    checks = {
        r._mapping["symbol"]: _split_check(r._mapping)
        for r in execute_sql(f"SELECT symbol, {_CHECK_COLUMNS} FROM split_checks", {}, fetch_results=True)
    }
    return universe_scores_from(closes, splits, checks)


def load_universe_scores(force: bool = False) -> dict[str, float]:
    """Cached (6 h) RS score of every rankable stored symbol. Requests that arrive while it
    loads wait for that load instead of starting their own."""
    global _uni
    with _uni_lock:
        if force or _uni is None or time.monotonic() - _uni[0] >= UNIVERSE_TTL:
            _uni = (time.monotonic(), _query_universe_scores())
        return _uni[1]
