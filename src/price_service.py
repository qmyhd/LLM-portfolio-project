"""
Price Service - Centralized OHLCV Data Access

This module is the SOLE source of truth for fetching price history and latest prices.
All price data comes from the Supabase ohlcv_daily table (Databento source).

Usage:
    from src.price_service import get_ohlcv, get_latest_close

    # Fetch OHLCV data for charting
    df = get_ohlcv("AAPL", date(2024, 1, 1), date(2024, 12, 31))

    # Get latest closing price
    price = get_latest_close("AAPL")

Environment Variables:
    DATABASE_URL   - Supabase PostgreSQL connection URL

Note:
    This module does NOT use yfinance or any external market data API.
    All data comes from Databento via the ohlcv_daily table in Supabase.
"""

from __future__ import annotations

import logging
import math
from datetime import date
from typing import Optional

import pandas as pd

from src.db import execute_sql, healthcheck
from src.market_data_service import _CRYPTO_SYMBOLS
from src.retry_utils import hardened_retry
from src.swr_cache import SwrCache

logger = logging.getLogger(__name__)

# Daily bars change once a night, so a page's routes and its 60-second polls share one read.
CLOSES_TTL = 300.0
_last_bars_cache = SwrCache(
    "last two bars", lambda syms: _query_last_bars(syms), fresh=CLOSES_TTL, fail=0, maxsize=2000, raises=True
)
_closes_cache = SwrCache(
    "close history", lambda keys: {k: _query_closes(*k) for k in keys}, fresh=CLOSES_TTL, fail=0, maxsize=16, raises=True
)


@hardened_retry(max_retries=3, delay=1)
def get_ohlcv(
    symbol: str,
    start: date,
    end: date,
) -> pd.DataFrame:
    """
    Fetch OHLCV daily bars for a symbol within a date range.

    Data is sourced from the Supabase ohlcv_daily table (Databento).

    Args:
        symbol: Stock ticker symbol (e.g., "AAPL", "MSFT")
        start: Start date (inclusive)
        end: End date (inclusive)

    Returns:
        DataFrame with columns: Date (index), Open, High, Low, Close, Volume
        Compatible with mplfinance charting.
        Returns empty DataFrame if no data found.

    Example:
        >>> from datetime import date
        >>> df = get_ohlcv("AAPL", date(2024, 1, 1), date(2024, 12, 31))
        >>> df.head()
                      Open    High     Low   Close    Volume
        Date
        2024-01-02  185.12  186.45  184.80  185.50  45000000
    """
    symbol = symbol.upper().strip()

    # Databento ohlcv_daily is equity-only; crypto tickers collide with equity names
    if symbol in _CRYPTO_SYMBOLS:
        return pd.DataFrame()

    try:
        rows = execute_sql(
            """
            SELECT
                date,
                open,
                high,
                low,
                close,
                volume
            FROM ohlcv_daily
            WHERE symbol = :symbol
              AND date >= :start_date
              AND date <= :end_date
            ORDER BY date ASC
            """,
            params={
                "symbol": symbol,
                "start_date": start,
                "end_date": end,
            },
            fetch_results=True,
        )

        if not rows:
            logger.info(f"No OHLCV data for {symbol} from {start} to {end}")
            return pd.DataFrame()

        # Create DataFrame with proper column names for mplfinance
        df = pd.DataFrame(
            rows,
            columns=["Date", "Open", "High", "Low", "Close", "Volume"],
        )

        # Convert date to datetime and set as index
        df["Date"] = pd.to_datetime(df["Date"])
        df.set_index("Date", inplace=True)

        # Ensure numeric types
        for col in ["Open", "High", "Low", "Close"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        volume_numeric = pd.to_numeric(df["Volume"], errors="coerce")
        df["Volume"] = pd.Series(volume_numeric).fillna(0).astype(int)

        # Drop any rows with NaN in OHLC columns
        df = df.dropna(subset=["Open", "High", "Low", "Close"])

        logger.debug(f"Fetched {len(df)} OHLCV records for {symbol}")
        return df

    except Exception as e:
        logger.error(f"Error fetching OHLCV for {symbol}: {e}")
        raise


def get_latest_closes_batch(symbols: list[str]) -> dict[str, float]:
    """
    Get the most recent closing prices for multiple symbols in a single query.

    This is much more efficient than calling get_latest_close() in a loop.

    Args:
        symbols: List of stock ticker symbols

    Returns:
        Dictionary mapping symbol to latest closing price.
        Symbols without data are omitted from the result.

    Example:
        >>> prices = get_latest_closes_batch(["AAPL", "MSFT", "GOOGL"])
        >>> print(prices)
        {"AAPL": 185.50, "MSFT": 420.25, "GOOGL": 175.30}
    """
    if not symbols:
        return {}

    # Normalize symbols and strip crypto (Databento has equity-only OHLCV data;
    # crypto tickers like BTC/ETH/SOL collide with equity names in ohlcv_daily)
    symbols = [s.upper().strip() for s in symbols if s.upper().strip() not in _CRYPTO_SYMBOLS]
    if not symbols:
        return {}

    try:
        bars = _last_bars(symbols)
    except Exception as e:
        logger.error(f"Error fetching batch prices: {e}")
        return {}
    return {sym: float(pair[0][1]) for sym, pair in bars.items() if pair[0][1] is not None}


_LAST_BARS_SQL = """
SELECT s.symbol, b.date, b.close
FROM unnest(CAST(:symbols AS text[])) AS s(symbol)
CROSS JOIN LATERAL (
    SELECT o.date, o.close
    FROM ohlcv_daily o
    WHERE o.symbol = s.symbol
    ORDER BY o.date DESC
    LIMIT 2
) b
"""


def _query_last_bars(symbols: list[str]) -> dict[str, list[tuple] | None]:
    """The two newest (date, close) bars per symbol, newest first; None for a symbol with none.
    Reads them through the (symbol, date DESC) index."""
    bars: dict[str, list[tuple]] = {}
    for row in execute_sql(_LAST_BARS_SQL, params={"symbols": symbols}, fetch_results=True) or []:
        m = row._mapping if hasattr(row, "_mapping") else row
        bars.setdefault(m["symbol"], []).append((m["date"], m["close"]))
    for pair in bars.values():
        pair.sort(key=lambda t: t[0], reverse=True)
    return {sym: bars.get(sym) for sym in symbols}


def _last_bars(symbols: list[str]) -> dict[str, list[tuple]]:
    return {sym: hit.value for sym, hit in _last_bars_cache.get_many(symbols).items()}


def _prior_session_closes(symbols: list[str]) -> dict[str, float]:
    """Close of the session before each symbol's latest bar.

    `ohlcv_daily` holds finished sessions only (the nightly run loads the previous day), so
    the latest bar is always dated before today, and "the last close before today" is the
    latest close itself: a day change against it is always 0. The day change that matches
    the latest close is latest vs the bar before it. A symbol with one bar, or a NULL close
    on the earlier bar, is left out.
    """
    from src.trade_story.prices import MAX_REF_GAP_DAYS

    found: dict[str, tuple] = {}
    for symbol, pair in _last_bars(symbols).items():
        if len(pair) < 2:
            continue
        (latest_date, _), (prev_date, close) = pair[0], pair[1]
        # Two bars further apart than a long weekend are not "yesterday and today": the
        # change would be a multi-week move shown as a day change (same limit as trade stories).
        if close is not None and (latest_date - prev_date).days <= MAX_REF_GAP_DAYS:
            found[symbol] = (prev_date, latest_date, float(close))
    if not found:
        return {}

    # A split between the two bars puts them on different share bases (a 10-for-1 reads
    # as -90%): bring the previous close onto the latest bar's basis.
    from src.trade_story.prices import load_splits_by_symbol

    try:
        splits = load_splits_by_symbol(list(found))
    except Exception as e:
        logger.warning(f"Could not load stock splits for previous closes: {e}")
        splits = {}
    result: dict[str, float] = {}
    for symbol, (prev_date, latest_date, close) in found.items():
        for s in splits.get(symbol, []):
            if prev_date < s.ex_date <= latest_date:
                close /= s.ratio
        result[symbol] = close
    return result


def get_previous_closes_batch(
    symbols: list[str], before_date: Optional[date] = None
) -> dict[str, float]:
    """
    Get the previous closing prices for multiple symbols in a single query.

    With `before_date`, returns the most recent close BEFORE that date for each symbol.
    Without it, returns the close of the session before each symbol's latest bar, the
    previous close that goes with `get_latest_closes_batch` (see `_prior_session_closes`).
    Useful for calculating daily change across a portfolio.

    Args:
        symbols: List of stock ticker symbols
        before_date: Get close before this date (default: the session before the latest bar)

    Returns:
        Dictionary mapping symbol to previous closing price.
        Symbols without data are omitted from the result.

    Example:
        >>> prices = get_previous_closes_batch(["AAPL", "MSFT"], date(2026, 1, 20))
        >>> print(prices)
        {"AAPL": 184.00, "MSFT": 418.50}
    """
    if not symbols:
        return {}

    # Strip crypto symbols — Databento ohlcv_daily is equity-only
    symbols = [s.upper().strip() for s in symbols if s.upper().strip() not in _CRYPTO_SYMBOLS]
    if not symbols:
        return {}

    try:
        if before_date is None:
            return _prior_session_closes(symbols)
        rows = execute_sql(
            """
            WITH prev_dates AS (
                SELECT symbol, MAX(date) as max_date
                FROM ohlcv_daily
                WHERE symbol = ANY(:symbols)
                  AND date < :before_date
                GROUP BY symbol
            )
            SELECT o.symbol, o.close
            FROM ohlcv_daily o
            JOIN prev_dates pd ON o.symbol = pd.symbol AND o.date = pd.max_date
            """,
            params={"symbols": symbols, "before_date": before_date},
            fetch_results=True,
        )

        if not rows:
            logger.debug(f"No previous close data for any of {len(symbols)} symbols")
            return {}

        result = {}
        for row in rows:
            row_data = dict(row._mapping) if hasattr(row, "_mapping") else row
            symbol = row_data["symbol"] if isinstance(row_data, dict) else row[0]
            close = row_data["close"] if isinstance(row_data, dict) else row[1]
            if close is not None:
                result[symbol] = float(close)

        logger.debug(
            f"Fetched previous closes for {len(result)}/{len(symbols)} symbols"
        )
        return result

    except Exception as e:
        logger.error(f"Error fetching batch previous closes: {e}")
        return {}


@hardened_retry(max_retries=3, delay=1)
def get_latest_close(symbol: str) -> Optional[float]:
    """
    Get the most recent closing price for a symbol.

    Data is sourced from the Supabase ohlcv_daily table (Databento).

    Args:
        symbol: Stock ticker symbol (e.g., "AAPL", "MSFT")

    Returns:
        Latest closing price as float, or None if not found.

    Example:
        >>> price = get_latest_close("AAPL")
        >>> print(f"AAPL last close: ${price:.2f}")
        AAPL last close: $185.50
    """
    symbol = symbol.upper().strip()

    # Databento ohlcv_daily is equity-only; crypto tickers collide with equity names
    if symbol in _CRYPTO_SYMBOLS:
        return None

    try:
        rows = execute_sql(
            """
            SELECT close
            FROM ohlcv_daily
            WHERE symbol = :symbol
            ORDER BY date DESC
            LIMIT 1
            """,
            params={"symbol": symbol},
            fetch_results=True,
        )

        if not rows or rows[0][0] is None:
            logger.debug(f"No price data found for {symbol}")
            return None

        close_price = float(rows[0][0])
        logger.debug(f"Latest close for {symbol}: ${close_price:.2f}")
        return close_price

    except Exception as e:
        logger.error(f"Error fetching latest close for {symbol}: {e}")
        return None


@hardened_retry(max_retries=3, delay=1)
def get_previous_close(
    symbol: str, before_date: Optional[date] = None
) -> Optional[float]:
    """
    Get the closing price before a specific date (for daily change calculations).

    Args:
        symbol: Stock ticker symbol (e.g., "AAPL", "MSFT")
        before_date: Get close before this date (default: the session before the latest
            bar, the previous close that goes with `get_latest_close`)

    Returns:
        Previous closing price as float, or None if not found.

    Example:
        >>> from datetime import date
        >>> prev = get_previous_close("AAPL", date(2024, 1, 15))
        >>> print(f"AAPL previous close: ${prev:.2f}")
    """
    symbol = symbol.upper().strip()

    if symbol in _CRYPTO_SYMBOLS:
        return None

    if before_date is None:
        try:
            return _prior_session_closes([symbol]).get(symbol)
        except Exception as e:
            logger.error(f"Error fetching previous close for {symbol}: {e}")
            return None

    try:
        rows = execute_sql(
            """
            SELECT close
            FROM ohlcv_daily
            WHERE symbol = :symbol
              AND date < :before_date
            ORDER BY date DESC
            LIMIT 1
            """,
            params={"symbol": symbol, "before_date": before_date},
            fetch_results=True,
        )

        if not rows or rows[0][0] is None:
            logger.info(f"No previous close found for {symbol} before {before_date}")
            return None

        close_price = float(rows[0][0])
        logger.debug(
            f"Previous close for {symbol} before {before_date}: ${close_price:.2f}"
        )
        return close_price

    except Exception as e:
        logger.error(f"Error fetching previous close for {symbol}: {e}")
        return None


def get_ohlcv_batch(
    symbols: list[str],
    start: date,
    end: date,
) -> dict[str, pd.DataFrame]:
    """
    Fetch OHLCV data for multiple symbols (batch operation).

    Args:
        symbols: List of ticker symbols
        start: Start date (inclusive)
        end: End date (inclusive)

    Returns:
        Dict mapping symbol -> DataFrame with OHLCV data
    """
    results = {}
    for symbol in symbols:
        try:
            df = get_ohlcv(symbol, start, end)
            if not df.empty:
                results[symbol.upper()] = df
        except Exception as e:
            logger.warning(f"Failed to fetch OHLCV for {symbol}: {e}")
    return results


def get_closes_batch(
    symbols: list[str], start: date, end: date, complete_only: bool = False
) -> dict[str, dict[str, float]]:
    """Raw daily closes of many symbols in one query: {symbol: {iso_date: close}}, oldest first.

    `complete_only` skips bars missing an open, high or low, as `get_ohlcv` does. Symbols
    without bars, and crypto (no rows here: the tickers collide), are left out. Callers share
    the returned dicts and must not change them.
    """
    wanted = sorted({s.upper().strip() for s in symbols} - _CRYPTO_SYMBOLS)
    if not wanted:
        return {}
    key = (tuple(wanted), start, end, complete_only)
    return _closes_cache.get_many([key])[key].value


def _query_closes(symbols: tuple[str, ...], start: date, end: date, complete_only: bool) -> dict[str, dict[str, float]]:
    # The sum is NULL or NaN when any of the four is, and neither passes the comparison.
    complete = "AND (open + high + low + close) <> 'NaN'" if complete_only else ""
    rows = execute_sql(
        f"""
        SELECT symbol, date, close
        FROM ohlcv_daily
        WHERE symbol = ANY(:symbols)
          AND date >= :start_date
          AND date <= :end_date
          AND close IS NOT NULL
          {complete}
        ORDER BY symbol, date
        """,
        params={"symbols": list(symbols), "start_date": start, "end_date": end},
        fetch_results=True,
    )
    out: dict[str, dict[str, float]] = {}
    for row in rows or []:
        m = row._mapping
        close = None if m["close"] is None else float(m["close"])
        if close is not None and not math.isnan(close):  # NaN is not valid JSON either
            out.setdefault(m["symbol"], {})[str(m["date"])] = close
    return out


def get_latest_close_batch(symbols: list[str]) -> dict[str, float]:
    """
    Get latest closing prices for multiple symbols (batch operation).

    Args:
        symbols: List of ticker symbols

    Returns:
        Dict mapping symbol -> latest close price
        (symbols with no data are omitted)
    """
    if not symbols:
        return {}

    # Clean symbols and strip crypto (Databento ohlcv_daily is equity-only)
    clean_symbols = [s.upper().strip() for s in symbols if s.upper().strip() not in _CRYPTO_SYMBOLS]
    if not clean_symbols:
        return {}

    try:
        # Use a more efficient batch query with DISTINCT ON
        rows = execute_sql(
            """
            SELECT DISTINCT ON (symbol)
                symbol,
                close
            FROM ohlcv_daily
            WHERE symbol = ANY(:symbols)
            ORDER BY symbol, date DESC
            """,
            params={"symbols": clean_symbols},
            fetch_results=True,
        )

        prices = {row[0]: float(row[1]) for row in rows if row[1] is not None}
        logger.debug(f"Fetched latest closes for {len(prices)}/{len(symbols)} symbols")
        return prices

    except Exception as e:
        logger.error(f"Error fetching batch prices: {e}")
        return {}


def is_available() -> bool:
    """
    Check if the price service is properly configured and connected.

    Returns:
        True if Supabase is configured and reachable, False otherwise.
    """
    return healthcheck()


# Alias for backwards compatibility if needed
get_daily_ohlcv = get_ohlcv
