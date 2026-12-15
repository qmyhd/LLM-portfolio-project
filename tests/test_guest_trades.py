"""Guest view of trades, activities and orders: percentages only for non-owners."""

from contextlib import ExitStack
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.main import app

TOTAL = 10000.0
SENTINELS = (
    "7.7777",
    "12345.67",
    "3.33",
    "4.44",
    "9.99",
    "ACC-SECRET-1",
    "Secret Brokerage",
    "units of NVDA @ $12345.67",
    "3.3333",
)


def _act(id_, type_, *, units=None, price=None, amount=None, fee=0.0, desc=None, option=None,
         symbol="NVDA", date="2026-11-10 10:00:00"):
    return {
        "id": id_, "account_id": "ACC-SECRET-1", "activity_type": type_, "side": type_.upper(),
        "trade_date": date, "executed_at": date, "settlement_date": None, "amount": amount,
        "price": price, "units": units, "symbol": symbol, "description": desc, "currency": "USD",
        "fee": fee, "fx_rate": None, "institution": "Secret Brokerage", "option_type": option,
        "created_at": date,
    }


ACTIVITIES = [
    _act("act-buy", "BUY", units=7.7777, price=6.43, amount=50.0, fee=3.33,
         desc="7.7777 units of NVDA @ $12345.67", date="2026-11-10 10:00:00"),
    _act("act-sell", "sell", units=2.5, price=100.0, amount=12345.67,
         desc="2.5 units of NVDA @ $100", date="2026-11-09 10:00:00"),
    _act("act-div", "DIVIDEND", units=0.0, price=0.0, amount=4.44, date="2026-11-08 10:00:00"),
    _act("act-rei", "REI", units=0.1, price=0.0, amount=9.99, date="2026-11-07 10:00:00"),
    # owner-only types
    _act("act-contrib", "CONTRIBUTION", amount=5000.0, date="2026-11-06 10:00:00"),
    _act("act-withdraw", "WITHDRAWAL", amount=-700.0, date="2026-11-05 10:00:00"),
    _act("act-posdebit", "POSDEBIT", amount=-20.0, date="2026-11-04 10:00:00"),
    _act("act-fee", "FEE", amount=-1.0, date="2026-11-03 10:00:00"),
    _act("act-interest", "INTEREST", amount=0.5, date="2026-11-02 10:00:00"),
    _act("act-optexp", "OPTIONEXPIRATION", units=1.0, price=0.0, amount=0.0, date="2026-11-01 10:00:00"),
    # an option trade the SQL condition removes (option_type set)
    _act("act-opt-buy", "BUY", units=1.0, price=2.5, amount=250.0, option="BUY_TO_OPEN",
         desc="2026-12-18 LONG CALL 1.000 units of NVDA @ $2.50 (OPEN)", date="2026-10-31 10:00:00"),
    # an option trade only the description text gives away (second layer)
    _act("act-opt-desc", "BUY", units=1.0, price=3.5, amount=350.0, option="",
         desc="2026-12-18 LONG CALL 1.000 units of NVDA @ $3.50 (OPEN)", date="2026-10-30 10:00:00"),
]
VISIBLE_IDS = ["act-buy", "act-sell", "act-div", "act-rei"]
HIDDEN_IDS = [a["id"] for a in ACTIVITIES if a["id"] not in VISIBLE_IDS]

ORDERS = [
    {"id": "ord-stock", "symbol": "NVDA", "side": "BUY", "type": "market", "quantity": 3.3333,
     "filled_quantity": 3.3333, "limit_price": None, "stop_price": None, "execution_price": 15.0,
     "status": "FILLED", "time_placed": "2026-11-11 09:00:00", "time_executed": "2026-11-11 09:00:01",
     "notified": False, "option_ticker": None},
    {"id": "ord-opt", "symbol": "NVDA", "side": "BUY", "type": "limit", "quantity": 2.0,
     "filled_quantity": 2.0, "limit_price": 3.0, "stop_price": None, "execution_price": 3.0,
     "status": "FILLED", "time_placed": "2026-11-12 09:00:00", "time_executed": "2026-11-12 09:00:01",
     "notified": False, "option_ticker": "NVDA261218C00200000"},
]
for _o in ORDERS:
    _o["price"] = _o["execution_price"]
    _o["units"] = _o["filled_quantity"]
    _o["amount"] = _o["execution_price"] * _o["filled_quantity"]
    _o["fee"] = 0
    _o["executed_at"] = _o["time_executed"]
    _o["description"] = None
    _o["account_id"] = "ACC-SECRET-1"


def _extra_order(id_, side, option_ticker=None):
    o = {"id": id_, "symbol": "NVDA", "side": side, "type": "market", "quantity": 1.0,
         "filled_quantity": 1.0, "limit_price": None, "stop_price": None, "execution_price": 20.0,
         "status": "FILLED", "time_placed": "2026-11-13 09:00:00", "time_executed": "2026-11-13 09:00:01",
         "notified": False, "option_ticker": option_ticker}
    o.update(price=20.0, units=1.0 + len(id_) / 100, amount=20.0, fee=0, executed_at=o["time_executed"],
             description=None, account_id="ACC-SECRET-1")
    return o


# Option orders the broker left without an option_ticker, and a reinvestment order.
EXTRA_ORDERS = [
    _extra_order("ord-buy-open", "BUY_OPEN"),
    _extra_order("ord-sell-close", "SELL_CLOSE"),
    _extra_order("ord-drip", "DRIP"),
]
TRADE_ACTIONS = ("BUY", "SELL", "BUY_OPEN", "SELL_CLOSE", "BUY_TO_COVER", "SELL_SHORT")


def make_sql(calls=None, extra_orders=False, ignore_desc_filter=False):
    """execute_sql stand-in: answers by query shape and applies the SQL conditions it can see."""
    from app.privacy import guest_activity_filter, guest_order_filter

    def fake(query, params=None, fetch_results=False, **_):
        params = params or {}
        if calls is not None:
            calls.append((query, params))
        q = " ".join(query.split())
        if "FROM positions p" in q:
            return [{"symbol": "NVDA", "quantity": 100.0, "average_buy_price": 100.0,
                     "current_price": 120.0}]
        if "FROM activities a" in q:
            rows = list(ACTIVITIES)
            if guest_activity_filter("a") in q:
                rows = [r for r in rows
                        if r["activity_type"].upper() in ("BUY", "SELL", "DIVIDEND", "REI")
                        and not (r["option_type"] or "")]
            if ":optdesc_0" in q and not ignore_desc_filter:
                markers = [v.strip("%") for k, v in params.items() if k.startswith("optdesc_")]
                assert len(markers) == 6
                rows = [r for r in rows
                        if not any(m in (r["description"] or "").upper() for m in markers)]
            for key in ("symbol", "ticker"):
                if key in params and (f"= :{key}" in q or f"= UPPER(:{key})" in q):
                    rows = [r for r in rows if r["symbol"].upper() == params[key].upper()]
            if "activity_type" in params:
                rows = [r for r in rows if r["activity_type"].upper() == params["activity_type"].upper()]
            if "atype_0" in params:
                wanted = {v for k, v in params.items() if k.startswith("atype_")}
                rows = [r for r in rows if r["activity_type"].upper() in wanted]
            elif "UPPER(a.activity_type) IN ('BUY', 'SELL')" in q:
                rows = [r for r in rows if r["activity_type"].upper() in ("BUY", "SELL")]
            if "COUNT(*)" in q:
                return [{"cnt": len(rows), "total": len(rows)}]
            if "OFFSET :offset" in q:
                rows = rows[params["offset"]: params["offset"] + params["limit"]]
            return rows
        if "FROM orders o" in q:
            rows = [] if "AND FALSE" in q else [*ORDERS, *(EXTRA_ORDERS if extra_orders else [])]
            if guest_order_filter("o") in q:
                rows = [r for r in rows
                        if r["side"].upper() in ("BUY", "SELL") and r["option_ticker"] is None]
            if "UPPER(o.action) IN (:act_0" in q:  # include_drip false
                rows = [r for r in rows if r["side"].upper() in TRADE_ACTIONS]
            if "COUNT(*)" in q:
                return [{"cnt": len(rows), "total": len(rows)}]
            if "OFFSET :offset" in q:
                rows = rows[params["offset"]: params["offset"] + params["limit"]]
            return rows
        raise AssertionError(f"unexpected SQL: {q[:90]}")

    return fake


MODULES = {
    "/trades/recent": "app.routes.trades",
    "/stocks/NVDA/trades": "app.routes.trades",
    "/activities": "app.routes.activities",
    "/orders": "app.routes.orders",
    "/stocks/NVDA/activities": "app.routes.stocks",
}


def _module_of(url: str) -> str:
    path = url.split("?")[0]
    return MODULES[path]


@pytest.fixture(autouse=True)
def _no_splits():
    with patch("app.routes.trades.load_splits_by_symbol", return_value={}):
        yield


@pytest.fixture
def get_as():
    saved = dict(app.dependency_overrides)

    def call(role: str, url: str, calls=None, total=TOTAL):
        viewer = OWNER_VIEWER if role == "owner" else Viewer(f"{role}-id", role)
        app.dependency_overrides[resolve_viewer] = lambda: viewer
        app.dependency_overrides[require_api_key] = lambda: None
        module = _module_of(url)
        with ExitStack() as stack:
            stack.enter_context(patch(f"{module}.execute_sql", side_effect=make_sql(calls)))
            stack.enter_context(patch(f"{module}.positions_total_value", return_value=total))
            return TestClient(app).get(url)

    yield call
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


ALL_URLS = [
    "/trades/recent?types=all&limit=50",
    "/stocks/NVDA/trades",
    "/activities?startDate=2020-01-01",
    "/orders",
    "/stocks/NVDA/activities",
]


# Owner responses recorded from the handlers before this change (pre-existing keys only). Updated
# 12/15: an option order has no share cost or P/L (it showed +3900%), both trade pages give the same
# average cost, and a sale older than the first recorded purchase has no known cost.
OWNER_BEFORE = {'/activities?startDate=2020-01-01': {'activities': [{'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'BUY',
                                                      'amount': 50.0,
                                                      'currency': 'USD',
                                                      'description': '7.7777 units of NVDA @ '
                                                                     '$12345.67',
                                                      'fee': 3.33,
                                                      'fxRate': None,
                                                      'id': 'act-buy',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': None,
                                                      'price': 6.43,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-11-10 10:00:00',
                                                      'units': 7.7777},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'sell',
                                                      'amount': 12345.67,
                                                      'currency': 'USD',
                                                      'description': '2.5 units of NVDA @ $100',
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-sell',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': None,
                                                      'price': 100.0,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-11-09 10:00:00',
                                                      'units': 2.5},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'DIVIDEND',
                                                      'amount': 4.44,
                                                      'currency': 'USD',
                                                      'description': None,
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-div',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': None,
                                                      'price': 0.0,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-11-08 10:00:00',
                                                      'units': 0.0},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'REI',
                                                      'amount': 9.99,
                                                      'currency': 'USD',
                                                      'description': None,
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-rei',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': None,
                                                      'price': 0.0,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-11-07 10:00:00',
                                                      'units': 0.1},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'CONTRIBUTION',
                                                      'amount': 5000.0,
                                                      'currency': 'USD',
                                                      'description': None,
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-contrib',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': None,
                                                      'price': None,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-11-06 10:00:00',
                                                      'units': None},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'WITHDRAWAL',
                                                      'amount': -700.0,
                                                      'currency': 'USD',
                                                      'description': None,
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-withdraw',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': None,
                                                      'price': None,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-11-05 10:00:00',
                                                      'units': None},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'POSDEBIT',
                                                      'amount': -20.0,
                                                      'currency': 'USD',
                                                      'description': None,
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-posdebit',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': None,
                                                      'price': None,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-11-04 10:00:00',
                                                      'units': None},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'FEE',
                                                      'amount': -1.0,
                                                      'currency': 'USD',
                                                      'description': None,
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-fee',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': None,
                                                      'price': None,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-11-03 10:00:00',
                                                      'units': None},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'INTEREST',
                                                      'amount': 0.5,
                                                      'currency': 'USD',
                                                      'description': None,
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-interest',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': None,
                                                      'price': None,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-11-02 10:00:00',
                                                      'units': None},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'OPTIONEXPIRATION',
                                                      'amount': 0.0,
                                                      'currency': 'USD',
                                                      'description': None,
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-optexp',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': None,
                                                      'price': 0.0,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-11-01 10:00:00',
                                                      'units': 1.0},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'BUY',
                                                      'amount': 250.0,
                                                      'currency': 'USD',
                                                      'description': '2026-12-18 LONG CALL 1.000 '
                                                                     'units of NVDA @ $2.50 (OPEN)',
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-opt-buy',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': 'BUY_TO_OPEN',
                                                      'price': 2.5,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-10-31 10:00:00',
                                                      'units': 1.0},
                                                     {'accountId': 'ACC-SECRET-1',
                                                      'activityType': 'BUY',
                                                      'amount': 350.0,
                                                      'currency': 'USD',
                                                      'description': '2026-12-18 LONG CALL 1.000 '
                                                                     'units of NVDA @ $3.50 (OPEN)',
                                                      'fee': 0.0,
                                                      'fxRate': None,
                                                      'id': 'act-opt-desc',
                                                      'institution': 'Secret Brokerage',
                                                      'optionType': '',
                                                      'price': 3.5,
                                                      'settlementDate': None,
                                                      'symbol': 'NVDA',
                                                      'tradeDate': '2026-10-30 10:00:00',
                                                      'units': 1.0}],
                                      'endDate': '2026-11-17',
                                      'startDate': '2020-01-01',
                                      'total': 12},
 '/orders': {'hasMore': False,
             'orders': [{'action': 'BUY',
                         'brokerageOrderId': 'ord-stock',
                         'executionPrice': 15.0,
                         'limitPrice': None,
                         'notifiedAt': None,
                         'orderType': 'market',
                         'status': 'FILLED',
                         'stopPrice': None,
                         'symbol': 'NVDA',
                         'timeExecuted': '2026-11-11 09:00:01',
                         'timePlaced': '2026-11-11 09:00:00',
                         'totalQuantity': 3.3333},
                        {'action': 'BUY',
                         'brokerageOrderId': 'ord-opt',
                         'executionPrice': 3.0,
                         'limitPrice': 3.0,
                         'notifiedAt': None,
                         'orderType': 'limit',
                         'status': 'FILLED',
                         'stopPrice': None,
                         'symbol': 'NVDA',
                         'timeExecuted': '2026-11-12 09:00:01',
                         'timePlaced': '2026-11-12 09:00:00',
                         'totalQuantity': 2.0}],
             'total': 2},
 '/stocks/NVDA/activities': {'activities': [{'activityType': 'BUY',
                                             'amount': 50.0,
                                             'description': '7.7777 units of NVDA @ $12345.67',
                                             'fee': 3.33,
                                             'id': 'act-buy',
                                             'price': 6.43,
                                             'tradeDate': '2026-11-10 10:00:00',
                                             'units': 7.7777},
                                            {'activityType': 'sell',
                                             'amount': 12345.67,
                                             'description': '2.5 units of NVDA @ $100',
                                             'fee': 0.0,
                                             'id': 'act-sell',
                                             'price': 100.0,
                                             'tradeDate': '2026-11-09 10:00:00',
                                             'units': 2.5},
                                            {'activityType': 'DIVIDEND',
                                             'amount': 4.44,
                                             'description': None,
                                             'fee': 0.0,
                                             'id': 'act-div',
                                             'price': 0.0,
                                             'tradeDate': '2026-11-08 10:00:00',
                                             'units': 0.0},
                                            {'activityType': 'REI',
                                             'amount': 9.99,
                                             'description': None,
                                             'fee': 0.0,
                                             'id': 'act-rei',
                                             'price': 0.0,
                                             'tradeDate': '2026-11-07 10:00:00',
                                             'units': 0.1},
                                            {'activityType': 'CONTRIBUTION',
                                             'amount': 5000.0,
                                             'description': None,
                                             'fee': 0.0,
                                             'id': 'act-contrib',
                                             'price': None,
                                             'tradeDate': '2026-11-06 10:00:00',
                                             'units': None},
                                            {'activityType': 'WITHDRAWAL',
                                             'amount': -700.0,
                                             'description': None,
                                             'fee': 0.0,
                                             'id': 'act-withdraw',
                                             'price': None,
                                             'tradeDate': '2026-11-05 10:00:00',
                                             'units': None},
                                            {'activityType': 'POSDEBIT',
                                             'amount': -20.0,
                                             'description': None,
                                             'fee': 0.0,
                                             'id': 'act-posdebit',
                                             'price': None,
                                             'tradeDate': '2026-11-04 10:00:00',
                                             'units': None},
                                            {'activityType': 'FEE',
                                             'amount': -1.0,
                                             'description': None,
                                             'fee': 0.0,
                                             'id': 'act-fee',
                                             'price': None,
                                             'tradeDate': '2026-11-03 10:00:00',
                                             'units': None},
                                            {'activityType': 'INTEREST',
                                             'amount': 0.5,
                                             'description': None,
                                             'fee': 0.0,
                                             'id': 'act-interest',
                                             'price': None,
                                             'tradeDate': '2026-11-02 10:00:00',
                                             'units': None},
                                            {'activityType': 'OPTIONEXPIRATION',
                                             'amount': 0.0,
                                             'description': None,
                                             'fee': 0.0,
                                             'id': 'act-optexp',
                                             'price': 0.0,
                                             'tradeDate': '2026-11-01 10:00:00',
                                             'units': 1.0},
                                            {'activityType': 'BUY',
                                             'amount': 250.0,
                                             'description': '2026-12-18 LONG CALL 1.000 units of '
                                                            'NVDA @ $2.50 (OPEN)',
                                             'fee': 0.0,
                                             'id': 'act-opt-buy',
                                             'price': 2.5,
                                             'tradeDate': '2026-10-31 10:00:00',
                                             'units': 1.0},
                                            {'activityType': 'BUY',
                                             'amount': 350.0,
                                             'description': '2026-12-18 LONG CALL 1.000 units of '
                                                            'NVDA @ $3.50 (OPEN)',
                                             'fee': 0.0,
                                             'id': 'act-opt-desc',
                                             'price': 3.5,
                                             'tradeDate': '2026-10-30 10:00:00',
                                             'units': 1.0}],
                             'ticker': 'NVDA',
                             'total': 12},
 '/stocks/NVDA/trades': {'ticker': 'NVDA',
                         'total': 14,
                         'trades': [{'amount': 6.0,
                                     'avgCost': None,
                                     'currentPrice': None,
                                     'description': None,
                                     'fee': 0.0,
                                     'id': 'ord-opt',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': 3.0,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'order',
                                     'symbol': 'NVDA',
                                     'totalShares': None,
                                     'tradeDate': '2026-11-12 09:00:01',
                                     'type': 'BUY',
                                     'units': 2.0,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': 49.9995,
                                     'avgCost': 9.0,
                                     'currentPrice': 120.0,
                                     'description': None,
                                     'fee': 0.0,
                                     'id': 'ord-stock',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': 15.0,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'order',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-11 09:00:01',
                                     'type': 'BUY',
                                     'units': 3.3333,
                                     'unrealizedPnl': 350.0,
                                     'unrealizedPnlPct': 700.0},
                                    {'amount': 50.0,
                                     'avgCost': 6.43,
                                     'currentPrice': 120.0,
                                     'description': '7.7777 units of NVDA @ $12345.67',
                                     'fee': 3.33,
                                     'id': 'act-buy',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': 6.43,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-10 10:00:00',
                                     'type': 'BUY',
                                     'units': 7.7777,
                                     'unrealizedPnl': 883.31,
                                     'unrealizedPnlPct': 1766.25},
                                    {'amount': 12345.67,
                                     'avgCost': None,
                                     'currentPrice': 120.0,
                                     'description': '2.5 units of NVDA @ $100',
                                     'fee': 0.0,
                                     'id': 'act-sell',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': 100.0,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-09 10:00:00',
                                     'type': 'SELL',
                                     'units': 2.5,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': 4.44,
                                     'avgCost': 100.0,
                                     'currentPrice': 120.0,
                                     'description': None,
                                     'fee': 0.0,
                                     'id': 'act-div',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': 0.0,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-08 10:00:00',
                                     'type': 'DIVIDEND',
                                     'units': 0.0,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': 9.99,
                                     'avgCost': 100.0,
                                     'currentPrice': 120.0,
                                     'description': None,
                                     'fee': 0.0,
                                     'id': 'act-rei',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': 0.0,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-07 10:00:00',
                                     'type': 'REI',
                                     'units': 0.1,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': 5000.0,
                                     'avgCost': 100.0,
                                     'currentPrice': 120.0,
                                     'description': None,
                                     'fee': 0.0,
                                     'id': 'act-contrib',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': None,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-06 10:00:00',
                                     'type': 'CONTRIBUTION',
                                     'units': None,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': -700.0,
                                     'avgCost': 100.0,
                                     'currentPrice': 120.0,
                                     'description': None,
                                     'fee': 0.0,
                                     'id': 'act-withdraw',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': None,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-05 10:00:00',
                                     'type': 'WITHDRAWAL',
                                     'units': None,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': -20.0,
                                     'avgCost': 100.0,
                                     'currentPrice': 120.0,
                                     'description': None,
                                     'fee': 0.0,
                                     'id': 'act-posdebit',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': None,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-04 10:00:00',
                                     'type': 'POSDEBIT',
                                     'units': None,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': -1.0,
                                     'avgCost': 100.0,
                                     'currentPrice': 120.0,
                                     'description': None,
                                     'fee': 0.0,
                                     'id': 'act-fee',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': None,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-03 10:00:00',
                                     'type': 'FEE',
                                     'units': None,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': 0.5,
                                     'avgCost': 100.0,
                                     'currentPrice': 120.0,
                                     'description': None,
                                     'fee': 0.0,
                                     'id': 'act-interest',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': None,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-02 10:00:00',
                                     'type': 'INTEREST',
                                     'units': None,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': 0.0,
                                     'avgCost': 100.0,
                                     'currentPrice': 120.0,
                                     'description': None,
                                     'fee': 0.0,
                                     'id': 'act-optexp',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': 0.0,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': 100.0,
                                     'tradeDate': '2026-11-01 10:00:00',
                                     'type': 'OPTIONEXPIRATION',
                                     'units': 1.0,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': 250.0,
                                     'avgCost': None,
                                     'currentPrice': None,
                                     'description': '2026-12-18 LONG CALL 1.000 units of NVDA @ '
                                                    '$2.50 (OPEN)',
                                     'fee': 0.0,
                                     'id': 'act-opt-buy',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': 2.5,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': None,
                                     'tradeDate': '2026-10-31 10:00:00',
                                     'type': 'BUY',
                                     'units': 1.0,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None},
                                    {'amount': 350.0,
                                     'avgCost': None,
                                     'currentPrice': None,
                                     'description': '2026-12-18 LONG CALL 1.000 units of NVDA @ '
                                                    '$3.50 (OPEN)',
                                     'fee': 0.0,
                                     'id': 'act-opt-desc',
                                     'marketValue': 12000.0,
                                     'portfolioPct': 100.0,
                                     'price': 3.5,
                                     'realizedPnl': None,
                                     'realizedPnlPct': None,
                                     'source': 'activity',
                                     'symbol': 'NVDA',
                                     'totalShares': None,
                                     'tradeDate': '2026-10-30 10:00:00',
                                     'type': 'BUY',
                                     'units': 1.0,
                                     'unrealizedPnl': None,
                                     'unrealizedPnlPct': None}]},
 '/trades/recent?types=all&limit=50': {'total': 14,
                                       'trades': [{'amount': 6.0,
                                                   'avgCost': None,
                                                   'currentPrice': None,
                                                   'description': None,
                                                   'fee': 0.0,
                                                   'id': 'ord-opt',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': 3.0,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'order',
                                                   'symbol': 'NVDA',
                                                   'totalShares': None,
                                                   'tradeDate': '2026-11-12 09:00:01',
                                                   'type': 'BUY',
                                                   'units': 2.0,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': 49.9995,
                                                   'avgCost': 9.0,
                                                   'currentPrice': 120.0,
                                                   'description': None,
                                                   'fee': 0.0,
                                                   'id': 'ord-stock',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': 15.0,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'order',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-11 09:00:01',
                                                   'type': 'BUY',
                                                   'units': 3.3333,
                                                   'unrealizedPnl': 350.0,
                                                   'unrealizedPnlPct': 700.0},
                                                  {'amount': 50.0,
                                                   'avgCost': 6.43,
                                                   'currentPrice': 120.0,
                                                   'description': '7.7777 units of NVDA @ '
                                                                  '$12345.67',
                                                   'fee': 3.33,
                                                   'id': 'act-buy',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': 6.43,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-10 10:00:00',
                                                   'type': 'BUY',
                                                   'units': 7.7777,
                                                   'unrealizedPnl': 883.31,
                                                   'unrealizedPnlPct': 1766.25},
                                                  {'amount': 12345.67,
                                                   'avgCost': None,
                                                   'currentPrice': 120.0,
                                                   'description': '2.5 units of NVDA @ $100',
                                                   'fee': 0.0,
                                                   'id': 'act-sell',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': 100.0,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-09 10:00:00',
                                                   'type': 'SELL',
                                                   'units': 2.5,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': 4.44,
                                                   'avgCost': 100.0,
                                                   'currentPrice': 120.0,
                                                   'description': None,
                                                   'fee': 0.0,
                                                   'id': 'act-div',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': 0.0,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-08 10:00:00',
                                                   'type': 'DIVIDEND',
                                                   'units': 0.0,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': 9.99,
                                                   'avgCost': 100.0,
                                                   'currentPrice': 120.0,
                                                   'description': None,
                                                   'fee': 0.0,
                                                   'id': 'act-rei',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': 0.0,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-07 10:00:00',
                                                   'type': 'REI',
                                                   'units': 0.1,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': 5000.0,
                                                   'avgCost': 100.0,
                                                   'currentPrice': 120.0,
                                                   'description': None,
                                                   'fee': 0.0,
                                                   'id': 'act-contrib',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': None,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-06 10:00:00',
                                                   'type': 'CONTRIBUTION',
                                                   'units': None,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': -700.0,
                                                   'avgCost': 100.0,
                                                   'currentPrice': 120.0,
                                                   'description': None,
                                                   'fee': 0.0,
                                                   'id': 'act-withdraw',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': None,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-05 10:00:00',
                                                   'type': 'WITHDRAWAL',
                                                   'units': None,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': -20.0,
                                                   'avgCost': 100.0,
                                                   'currentPrice': 120.0,
                                                   'description': None,
                                                   'fee': 0.0,
                                                   'id': 'act-posdebit',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': None,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-04 10:00:00',
                                                   'type': 'POSDEBIT',
                                                   'units': None,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': -1.0,
                                                   'avgCost': 100.0,
                                                   'currentPrice': 120.0,
                                                   'description': None,
                                                   'fee': 0.0,
                                                   'id': 'act-fee',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': None,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-03 10:00:00',
                                                   'type': 'FEE',
                                                   'units': None,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': 0.5,
                                                   'avgCost': 100.0,
                                                   'currentPrice': 120.0,
                                                   'description': None,
                                                   'fee': 0.0,
                                                   'id': 'act-interest',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': None,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-02 10:00:00',
                                                   'type': 'INTEREST',
                                                   'units': None,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': 0.0,
                                                   'avgCost': 100.0,
                                                   'currentPrice': 120.0,
                                                   'description': None,
                                                   'fee': 0.0,
                                                   'id': 'act-optexp',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': 0.0,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': 100.0,
                                                   'tradeDate': '2026-11-01 10:00:00',
                                                   'type': 'OPTIONEXPIRATION',
                                                   'units': 1.0,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': 250.0,
                                                   'avgCost': None,
                                                   'currentPrice': None,
                                                   'description': '2026-12-18 LONG CALL 1.000 '
                                                                  'units of NVDA @ $2.50 (OPEN)',
                                                   'fee': 0.0,
                                                   'id': 'act-opt-buy',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': 2.5,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': None,
                                                   'tradeDate': '2026-10-31 10:00:00',
                                                   'type': 'BUY',
                                                   'units': 1.0,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None},
                                                  {'amount': 350.0,
                                                   'avgCost': None,
                                                   'currentPrice': None,
                                                   'description': '2026-12-18 LONG CALL 1.000 '
                                                                  'units of NVDA @ $3.50 (OPEN)',
                                                   'fee': 0.0,
                                                   'id': 'act-opt-desc',
                                                   'marketValue': 12000.0,
                                                   'portfolioPct': 100.0,
                                                   'price': 3.5,
                                                   'realizedPnl': None,
                                                   'realizedPnlPct': None,
                                                   'source': 'activity',
                                                   'symbol': 'NVDA',
                                                   'totalShares': None,
                                                   'tradeDate': '2026-10-30 10:00:00',
                                                   'type': 'BUY',
                                                   'units': 1.0,
                                                   'unrealizedPnl': None,
                                                   'unrealizedPnlPct': None}]}}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

ROLES = ["guest", "family"]
RECENT = "/trades/recent?types=all&limit=50"
STOCK_TRADES = "/stocks/NVDA/trades"
ACTIVITIES_URL = "/activities?startDate=2020-01-01"
ORDERS_URL = "/orders"
STOCK_ACTS = "/stocks/NVDA/activities"

LIST_KEY = {
    RECENT: "trades",
    STOCK_TRADES: "trades",
    ACTIVITIES_URL: "activities",
    ORDERS_URL: "orders",
    STOCK_ACTS: "activities",
}
ID_KEY = {"trades": "id", "activities": "id", "orders": "brokerageOrderId"}
_TRADE_TEXT = ("7.7777", "12345.67", "3.33", "4.44", "9.99", "units of NVDA @ $12345.67")
# the strings an owner sees on each route
OWNER_MARKERS = {
    RECENT: _TRADE_TEXT,
    STOCK_TRADES: _TRADE_TEXT,
    ACTIVITIES_URL: (*_TRADE_TEXT, "ACC-SECRET-1", "Secret Brokerage"),
    ORDERS_URL: ("3.3333",),
    STOCK_ACTS: _TRADE_TEXT,
}
_TRADE_PRIVATE = (
    "units", "amount", "fee", "description", "totalShares", "marketValue", "realizedPnl", "unrealizedPnl",
)
_TRADE_PUBLIC = (
    "price", "currentPrice", "avgCost", "portfolioPct", "realizedPnlPct", "unrealizedPnlPct", "tradePct",
)
PRIVATE_FIELDS = {
    RECENT: _TRADE_PRIVATE,
    STOCK_TRADES: _TRADE_PRIVATE,
    ACTIVITIES_URL: ("accountId", "amount", "units", "description", "fee", "institution"),
    ORDERS_URL: ("totalQuantity",),
    STOCK_ACTS: ("units", "amount", "fee", "description"),
}
PUBLIC_FIELDS = {
    RECENT: _TRADE_PUBLIC,
    STOCK_TRADES: _TRADE_PUBLIC,
    ACTIVITIES_URL: ("price", "fxRate", "tradePct"),
    ORDERS_URL: ("executionPrice", "limitPrice", "stopPrice", "tradePct"),
    STOCK_ACTS: ("price", "tradePct"),
}
# raw ids a guest may see on each route. The row whose option_type is empty but whose
# description reads like an option is removed in SQL on every route.
_TRADES_GUEST = {"act-buy", "act-sell", "act-div", "act-rei", "ord-stock"}
_PLAIN_GUEST = {"act-buy", "act-sell", "act-div", "act-rei"}
GUEST_IDS = {
    RECENT: _TRADES_GUEST,
    STOCK_TRADES: _TRADES_GUEST,
    ACTIVITIES_URL: _PLAIN_GUEST,
    ORDERS_URL: {"ord-stock"},
    STOCK_ACTS: _PLAIN_GUEST,
}


# `endDate` defaults to "today", which moves (and differs between UTC and local), so it is
# not part of the recorded comparison; it is checked as a date below.
_VOLATILE = {"tradePct", "endDate"}


def _strip_trade_pct(obj):
    if isinstance(obj, dict):
        return {k: _strip_trade_pct(v) for k, v in obj.items() if k not in _VOLATILE}
    if isinstance(obj, list):
        return [_strip_trade_pct(v) for v in obj]
    return obj


def _items(url, data):
    return data[LIST_KEY[url]]


def _ids(url, data):
    return [i[ID_KEY[LIST_KEY[url]]] for i in _items(url, data)]


def _call_with(url, viewer, **patches):
    """GET `url` as `viewer` with the module's positions_total_value patched as given."""
    module = _module_of(url)
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[resolve_viewer] = lambda: viewer
    app.dependency_overrides[require_api_key] = lambda: None
    try:
        with patch(f"{module}.execute_sql", side_effect=make_sql()), patch(
            f"{module}.positions_total_value", **patches
        ) as total:
            data = TestClient(app).get(url).json()
        return data, total
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


# ---------------------------------------------------------------------------
# owner: unchanged except for tradePct
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", ALL_URLS)
def test_owner_response_unchanged_plus_trade_pct(get_as, url):
    data = get_as("owner", url).json()
    assert _strip_trade_pct(data) == _strip_trade_pct(OWNER_BEFORE[url])
    if "endDate" in data:
        assert len(data["endDate"]) == 10 and data["endDate"][4] == "-"
    for item in _items(url, data):
        assert "tradePct" in item


@pytest.mark.parametrize("url", ALL_URLS)
def test_owner_sees_sentinels(get_as, url):
    text = get_as("owner", url).text
    for s in OWNER_MARKERS[url]:
        assert s in text, s


def test_owner_trade_pct_values(get_as):
    acts = {a["id"]: a["tradePct"] for a in get_as("owner", ACTIVITIES_URL).json()["activities"]}
    assert acts["act-buy"] == 0.5  # $50 of a $10,000 total
    assert acts["act-sell"] == 123.46  # abs(amount) over the total
    assert acts["act-withdraw"] == 7.0  # abs of a negative amount
    assert acts["act-div"] is None and acts["act-rei"] is None
    assert acts["act-optexp"] is None  # no amount
    orders = {o["brokerageOrderId"]: o for o in get_as("owner", ORDERS_URL).json()["orders"]}
    assert orders["ord-stock"]["tradePct"] == 0.5  # 3.3333 x 15 = 49.9995
    trades = {t["id"]: t["tradePct"] for t in get_as("owner", STOCK_TRADES).json()["trades"]}
    assert trades["act-buy"] == 0.5 and trades["ord-stock"] == 0.5
    assert trades["act-div"] is None and trades["act-rei"] is None
    stock = {a["id"]: a["tradePct"] for a in get_as("owner", STOCK_ACTS).json()["activities"]}
    assert stock["act-buy"] == 0.5 and stock["act-div"] is None


@pytest.mark.parametrize("url", ALL_URLS)
def test_trade_pct_none_when_total_zero(get_as, url):
    for role in ("owner", "guest"):
        data = get_as(role, url, total=0.0).json()
        assert all(i["tradePct"] is None for i in _items(url, data)), role


@pytest.mark.parametrize("url", ALL_URLS)
def test_trade_pct_none_when_total_fails(url):
    data, _ = _call_with(url, OWNER_VIEWER, side_effect=RuntimeError("boom"))
    assert len(_items(url, data)) > 0  # a failed total does not blank the list
    assert all(i["tradePct"] is None for i in _items(url, data))


@pytest.mark.parametrize("url", ALL_URLS)
def test_total_computed_once_per_request(url):
    _, total = _call_with(url, OWNER_VIEWER, return_value=TOTAL)
    assert total.call_count == 1


# ---------------------------------------------------------------------------
# non-owners
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("url", ALL_URLS)
def test_non_owner_private_fields_null_public_equal(get_as, role, url):
    from app.privacy import opaque_id

    key = ID_KEY[LIST_KEY[url]]
    owner = {opaque_id(i[key]): i for i in _items(url, get_as("owner", url).json())}
    items = _items(url, get_as(role, url).json())
    assert len(items) == len(GUEST_IDS[url])
    for item in items:
        for k in PRIVATE_FIELDS[url]:
            assert k in item and item[k] is None, k
        for k in PUBLIC_FIELDS[url]:
            assert item[k] == owner[item[key]][k], k


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("url", ALL_URLS)
def test_non_owner_ids_are_opaque_and_stable(get_as, role, url):
    from app.privacy import opaque_id

    first = _ids(url, get_as(role, url).json())
    assert first == _ids(url, get_as(role, url).json())
    assert set(first) == {opaque_id(r) for r in GUEST_IDS[url]}
    assert not set(first) & set(GUEST_IDS[url])


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("url", ALL_URLS)
def test_non_owner_sees_only_allowed_rows(get_as, role, url):
    from app.privacy import opaque_id

    data = get_as(role, url).json()
    seen = set(_ids(url, data))
    assert seen == {opaque_id(r) for r in GUEST_IDS[url]}
    for hidden in [*HIDDEN_IDS, "ord-opt"]:
        assert opaque_id(hidden) not in seen, hidden
    assert data["total"] == len(GUEST_IDS[url])  # total counts only visible rows
    if LIST_KEY[url] != "orders":
        kinds = {i.get("activityType") or i.get("type") for i in _items(url, data)}
        assert {k.upper() for k in kinds} <= {"BUY", "SELL", "DIVIDEND", "REI"}


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("url", ALL_URLS)
def test_non_owner_response_has_no_hidden_hint(get_as, role, url):
    data = get_as(role, url).json()
    owner = get_as("owner", url).json()
    assert set(data) == set(owner)  # same keys; no extra "hidden N rows" field


@pytest.mark.parametrize("role", ROLES)
def test_non_owner_dividend_rows(get_as, role):
    from app.privacy import opaque_id

    acts = {a["id"]: a for a in get_as(role, ACTIVITIES_URL).json()["activities"]}
    assert acts[opaque_id("act-buy")]["tradePct"] == 0.5
    dividend = acts[opaque_id("act-div")]
    assert dividend["tradePct"] is None and dividend["price"] == 0.0
    assert acts[opaque_id("act-rei")]["tradePct"] is None


def test_owner_gets_hidden_types(get_as):
    ids = {a["id"] for a in get_as("owner", ACTIVITIES_URL).json()["activities"]}
    assert set(HIDDEN_IDS) | set(VISIBLE_IDS) == ids
    trade_ids = {t["id"] for t in get_as("owner", RECENT).json()["trades"]}
    assert set(HIDDEN_IDS) <= trade_ids
    assert "ord-opt" in {o["brokerageOrderId"] for o in get_as("owner", ORDERS_URL).json()["orders"]}


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("url", ALL_URLS)
def test_sentinels_absent_for_non_owner(get_as, role, url):
    text = get_as(role, url).text
    for s in SENTINELS:
        assert s not in text, s


# requests naming a hidden type are not errors: they return the allowed rows that match (none)
@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(
    "url,key",
    [
        ("/activities?startDate=2020-01-01&activityType=WITHDRAWAL", "activities"),
        ("/activities?startDate=2020-01-01&activityType=contribution", "activities"),
        ("/trades/recent?types=WITHDRAWAL,FEE", "trades"),
        ("/trades/recent?types=OPTIONEXPIRATION&limit=50", "trades"),
    ],
)
def test_hidden_type_request_returns_nothing(role, url, key):
    viewer = Viewer(f"{role}-id", role)
    module = _module_of(url)
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[resolve_viewer] = lambda: viewer
    app.dependency_overrides[require_api_key] = lambda: None
    try:
        with patch(f"{module}.execute_sql", side_effect=make_sql()), patch(
            f"{module}.positions_total_value", return_value=TOTAL
        ):
            resp = TestClient(app).get(url)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
    assert resp.status_code == 200
    data = resp.json()
    assert data[key] == [] and data["total"] == 0


@pytest.mark.parametrize("role", ROLES)
def test_types_all_returns_only_allowed(get_as, role):
    data = get_as(role, RECENT).json()
    assert {t["type"] for t in data["trades"]} <= {"BUY", "SELL", "DIVIDEND", "REI"}
    assert data["total"] == 5
    only = get_as(role, "/trades/recent?types=DIVIDEND").json()
    assert [t["type"] for t in only["trades"]] == ["DIVIDEND"]


def test_owner_hidden_type_request_still_works(get_as):
    data = get_as("owner", "/activities?startDate=2020-01-01&activityType=WITHDRAWAL").json()
    assert [a["id"] for a in data["activities"]] == ["act-withdraw"] and data["total"] == 1


def test_non_owner_sql_carries_the_filter(get_as):
    from app.privacy import guest_activity_filter, guest_order_filter

    def normalized(calls):
        return [" ".join(q.split()) for q, _ in calls]

    for role in ROLES:
        for url, flt in (
            (ACTIVITIES_URL, guest_activity_filter("a")),
            (STOCK_ACTS, guest_activity_filter("a")),
            (ORDERS_URL, guest_order_filter("o")),
        ):
            calls: list = []
            get_as(role, url, calls=calls)
            queries = normalized(calls)
            assert len(queries) == 2 and all(flt in q for q in queries), (role, url)
        calls = []
        get_as(role, STOCK_TRADES, calls=calls)
        by_table = {t: [q for q in normalized(calls) if f"FROM {t}" in q] for t in ("activities a", "orders o")}
        assert all(guest_activity_filter("a") in q for q in by_table["activities a"])
        assert all(guest_order_filter("o") in q for q in by_table["orders o"])
        calls = []
        get_as(role, "/trades/recent?limit=5", calls=calls)
        activity_queries = [q for q in normalized(calls) if "FROM activities a" in q]
        assert len(activity_queries) == 2  # the window and the full history for the basis walk
        assert all(guest_activity_filter("a") in q for q in activity_queries)
    calls = []
    get_as("owner", ACTIVITIES_URL, calls=calls)
    assert not any(guest_activity_filter("a") in q for q in normalized(calls))


@pytest.mark.parametrize("role", ROLES)
def test_pagination_total_matches_filtered_count(get_as, role):
    pages = [get_as(role, f"{ACTIVITIES_URL}&limit=2&offset={o}").json() for o in (0, 2, 4)]
    assert [p["total"] for p in pages] == [4, 4, 4]
    assert [len(p["activities"]) for p in pages] == [2, 2, 0]
    assert get_as("owner", f"{ACTIVITIES_URL}&limit=2").json()["total"] == 12
    stock = get_as(role, "/stocks/NVDA/activities?limit=3&offset=3").json()
    assert stock["total"] == 4 and len(stock["activities"]) == 1
    orders = get_as(role, "/orders?limit=1").json()
    assert orders["total"] == 1 and orders["hasMore"] is False
    assert get_as("owner", "/orders?limit=1").json()["hasMore"] is True
    trades = get_as(role, "/stocks/NVDA/trades?limit=2&offset=4").json()
    assert trades["total"] == 5 and len(trades["trades"]) == 1


def _get(role, url, **sql):
    viewer = OWNER_VIEWER if role == "owner" else Viewer(f"{role}-id", role)
    module = _module_of(url)
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[resolve_viewer] = lambda: viewer
    app.dependency_overrides[require_api_key] = lambda: None
    try:
        with patch(f"{module}.execute_sql", side_effect=make_sql(**sql)), patch(
            f"{module}.positions_total_value", return_value=TOTAL
        ):
            return TestClient(app).get(url).json()
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


def test_description_text_second_layer_on_trades():
    """With the SQL description filter bypassed, the Python check still drops the option row."""
    from app.privacy import opaque_id

    for url in (RECENT, STOCK_TRADES):
        data = _get("guest", url, ignore_desc_filter=True)
        assert opaque_id("act-opt-desc") not in {t["id"] for t in data["trades"]}
        assert data["total"] == 5


EXTRA_IDS = {"ord-buy-open", "ord-sell-close", "ord-drip"}
ORDER_URLS = [
    "/orders?include_drip=true",
    "/orders",
    "/stocks/NVDA/trades",
    "/trades/recent?types=all&limit=50",
]


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("url", ORDER_URLS)
def test_non_owner_never_sees_option_or_drip_orders(role, url):
    from app.privacy import opaque_id

    key = "brokerageOrderId" if url.startswith("/orders") else "id"
    listing = "orders" if url.startswith("/orders") else "trades"
    ids = {i[key] for i in _get(role, url, extra_orders=True)[listing]}
    hidden = EXTRA_IDS | {"ord-opt"}
    assert not ids & hidden and not ids & {opaque_id(h) for h in hidden}
    assert opaque_id("ord-stock") in ids


def test_owner_still_sees_option_and_drip_orders():
    data = _get("owner", "/orders?include_drip=true", extra_orders=True)
    assert EXTRA_IDS | {"ord-opt", "ord-stock"} == {o["brokerageOrderId"] for o in data["orders"]}
    # without include_drip the owner keeps the existing action filter: option actions stay, DRIP goes
    default = {o["brokerageOrderId"] for o in _get("owner", "/orders", extra_orders=True)["orders"]}
    assert {"ord-buy-open", "ord-sell-close"} <= default and "ord-drip" not in default
    for url in ("/stocks/NVDA/trades", "/trades/recent?types=all&limit=50"):
        ids = {t["id"] for t in _get("owner", url, extra_orders=True)["trades"]}
        assert EXTRA_IDS | {"ord-opt"} <= ids


def test_guest_order_filter_text():
    from app.privacy import guest_order_filter

    flt = guest_order_filter("o")
    assert "UPPER(o.action) IN ('BUY', 'SELL')" in flt and "o.option_ticker IS NULL" in flt


@pytest.mark.parametrize("kind", ["DRIP", "drip", "DIVIDEND", "dividend_reinvest", "REI", "rei"])
def test_trade_pct_none_for_drip_dividend_rei(kind):
    from app.privacy import trade_pct

    assert trade_pct(50.0, 10000.0, kind) is None
    assert trade_pct(50.0, 10000.0, "BUY") == 0.5


def test_option_description_row_hidden_for_guest_and_visible_to_owner():
    from app.privacy import opaque_id

    for url in (ACTIVITIES_URL, STOCK_ACTS, RECENT, STOCK_TRADES):
        key = ID_KEY[LIST_KEY[url]]
        guest = _get("guest", url)
        assert opaque_id("act-opt-desc") not in {i[key] for i in _items(url, guest)}
        assert guest["total"] == len(GUEST_IDS[url])
        owner = _get("owner", url)
        assert "act-opt-desc" in {i[key] for i in _items(url, owner)}


def test_option_description_filter_uses_bound_params():
    from app.privacy import OPTION_DESC_MARKERS, guest_option_desc_filter

    sql, params = guest_option_desc_filter("a")
    assert sql.count("NOT LIKE") == len(OPTION_DESC_MARKERS)
    assert params["optdesc_0"] == f"%{OPTION_DESC_MARKERS[0]}%"
    assert not any(m in sql for m in OPTION_DESC_MARKERS)
