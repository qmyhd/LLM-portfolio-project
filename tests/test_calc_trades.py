"""Trade P/L, worked by hand: splits, accounts, options, unknown cost, duplicates."""

from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest

from app.routes.trades import (
    _build_position_map,
    _compute_historical_basis,
    _enrich_trade,
    _merge_and_dedup,
    _trade_day,
)
from src.yahoo_history import Split

NVDA = {"NVDA": [Split(date(2024, 6, 10), 10.0)]}


def t(side, units, price, when, **kw):
    return {"id": f"{side}-{when}", "symbol": "NVDA", "side": side, "units": units, "price": price,
            "amount": (price or 0) * units, "executed_at": when, "source": "activity", **kw}


def enrich(trade, avg=None, cur=None, qty=0.0):
    pos = {"NVDA": {"quantity": qty, "avg_cost": avg, "current_price": cur, "market_value": 0.0}} if cur else {}
    return _enrich_trade(trade, pos, 0.0)


def test_sale_after_a_split():
    # Buy 1 @ $1,000. 10-for-1: now 10 @ $100. Sell 5 @ $120: 5 x $20 = +$100, +20%.
    buy, sell = t("BUY", 1, 1000.0, "2024-05-01"), t("SELL", 5, 120.0, "2024-07-01")
    _compute_historical_basis([buy, sell], NVDA)
    out = enrich(sell)
    assert (out.avgCost, out.realizedPnl, out.realizedPnlPct) == (100.0, 100.0, 20.0)


def test_purchases_on_both_sides_of_a_split_average_correctly():
    # 1 @ $1,000 = 10 new shares @ $100; then 10 @ $140. Average $120, sell 20 @ $132: +$240, +10%.
    # Unadjusted, the average was $2,400 / 11 = $218 and the sale showed -39.5%.
    trades = [t("BUY", 1, 1000.0, "2024-05-01"), t("BUY", 10, 140.0, "2024-08-01"), t("SELL", 20, 132.0, "2024-09-01")]
    _compute_historical_basis(trades, NVDA)
    out = enrich(trades[2])
    assert (out.realizedPnl, out.realizedPnlPct) == (240.0, 10.0)


def test_open_purchase_from_before_a_split():
    # Bought 2 @ $1,000 = 20 shares @ $100. At $150 today: +$1,000, +50% (showed -$1,700, -85%).
    buy = t("BUY", 2, 1000.0, "2024-05-01")
    _compute_historical_basis([buy], NVDA)
    out = enrich(buy, avg=100.0, cur=150.0, qty=20)
    assert (out.unrealizedPnl, out.unrealizedPnlPct) == (1000.0, 50.0)
    assert out.avgCost == 1000.0  # on the share count of the trade, like its price


def test_split_day_trade_dates():
    midnight = datetime(2024, 6, 10, tzinfo=timezone.utc)  # a bare trade date
    assert _trade_day(midnight) == date(2024, 6, 10)
    assert _trade_day(datetime(2024, 6, 11, 0, 30, tzinfo=timezone.utc)) == date(2024, 6, 10)  # 8:30 PM ET


def test_each_account_uses_its_own_cost():
    # IRA holds 10 @ $100; the other account buys 10 @ $200 and sells them @ $200: 0%, not +33%.
    trades = [
        t("BUY", 10, 100.0, "2026-01-02", account_id="ira"),
        t("BUY", 10, 200.0, "2026-01-03", account_id="ind"),
        t("SELL", 10, 200.0, "2026-01-04", account_id="ind"),
    ]
    _compute_historical_basis(trades)
    assert enrich(trades[2]).realizedPnlPct == 0.0


def test_option_order_is_not_a_share():
    # 1 share @ $100, then 1 contract at $2. The share's cost stays $100; the contract has no share P/L.
    share = t("BUY", 1, 100.0, "2026-01-02")
    contract = t("BUY", 1, 2.0, "2026-01-03", option_ticker="NVDA261218C00200000", source="order")
    sell = t("SELL", 1, 110.0, "2026-01-04")
    _compute_historical_basis([share, contract, sell])
    assert enrich(sell).realizedPnlPct == 10.0
    assert enrich(contract, avg=100.0, cur=120.0, qty=1).unrealizedPnlPct is None


def test_sale_bigger_than_the_recorded_purchases_has_no_known_cost():
    # 2 bought @ $100 on record, 10 sold @ $120: the cost of 8 is unknown (showed +$200).
    trades = [t("BUY", 2, 100.0, "2026-01-02"), t("SELL", 10, 120.0, "2026-01-03")]
    _compute_historical_basis(trades)
    out = enrich(trades[1], avg=90.0, cur=130.0, qty=5)
    assert (out.realizedPnl, out.realizedPnlPct, out.avgCost) == (None, None, None)


def test_rounding_dust_does_not_hide_a_sale():
    trades = [t("BUY", 10, 100.0, "2026-01-02"), t("SELL", 10.0001, 120.0, "2026-01-03")]
    _compute_historical_basis(trades)
    assert enrich(trades[1]).realizedPnlPct == 20.0


def test_sale_before_the_first_recorded_purchase():
    # Sold @ $50 in January, bought @ $80 in March. Today's $80 average is the March shares
    # (showed -37.5%). With no later purchase today's average is the one that was sold from.
    sold, bought = t("SELL", 10, 50.0, "2026-01-02"), t("BUY", 10, 80.0, "2026-03-02")
    _compute_historical_basis([sold, bought])
    assert enrich(sold, avg=80.0, cur=90.0, qty=10).realizedPnlPct is None
    alone = t("SELL", 10, 50.0, "2026-01-02")
    _compute_historical_basis([alone])
    assert enrich(alone, avg=40.0, cur=90.0, qty=10).realizedPnlPct == 25.0


def test_sale_without_a_price_still_takes_its_shares_out():
    # 10 @ $100, all sold (no price on record), 10 @ $200, sold @ $220: +10%, not +46.7%.
    trades = [t("BUY", 10, 100.0, "2026-01-02"), t("SELL", 10, None, "2026-01-03"),
              t("BUY", 10, 200.0, "2026-01-04"), t("SELL", 10, 220.0, "2026-01-05")]
    _compute_historical_basis(trades)
    assert enrich(trades[3]).realizedPnlPct == 10.0


def test_two_equal_purchases_in_one_minute_stay_two():
    acts = [t("BUY", 1, 100.0, "2026-01-02 10:00:05", id="a1"), t("BUY", 1, 100.0, "2026-01-02 10:00:40", id="a2")]
    orders = [t("BUY", 1, 100.0, "2026-01-02 10:00:05", id="o1", source="order"),
              t("BUY", 1, 100.0, "2026-01-02 10:00:40", id="o2", source="order")]
    assert {x["id"] for x in _merge_and_dedup(acts, orders)} == {"a1", "a2"}
    assert {x["id"] for x in _merge_and_dedup([], orders)} == {"o1", "o2"}


def test_same_trade_in_two_accounts_stays_two():
    acts = [t("BUY", 1, 100.0, "2026-01-02 10:00:00", id="a1", account_id="ira")]
    orders = [t("BUY", 1, 100.0, "2026-01-02 10:00:00", id="o1", source="order", account_id="ind")]
    assert len(_merge_and_dedup(acts, orders)) == 2


def test_order_filled_in_parts_is_counted_once():
    acts = [t("BUY", 4, 100.0, "2026-01-02 10:00:05", id="a1"), t("BUY", 6, 100.0, "2026-01-02 10:00:40", id="a2")]
    order = t("BUY", 10, 100.0, "2026-01-02 10:00:40", id="o1", source="order")
    assert {x["id"] for x in _merge_and_dedup(acts, [order])} == {"a1", "a2"}


def test_account_without_a_cost_is_not_a_cost_of_zero():
    rows = [{"symbol": "NVDA", "quantity": 10, "average_buy_price": 100.0, "current_price": 110.0},
            {"symbol": "NVDA", "quantity": 10, "average_buy_price": None, "current_price": 110.0}]
    assert _build_position_map(rows)["NVDA"]["avg_cost"] == 100.0  # was 50


@pytest.mark.parametrize("url", ["/trades/recent?types=SELL", "/stocks/NVDA/trades"])
def test_both_pages_use_old_orders_and_purchases_outside_the_filter(url):
    """The purchase is only in `orders`, long before the window, and the filter asks for sales."""
    from fastapi.testclient import TestClient

    from app.main import app

    buy = {**t("BUY", 10, 100.0, "2025-01-02 10:00:00"), "account_id": "x"}
    sell = {**t("SELL", 10, 130.0, "2026-12-01 10:00:00"), "account_id": "x"}

    def sql(query, params=None, fetch_results=False):
        if "FROM orders o" in query and ":cutoff" not in query:
            return [dict(buy)]
        if "FROM activities a" in query:
            return [dict(sell)]
        return []

    with (
        patch.dict("os.environ", {"DISABLE_AUTH": "true"}),
        patch("app.routes.trades.execute_sql", side_effect=sql),
        patch("app.routes.trades.positions_total_value", return_value=0.0),
        patch("app.routes.trades.load_splits_by_symbol", return_value={}),
    ):
        rows = TestClient(app).get(url).json()["trades"]
    assert next(r for r in rows if r["type"] == "SELL")["realizedPnlPct"] == 30.0
