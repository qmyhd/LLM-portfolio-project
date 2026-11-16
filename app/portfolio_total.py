"""
Shared portfolio valuation: the price cascade and the positions-only total equity.

`GET /portfolio` and `positions_total_value` both price a position with `pick_price`,
so a total computed elsewhere (trade-size percentages) matches `totalEquity` there.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any

from src.bucket import validate_bucket
from src.db import execute_sql
from src.market_data_service import (
    _CRYPTO_SYMBOLS,
    get_realtime_quotes_batch,
)
from src.price_service import get_latest_closes_batch

logger = logging.getLogger(__name__)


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
        logger.info(
            f"💱 {symbol}: Databento missing, using SnapTrade price "
            f"${snaptrade_price:.2f} (avg_cost=${avg_cost:.2f})"
        )
        return snaptrade_price, "snaptrade"
    if yf_price:
        price = float(yf_price)
        logger.info(f"📊 {symbol}: Using yfinance price ${price:.2f}")
        return price, "yfinance"
    price = avg_cost or 0.0
    if price > 0:
        logger.warning(f"⚠️ {symbol}: No price sources, falling back to avg_cost=${price:.2f}")
    else:
        logger.warning(f"⚠️ {symbol}: No price sources and no avg_cost, using $0.00")
    return price, "avgcost"


def positions_total_value(bucket: str | None) -> float:
    """Total equity (positions only, no cash) exactly as `GET /portfolio` reports it.

    Rows of one ticker are summed after each is rounded to cents, as the route's
    per-ticker merge does, so the two totals agree to the cent.
    """
    bucket = validate_bucket(bucket)
    where = (
        "p.quantity > 0"
        " AND NOT EXISTS ("
        "   SELECT 1 FROM accounts a"
        "   WHERE a.id = p.account_id AND a.connection_status = 'deleted'"
        " )"
    )
    params: dict[str, Any] | None = None
    if bucket:
        where += (
            " AND EXISTS ("
            "   SELECT 1 FROM accounts ab"
            "   WHERE ab.id = p.account_id AND ab.bucket = :bucket"
            " )"
        )
        params = {"bucket": bucket}

    rows = execute_sql(
        f"""
        SELECT p.symbol, p.quantity, p.average_buy_price as average_cost,
               p.price as snaptrade_price
        FROM positions p
        WHERE {where}
        """,
        params=params,
        fetch_results=True,
    )
    position_rows: list[dict[str, Any]] = [
        dict(r._mapping) if hasattr(r, "_mapping") else dict(r) for r in rows or []
    ]
    if not position_rows:
        return 0.0

    symbols = [r["symbol"] for r in position_rows]
    crypto_syms = [s for s in symbols if s in _CRYPTO_SYMBOLS]
    equity_syms = [s for s in symbols if s not in _CRYPTO_SYMBOLS]
    prices_map = get_latest_closes_batch(equity_syms) if equity_syms else {}
    yf_quotes: dict[str, dict] = {}
    yf_needed = crypto_syms + [s for s in equity_syms if s not in prices_map]
    if yf_needed:
        try:
            yf_quotes = get_realtime_quotes_batch(yf_needed)
        except Exception as exc:
            logger.debug("yfinance batch quotes skipped: %s", exc)

    by_symbol: dict[str, float] = defaultdict(float)
    for r in position_rows:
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
    return sum(round(v, 2) for v in by_symbol.values())
