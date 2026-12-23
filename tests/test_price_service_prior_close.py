"""Previous close = the session before each symbol's latest bar, not "before today".

`ohlcv_daily` only holds finished sessions (the nightly run loads yesterday's bar), so the
latest bar is always dated before today. "The last close before today" was therefore the
latest close itself, and every day change priced from Databento read 0.00%.
"""

from datetime import date
from unittest.mock import patch

import pytest

from src import price_service
from src.yahoo_history import Split


@pytest.fixture(autouse=True)
def _no_splits():
    with patch("src.trade_story.prices.load_splits_by_symbol", return_value={}) as m:
        yield m


def _rows(*triples):
    """(symbol, date, close) rows as the two-newest-bars-per-symbol query returns them."""
    return [{"symbol": s, "date": d, "close": c} for s, d, c in triples]


class _Row(dict):
    @property
    def _mapping(self):
        return self


def _fake_sql(rows):
    def _run(query, params=None, fetch_results=False):
        return [_Row(r) for r in rows]

    return _run


def test_batch_previous_close_is_the_session_before_the_latest_bar():
    rows = _rows(
        ("AAPL", date(2026, 12, 11), 200.0),  # latest (Friday)
        ("AAPL", date(2026, 12, 10), 190.0),  # the session before it
        ("MSFT", date(2026, 12, 10), 400.0),  # MSFT's newest bar is a day older
        ("MSFT", date(2026, 12, 9), 380.0),
    )
    with patch.object(price_service, "execute_sql", side_effect=_fake_sql(rows)):
        prev = price_service.get_previous_closes_batch(["AAPL", "MSFT"])
    assert prev == {"AAPL": 190.0, "MSFT": 380.0}


def test_batch_previous_close_order_of_rows_does_not_matter():
    rows = _rows(
        ("AAPL", date(2026, 12, 10), 190.0),
        ("AAPL", date(2026, 12, 11), 200.0),
    )
    with patch.object(price_service, "execute_sql", side_effect=_fake_sql(rows)):
        assert price_service.get_previous_closes_batch(["AAPL"]) == {"AAPL": 190.0}


def test_batch_previous_close_missing_with_a_single_bar_or_null_close():
    rows = _rows(
        ("NEW", date(2026, 12, 11), 10.0),  # IPO: one bar, no previous session
        ("GAP", date(2026, 12, 11), 5.0),
        ("GAP", date(2026, 12, 10), None),
    )
    with patch.object(price_service, "execute_sql", side_effect=_fake_sql(rows)):
        assert price_service.get_previous_closes_batch(["NEW", "GAP"]) == {}


def test_batch_previous_close_with_explicit_date_keeps_the_old_meaning():
    seen = {}

    def _run(query, params=None, fetch_results=False):
        seen.update(params or {})
        return [_Row({"symbol": "AAPL", "close": 150.0})]

    with patch.object(price_service, "execute_sql", side_effect=_run):
        prev = price_service.get_previous_closes_batch(["AAPL"], date(2026, 1, 20))
    assert prev == {"AAPL": 150.0}
    assert seen["before_date"] == date(2026, 1, 20)


def test_single_previous_close_is_the_session_before_the_latest_bar():
    rows = _rows(
        ("NVDA", date(2026, 12, 11), 180.0),
        ("NVDA", date(2026, 12, 10), 175.0),
    )
    with patch.object(price_service, "execute_sql", side_effect=_fake_sql(rows)):
        assert price_service.get_previous_close("NVDA") == 175.0


def test_crypto_never_reaches_the_table():
    with patch.object(price_service, "execute_sql") as sql:
        assert price_service.get_previous_closes_batch(["BTC"]) == {}
        assert price_service.get_previous_close("ETH") is None
    sql.assert_not_called()


def test_previous_close_is_put_on_the_latest_bars_share_basis_across_a_split(_no_splits):
    rows = _rows(
        ("NVDA", date(2026, 6, 9), 110.0),  # first bar after a 10-for-1
        ("NVDA", date(2026, 6, 8), 1000.0),
        ("AAPL", date(2026, 6, 9), 200.0),
        ("AAPL", date(2026, 6, 8), 190.0),
    )
    _no_splits.return_value = {
        "NVDA": [Split(date(2024, 6, 10), 10.0), Split(date(2026, 6, 9), 10.0)],
        "AAPL": [Split(date(2026, 6, 10), 4.0)],  # after the latest bar: not applied yet
    }
    with patch.object(price_service, "execute_sql", side_effect=_fake_sql(rows)):
        prev = price_service.get_previous_closes_batch(["NVDA", "AAPL"])
    assert prev == {"NVDA": 100.0, "AAPL": 190.0}


def test_previous_close_omitted_when_the_two_bars_are_far_apart():
    """A symbol whose newest two bars are weeks apart (a stale feed) has no day change."""
    rows = _rows(
        ("OLD", date(2026, 12, 11), 200.0),
        ("OLD", date(2026, 11, 20), 150.0),  # 21 days earlier
        ("NEAR", date(2026, 12, 11), 100.0),
        ("NEAR", date(2026, 12, 4), 90.0),  # 7 days: over the limit
        ("OK", date(2026, 12, 8), 50.0),
        ("OK", date(2026, 12, 2), 48.0),  # 6 days: kept
    )
    with patch.object(price_service, "execute_sql", side_effect=_fake_sql(rows)):
        prev = price_service.get_previous_closes_batch(["OLD", "NEAR", "OK"])
    assert prev == {"OK": 48.0}

def test_a_stock_held_in_two_accounts_still_has_its_previous_close():
    """GET /portfolio passes one symbol per position row, so a stock in two accounts comes
    twice. The query then returned its two bars twice, the latest close was taken as its own
    previous close, and the day change read 0."""
    bars = {"NVDA": [(date(2026, 12, 21), 141.44), (date(2026, 12, 18), 141.22)]}

    def _run(query, params=None, fetch_results=False):
        # unnest() yields one row per array element, repeats included
        return [_Row({"symbol": s, "date": d, "close": c}) for s in params["symbols"] for d, c in bars[s]]

    with patch.object(price_service, "execute_sql", side_effect=_run):
        assert price_service.get_previous_closes_batch(["NVDA", "NVDA"]) == {"NVDA": 141.22}
        assert price_service.get_previous_closes_batch(["NVDA", " nvda"]) == {"NVDA": 141.22}
