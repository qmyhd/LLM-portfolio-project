from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd

import pytest

from src.yahoo_history import NoYahooData, Split, fetch_history, fetch_raw_daily_bars, fetch_splits, unadjust


def _frame():
    return pd.DataFrame(
        {
            "symbol": ["X", "X"],
            "date": [date(2026, 1, 5), date(2026, 1, 6)],
            "open": [1.0, 1.1],
            "high": [1.0, 1.1],
            "low": [1.0, 1.1],
            "close": [1.00, 1.10],
            "volume": [100, 200],
        }
    )


def test_unadjust_reverse_split():
    out = unadjust(_frame(), [Split(date(2026, 1, 6), 0.1)])
    assert [round(v, 6) for v in out["close"]] == [0.10, 1.10]
    assert [round(v, 6) for v in out["open"]] == [0.10, 1.10]
    assert list(out["volume"]) == [1000, 200]


def test_unadjust_no_splits_identity():
    out = unadjust(_frame(), [])
    pd.testing.assert_frame_equal(out, _frame())


def test_unadjust_forward_split_and_multiple():
    df = _frame()
    out = unadjust(df, [Split(date(2026, 1, 6), 2.0), Split(date(2026, 1, 7), 3.0)])
    assert round(out["close"][0], 6) == 6.0  # 1.00 * 2 * 3
    assert round(out["close"][1], 6) == 3.3  # 1.10 * 3
    assert out["volume"][0] == 100 / 6


def _hist():
    idx = pd.DatetimeIndex(
        ["2026-01-05", "2026-01-06"], tz="America/New_York"
    )
    return pd.DataFrame(
        {
            "Open": [1.0, 1.1],
            "High": [1.0, 1.1],
            "Low": [1.0, 1.1],
            "Close": [1.0, 1.1],
            "Volume": [100, 200],
            "Stock Splits": [0.0, 0.1],
        },
        index=idx,
    )


def test_fetch_raw_daily_bars_normalises_dates_and_unadjusts():
    tk = MagicMock()
    tk.history.return_value = _hist()
    with patch("src.yahoo_history.yf.Ticker", return_value=tk) as T:
        df = fetch_raw_daily_bars("X", date(2026, 1, 1), date(2026, 1, 10))
    T.assert_called_with("X")
    assert tk.history.call_args.kwargs["auto_adjust"] is False
    assert list(df["date"]) == [date(2026, 1, 5), date(2026, 1, 6)]
    assert round(df["close"][0], 6) == 0.10
    assert list(df.columns) == ["symbol", "date", "open", "high", "low", "close", "volume"]


def test_fetch_splits_reads_column():
    tk = MagicMock()
    tk.history.return_value = _hist()
    with patch("src.yahoo_history.yf.Ticker", return_value=tk):
        assert fetch_splits("X") == [Split(date(2026, 1, 6), 0.1)]
    tk.history.return_value = _hist().assign(**{"Stock Splits": 0.0})
    with patch("src.yahoo_history.yf.Ticker", return_value=tk):
        assert fetch_splits("X") == []  # a real history with no splits in it


@pytest.mark.parametrize("hist", [None, pd.DataFrame(), _hist().drop(columns="Stock Splits")])
def test_no_history_is_an_error_not_no_splits(hist):
    """yfinance returns an empty frame on most errors."""
    tk = MagicMock()
    tk.history.return_value = hist
    with patch("src.yahoo_history.yf.Ticker", return_value=tk), pytest.raises(NoYahooData):
        fetch_splits("X")


def test_bars_are_never_unadjusted_with_an_unknown_split_list():
    tk = MagicMock()
    tk.history.side_effect = [_hist(), pd.DataFrame()]
    with patch("src.yahoo_history.yf.Ticker", return_value=tk), pytest.raises(NoYahooData):
        fetch_raw_daily_bars("X", date(2026, 1, 1), date(2026, 1, 10))


def test_history_has_the_split_adjusted_closes_without_unusable_ones():
    tk = MagicMock()
    tk.history.return_value = _hist()
    with patch("src.yahoo_history.yf.Ticker", return_value=tk):
        h = fetch_history("X")
    assert h.splits == [Split(date(2026, 1, 6), 0.1)]
    assert h.closes == [(date(2026, 1, 5), 1.0), (date(2026, 1, 6), 1.1)]  # as Yahoo gives them, not un-adjusted
    assert tk.history.call_args.kwargs == {"period": "max", "interval": "1d", "auto_adjust": False, "actions": True}
    tk.history.return_value = _hist().assign(Close=[float("nan"), 1.1])
    with patch("src.yahoo_history.yf.Ticker", return_value=tk):
        assert fetch_history("X").closes == [(date(2026, 1, 6), 1.1)]


def test_dots_become_dashes_for_yahoo_only():
    tk = MagicMock()
    tk.history.return_value = _hist()
    with patch("src.yahoo_history.yf.Ticker", return_value=tk) as T:
        df = fetch_raw_daily_bars("BRK.B", date(2026, 1, 1), date(2026, 1, 10))
    assert {c.args for c in T.call_args_list} == {("BRK-B",)}
    assert set(df["symbol"]) == {"BRK.B"}
