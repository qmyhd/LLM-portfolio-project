"""Crypto daily closes: one Yahoo history per symbol, sliced to the window asked for."""

from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import src.market_data_service as mds


@pytest.fixture
def yahoo():
    """yfinance.Ticker answering with a fixed history; `.history.return_value` can be replaced."""
    ticker = MagicMock()
    ticker.history.return_value = _history([100.0, 110.0, 120.0])
    with patch("yfinance.Ticker", return_value=ticker) as ctor:
        ctor.history = ticker.history
        yield ctor


def _history(closes):
    return pd.DataFrame({"Close": closes}, index=pd.date_range("2026-05-01", periods=len(closes)))


def test_maps_the_symbol_and_slices_every_window_from_one_fetch(yahoo):
    got = mds.get_crypto_price_series_batch(["BTC"], date(2026, 5, 1), date(2026, 5, 2))
    assert got == {"BTC": {"2026-05-01": 100.0, "2026-05-02": 110.0}}
    assert mds.get_crypto_price_series_batch(["BTC"], date(2026, 5, 2), date(2026, 5, 9)) == {
        "BTC": {"2026-05-02": 110.0, "2026-05-03": 120.0}
    }
    yahoo.assert_called_once_with("BTC-USD")


def test_a_failure_leaves_the_symbol_out():
    with patch("src.market_data_service._fetch_crypto_price_series", side_effect=RuntimeError("network down")):
        assert mds.get_crypto_price_series_batch(["ETH"], date(2026, 5, 1), date(2026, 5, 2)) == {}


def test_drops_nan_closes(yahoo):
    """yfinance returns a NaN close for an incomplete day: never in the series or the JSON."""
    yahoo.history.return_value = _history([100.0, float("nan"), 110.0])
    got = mds.get_crypto_price_series_batch(["BTC"], date(2026, 5, 1), date(2026, 5, 3))
    assert got == {"BTC": {"2026-05-01": 100.0, "2026-05-03": 110.0}}
