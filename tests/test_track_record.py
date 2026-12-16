from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest

from src.yahoo_history import Split


@pytest.fixture(autouse=True)
def splits():
    with patch("app.routes.trades.load_splits_by_symbol", return_value={}) as m:
        yield m


class _Row(dict):
    """A SQLAlchemy-like row that tests can amend with |."""

    @property
    def _mapping(self):
        return dict(self)

    def __or__(self, other):
        return _Row({**self, **other})


def _row(d):
    return _Row(d)


@patch("app.track_record.execute_sql")
def test_track_record_realized_and_winrate(mock_sql):
    # One symbol: BUY 10 @100, SELL 10 @120 (closed, +20%). Then a position row.
    activities = [
        _row({"id": "a1", "symbol": "AAPL", "side": "BUY", "price": 100.0, "units": 10,
              "amount": 1000.0, "fee": 0.0, "executed_at": datetime(2026, 1, 2), "description": None}),
        _row({"id": "a2", "symbol": "AAPL", "side": "SELL", "price": 120.0, "units": 10,
              "amount": 1200.0, "fee": 0.0, "executed_at": datetime(2026, 2, 1), "description": None}),
    ]
    positions = []  # nothing held now
    all_positions = []
    mock_sql.side_effect = [activities, [], positions, all_positions]

    from app.track_record import compute_stock_track_record
    tr = compute_stock_track_record("AAPL", None)

    assert tr["symbol"] == "AAPL"
    assert tr["tradeCount"] == 2
    assert tr["winRate"] == 100.0          # the single closed SELL was profitable
    assert round(tr["realizedPnlPct"], 1) == 20.0
    assert tr["avgHoldDays"] == 30          # Jan 2 -> Feb 1
    assert tr["currentQty"] == 0.0


@patch("app.track_record.execute_sql")
def test_track_record_empty(mock_sql):
    mock_sql.side_effect = [[], [], [], []]
    from app.track_record import compute_stock_track_record
    tr = compute_stock_track_record("ZZZZ", None)
    assert tr["tradeCount"] == 0
    assert tr["realizedPnlPct"] == 0.0
    assert tr["winRate"] is None  # no closed sale, so no rate


def _t(side, units, price, when, **kw):
    return _row({"id": f"{side}{when}", "symbol": "NVDA", "side": side, "price": price, "units": units,
                 "amount": 0.0, "fee": 0.0, "executed_at": when, "description": None, **kw})


def _record(activities, orders=()):
    from app.track_record import compute_stock_track_record

    with patch("app.track_record.execute_sql", side_effect=[list(activities), list(orders), [], []]):
        return compute_stock_track_record("NVDA", None)


def test_hold_is_measured_from_the_current_holding():
    # In and out in 2021, back in on 1/1/2026 and out 10 days later: holds of 30 and 10 days,
    # average 20. Measured from the first purchase ever, the second was 1,836 days.
    tr = _record([
        _t("BUY", 1, 10.0, datetime(2021, 1, 1)), _t("SELL", 1, 11.0, datetime(2021, 1, 31)),
        _t("BUY", 1, 100.0, datetime(2026, 1, 1)), _t("SELL", 1, 110.0, datetime(2026, 1, 11)),
    ])
    assert tr["avgHoldDays"] == 20


def test_dividends_are_not_trades():
    tr = _record([
        _t("BUY", 1, 10.0, datetime(2026, 1, 1)), _t("DIVIDEND", 0, None, datetime(2026, 2, 1)),
        _t("FEE", None, None, datetime(2026, 3, 1)),
    ])
    assert tr["tradeCount"] == 1
    assert tr["lastTradeDate"].startswith("2026-01-01")


def test_split_between_purchase_and_sale(splits):
    # 1 @ $1,000 is 10 @ $100 after the split; sold @ $120: +20%, a win (was -88%, a loss).
    splits.return_value = {"NVDA": [Split(date(2024, 6, 10), 10.0)]}
    tr = _record([_t("BUY", 1, 1000.0, datetime(2024, 5, 1)), _t("SELL", 10, 120.0, datetime(2024, 7, 1))])
    assert (tr["realizedPnlPct"], tr["winRate"]) == (20.0, 100.0)


def test_a_sale_with_unknown_cost_is_left_out():
    tr = _record([_t("BUY", 1, 100.0, datetime(2026, 1, 1)), _t("SELL", 10, 200.0, datetime(2026, 1, 5))])
    assert tr["tradeCount"] == 2 and tr["realizedPnlPct"] == 0.0 and tr["best"] == 0.0
    assert tr["winRate"] is None


def test_return_is_total_profit_over_total_cost():
    # 1 @ $100 sold @ $50 (-$50), 9 @ $100 sold @ $110 (+$90): +$40 on $1,000 = +4% (the plain
    # average of -50% and +10% was -20%).
    tr = _record([_t("BUY", 10, 100.0, datetime(2026, 1, 1)), _t("SELL", -1, 50.0, datetime(2026, 1, 2)),
                  _t("SELL", -9, 110.0, datetime(2026, 1, 3))])
    assert (tr["realizedPnlPct"], tr["winRate"], tr["best"], tr["worst"]) == (4.0, 50.0, 10.0, -50.0)


def test_break_even_is_neither_a_win_nor_a_loss():
    buys = [_t("BUY", 3, 100.0, datetime(2026, 1, 1))]
    even, up = _t("SELL", -1, 100.004, datetime(2026, 1, 2)), _t("SELL", -1, 110.0, datetime(2026, 1, 3))
    assert _record([*buys, even, up])["winRate"] == 100.0
    assert _record([*buys, even])["winRate"] is None


def test_reinvested_dividends_count_in_cost_but_are_not_trades():
    # 10 @ $100, then a $22 dividend buys 0.2 more: $1,022 for 10.2 shares. All sold @ $110 = $1,122:
    # +9.78% (blank without the 0.2). One purchase, one sale, held 30 days.
    tr = _record([_t("BUY", 10, 100.0, datetime(2026, 1, 1)),
                  _t("REI", 0.2, 110.0, datetime(2026, 1, 15)) | {"amount": -22.0},
                  _t("SELL", -10.2, 110.0, datetime(2026, 1, 31))])
    assert (tr["tradeCount"], tr["realizedPnlPct"], tr["winRate"], tr["avgHoldDays"]) == (2, 9.78, 100.0, 30)


def test_a_leftover_reinvestment_is_not_an_entry():
    # A dividend paid after the 2021 sale buys 0.01 share. The holding starts with the 2026 purchase.
    tr = _record([_t("BUY", 10, 100.0, datetime(2021, 1, 1)), _t("SELL", -10, 100.0, datetime(2021, 1, 11)),
                  _t("REI", 0.01, 100.0, datetime(2021, 2, 1)) | {"amount": 1.0},
                  _t("BUY", 10, 100.0, datetime(2026, 1, 1)), _t("SELL", -10, 120.0, datetime(2026, 1, 11))])
    assert tr["avgHoldDays"] == 10


def test_prices_as_the_database_returns_them():
    """numeric columns come back as Decimal, which does not divide by the float average cost."""
    tr = _record([_t("BUY", Decimal("2"), Decimal("100"), datetime(2026, 1, 1)),
                  _t("SELL", Decimal("2"), Decimal("110"), datetime(2026, 1, 5))])
    assert tr["realizedPnlPct"] == 10.0
