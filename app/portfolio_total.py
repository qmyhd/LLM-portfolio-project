"""
Shared portfolio valuation: the price cascade and the positions-only total equity.

`GET /portfolio` and `positions_total_value` both price a position with `pick_price`,
so a total computed elsewhere (trade-size percentages) matches `totalEquity` there.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from functools import partial
from typing import Any, Callable

from src.bucket import validate_bucket
from src.db import execute_sql
from src.market_data_service import (
    _CRYPTO_SYMBOLS,
    get_realtime_quotes_batch,
)
from src.price_service import get_latest_closes_batch

logger = logging.getLogger(__name__)

# pick_price's source when nobody has a price: the value stands in at cost, and any P/L
# against it would be a made-up 0.
UNPRICED = "avgcost"


def pick_price(
    symbol: str,
    avg_cost: float,
    snaptrade_price: float,
    databento_price: float | None,
    yf_price: float | None,
) -> tuple[float, str]:
    """Current price and its source: Databento, SnapTrade, yfinance, avg cost, then 0."""
    if databento_price:
        return float(databento_price), "databento"
    if snaptrade_price > 0:
        logger.debug(
            f"💱 {symbol}: Databento missing, using SnapTrade price "
            f"${snaptrade_price:.2f} (avg_cost=${avg_cost:.2f})"
        )
        return snaptrade_price, "snaptrade"
    if yf_price:
        price = float(yf_price)
        logger.debug(f"📊 {symbol}: Using yfinance price ${price:.2f}")
        return price, "yfinance"
    price = avg_cost or 0.0
    if price > 0:
        logger.warning(f"⚠️ {symbol}: No price sources, falling back to avg_cost=${price:.2f}")
    else:
        logger.warning(f"⚠️ {symbol}: No price sources and no avg_cost, using $0.00")
    return price, UNPRICED


def positions_where(bucket: str | None, account_id: str | None = None) -> tuple[str, dict[str, Any]]:
    """WHERE clause (alias `p`) and params for the current positions.

    `quantity > 0`; rows of deleted (orphaned) accounts are excluded unless one account
    is requested; `bucket` restricts to the accounts in that bucket (None means all).
    """
    where = "p.quantity > 0"
    params: dict[str, Any] = {}
    if account_id:
        where += " AND p.account_id = :account_id"
        params["account_id"] = account_id
    else:
        where += (
            " AND NOT EXISTS ("
            "   SELECT 1 FROM accounts a"
            "   WHERE a.id = p.account_id"
            "   AND a.connection_status = 'deleted'"
            " )"
        )
    if bucket:
        where += (
            " AND EXISTS ("
            "   SELECT 1 FROM accounts ab"
            "   WHERE ab.id = p.account_id"
            "   AND ab.bucket = :bucket"
            " )"
        )
        params["bucket"] = bucket
    return where, params


def fetch_price_inputs(
    symbols: list[str],
    *,
    latest_closes: Callable[[list[str]], dict],
    previous_closes: Callable[[list[str]], dict] | None,
    realtime_quotes: Callable[[list[str]], dict],
) -> tuple[dict, dict, dict]:
    """Batch price inputs: (latest closes, previous closes, realtime quotes).

    Crypto never goes to Databento (ticker collisions: BTC, ETH); realtime quotes cover all
    crypto plus equities Databento lacks. The callers pass the helpers so each module's own
    names stay patchable. `previous_closes=None` skips that fetch.
    """
    crypto_syms = [s for s in symbols if s in _CRYPTO_SYMBOLS]
    equity_syms = [s for s in symbols if s not in _CRYPTO_SYMBOLS]
    prices_map = latest_closes(equity_syms) if equity_syms else {}
    prev_closes_map = previous_closes(equity_syms) if previous_closes and equity_syms else {}
    yf_quotes: dict = {}
    yf_needed = crypto_syms + [s for s in equity_syms if s not in prices_map]
    if yf_needed:
        try:
            yf_quotes = realtime_quotes(yf_needed)
        except Exception as exc:
            logger.debug("yfinance batch quotes skipped: %s", exc)
    return prices_map, prev_closes_map, yf_quotes


def equity_by_symbol(rows: list[dict[str, Any]], prices_map: dict, yf_quotes: dict) -> dict[str, float]:
    """Equity per ticker merged across accounts, rounded as the route's merge does.

    Each row is priced with `pick_price` and rounded to cents before rows of one ticker are
    summed, so the values agree with `GET /portfolio` to the cent.
    """
    by_symbol: dict[str, float] = defaultdict(float)
    for r in rows:
        symbol = r["symbol"]
        quantity = float(r["quantity"] or 0)
        avg_cost = float(r["average_cost"] or 0)
        yf_quote = yf_quotes.get(symbol)
        price, _ = pick_price(
            symbol,
            avg_cost,
            float(r.get("snaptrade_price") or 0),
            prices_map.get(symbol),
            yf_quote["price"] if yf_quote else None,
        )
        by_symbol[symbol] += round(quantity * price, 2)
    return {k: round(v, 2) for k, v in by_symbol.items()}


TOTAL_CACHE_TTL = 30.0  # seconds
_TOTAL_CACHE_MAX = 16  # one entry per bucket; the cap only guards against odd keys
_total_cache: dict[str | None, tuple[float, float]] = {}
_total_lock = threading.Lock()
_FLIGHT_LOCKS_MAX = 64  # one lock per bucket; pruned (idle ones only) past this
_flight_locks: dict[str | None, threading.Lock] = {}


def clear_total_cache() -> None:
    """Drop every cached total (tests, and anything that just changed positions)."""
    with _total_lock:
        _total_cache.clear()


def _fresh_total(key: str | None) -> float | None:
    """The cached total for `key` when still within the TTL, else None."""
    with _total_lock:
        hit = _total_cache.get(key)
        if hit and time.monotonic() - hit[0] < TOTAL_CACHE_TTL:
            return hit[1]
    return None


def _flight_lock(key: str | None) -> threading.Lock:
    """The lock that serialises cold computations for `key` (one per bucket)."""
    with _total_lock:
        if len(_flight_locks) >= _FLIGHT_LOCKS_MAX:
            for k in [k for k, lk in _flight_locks.items() if not lk.locked()]:
                del _flight_locks[k]
        return _flight_locks.setdefault(key, threading.Lock())


def positions_total_value(bucket: str | None) -> float:
    """Total equity (positions only, no cash) exactly as `GET /portfolio` reports it.

    Cached in-process for `TOTAL_CACHE_TTL` seconds per bucket, and single-flight: concurrent
    cold callers for one bucket wait on a per-bucket lock for the first caller's result
    instead of each running the SQL and price fetches. A failure is not cached; the waiters
    then compute for themselves, one at a time. The work is blocking, so async routes call it
    with `run_in_threadpool`.
    """
    key = bucket or None
    value = _fresh_total(key)
    if value is not None:
        return value
    with _flight_lock(key):
        value = _fresh_total(key)  # another caller may have filled it while we waited
        if value is not None:
            return value
        value = _compute_positions_total(bucket)
        with _total_lock:
            if len(_total_cache) >= _TOTAL_CACHE_MAX:
                _total_cache.pop(min(_total_cache, key=lambda k: _total_cache[k][0]), None)
            _total_cache[key] = (time.monotonic(), value)
    return value


def _compute_positions_total(bucket: str | None) -> float:
    where, params = positions_where(validate_bucket(bucket))
    rows = execute_sql(
        f"""
        SELECT p.symbol, p.quantity, p.average_buy_price as average_cost,
               p.price as snaptrade_price
        FROM positions p
        WHERE {where}
        """,
        params=params or None,
        fetch_results=True,
    )
    position_rows: list[dict[str, Any]] = [
        dict(r._mapping) if hasattr(r, "_mapping") else dict(r) for r in rows or []
    ]
    if not position_rows:
        return 0.0
    prices_map, _, yf_quotes = fetch_price_inputs(
        [r["symbol"] for r in position_rows],
        latest_closes=get_latest_closes_batch,
        previous_closes=None,
        realtime_quotes=partial(get_realtime_quotes_batch, wait=0),
    )
    return round(sum(equity_by_symbol(position_rows, prices_map, yf_quotes).values()), 2)


def needs_total(rows: list[tuple[float | None, str | None]]) -> bool:
    """True when at least one (size, activity type) pair would get a percentage from the total.

    Dividends, reinvestments and rows with no size never use it, so a page of those can skip
    the price fetch entirely.
    """
    from app.privacy import trade_pct

    return any(trade_pct(size, 1.0, kind) is not None for size, kind in rows)
