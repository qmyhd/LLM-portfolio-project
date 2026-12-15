"""Guest view of GET /stocks/{t} and GET /stocks/{t}/ohlcv: percentages only for non-owners."""

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.main import app

TOTAL = 50000.0
PRICE = 1587.316  # 7.7777 * PRICE rounds to 12345.67
OPTION_PRICE = "777.01"
SENTINELS_PROFILE = ("7.7777", "12345.67", "ACC-SECRET-1")
SENTINELS_OHLCV = ("3.3333", "1.1111", "7.7777", "12345.67", "ACC-SECRET-1")


def row(data: dict):
    r = MagicMock()
    r._mapping = data
    return r


def _pos(symbol, qty, avg, snap, account="ACC-SECRET-1", deleted=False):
    return {
        "symbol": symbol, "quantity": qty, "average_buy_price": avg, "average_cost": avg,
        "snaptrade_price": snap, "account_id": account, "_deleted": deleted,
    }


POSITIONS = [
    _pos("NVDA", 7.7777, 100.0, 0.0),
    _pos("MSFT", 100, 100.0, 120.0, account="ACC-SECRET-2"),
]


def _order(id_, action, qty, price, day, option_ticker=None):
    return {
        "id": id_, "action": action, "filled_quantity": qty, "execution_price": price,
        "time_executed": f"2026-11-{day:02d} 09:00:01", "date": f"2026-11-{day:02d}",
        "option_ticker": option_ticker,
    }


ORDERS = [
    _order("o-buy", "BUY", 3.3333, 15.0, 11),
    _order("o-sell", "SELL", 1.1111, 16.0, 12),
    _order("o-opt", "BUY", 2.0, float(OPTION_PRICE), 13, option_ticker="NVDA261218C00200000"),
    _order("o-buy-open", "BUY_OPEN", 1.0, float(OPTION_PRICE) + 1, 14),
]


def make_sql(positions=POSITIONS):
    """execute_sql stand-in for the stocks module: answers by query shape, applies the SQL it sees."""
    from app.privacy import guest_order_filter

    def fake(query, params=None, fetch_results=False, **_):
        params = params or {}
        q = " ".join(query.split())
        if "FROM ohlcv_daily" in q:
            return [row({"year_high": 1700.0, "year_low": 900.0, "avg_vol_30d": 1000.0})]
        if "FROM positions p" in q:
            sym = params.get("s", "").upper()
            rows = [p for p in positions if p["quantity"] > 0 and not p["_deleted"]]
            if "SUM(p.quantity)" in q:
                mine = [p for p in rows if p["symbol"] == sym]
                qty = sum(p["quantity"] for p in mine)
                cost = sum(p["quantity"] * p["average_buy_price"] for p in mine)
                return [{"quantity": qty or None, "average_buy_price": cost / qty if qty else None}]
            if "UPPER(p.symbol) = :sym" in q:
                rows = [p for p in rows if p["symbol"].upper() == params["sym"]]
            return [row(p) for p in rows]
        if "FROM orders o" in q:
            rows = list(ORDERS)
            if guest_order_filter("o") in q:
                rows = [r for r in rows if r["action"] in ("BUY", "SELL") and r["option_ticker"] is None]
            if "COUNT(*)" in q:
                sizes = [r["filled_quantity"] for r in rows]
                return [row({
                    "total": len(rows),
                    "buys": sum(r["action"] == "BUY" for r in rows),
                    "sells": sum(r["action"] == "SELL" for r in rows),
                    "avg_size": sum(sizes) / len(sizes) if sizes else None,
                    "first_trade": rows[0]["time_executed"] if rows else None,
                    "last_trade": rows[-1]["time_executed"] if rows else None,
                })]
            return [
                {"date": r["date"], "side": r["action"], "price": r["execution_price"],
                 "quantity": r["filled_quantity"]}
                for r in rows
            ]
        if "FROM discord_parsed_ideas dpi" in q:
            return [row({"total_mentions": 4, "m30d": 2, "m7d": 1, "bull": 3, "bear": 1, "neut": 0,
                         "sent_all": 0.5, "sent_30d": 0.4, "sent_7d": 0.3,
                         "first_at": None, "last_at": None})]
        if "FROM discord_parsed_ideas" in q:
            return [row({"exec": 1, "plan": 2, "ta": 3, "opt": 4, "cat": 5})]
        raise AssertionError(f"unexpected SQL: {q[:90]}")

    return fake


def _bars():
    idx = pd.to_datetime(["2026-11-10", "2026-11-11", "2026-11-12"])
    return pd.DataFrame(
        {"Open": [1.0, 2.0, 3.0], "High": [2.0, 3.0, 4.0], "Low": [0.5, 1.5, 2.5],
         "Close": [1.5, 2.5, 3.5], "Volume": [10, 20, 30]},
        index=idx,
    )


def _viewer(role):
    return OWNER_VIEWER if role == "owner" else Viewer(f"{role}-id", role)


@pytest.fixture
def get_as():
    saved = dict(app.dependency_overrides)

    def call(role, url, positions=POSITIONS, total=TOTAL, price=PRICE):
        app.dependency_overrides[resolve_viewer] = lambda: _viewer(role)
        app.dependency_overrides[require_api_key] = lambda: None
        with ExitStack() as stack:
            stack.enter_context(patch("app.routes.stocks.execute_sql", side_effect=make_sql(positions)))
            stack.enter_context(patch("app.routes.stocks.positions_total_value", return_value=total))
            stack.enter_context(patch("app.routes.stocks.get_latest_close", return_value=price))
            stack.enter_context(patch("app.routes.stocks.get_previous_close", return_value=price - 1))
            stack.enter_context(patch("app.routes.stocks.get_latest_closes_batch", return_value={"NVDA": price}))
            stack.enter_context(patch("app.routes.stocks.get_realtime_quotes_batch", return_value={}))
            stack.enter_context(patch("app.routes.stocks.get_ohlcv", return_value=_bars()))
            stack.enter_context(patch("src.market_data_service.get_return_metrics", return_value={}))
            stack.enter_context(patch("src.market_data_service.get_company_info", return_value={}))
            return TestClient(app).get(url)

    yield call
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


# Owner responses recorded from the handlers before this change (pre-existing keys only).
OWNER_PROFILE_BEFORE = {
    "avgBuyPrice": 100.0, "avgOrderSize": 1.86, "avgSentimentScore": 0.5,
    "avgSentimentScore30d": 0.4, "avgSentimentScore7d": 0.3, "avgVolume30d": 1000,
    "bearishMentionPct": 25.0, "bullishMentionPct": 75.0, "buyOrdersCount": 2, "companyName": None,
    "currentPositionQty": 7.7777, "currentPositionValue": 12345.67, "dailyChangePct": 0.06,
    "firstMentionedAt": None, "firstTradeDate": "2026-11-11 09:00:01", "industry": None,
    "labelCatalystNewsCount": 5, "labelOptionsCount": 4, "labelTechnicalAnalysisCount": 3,
    "labelTradeExecutionCount": 1, "labelTradePlanCount": 2, "lastMentionedAt": None,
    "lastTradeDate": "2026-11-14 09:00:01", "latestClosePrice": 1587.32, "marketCap": None,
    "mentionCount30d": 2, "mentionCount7d": 1, "neutralMentionPct": 0.0,
    "previousClosePrice": 1586.32, "return1mPct": None, "return1wPct": None, "return1yPct": None,
    "return3mPct": None, "sector": None, "sellOrdersCount": 1, "ticker": "NVDA",
    "totalMentionCount": 4, "totalOrdersCount": 4, "unrealizedPnl": 11567.9,
    "unrealizedPnlPct": 1487.32, "volatility30d": None, "volatility90d": None,
    "yearHigh": 1700.0, "yearLow": 900.0,
}
OWNER_OHLCV_BEFORE = {
    "data": [
        {"close": 1.5, "date": "2026-11-10", "high": 2.0, "low": 0.5, "open": 1.0, "volume": 10},
        {"close": 2.5, "date": "2026-11-11", "high": 3.0, "low": 1.5, "open": 2.0, "volume": 20},
        {"close": 3.5, "date": "2026-11-12", "high": 4.0, "low": 2.5, "open": 3.0, "volume": 30},
    ],
    "orders": [
        {"action": "BUY", "date": "2026-11-11", "price": 15.0, "quantity": 3.3333},
        {"action": "SELL", "date": "2026-11-12", "price": 16.0, "quantity": 1.1111},
        {"action": "BUY", "date": "2026-11-13", "price": 777.01, "quantity": 2.0},
        {"action": "BUY_OPEN", "date": "2026-11-14", "price": 778.01, "quantity": 1.0},
    ],
    "period": "1M",
    "ticker": "NVDA",
}

NEW_KEYS = {"held", "positionWeightPct", "mixedMentionPct"}


def test_owner_profile_unchanged_except_new_fields(get_as):
    data = get_as("owner", "/stocks/NVDA").json()
    data.pop("lastUpdated")
    assert {k: v for k, v in data.items() if k not in NEW_KEYS} == {
        k: v for k, v in OWNER_PROFILE_BEFORE.items() if k != "lastUpdated"
    }
    assert data["held"] is True
    assert data["positionWeightPct"] == 24.69


def test_owner_ohlcv_unchanged(get_as):
    assert get_as("owner", "/stocks/NVDA/ohlcv?period=1M").json() == OWNER_OHLCV_BEFORE


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_profile_hides_sizes_and_keeps_percentages(get_as, role):
    data = get_as(role, "/stocks/NVDA").json()
    for key in ("currentPositionQty", "currentPositionValue", "unrealizedPnl", "avgOrderSize"):
        assert key in data and data[key] is None
    owner = get_as("owner", "/stocks/NVDA").json()
    for key in ("avgBuyPrice", "unrealizedPnlPct"):
        assert data[key] == owner[key] and data[key] is not None
    assert data["held"] is True
    assert data["positionWeightPct"] == 24.69


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_order_counts_exclude_option_orders(get_as, role):
    owner = get_as("owner", "/stocks/NVDA").json()
    assert (owner["totalOrdersCount"], owner["buyOrdersCount"], owner["sellOrdersCount"]) == (4, 2, 1)
    data = get_as(role, "/stocks/NVDA").json()
    assert (data["totalOrdersCount"], data["buyOrdersCount"], data["sellOrdersCount"]) == (2, 1, 1)


@pytest.mark.parametrize("role", ["owner", "guest", "family"])
def test_held_true_with_position_false_without(get_as, role):
    held = get_as(role, "/stocks/NVDA").json()
    assert held["held"] is True and held["positionWeightPct"] == 24.69
    none = get_as(role, "/stocks/NVDA", positions=[]).json()
    assert none["held"] is False and none["positionWeightPct"] is None


@pytest.mark.parametrize("role", ["owner", "guest"])
def test_held_ignores_the_bucket_filter_and_deleted_accounts(get_as, role):
    deleted = [_pos("NVDA", 5, 100.0, 0.0, deleted=True)]
    assert get_as(role, "/stocks/NVDA", positions=deleted).json()["held"] is False
    # a bucket filter scopes the owner's numbers; held still reflects every account
    data = get_as(role, "/stocks/NVDA?bucket=long_term").json()
    assert data["held"] is True


@pytest.mark.parametrize("role", ["owner", "guest"])
def test_weight_is_null_when_the_total_is_zero(get_as, role):
    data = get_as(role, "/stocks/NVDA", total=0.0).json()
    assert data["held"] is True and data["positionWeightPct"] is None


@pytest.mark.parametrize("role", ["guest", "family"])
def test_no_sentinel_in_non_owner_responses(get_as, role):
    profile = get_as(role, "/stocks/NVDA").text
    ohlcv = get_as(role, "/stocks/NVDA/ohlcv?period=1M").text
    for s in SENTINELS_PROFILE:
        assert s not in profile, s
    for s in SENTINELS_OHLCV:
        assert s not in ohlcv, s
    assert OPTION_PRICE not in ohlcv
    assert "778.01" not in ohlcv


def test_owner_responses_contain_the_sentinels(get_as):
    profile = get_as("owner", "/stocks/NVDA").text
    assert "7.7777" in profile and "12345.67" in profile
    ohlcv = get_as("owner", "/stocks/NVDA/ohlcv?period=1M").text
    assert "3.3333" in ohlcv and "1.1111" in ohlcv and OPTION_PRICE in ohlcv


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_markers_keep_price_side_date_and_drop_quantity_and_options(get_as, role):
    body = get_as(role, "/stocks/NVDA/ohlcv?period=1M").json()
    assert body["orders"] == [
        {"date": "2026-11-11", "action": "BUY", "price": 15.0, "quantity": None},
        {"date": "2026-11-12", "action": "SELL", "price": 16.0, "quantity": None},
    ]
    assert [b["close"] for b in body["data"]] == [1.5, 2.5, 3.5]


@pytest.mark.parametrize("role", ["owner", "guest", "family"])
def test_ohlcv_cache_control_owner_private_five_minutes_others_never_stored(get_as, role):
    resp = get_as(role, "/stocks/NVDA/ohlcv?period=1M")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == (
        "private, max-age=300" if role == "owner" else "no-store"
    )


def test_guest_order_query_carries_the_sql_filter():
    from app.privacy import guest_order_filter

    seen = []
    base = make_sql()

    def spy(query, params=None, fetch_results=False, **kw):
        seen.append(" ".join(query.split()))
        return base(query, params, fetch_results, **kw)

    saved = dict(app.dependency_overrides)
    app.dependency_overrides[resolve_viewer] = lambda: Viewer("g", "guest")
    app.dependency_overrides[require_api_key] = lambda: None
    try:
        with ExitStack() as stack:
            stack.enter_context(patch("app.routes.stocks.execute_sql", side_effect=spy))
            stack.enter_context(patch("app.routes.stocks.positions_total_value", return_value=TOTAL))
            stack.enter_context(patch("app.routes.stocks.get_latest_close", return_value=PRICE))
            stack.enter_context(patch("app.routes.stocks.get_previous_close", return_value=PRICE))
            stack.enter_context(patch("app.routes.stocks.get_latest_closes_batch", return_value={"NVDA": PRICE}))
            stack.enter_context(patch("app.routes.stocks.get_realtime_quotes_batch", return_value={}))
            stack.enter_context(patch("app.routes.stocks.get_ohlcv", return_value=_bars()))
            stack.enter_context(patch("src.market_data_service.get_return_metrics", return_value={}))
            stack.enter_context(patch("src.market_data_service.get_company_info", return_value={}))
            client = TestClient(app)
            client.get("/stocks/NVDA")
            client.get("/stocks/NVDA/ohlcv?period=1M")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
    order_queries = [q for q in seen if "FROM orders o" in q]
    assert len(order_queries) == 2
    assert all(guest_order_filter("o") in q for q in order_queries)


def test_weight_equals_portfolio_diversity_with_no_bucket_filter():
    """The stock page weight is the same number /portfolio calls portfolioDiversity."""
    from tests.test_guest_portfolio import POSITIONS as PF_POSITIONS
    from tests.test_guest_portfolio import patched as portfolio_patched

    stock_rows = [
        {"symbol": p["symbol"], "quantity": p["quantity"], "average_buy_price": p["average_cost"],
         "average_cost": p["average_cost"], "snaptrade_price": p["snaptrade_price"],
         "account_id": p["account_id"], "_deleted": p["_deleted"]}
        for p in PF_POSITIONS
    ]
    latest = {"AAPL": 178.0, "MSFT": 123.4567, "VOO": 110.0}
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[resolve_viewer] = lambda: OWNER_VIEWER
    app.dependency_overrides[require_api_key] = lambda: None
    try:
        client = TestClient(app)
        with portfolio_patched() as _, patch(
            "app.portfolio_total.execute_sql", side_effect=_portfolio_total_sql(stock_rows)
        ), patch("app.portfolio_total.get_latest_closes_batch", return_value=latest), patch(
            "app.portfolio_total.get_realtime_quotes_batch",
            return_value={"BTC": {"price": 60000.0, "previousClose": 59000.0}},
        ):
            with patch("app.routes.portfolio.get_return_metrics", return_value=None):
                pf = client.get("/portfolio").json()
            diversity = {p["symbol"]: p["portfolioDiversity"] for p in pf["positions"]}
        for sym in ("AAPL", "MSFT", "VOO", "BTC"):
            with ExitStack() as stack:
                stack.enter_context(
                    patch("app.routes.stocks.execute_sql", side_effect=make_sql(stock_rows))
                )
                stack.enter_context(patch("app.portfolio_total.execute_sql", side_effect=_portfolio_total_sql(stock_rows)))
                stack.enter_context(patch("app.portfolio_total.get_latest_closes_batch", return_value=latest))
                stack.enter_context(patch("app.portfolio_total.get_realtime_quotes_batch", return_value={"BTC": {"price": 60000.0, "previousClose": 59000.0}}))
                stack.enter_context(patch("app.routes.stocks.get_latest_close", return_value=latest.get(sym, 1.0)))
                stack.enter_context(patch("app.routes.stocks.get_previous_close", return_value=latest.get(sym, 1.0)))
                stack.enter_context(patch("app.routes.stocks.get_latest_closes_batch", return_value=latest))
                stack.enter_context(patch("app.routes.stocks.get_realtime_quotes_batch", return_value={"BTC": {"price": 60000.0, "previousClose": 59000.0}}))
                stack.enter_context(patch("src.market_data_service.get_return_metrics", return_value={}))
                stack.enter_context(patch("src.market_data_service.get_company_info", return_value={}))
                body = client.get(f"/stocks/{sym}").json()
            assert diversity[sym] is not None
            assert body["positionWeightPct"] == diversity[sym], sym
            assert body["held"] is True
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


def _portfolio_total_sql(stock_rows):
    def fake(query, params=None, fetch_results=False, **_):
        assert "FROM positions p" in " ".join(query.split())
        return [row(p) for p in stock_rows if p["quantity"] > 0 and not p["_deleted"]]

    return fake
