"""
Market Data Service — yfinance wrapper, cached.

Provides supplementary market data as a FALLBACK to Databento/SnapTrade.
All public functions return None or empty dicts on failure — they never raise
exceptions to callers.

Quotes, return metrics, company info and crypto history are stale-while-revalidate
(`src/swr_cache.py`): past its fresh time the last good value is still served while one
background fetch replaces it. `wait` says what happens when there is no such value: None
(default) fetches now, 0 returns at once without it, n seconds gives the fetch that long.

This module is NOT the primary price source.  ``src/price_service.py``
(Databento via ``ohlcv_daily``) remains the source of truth for OHLCV data.
"""

import logging
import math
import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any, Optional

from cachetools import TTLCache

from src.retry_utils import hardened_retry
from src.swr_cache import SwrCache

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Cache configuration  (thread-safe, one per data category; market data only, same for every role)
# ---------------------------------------------------------------------------
# Lambdas, so a fetcher is looked up when it runs (tests patch them by name).
_HOUR = 3_600.0
_DAY = 24 * _HOUR

_company_cache = SwrCache(
    "company info", lambda syms: _fetch_each(_fetch_company_info, syms),
    fresh=_DAY, keep=30 * _DAY, miss=_HOUR, fail=300,
)
# A quote keeps its price for a day as a last resort, but its day change only for an hour
# (see get_realtime_quotes_batch).
_quote_cache = SwrCache(
    "quotes", lambda syms: _fetch_quotes(syms), fresh=300, keep=_DAY, fail=60
)
QUOTE_DAY_CHANGE_MAX_AGE = _HOUR
# A failed fetch (yfinance down, rate limited) is retried after 5 minutes; a real "no history"
# answer is worth the hour.
_returns_cache = SwrCache(
    "return metrics", lambda syms: _fetch_each(_fetch_return_metrics, syms),
    fresh=_HOUR, keep=_DAY, fail=300,
)
# Two years per symbol, sliced per request: every chart period comes from one fetch a symbol.
CRYPTO_HISTORY_DAYS = 740
_crypto_history_cache = SwrCache(
    "crypto history", lambda syms: _fetch_each(_fetch_crypto_history, syms),
    fresh=_HOUR, keep=7 * _DAY, miss=300, fail=60, maxsize=50,
)

_search_cache = TTLCache(maxsize=200, ttl=3_600)  # 1 h
_search_lock = threading.Lock()

# Known crypto tickers that need -USD suffix for yfinance
_CRYPTO_SYMBOLS = frozenset(
    {"XRP", "BTC", "ETH", "SOL", "ADA", "DOGE", "AVAX", "LINK", "DOT", "MATIC", "SHIB",
     "PEPE", "TRUMP"}
)

# Canonical identity for each crypto asset — single source of truth
# quote_symbol: yfinance-compatible symbol for price fetching
# tv_symbol: TradingView widget symbol (EXCHANGE:PAIR format)
CRYPTO_IDENTITY: dict[str, dict[str, str]] = {
    "BTC":   {"quote_symbol": "BTC-USD",   "tv_symbol": "COINBASE:BTCUSD"},
    "ETH":   {"quote_symbol": "ETH-USD",   "tv_symbol": "COINBASE:ETHUSD"},
    "SOL":   {"quote_symbol": "SOL-USD",   "tv_symbol": "COINBASE:SOLUSD"},
    "XRP":   {"quote_symbol": "XRP-USD",   "tv_symbol": "COINBASE:XRPUSD"},
    "ADA":   {"quote_symbol": "ADA-USD",   "tv_symbol": "COINBASE:ADAUSD"},
    "DOGE":  {"quote_symbol": "DOGE-USD",  "tv_symbol": "COINBASE:DOGEUSD"},
    "AVAX":  {"quote_symbol": "AVAX-USD",  "tv_symbol": "COINBASE:AVAXUSD"},
    "LINK":  {"quote_symbol": "LINK-USD",  "tv_symbol": "COINBASE:LINKUSD"},
    "DOT":   {"quote_symbol": "DOT-USD",   "tv_symbol": "COINBASE:DOTUSD"},
    "MATIC": {"quote_symbol": "MATIC-USD", "tv_symbol": "COINBASE:MATICUSD"},
    "SHIB":  {"quote_symbol": "SHIB-USD",  "tv_symbol": "COINBASE:SHIBUSD"},
    "PEPE":  {"quote_symbol": "PEPE-USD",  "tv_symbol": "CRYPTO:PEPEUSD"},
    "TRUMP": {"quote_symbol": "TRUMP-USD", "tv_symbol": "CRYPTO:TRUMPUSD"},
}


def _yf_symbol(symbol: str) -> str:
    """Normalise a portfolio symbol into a yfinance-compatible symbol."""
    identity = CRYPTO_IDENTITY.get(symbol)
    if identity:
        return identity["quote_symbol"]
    return symbol


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_company_info(symbol: str, wait: float | None = None) -> Optional[dict]:
    """Return ``{name, sector, industry, marketCap}`` or *None* on failure."""
    symbol = symbol.upper().strip()
    hit = _company_cache.get_many([symbol], wait).get(symbol)
    return hit.value if hit else None


def get_realtime_quote(symbol: str) -> Optional[dict]:
    """Return ``{price, previousClose, dayChange, dayChangePct}`` or *None*."""
    return get_realtime_quotes_batch([symbol]).get(symbol.upper().strip())


def get_realtime_quotes_batch(symbols: list[str], wait: float | None = None) -> dict[str, dict]:
    """Quotes for many symbols, fetched as one job: {symbol: quote}. Failures are left out.

    A quote served past ``QUOTE_DAY_CHANGE_MAX_AGE`` carries its price only: previousClose,
    dayChange and dayChangePct are None, because an old change is not today's.
    """
    hits = _quote_cache.get_many([s.upper().strip() for s in symbols], wait)
    return {
        sym: hit.value
        if hit.age < QUOTE_DAY_CHANGE_MAX_AGE
        else {**hit.value, "previousClose": None, "dayChange": None, "dayChangePct": None}
        for sym, hit in hits.items()
    }


def get_yahoo_return_metrics(symbols: list[str], wait: float | None = None) -> dict[str, dict]:
    """``{return1w, return1m, return3m, return1y, volatility30d, volatility90d}`` per symbol, from
    Yahoo. Routes use ``src.return_metrics``, which reads stored bars first."""
    hits = _returns_cache.get_many([s.upper().strip() for s in symbols], wait)
    return {sym: hit.value for sym, hit in hits.items()}


def yahoo_stale_since(symbol: str) -> Optional[datetime]:
    """Fetch time of the oldest past-its-time company info or return metrics served for
    ``symbol``; None when what is served is current."""
    symbol = symbol.upper().strip()
    times = [c.stale_since(symbol) for c in (_company_cache, _returns_cache)]
    return min((t for t in times if t), default=None)


def _fetch_each(fetch_one: Callable[[str], Any], symbols: list[str]) -> dict[str, Any]:
    """``fetch_one`` per symbol. One that raises is left out (retried soon); None is an answer."""
    out: dict[str, Any] = {}
    for symbol in symbols:
        try:
            out[symbol] = fetch_one(symbol) or None
        except Exception as e:
            logger.warning("yfinance lookup failed for %s: %s", symbol, e)
    return out


def _fetch_quotes(symbols: list[str]) -> dict[str, dict | None]:
    if len(symbols) > 1:
        try:
            return _fetch_quotes_batch(symbols)
        except Exception as e:
            logger.warning("yfinance batch quote failed: %s", e)
    return _fetch_each(_fetch_realtime_quote, symbols)


@hardened_retry(max_retries=2, delay=1)
def _fetch_crypto_price_series(symbol: str, start: date, end: date) -> dict[str, float]:
    import yfinance as yf

    ticker = yf.Ticker(_yf_symbol(symbol))
    # yfinance treats `end` as exclusive; add a day so `end` is included.
    hist = ticker.history(
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),
        interval="1d",
    )
    if hist is None or hist.empty:
        return {}
    out: dict[str, float] = {}
    for ts, close in hist["Close"].items():
        c = float(close)
        if not math.isfinite(c):
            # Drop NaN/inf closes (yfinance returns them for incomplete/sparse
            # days) — mirrors the equity path's dropna. A NaN otherwise zeroes
            # the whole return-series or emits invalid JSON.
            continue
        out[ts.date().isoformat()] = c
    return out


def _fetch_crypto_history(symbol: str) -> dict[str, float]:
    today = date.today()
    return _fetch_crypto_price_series(symbol, today - timedelta(days=CRYPTO_HISTORY_DAYS), today)


def get_crypto_price_series_batch(
    symbols: list[str], start: date, end: date, wait: float | None = None
) -> dict[str, dict[str, float]]:
    """Daily close series per crypto symbol over [start, end] inclusive: {symbol: {iso_date: close}}.

    A symbol that cannot be had is left out (never raises). Each symbol is its own background
    fetch, so ``wait`` covers them all together. History reaches back CRYPTO_HISTORY_DAYS.
    """
    symbols = list(dict.fromkeys(s.upper().strip() for s in symbols))
    if wait is not None:
        for symbol in symbols:
            _crypto_history_cache.get_many([symbol], wait=0)
    lo, hi = start.isoformat(), end.isoformat()
    return {
        sym: {d: c for d, c in hit.value.items() if lo <= d <= hi}
        for sym, hit in _crypto_history_cache.get_many(symbols, wait).items()
    }


def search_symbols(query: str) -> list[dict]:
    """Search for symbols.  Returns ``[{symbol, name, type}]`` or ``[]``."""
    query = query.strip()
    if not query:
        return []

    cache_key = query.lower()

    with _search_lock:
        cached = _search_cache.get(cache_key)
        if cached is not None:
            return cached

    try:
        result = _fetch_search_results(query)
        with _search_lock:
            _search_cache[cache_key] = result
        return result
    except Exception as e:
        logger.warning("yfinance search failed for '%s': %s", query, e)
        return []


def is_available() -> bool:
    """Quick check whether the ``yfinance`` package is importable."""
    try:
        import yfinance as _yf  # noqa: F401
        return True
    except ImportError:
        return False


# ---------------------------------------------------------------------------
# Internal fetchers (retried, never called directly by routes)
# ---------------------------------------------------------------------------


@hardened_retry(max_retries=2, delay=1)
def _fetch_company_info(symbol: str) -> Optional[dict]:
    import yfinance as yf

    ticker = yf.Ticker(_yf_symbol(symbol))
    info = ticker.info or {}

    # yfinance returns a near-empty dict for invalid symbols
    if not info.get("regularMarketPrice") and not info.get("currentPrice"):
        return None

    return {
        "name": info.get("shortName") or info.get("longName") or symbol,
        "sector": info.get("sector") or "",
        "industry": info.get("industry") or "",
        "marketCap": info.get("marketCap") or 0,
    }


@hardened_retry(max_retries=2, delay=1)
def _fetch_realtime_quote(symbol: str) -> Optional[dict]:
    import yfinance as yf

    ticker = yf.Ticker(_yf_symbol(symbol))
    info = ticker.info or {}

    price = info.get("regularMarketPrice") or info.get("currentPrice")
    prev_close = info.get("regularMarketPreviousClose") or info.get("previousClose")

    if price is None:
        return None

    day_change = (price - prev_close) if prev_close else 0.0
    day_change_pct = ((day_change / prev_close) * 100) if prev_close else 0.0

    return {
        "price": float(price),
        "previousClose": float(prev_close) if prev_close else float(price),
        "dayChange": round(day_change, 4),
        "dayChangePct": round(day_change_pct, 4),
    }


@hardened_retry(max_retries=2, delay=1)
def _fetch_quotes_batch(symbols: list[str]) -> dict[str, dict]:
    import yfinance as yf

    yf_syms = [_yf_symbol(s) for s in symbols]
    tickers = yf.Tickers(" ".join(yf_syms))

    # Build a reverse map: yfinance symbol → original symbol
    yf_to_orig = {_yf_symbol(s): s for s in symbols}

    results: dict[str, dict] = {}
    for yf_sym in yf_syms:
        try:
            info = tickers.tickers[yf_sym].info or {}
            price = info.get("regularMarketPrice") or info.get("currentPrice")
            prev_close = info.get("regularMarketPreviousClose") or info.get("previousClose")

            if price is None:
                continue

            day_change = (price - prev_close) if prev_close else 0.0
            day_change_pct = ((day_change / prev_close) * 100) if prev_close else 0.0

            orig = yf_to_orig.get(yf_sym, yf_sym)
            results[orig] = {
                "price": float(price),
                "previousClose": float(prev_close) if prev_close else float(price),
                "dayChange": round(day_change, 4),
                "dayChangePct": round(day_change_pct, 4),
            }
        except Exception as exc:
            logger.debug("yfinance batch: skipping %s: %s", yf_sym, exc)

    return results


@hardened_retry(max_retries=2, delay=1)
def _fetch_return_metrics(symbol: str) -> Optional[dict]:
    import numpy as np
    import yfinance as yf

    ticker = yf.Ticker(_yf_symbol(symbol))
    hist = ticker.history(period="1y", interval="1d")

    if hist is None or hist.empty or len(hist) < 5:
        return None

    closes = hist["Close"]
    current = float(closes.iloc[-1])

    def _return_pct(days_back: int) -> Optional[float]:
        if len(closes) > days_back:
            old_price = float(closes.iloc[-days_back - 1])
            if old_price > 0:
                return round(((current - old_price) / old_price) * 100, 2)
        return None

    def _volatility(days: int) -> Optional[float]:
        if len(closes) > days:
            recent = closes.iloc[-days:]
            daily_returns = recent.pct_change().dropna()
            if len(daily_returns) > 1:
                return round(float(daily_returns.std() * np.sqrt(252) * 100), 2)
        return None

    return {
        "return1w": _return_pct(5),
        "return1m": _return_pct(21),
        "return3m": _return_pct(63),
        "return1y": _return_pct(252),
        "volatility30d": _volatility(30),
        "volatility90d": _volatility(90),
    }


@hardened_retry(max_retries=2, delay=1)
def _fetch_search_results(query: str) -> list[dict]:
    import yfinance as yf

    search = yf.Search(query)
    results: list[dict] = []

    for item in getattr(search, "quotes", []) or []:
        symbol = item.get("symbol", "")
        if not symbol:
            continue

        quote_type = (item.get("quoteType") or "").lower()
        if quote_type == "etf":
            item_type = "etf"
        elif quote_type == "cryptocurrency":
            item_type = "crypto"
        else:
            item_type = "stock"

        results.append(
            {
                "symbol": symbol,
                "name": item.get("shortname") or item.get("longname") or symbol,
                "type": item_type,
            }
        )

    return results[:20]
