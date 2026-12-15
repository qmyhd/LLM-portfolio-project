"""Yahoo Finance daily history, stored raw (not split-adjusted).

Yahoo's OHLC is split-adjusted even with ``auto_adjust=False``, so bars are
un-adjusted here using the split list before they are stored. Split
adjustment for scoring happens later, at compute time, from ``stock_splits``.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import NamedTuple

import pandas as pd
import yfinance as yf

from src.market_data_service import _yf_symbol

Split = NamedTuple("Split", [("ex_date", date), ("ratio", float)])

# closes: (session date, split-adjusted close) oldest first, without unusable prices.
YahooHistory = NamedTuple("YahooHistory", [("splits", list[Split]), ("closes", list[tuple[date, float]])])


class NoYahooData(Exception):
    """Yahoo returned no price history, which is also what yfinance returns on most errors. It
    says nothing about splits."""


def _yahoo_symbol(symbol: str) -> str:
    """Our symbol as Yahoo spells it: share classes use a dash (BRK.B is BRK-B there)."""
    return _yf_symbol(symbol).replace(".", "-")


COLUMNS = ["symbol", "date", "open", "high", "low", "close", "volume"]
_PRICE_COLS = ["open", "high", "low", "close"]


def _local_dates(index: pd.DatetimeIndex) -> list[date]:
    """Yahoo's index is exchange-local midnight; read the ET calendar date."""
    if index.tz is None:
        index = index.tz_localize("America/New_York")
    return list(index.tz_convert("America/New_York").date)


def _splits_from_history(hist: pd.DataFrame) -> list[Split]:
    if hist is None or hist.empty or "Stock Splits" not in hist.columns:
        raise NoYahooData("Yahoo returned no price history")
    col = hist["Stock Splits"]
    dates = _local_dates(hist.index)
    return [
        Split(d, float(r))
        for d, r in zip(dates, col)
        if pd.notna(r) and float(r) > 0
    ]


def fetch_history(symbol: str) -> YahooHistory:
    """Yahoo's whole daily history for ``symbol``: every split it lists (ratio = new shares per
    old) and its split-adjusted closes. No history at all raises ``NoYahooData``."""
    hist = yf.Ticker(_yahoo_symbol(symbol)).history(
        period="max", interval="1d", auto_adjust=False, actions=True
    )
    splits = _splits_from_history(hist)
    closes = [(d, float(c)) for d, c in zip(_local_dates(hist.index), hist["Close"], strict=True)]
    return YahooHistory(splits, [(d, c) for d, c in closes if math.isfinite(c) and c > 0])


def fetch_splits(symbol: str) -> list[Split]:
    """The splits of `fetch_history`. An empty list means Yahoo has a history with none in it."""
    return fetch_history(symbol).splits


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


_ET = ZoneInfo("America/New_York")


def last_completed_session_date(now: datetime | None = None) -> date:
    """ET date of the newest session that can have closed: today after 16:00
    ET, otherwise yesterday. Never store a bar later than this (an intraday
    bar would stick, since inserts are DO NOTHING)."""
    now_et = (now or datetime.now(_ET)).astimezone(_ET)
    today = now_et.date()
    return today if now_et.hour >= 16 else today - timedelta(days=1)


def fetch_raw_daily_bars(
    symbol: str, start: date, end: date, now: datetime | None = None
) -> pd.DataFrame:
    """Un-adjusted daily bars for [start, end] inclusive, capped at the last
    completed ET session (``end`` is clamped, and later bars are dropped)."""
    end = min(end, last_completed_session_date(now))
    if end < start:
        return pd.DataFrame(columns=COLUMNS)
    ticker = yf.Ticker(_yahoo_symbol(symbol))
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
    df = df[df["date"] <= end].dropna(subset=["close"]).reset_index(drop=True)
    return unadjust(df, splits)
