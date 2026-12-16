"""The bot's position report, worked by hand."""

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from src.position_analysis import analyze_position_history, generate_position_report
from src.yahoo_history import Split

WINDOW = (datetime(2026, 12, 1), datetime(2026, 12, 31))


def _t(action, when, qty, price):
    return {"symbol": "NVDA", "side": action, "executed_at": pd.Timestamp(when), "price": price,
            "units": -qty if action == "SELL" else qty, "amount": qty * price}


def _patched(trades, price, splits=(), fn=analyze_position_history):
    with (
        patch("src.position_analysis._load_share_history", return_value=[dict(x) for x in trades]),
        patch("src.trade_story.prices.load_splits_by_symbol", return_value={"NVDA": list(splits)}),
        patch("src.position_analysis.get_current_price", return_value=price),
    ):
        return fn("NVDA", *WINDOW)


def test_shares_bought_before_the_window_keep_their_cost():
    # 10 @ $100 in January; sell 4 @ $150 in December: +$200; 6 left, +$300 at $150.
    s = _patched([_t("BUY", "2026-01-05", 10, 100.0), _t("SELL", "2026-12-05", 4, 150.0)], 150.0)
    p = s["position_summary"]
    assert (p["current_shares"], p["realized_pnl"], p["unrealized_pnl"]) == (6, 200.0, 300.0)
    assert s["trading_activity"]["total_trades"] == 1


def test_selling_more_than_is_on_record():
    # Sell 15 with 10 @ $100 on record: the cost is not known, and nothing is owed afterwards.
    # Then 10 @ $130: 10 shares at $130 (the count went to -5, so it was 5 shares at $260).
    p = _patched([_t("BUY", "2026-12-01", 10, 100.0), _t("SELL", "2026-12-02", 15, 120.0),
                  _t("BUY", "2026-12-03", 10, 130.0)], 130.0)["position_summary"]
    assert (p["realized_pnl"], p["current_shares"], p["current_cost_basis"]) == (0.0, 10, 130.0)


def test_split_between_purchase_and_today():
    s = _patched([_t("BUY", "2026-12-01", 1, 1000.0)], 120.0, [Split(date(2026, 12, 10), 10.0)])
    p = s["position_summary"]
    assert (p["current_shares"], p["current_cost_basis"], p["unrealized_pnl"]) == (10, 100.0, 200.0)
    line = [(c["date"].date(), c["avg_cost_basis"]) for c in s["timeline_data"]["cost_basis_evolution"]]
    assert line == [(date(2026, 12, 1), 1000.0), (date(2026, 12, 10), 100.0)]  # follows the raw chart


def test_no_price_is_not_a_total_loss():
    trades = [_t("BUY", "2026-12-01", 10, 100.0)]
    assert _patched(trades, 0.0)["position_summary"]["unrealized_pnl"] is None  # was -$1,000
    assert "Unrealized P/L: unknown" in _patched(trades, 0.0, fn=generate_position_report)


def test_average_price_is_per_share_and_win_rate_is_per_sale():
    trades = [_t("BUY", "2026-12-01", 1, 100.0), _t("BUY", "2026-12-02", 99, 200.0),
              _t("SELL", "2026-12-03", 10, 250.0), _t("SELL", "2026-12-04", 10, 150.0)]
    s = _patched(trades, 199.0)
    assert s["trading_activity"]["avg_buy_price"] == 199.0  # was 150
    assert s["position_summary"]["win_rate_pct"] == 50.0  # one up, one down
    assert "Win Rate: 50% of sales" in _patched(trades, 199.0, fn=generate_position_report)


def test_coin_is_not_priced_from_a_stock():
    from src.position_analysis import get_current_price

    with patch("src.db.execute_sql", return_value=[(22.5,)]) as sql:
        assert get_current_price("SOL") == 0.0
    sql.assert_not_called()


def test_history_comes_from_both_tables_with_reinvestments():
    """10 @ $100 (an old activity), $30 reinvested into 0.25, 5 @ $110 (an order only)."""
    activities = [
        {"id": "a1", "symbol": "NVDA", "side": "BUY", "price": 100, "units": 10, "amount": 1000,
         "executed_at": pd.Timestamp("2022-01-03"), "account_id": "x"},
        {"id": "a2", "symbol": "NVDA", "side": "REI", "price": 120, "units": 0.25, "amount": 30,
         "executed_at": pd.Timestamp("2026-12-03"), "account_id": "x"},
    ]
    orders = [{"id": "o1", "symbol": "NVDA", "side": "BUY", "price": 110, "units": 5, "amount": 0,
               "executed_at": pd.Timestamp("2026-12-04"), "account_id": "x"}]
    queries = []

    def sql(query, params=None, fetch_results=False):
        queries.append(query)
        return [SimpleNamespace(_mapping=r) for r in (activities if "FROM activities" in query else orders)]

    with (
        patch("src.db.execute_sql", sql),
        patch("src.trade_story.prices.load_splits_by_symbol", return_value={}),
        patch("src.position_analysis.get_current_price", return_value=110.0),
    ):
        s = analyze_position_history("nvda", *WINDOW)
    p = s["position_summary"]
    assert p["current_shares"] == 15.25
    assert p["current_cost_basis"] * 15.25 == pytest.approx(1000 + 30 + 550)
    assert s["trading_activity"]["buy_trades"] == 1  # only the December purchase; REI is not a trade
    assert all("CAST(:end_date AS date) + 1" in q for q in queries)


def test_shares_moved_in_make_the_open_result_unknown():
    s = _patched([_t("EXTERNAL_ASSET_TRANSFER_IN", "2026-01-05", 10, 0.0), _t("BUY", "2026-12-01", 1, 100.0)], 120.0)
    p = s["position_summary"]
    assert (p["current_shares"], p["unrealized_pnl"], p["current_cost_basis"]) == (11, None, 100.0)


def test_first_trade_in_the_window_a_sale_books_nothing():
    trades = [_t("SELL", "2026-12-02", 5, 110.0), _t("BUY", "2026-12-03", 10, 100.0), _t("SELL", "2026-12-04", 4, 120.0)]
    out = _patched(trades, 125.0)
    assert out["timeline_data"]["pnl_evolution"][0]["trade_pnl"] == 0
    assert out["position_summary"]["realized_pnl"] == (120.0 - 100.0) * 4.0
