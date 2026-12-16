"""GET /stocks/{ticker}: a held position is priced as on /portfolio, never at 0.

Every coin, and any ticker without a stored close, used to be valued at 0 and so read -100%.
"""

from contextlib import ExitStack
from datetime import date
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.main import app
from tests._budget_world import Row, World
from tests.test_request_budget import settle

TOTAL = 10_000.0


def pos(symbol, qty, avg, broker, bucket="long_term"):
    return {"symbol": symbol, "quantity": qty, "average_cost": avg, "snaptrade_price": broker, "_bucket": bucket}


@pytest.fixture
def stock(monkeypatch):
    """(role, ticker, positions) -> the route's JSON. Yahoo quotes every symbol at 50, up from 40."""
    monkeypatch.setenv("DISABLE_AUTH", "true")
    world = World()
    world.bars["SOL"] = [(date(2026, 12, 14), 999.0)]  # a stock that shares the coin's ticker
    held: list[dict] = []

    def sql(query, params=None, fetch_results=False, **_):
        q, p = " ".join(query.split()), params or {}
        if "FROM positions p" in q:
            rows = [r for r in held if p.get("bucket") in (None, r["_bucket"])]
            if "SUM(p.quantity)" in q:
                qty = sum(r["quantity"] for r in rows)
                cost = sum(r["quantity"] * r["average_cost"] for r in rows)
                return [Row(quantity=qty or None, average_buy_price=cost / qty if qty else None)]
            return [Row(**{k: v for k, v in r.items() if k != "_bucket"}) for r in rows]
        return [Row(ok=1)] if "FROM symbols" in q else []

    def call(role, ticker, positions, warm=True, bucket=None):
        held[:] = positions
        viewer = OWNER_VIEWER if role == "owner" else Viewer("g", role)
        app.dependency_overrides[resolve_viewer] = lambda: viewer
        if warm:
            from src.market_data_service import get_realtime_quotes_batch

            get_realtime_quotes_batch([ticker])
        resp = TestClient(app).get(f"/stocks/{ticker}" + (f"?bucket={bucket}" if bucket else ""))
        assert resp.status_code == 200, resp.text
        return resp.json()

    call.world = world
    with world.installed(), ExitStack() as stack:
        stack.enter_context(patch("app.routes.stocks.execute_sql", side_effect=sql))
        stack.enter_context(patch("app.routes.stocks.positions_total_value", return_value=TOTAL))
        yield call
        world.gate.set()
        settle()


def money(body):
    return tuple(body[k] for k in ("currentPositionValue", "unrealizedPnl", "unrealizedPnlPct"))


def test_a_coin_is_valued_at_the_brokers_price_not_zero(stock):
    body = stock("owner", "SOL", [pos("SOL", 10, 100, 120)])
    assert money(body) == (1200.0, 200.0, 20.0)
    assert body["positionWeightPct"] == 12.0


def test_a_coin_without_a_broker_price_uses_its_own_quote_never_the_stocks_close(stock):
    body = stock("owner", "SOL", [pos("SOL", 10, 40, 0)])
    assert money(body) == (500.0, 100.0, 25.0)
    assert body["latestClosePrice"] is None  # 999 is the stock's
    assert {symbol for _, symbol in stock.world.yahoo} == {"SOL-USD"}


def test_a_stock_without_a_stored_close_uses_the_broker_then_yahoo(stock):
    assert money(stock("owner", "NOBARS", [pos("NOBARS", 10, 100, 110)])) == (1100.0, 100.0, 10.0)
    assert money(stock("owner", "NOBARS", [pos("NOBARS", 10, 40, 0)])) == (500.0, 100.0, 25.0)


def test_the_stored_close_still_comes_first(stock):
    assert money(stock("owner", "EQ00", [pos("EQ00", 10, 100, 5)])) == (1299.0, 299.0, 29.9)


@pytest.mark.parametrize("role", ["owner", "guest"])
def test_at_cost_the_pnl_is_unknown_and_the_weight_stays(stock, role):
    stock.world.gate.clear()  # Yahoo hangs: only the cost is left
    body = stock(role, "SOL", [pos("SOL", 10, 37.77, 0)], warm=False)
    assert body["unrealizedPnl"] is None and body["unrealizedPnlPct"] is None
    assert body["held"] is True and body["positionWeightPct"] == 3.78
    assert body["currentPositionValue"] == (377.7 if role == "owner" else None)
    assert body["currentPositionQty"] == (10 if role == "owner" else None)
    assert [k for k, v in body.items() if v == 37.77] == ["avgBuyPrice"]  # public by the owner's list


def test_accounts_without_a_price_are_left_out_of_the_pnl_only(stock):
    stock.world.gate.clear()
    body = stock("owner", "SOL", [pos("SOL", 10, 50, 60), pos("SOL", 30, 40, 0)], warm=False)
    assert money(body) == (1800.0, 100.0, 20.0)  # 600 vs 500; 30 more at their cost of 1,200
    assert body["currentPositionQty"] == 40 and body["avgBuyPrice"] == 42.5


def test_a_guest_sees_the_percentages_and_no_size(stock):
    body = stock("guest", "SOL", [pos("SOL", 10, 100, 120)])
    assert body["unrealizedPnlPct"] == 20.0 and body["positionWeightPct"] == 12.0
    assert all(body[k] is None for k in ("currentPositionQty", "currentPositionValue", "unrealizedPnl"))


def test_a_bucket_scopes_the_position_but_not_the_weight(stock):
    rows = [pos("SOL", 10, 100, 120), pos("SOL", 5, 60, 120, bucket="swing")]
    body = stock("owner", "SOL", rows, bucket="swing")
    assert money(body) == (600.0, 300.0, 100.0) and body["currentPositionQty"] == 5
    assert body["positionWeightPct"] == 18.0
    elsewhere = stock("owner", "SOL", rows, bucket="day")
    assert elsewhere["currentPositionQty"] is None and money(elsewhere) == (None, None, None)
    assert elsewhere["held"] is True


def test_not_held(stock):
    body = stock("owner", "SOL", [])
    assert body["held"] is False and body["positionWeightPct"] is None
    assert body["currentPositionQty"] is None and body["avgBuyPrice"] is None and money(body) == (None, None, None)
