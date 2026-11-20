"""Yahoo Finance daily history, stored raw (not split-adjusted).

Yahoo's OHLC is split-adjusted even with ``auto_adjust=False``, so bars are
un-adjusted here using the split list before they are stored. Split
adjustment for scoring happens later, at compute time, from ``stock_splits``.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import NamedTuple

import pandas as pd
import yfinance as yf

from src.market_data_service import _yf_symbol

Split = NamedTuple("Split", [("ex_date", date), ("ratio", float)])

COLUMNS = ["symbol", "date", "open", "high", "low", "close", "volume"]
_PRICE_COLS = ["open", "high", "low", "close"]


def _local_dates(index: pd.DatetimeIndex) -> list[date]:
    """Yahoo's index is exchange-local midnight; read the ET calendar date."""
    if index.tz is None:
        index = index.tz_localize("America/New_York")
    return list(index.tz_convert("America/New_York").date)


def _splits_from_history(hist: pd.DataFrame) -> list[Split]:
    if hist is None or hist.empty or "Stock Splits" not in hist.columns:
        return []
    col = hist["Stock Splits"]
    dates = _local_dates(hist.index)
    return [
        Split(d, float(r))
        for d, r in zip(dates, col)
        if pd.notna(r) and float(r) > 0
    ]


def fetch_splits(symbol: str) -> list[Split]:
    """All splits Yahoo knows for ``symbol`` (ratio = new shares per old)."""
    hist = yf.Ticker(_yf_symbol(symbol)).history(
        period="max", interval="1d", auto_adjust=False, actions=True
    )
    return _splits_from_history(hist)


def unadjust(df: pd.DataFrame, splits: list[Split]) -> pd.DataFrame:
    """Undo split adjustment: price on d is multiplied by the product of the
    ratios of splits with ``ex_date > d``; volume is divided by it."""
    out = df.copy()
    if out.empty or not splits:
        return out
    factors = []
    for d in out["date"]:
        f = 1.0
        for s in splits:
            if s.ex_date > d:
                f *= s.ratio
        factors.append(f)
    f = pd.Series(factors, index=out.index)
    for c in _PRICE_COLS:
        out[c] = out[c] * f
    out["volume"] = out["volume"] / f
    return out


def fetch_raw_daily_bars(symbol: str, start: date, end: date) -> pd.DataFrame:
    """Un-adjusted daily bars for [start, end] inclusive."""
    ticker = yf.Ticker(_yf_symbol(symbol))
    hist = ticker.history(
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),
        interval="1d",
        auto_adjust=False,
        actions=True,
    )
    if hist is None or hist.empty:
        return pd.DataFrame(columns=COLUMNS)
    # Splits after the window still shift every bar in it: use the full list.
    splits = fetch_splits(symbol)
    df = pd.DataFrame(
        {
            "symbol": symbol,
            "date": _local_dates(hist.index),
            "open": hist["Open"].to_numpy(),
            "high": hist["High"].to_numpy(),
            "low": hist["Low"].to_numpy(),
            "close": hist["Close"].to_numpy(),
            "volume": hist["Volume"].to_numpy(),
        }
    )[COLUMNS]
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    return unadjust(df, splits)
