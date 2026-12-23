"""
Tests for market_data_service.py — yfinance wrapper.

All tests mock yfinance to avoid network calls.
"""

import threading
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _clear_caches():
    """Clear all TTL caches between tests to avoid cross-test pollution."""
    from src.market_data_service import (
        _company_cache,
        _company_lock,
        _quote_cache,
        _quote_lock,
        _returns_cache,
        _returns_fail_cache,
        _returns_lock,
        _search_cache,
        _search_lock,
    )
    with _company_lock:
        _company_cache.clear()
    with _quote_lock:
        _quote_cache.clear()
    with _returns_lock:
        _returns_cache.clear()
        _returns_fail_cache.clear()
    with _search_lock:
        _search_cache.clear()


@pytest.fixture(autouse=True)
def clear_caches():
    _clear_caches()
    yield
    _clear_caches()


# ---------------------------------------------------------------------------
# get_company_info
# ---------------------------------------------------------------------------

class TestGetCompanyInfo:

    @patch("src.market_data_service.yf", create=True)
    def test_returns_company_data(self, mock_yf):
        mock_ticker = MagicMock()
        mock_ticker.info = {
            "shortName": "Apple Inc.",
            "sector": "Technology",
            "industry": "Consumer Electronics",
            "marketCap": 3_000_000_000_000,
            "regularMarketPrice": 185.50,
        }
        mock_yf.Ticker.return_value = mock_ticker

        # Patch at the import site used inside the function
        with patch("src.market_data_service._fetch_company_info") as mock_fetch:
            mock_fetch.return_value = {
                "name": "Apple Inc.",
                "sector": "Technology",
                "industry": "Consumer Electronics",
                "marketCap": 3_000_000_000_000,
            }
            from src.market_data_service import get_company_info

            result = get_company_info("AAPL")

        assert result is not None
        assert result["name"] == "Apple Inc."
        assert result["sector"] == "Technology"

    def test_returns_none_on_exception(self):
        with patch("src.market_data_service._fetch_company_info", side_effect=Exception("boom")):
            from src.market_data_service import get_company_info

            result = get_company_info("INVALID")
        assert result is None


# ---------------------------------------------------------------------------
# get_realtime_quote
# ---------------------------------------------------------------------------

class TestGetRealtimeQuote:

    def test_calculates_day_change(self):
        with patch("src.market_data_service._fetch_realtime_quote") as mock_fetch:
            mock_fetch.return_value = {
                "price": 185.50,
                "previousClose": 183.00,
                "dayChange": 2.50,
                "dayChangePct": 1.3661,
            }
            from src.market_data_service import get_realtime_quote

            result = get_realtime_quote("AAPL")

        assert result is not None
        assert result["price"] == 185.50
        assert result["previousClose"] == 183.00
        assert result["dayChange"] == 2.50
        assert abs(result["dayChangePct"] - 1.37) < 0.1

    def test_returns_none_on_failure(self):
        with patch("src.market_data_service._fetch_realtime_quote", side_effect=Exception("net err")):
            from src.market_data_service import get_realtime_quote

            result = get_realtime_quote("AAPL")
        assert result is None


# ---------------------------------------------------------------------------
# get_realtime_quotes_batch
# ---------------------------------------------------------------------------

class TestGetRealtimeQuotesBatch:

    def test_empty_list(self):
        from src.market_data_service import get_realtime_quotes_batch

        assert get_realtime_quotes_batch([]) == {}

    def test_returns_batch_results(self):
        with patch("src.market_data_service._fetch_quotes_batch") as mock_batch:
            mock_batch.return_value = {
                "AAPL": {"price": 185.0, "previousClose": 183.0, "dayChange": 2.0, "dayChangePct": 1.09},
                "MSFT": {"price": 420.0, "previousClose": 418.0, "dayChange": 2.0, "dayChangePct": 0.48},
            }
            from src.market_data_service import get_realtime_quotes_batch

            result = get_realtime_quotes_batch(["AAPL", "MSFT"])

        assert "AAPL" in result
        assert "MSFT" in result
        assert result["AAPL"]["price"] == 185.0

    def test_falls_back_to_individual_on_batch_failure(self):
        with (
            patch("src.market_data_service._fetch_quotes_batch", side_effect=Exception("batch fail")),
            patch("src.market_data_service._fetch_realtime_quote") as mock_single,
        ):
            mock_single.return_value = {
                "price": 185.0,
                "previousClose": 183.0,
                "dayChange": 2.0,
                "dayChangePct": 1.09,
            }
            from src.market_data_service import get_realtime_quotes_batch

            result = get_realtime_quotes_batch(["AAPL"])

        assert "AAPL" in result


# ---------------------------------------------------------------------------
# get_return_metrics
# ---------------------------------------------------------------------------

class TestGetReturnMetrics:

    def test_returns_metrics(self):
        with patch("src.market_data_service._fetch_return_metrics") as mock_fetch:
            mock_fetch.return_value = {
                "return1w": 2.5,
                "return1m": 5.1,
                "return3m": 12.3,
                "return1y": 35.7,
                "volatility30d": 22.4,
                "volatility90d": 20.1,
            }
            from src.market_data_service import get_return_metrics

            result = get_return_metrics("AAPL")

        assert result is not None
        assert result["return1w"] == 2.5
        assert result["volatility30d"] == 22.4

    def test_returns_none_on_failure(self):
        with patch("src.market_data_service._fetch_return_metrics", side_effect=Exception("err")):
            from src.market_data_service import get_return_metrics

            result = get_return_metrics("AAPL")
        assert result is None

    def test_a_failed_fetch_is_cached_for_minutes_not_an_hour(self):
        """A yfinance outage must not blank a ticker's returns for an hour after it ends."""
        import src.market_data_service as m

        with patch("src.market_data_service._fetch_return_metrics", side_effect=Exception("down")) as f:
            assert m.get_return_metrics("AAPL") is None
            assert m.get_return_metrics("AAPL") is None
        assert f.call_count == 1  # remembered briefly, so a page load does not retry per call
        assert m._returns_fail_cache.ttl == 300
        assert "AAPL" in m._returns_fail_cache and "AAPL" not in m._returns_cache

        # a genuine "no history" answer keeps the hour
        with patch("src.market_data_service._fetch_return_metrics", return_value=None):
            assert m.get_return_metrics("ZZZZ") is None
        assert "ZZZZ" in m._returns_cache

    def test_a_miss_is_remembered_so_portfolio_loads_do_not_refetch(self):
        """GET /portfolio asks for every holding's metrics in turn. A ticker yfinance has no
        history for (or a fetch that fails after its retries) used to be asked again on every
        page load, a network call (and up to 3 s of retry sleeps) per such ticker per load."""
        from src.market_data_service import get_return_metrics

        with patch("src.market_data_service._fetch_return_metrics", return_value=None) as none_fetch:
            assert get_return_metrics("DELISTED") is None
            assert get_return_metrics("DELISTED") is None
        assert none_fetch.call_count == 1

        with patch("src.market_data_service._fetch_return_metrics", side_effect=Exception("err")) as bad:
            assert get_return_metrics("FLAKY") is None
            assert get_return_metrics("FLAKY") is None
        assert bad.call_count == 1

    @staticmethod
    def _metrics_for(closes):
        import pandas as pd

        from src.market_data_service import _fetch_return_metrics

        ticker = MagicMock()
        ticker.history.return_value = pd.DataFrame({"Close": closes})
        with patch("yfinance.Ticker", return_value=ticker):
            return _fetch_return_metrics("RKLB")

    def test_an_unfinished_day_without_a_close_is_ignored(self):
        """After the close Yahoo can list today with an empty close. Every return was then NaN,
        which is not valid JSON, so GET /stocks/{ticker} answered 500 for every stock."""
        import json

        closes = [100.0 + i for i in range(100)]
        got = self._metrics_for([*closes, float("nan")])
        assert got == self._metrics_for(closes)
        assert got["return1w"] == round((199 - 194) / 194 * 100, 2)
        json.dumps(got, allow_nan=False)

    def test_too_few_real_closes_is_no_metrics(self):
        assert self._metrics_for([10.0, 11.0, 12.0, 13.0, float("nan")]) is None


# ---------------------------------------------------------------------------
# search_symbols
# ---------------------------------------------------------------------------

class TestSearchSymbols:

    def test_returns_results(self):
        with patch("src.market_data_service._fetch_search_results") as mock_fetch:
            mock_fetch.return_value = [
                {"symbol": "AAPL", "name": "Apple Inc.", "type": "stock"},
                {"symbol": "AAPLX", "name": "Something Else", "type": "stock"},
            ]
            from src.market_data_service import search_symbols

            result = search_symbols("AAPL")

        assert len(result) == 2
        assert result[0]["symbol"] == "AAPL"

    def test_empty_query(self):
        from src.market_data_service import search_symbols

        assert search_symbols("") == []
        assert search_symbols("  ") == []

    def test_returns_empty_on_failure(self):
        with patch("src.market_data_service._fetch_search_results", side_effect=Exception("err")):
            from src.market_data_service import search_symbols

            result = search_symbols("test")
        assert result == []


# ---------------------------------------------------------------------------
# Caching behaviour
# ---------------------------------------------------------------------------

class TestCaching:

    def test_second_call_uses_cache(self):
        call_count = 0

        def counting_fetch(symbol):
            nonlocal call_count
            call_count += 1
            return {"name": "Test", "sector": "", "industry": "", "marketCap": 0}

        with patch("src.market_data_service._fetch_company_info", side_effect=counting_fetch):
            from src.market_data_service import get_company_info

            get_company_info("AAPL")
            get_company_info("AAPL")

        assert call_count == 1  # Second call served from cache


# ---------------------------------------------------------------------------
# Crypto symbol normalisation
# ---------------------------------------------------------------------------

class TestCryptoNormalisation:

    def test_crypto_gets_usd_suffix(self):
        from src.market_data_service import _yf_symbol

        assert _yf_symbol("XRP") == "XRP-USD"
        assert _yf_symbol("BTC") == "BTC-USD"
        assert _yf_symbol("AAPL") == "AAPL"


# ---------------------------------------------------------------------------
# is_available
# ---------------------------------------------------------------------------

class TestIsAvailable:

    def test_true_when_importable(self):
        from src.market_data_service import is_available

        assert is_available() is True


# ---------------------------------------------------------------------------
# CRYPTO_IDENTITY
# ---------------------------------------------------------------------------

class TestCryptoIdentity:
    def test_crypto_identity_has_all_crypto_symbols(self):
        from src.market_data_service import _CRYPTO_SYMBOLS, CRYPTO_IDENTITY
        for sym in _CRYPTO_SYMBOLS:
            assert sym in CRYPTO_IDENTITY, f"{sym} missing from CRYPTO_IDENTITY"

    def test_crypto_identity_has_required_keys(self):
        from src.market_data_service import CRYPTO_IDENTITY
        for sym, info in CRYPTO_IDENTITY.items():
            assert "quote_symbol" in info, f"{sym} missing quote_symbol"
            assert "tv_symbol" in info, f"{sym} missing tv_symbol"
            assert info["quote_symbol"].endswith("-USD"), f"{sym} quote_symbol should end with -USD"

    def test_yf_symbol_uses_crypto_identity(self):
        from src.market_data_service import _yf_symbol
        assert _yf_symbol("BTC") == "BTC-USD"
        assert _yf_symbol("XRP") == "XRP-USD"
        assert _yf_symbol("TRUMP") == "TRUMP-USD"
        assert _yf_symbol("AAPL") == "AAPL"

    def test_crypto_identity_tv_symbols_have_exchange(self):
        from src.market_data_service import CRYPTO_IDENTITY
        for sym, info in CRYPTO_IDENTITY.items():
            assert ":" in info["tv_symbol"], f"{sym} tv_symbol must be EXCHANGE:SYMBOL format"


class TestHypeLtcUni:
    """Coins the owner has traded. Their Yahoo symbols could not be checked, so a missing or wrong
    quote must leave the broker's price in charge."""

    COINS = (("HYPE", "HYPE32196-USD"), ("LTC", "LTC-USD"), ("UNI", "UNI7083-USD"))

    def test_listed_with_their_yahoo_symbols(self):
        from src.market_data_service import _CRYPTO_SYMBOLS, _yf_symbol
        for sym, yahoo in self.COINS:
            assert sym in _CRYPTO_SYMBOLS and _yf_symbol(sym) == yahoo

    def test_a_coin_yahoo_does_not_know_is_omitted_without_spoiling_the_others(self):
        from src.market_data_service import _fetch_quotes_batch
        good = MagicMock(info={"regularMarketPrice": 80.0, "regularMarketPreviousClose": 100.0})
        fake = MagicMock(tickers={"HYPE32196-USD": MagicMock(info={}), "LTC-USD": good})  # UNI's key is missing
        with patch("yfinance.Tickers", return_value=fake):
            out = _fetch_quotes_batch(["HYPE", "LTC", "UNI"])
        assert set(out) == {"LTC"} and out["LTC"]["price"] == 80.0

    def test_broker_price_wins_over_an_empty_or_wrong_quote(self):
        from app.portfolio_total import fetch_price_inputs, pick_price
        for quotes in ({}, {s: {"price": 0.0001, "previousClose": 1.0} for s, _ in self.COINS}):
            stored = MagicMock(return_value={})
            prices, _, got = fetch_price_inputs(
                [s for s, _ in self.COINS], latest_closes=stored, previous_closes=stored, realtime_quotes=lambda s: quotes
            )
            stored.assert_not_called()  # never the bars of LTC Properties
            for sym, _ in self.COINS:
                quote = got.get(sym)
                assert pick_price(sym, 10.0, 25.0, prices.get(sym), quote and quote["price"]) == (25.0, "snaptrade")
