"""Fill the market-data caches after a start, so the first page does not pay for it.

Runs once in a background thread: the server answers (and /health with it) meanwhile, and a
request that arrives early shares the fetches already running instead of starting its own.
Only market data is loaded; nothing a role check decides about is cached here.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, timedelta

from app.portfolio_total import positions_where
from src.db import execute_sql
from src.market_data_service import (
    _CRYPTO_SYMBOLS,
    CRYPTO_HISTORY_DAYS,
    get_crypto_price_series_batch,
    get_realtime_quotes_batch,
)
from src.price_service import get_latest_closes_batch, get_previous_closes_batch
from src.return_metrics import get_return_metrics_batch

logger = logging.getLogger(__name__)


def warm_caches() -> None:
    """Closes, returns, quotes and crypto history of the held symbols. Never raises."""
    started = time.perf_counter()
    try:
        where, params = positions_where(None)
        rows = execute_sql(
            f"SELECT DISTINCT p.symbol FROM positions p WHERE {where}", params=params or None, fetch_results=True
        )
        symbols = [r._mapping["symbol"] for r in rows or []]
        if not symbols:
            return
        crypto = [s for s in symbols if s in _CRYPTO_SYMBOLS]
        equities = [s for s in symbols if s not in _CRYPTO_SYMBOLS]
        closes = get_latest_closes_batch(equities)
        get_previous_closes_batch(equities)
        get_return_metrics_batch(symbols)  # stored bars now; Yahoo's part goes on in its own thread
        today = date.today()
        get_crypto_price_series_batch(crypto, today - timedelta(days=CRYPTO_HISTORY_DAYS), today, wait=0)
        get_realtime_quotes_batch(crypto + [s for s in equities if s not in closes])
    except Exception:
        logger.warning("Cache warm-up stopped; requests will fill the caches", exc_info=True)
    else:
        logger.info("Caches warm for %d symbols in %.1fs", len(symbols), time.perf_counter() - started)


def start() -> threading.Thread:
    thread = threading.Thread(target=warm_caches, name="cache-warm-up", daemon=True)
    thread.start()
    return thread
