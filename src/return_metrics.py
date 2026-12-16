"""Trailing returns and volatility, from stored daily bars first.

`ohlcv_daily` answers for every equity in one query. Yahoo is asked only for what the stored
bars cannot say (crypto, a short or stale history, an unexplained split-sized jump), as one
background job that never holds up the caller unless it asks to wait.

Definitions, all on finished sessions and split-adjusted closes (dividends not included):
- return over n sessions: last close vs the close n sessions earlier (5, 21, 63, 252), in percent;
- volatility over n closes: sample standard deviation of their daily changes x sqrt(252), in percent.
A window whose bars span too many calendar days (trade_story.prices.forward's gap rule) is None.
"""

from __future__ import annotations

import logging
import math
import statistics
from datetime import date, datetime

from src.db import execute_sql
from src.market.quality import bad_prices, comparable_from, is_stale, usable_from
from src.market_data_service import _CRYPTO_SYMBOLS, get_yahoo_return_metrics
from src.swr_cache import SwrCache
from src.trade_story.prices import ET, adjust_factor, load_splits_by_symbol, spans_gap

logger = logging.getLogger(__name__)

RETURN_SESSIONS = {"return1w": 5, "return1m": 21, "return3m": 63, "return1y": 252}
VOLATILITY_CLOSES = {"volatility30d": 30, "volatility90d": 90}
_BARS_NEEDED = max(RETURN_SESSIONS.values()) + 1

_BARS_SQL = """
SELECT s.symbol, b.date, b.close
FROM unnest(CAST(:symbols AS text[])) AS s(symbol)
CROSS JOIN LATERAL (
    SELECT o.date, o.close
    FROM ohlcv_daily o
    WHERE o.symbol = s.symbol AND o.close IS NOT NULL
    ORDER BY o.date DESC
    LIMIT :bars
) b
"""

Series = list[tuple[date, float]]

_stored_cache = SwrCache(
    "stored returns", lambda syms: stored_return_metrics(syms), fresh=3600, keep=6 * 3600, miss=600, fail=0, raises=True
)


def get_return_metrics_batch(
    symbols: list[str], need: tuple[str, ...] = ("return1w",), wait: float | None = 0
) -> dict[str, dict]:
    """{symbol: {return1w, return1m, return3m, return1y, volatility30d, volatility90d}}.

    Stored bars answer first. A symbol missing any of `need` is also asked of Yahoo, whose
    numbers fill only what is None. `wait` is for Yahoo alone (see market_data_service); with 0
    the first call leaves the gaps None and a later one has them.
    """
    symbols = list(dict.fromkeys(s.upper().strip() for s in symbols))
    stored: dict[str, dict] = {}
    equities = [s for s in symbols if s not in _CRYPTO_SYMBOLS]
    ask = [s for s in symbols if s in _CRYPTO_SYMBOLS]
    try:
        stored = {sym: hit.value for sym, hit in _stored_cache.get_many(equities).items()}
        ask += [s for s in equities if any(stored.get(s, {}).get(f) is None for f in need)]
    except Exception:
        logger.warning("Could not compute returns from stored bars", exc_info=True)
    out = dict(stored)
    for sym, yahoo in get_yahoo_return_metrics(ask, wait).items():
        mine = stored.get(sym, {})
        out[sym] = {f: v if mine.get(f) is None else mine[f] for f, v in yahoo.items()}
    return out


def stored_return_metrics(symbols: list[str], today: date | None = None) -> dict[str, dict | None]:
    """Metrics of each symbol from its stored bars; None when they cannot be trusted or used."""
    if not symbols:
        return {}
    today = today or datetime.now(ET).date()
    rows = execute_sql(_BARS_SQL, params={"symbols": list(symbols), "bars": _BARS_NEEDED}, fetch_results=True)
    raw: dict[str, Series] = {}
    for r in rows or []:
        m = r._mapping
        raw.setdefault(m["symbol"], []).append((m["date"], float(m["close"])))
    splits = load_splits_by_symbol(list(raw)) if raw else {}
    out: dict[str, dict | None] = dict.fromkeys(symbols)
    for sym, bars in raw.items():
        series = [
            (d, c * adjust_factor(splits.get(sym, []), d)) for d, c in sorted(bars) if math.isfinite(c) and c > 0
        ]
        out[sym] = metrics_from_closes(_usable(series, today))
    return out


def _usable(series: Series, today: date) -> Series:
    """The bars the last close may be compared with: none when the feed has stopped or a recent
    jump looks like an unrecorded split (same checks as the stock vitals)."""
    bad = {j.i for j in bad_prices(series)}
    series = [bar for i, bar in enumerate(series) if i not in bad]
    if not series or is_stale(series[-1][0], [], today):
        return []
    start, blocked = usable_from(series)
    if blocked:
        return []
    series = series[start:]
    return series[comparable_from(series) :]


def metrics_from_closes(series: Series) -> dict | None:
    """The six metrics of a split-adjusted series, oldest first; None when not even one fits."""

    def window(sessions: int) -> Series | None:
        bars = series[-sessions - 1 :]
        if len(bars) <= sessions or spans_gap(bars[0][0], bars[-1][0], sessions):
            return None
        return bars

    out: dict[str, float | None] = {}
    for field, n in RETURN_SESSIONS.items():
        w = window(n)
        out[field] = round((w[-1][1] / w[0][1] - 1) * 100, 2) if w else None
    for field, n in VOLATILITY_CLOSES.items():
        w = window(n - 1) if len(series) > n else None
        changes = [b[1] / a[1] - 1 for a, b in zip(w, w[1:], strict=False)] if w else []
        out[field] = round(statistics.stdev(changes) * math.sqrt(252) * 100, 2) if changes else None
    return out if any(v is not None for v in out.values()) else None
