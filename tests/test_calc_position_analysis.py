"""The bot's position report, worked by hand."""

from datetime import date, datetime
from unittest.mock import patch

import pandas as pd
import pytest

from src.position_analysis import analyze_position_history, generate_position_report
from src.yahoo_history import Split

WINDOW = (datetime(2026, 12, 1), datetime(2026, 12, 31))


def _t(action, when, qty, price):
    return {"symbol": "NVDA", "action": action, "execution_date": pd.Timestamp(when), "execution_price": price,
            "total_quantity": qty, "trade_value": qty * price}


def _patched(trades, price, splits=(), fn=analyze_position_history):
    with (
        patch("src.trade_queries.query_trade_data", return_value=pd.DataFrame(trades)),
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
    # Sell 15 with 10 @ $100 on record: P/L on 10 only (+$200), and nothing is owed afterwards.
    # Then 10 @ $130: 10 shares at $130 (the count went to -5, so it was 5 shares at $260).
    p = _patched([_t("BUY", "2026-12-01", 10, 100.0), _t("SELL", "2026-12-02", 15, 120.0),
                  _t("BUY", "2026-12-03", 10, 130.0)], 130.0)["position_summary"]
    assert (p["realized_pnl"], p["current_shares"], p["current_cost_basis"]) == (200.0, 10, 130.0)


def test_split_between_purchase_and_today():
    s = _patched([_t("BUY", "2026-12-01", 1, 1000.0)], 120.0, [Split(date(2026, 12, 10), 10.0)])
    p = s["position_summary"]
    assert (p["current_shares"], p["current_cost_basis"], p["unrealized_pnl"]) == (10, 100.0, 200.0)
    line = [(c["date"].date(), c["avg_cost_basis"]) for c in s["timeline_data"]["cost_basis_evolution"]]
    assert line == [(date(2026, 12, 1), 1000.0), (date(2026, 12, 10), 100.0)]  # follows the raw chart


def test_no_price_is_not_a_total_loss():
    trades = [_t("BUY", "2026-12-01", 10, 100.0)]
    assert _patched(trades, 0.0)["position_summary"]["unrealized_pnl"] is None  # was -$1,000
    assert "Unrealized P/L: no price" in _patched(trades, 0.0, fn=generate_position_report)


def test_average_price_is_per_share_and_win_rate_is_per_sale():
    trades = [_t("BUY", "2026-12-01", 1, 100.0), _t("BUY", "2026-12-02", 99, 200.0),
              _t("SELL", "2026-12-03", 10, 250.0), _t("SELL", "2026-12-04", 10, 150.0)]
    s = _patched(trades, 199.0)
    assert s["trading_activity"]["avg_buy_price"] == 199.0  # was 150
    assert s["position_summary"]["win_rate_pct"] == 50.0  # one up, one down
    assert "Win Rate: 50% of sales" in _patched(trades, 199.0, fn=generate_position_report)


def test_coin_is_not_priced_from_a_stock():
    from src.position_analysis import get_current_price

    with patch("src.db.execute_sql", side_effect=AssertionError("no query")):
        assert get_current_price("SOL") == pytest.approx(0.0)
