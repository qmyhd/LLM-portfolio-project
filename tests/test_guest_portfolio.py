"""Guest view of GET /portfolio and GET /portfolio/movers: percentages only for non-owners."""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.main import app


def row(data: dict):
    r = MagicMock()
    r._mapping = data
    return r


def _pos(symbol, qty, avg, snap, acct, asset_type, name, bucket="long_term", deleted=False):
    return {
        "_bucket": bucket, "_deleted": deleted,
        "symbol": symbol, "quantity": qty, "average_cost": avg, "snaptrade_price": snap,
        "raw_symbol": symbol, "account_id": acct, "exchange_code": None,
        "asset_type": asset_type, "company_name": name,
    }


POSITIONS = [
    _pos("AAPL", 10, 150, 178, "ACC-SECRET-1", "Common Stock", "Apple Inc."),
    _pos("AAPL", 5, 160, 178, "ACC-SECRET-2", "Common Stock", "Apple Inc."),
    _pos("MSFT", 100, 100, 120, "ACC-SECRET-1", "Common Stock", "Microsoft"),
    _pos("VOO", 7.7777, 100, 108, "ACC-SECRET-2", "ETF", "Vanguard S&P 500"),
    _pos("BTC", 0.5, 50000, 59000, "ACC-SECRET-1", "Cryptocurrency", "Bitcoin"),
]
LATEST = {"AAPL": 178.0, "MSFT": 123.4567, "VOO": 110.0}  # MSFT equity = 12345.67
PREV = {"AAPL": 176.0, "MSFT": 120.0, "VOO": 109.0}
YF = {"BTC": {"price": 60000.0, "previousClose": 59000.0, "dayChange": 1000, "dayChangePct": 1.3}}
CASH = 2500.0
SENTINELS = ("7.7777", "12345.67", "ACC-SECRET-1", "ACC-SECRET-2")


def make_sql(positions=POSITIONS, cash=CASH, calls=None):
    """execute_sql stand-in that answers by query shape and records (sql, params)."""

    def fake(query, params=None, fetch_results=False, **_):
        if calls is not None:
            calls.append((query, params))
        q = " ".join(query.split())
        if "FROM positions p" in q:
            rows = positions
            if "p.quantity > 0" in q:
                rows = [p for p in rows if p["quantity"] > 0]
            if "connection_status = 'deleted'" in q:
                rows = [p for p in rows if not p["_deleted"]]
            if params and params.get("bucket"):
                rows = [p for p in rows if p["_bucket"] == params["bucket"]]
            return [row(p) for p in rows]
        if "FROM account_balances" in q:
            return [row({"total_cash": cash, "total_buying_power": cash})]
        if "MAX(sync_timestamp)" in q:
            return [row({"last_update": "2026-03-01T18:00:00+00:00"})]
        if "connection_status" in q:
            return [row({"status": "connected"})]
        raise AssertionError(f"unexpected SQL: {q[:80]}")

    return fake


def patched(module="app.routes.portfolio", calls=None, positions=POSITIONS, latest=LATEST, yf=YF, prev=PREV):
    """Context managers patching the SQL and price helpers of `module`."""
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch(f"{module}.execute_sql", side_effect=make_sql(positions, calls=calls)))
    stack.enter_context(patch(f"{module}.get_latest_closes_batch", return_value=latest))
    if module == "app.routes.portfolio":  # the total never needs previous closes
        stack.enter_context(patch(f"{module}.get_previous_closes_batch", return_value=prev))
    stack.enter_context(patch(f"{module}.get_realtime_quotes_batch", return_value=yf))
    return stack


# Owner responses recorded from the handler before this change (pre-existing keys only).
OWNER_PORTFOLIO_BEFORE = {'positions': [{'accountId': 'ACC-SECRET-1,ACC-SECRET-2',
                'assetType': 'equity',
                'averageBuyPrice': 153.33,
                'companyName': 'Apple Inc.',
                'currentPrice': 178.0,
                'dayChange': 30.0,
                'dayChangePercent': 1.14,
                'equity': 2670.0,
                'openPnl': 370.0,
                'openPnlPercent': 16.09,
                'portfolioDiversity': 5.88,
                'quantity': 15.0,
                'rawSymbol': 'AAPL',
                'symbol': 'AAPL',
                'tvSymbol': 'AAPL',
                'weekChangePct': None},
               {'accountId': 'ACC-SECRET-1',
                'assetType': 'equity',
                'averageBuyPrice': 100.0,
                'companyName': 'Microsoft',
                'currentPrice': 123.46,
                'dayChange': 345.67,
                'dayChangePercent': 2.88,
                'equity': 12345.67,
                'openPnl': 2345.67,
                'openPnlPercent': 23.46,
                'portfolioDiversity': 27.21,
                'quantity': 100.0,
                'rawSymbol': 'MSFT',
                'symbol': 'MSFT',
                'tvSymbol': 'MSFT',
                'weekChangePct': None},
               {'accountId': 'ACC-SECRET-2',
                'assetType': 'etf',
                'averageBuyPrice': 100.0,
                'companyName': 'Vanguard S&P 500',
                'currentPrice': 110.0,
                'dayChange': 7.78,
                'dayChangePercent': 0.92,
                'equity': 855.55,
                'openPnl': 77.78,
                'openPnlPercent': 10.0,
                'portfolioDiversity': 1.89,
                'quantity': 7.7777,
                'rawSymbol': 'VOO',
                'symbol': 'VOO',
                'tvSymbol': 'VOO',
                'weekChangePct': None},
               {'accountId': 'ACC-SECRET-1',
                'assetType': 'crypto',
                'averageBuyPrice': 50000.0,
                'companyName': 'Bitcoin',
                'currentPrice': 59000.0,
                'dayChange': 383.5,
                'dayChangePercent': 1.3,
                'equity': 29500.0,
                'openPnl': 4500.0,
                'openPnlPercent': 18.0,
                'portfolioDiversity': 65.02,
                'quantity': 0.5,
                'rawSymbol': 'BTC',
                'symbol': 'BTC',
                'tvSymbol': 'COINBASE:BTCUSD',
                'weekChangePct': None}],
 'recon': {'cashForTotal': 2500.0,
           'cashRaw': 2500.0,
           'positions': [{'databentoPrice': 178.0,
                          'prevCloseSource': 'databento',
                          'prevCloseValue': 176.0,
                          'priceSource': 'databento',
                          'priceUsed': 178.0,
                          'snaptradePrice': 178.0,
                          'symbol': 'AAPL',
                          'yfinancePrice': None},
                         {'databentoPrice': 178.0,
                          'prevCloseSource': 'databento',
                          'prevCloseValue': 176.0,
                          'priceSource': 'databento',
                          'priceUsed': 178.0,
                          'snaptradePrice': 178.0,
                          'symbol': 'AAPL',
                          'yfinancePrice': None},
                         {'databentoPrice': 123.4567,
                          'prevCloseSource': 'databento',
                          'prevCloseValue': 120.0,
                          'priceSource': 'databento',
                          'priceUsed': 123.4567,
                          'snaptradePrice': 120.0,
                          'symbol': 'MSFT',
                          'yfinancePrice': None},
                         {'databentoPrice': 110.0,
                          'prevCloseSource': 'databento',
                          'prevCloseValue': 109.0,
                          'priceSource': 'databento',
                          'priceUsed': 110.0,
                          'snaptradePrice': 108.0,
                          'symbol': 'VOO',
                          'yfinancePrice': None},
                         {'databentoPrice': None,
                          'prevCloseSource': 'yfinance',
                          'prevCloseValue': 59000.0,
                          'priceSource': 'snaptrade',
                          'priceUsed': 59000.0,
                          'snaptradePrice': 59000.0,
                          'symbol': 'BTC',
                          'yfinancePrice': 60000.0}],
           'priceSourceBreakdown': {'databento': 4, 'snaptrade': 1},
           'totalCostComputed': 38077.77,
           'totalEquityComputed': 45371.22},
 'summary': {'assetBreakdown': {'crypto': 29500.0, 'equity': 15015.67, 'etf': 855.55},
             'buyingPower': 2500.0,
             'cashBalance': 2500.0,
             'connectionStatus': 'connected',
             'cryptoPnl': 4500.0,
             'cryptoValue': 29500.0,
             'dayChange': 766.95,
             'dayChangePercent': 1.63,
             'lastSync': '2026-03-01T18:00:00+00:00',
             'positionsCount': 4,
             'source': 'snaptrade',
             'totalCost': 38077.77,
             'totalEquity': 45371.22,
             'totalValue': 47871.22,
             'unrealizedPL': 7293.45,
             'unrealizedPLPercent': 19.15}}

OWNER_MOVERS_BEFORE = {'source': 'intraday',
 'topGainers': [{'currentPrice': 123.46,
                 'dayChange': 345.67,
                 'dayChangePct': 2.88,
                 'equity': 12345.67,
                 'openPnlPct': 23.46,
                 'previousClose': 120.0,
                 'quantity': 100.0,
                 'symbol': 'MSFT'},
                {'currentPrice': 59000.0,
                 'dayChange': 383.5,
                 'dayChangePct': 1.3,
                 'equity': 29500.0,
                 'openPnlPct': 18.0,
                 'previousClose': 59000.0,
                 'quantity': 0.5,
                 'symbol': 'BTC'},
                {'currentPrice': 178.0,
                 'dayChange': 20.0,
                 'dayChangePct': 1.14,
                 'equity': 1780.0,
                 'openPnlPct': 18.67,
                 'previousClose': 176.0,
                 'quantity': 10.0,
                 'symbol': 'AAPL'},
                {'currentPrice': 110.0,
                 'dayChange': 7.78,
                 'dayChangePct': 0.92,
                 'equity': 855.55,
                 'openPnlPct': 10.0,
                 'previousClose': 109.0,
                 'quantity': 7.7777,
                 'symbol': 'VOO'}],
 'topLosers': []}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def get_as():
    """Call a route as a given role with the seeded data; returns the response."""
    saved = dict(app.dependency_overrides)

    def call(role: str, url: str, calls=None, **seed):
        viewer = OWNER_VIEWER if role == "owner" else Viewer(f"{role}-id", role)
        app.dependency_overrides[resolve_viewer] = lambda: viewer
        app.dependency_overrides[require_api_key] = lambda: None
        with patched(calls=calls, **seed), patch("app.routes.portfolio.get_return_metrics_batch", return_value={}):
            return TestClient(app).get(url)

    yield call
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


def _without(d: dict, keys) -> dict:
    return {k: v for k, v in d.items() if k not in keys}


NEW_SUMMARY = {"unpricedCount", "assetBreakdownPct", "cryptoWeightPct", "cryptoPnlPct", "cashWeightPct"}
SUMMARY_DOLLARS = (
    "totalValue", "totalEquity", "totalCost", "unrealizedPL", "dayChange",
    "cashBalance", "buyingPower", "assetBreakdown", "cryptoValue", "cryptoPnl",
)
POSITION_PRIVATE = ("accountId", "quantity", "equity", "openPnl", "dayChange")
POSITION_PUBLIC = (
    "averageBuyPrice", "currentPrice", "openPnlPercent", "dayChangePercent", "portfolioDiversity",
)


# ---------------------------------------------------------------------------
# owner: unchanged except for added fields
# ---------------------------------------------------------------------------


def test_owner_portfolio_unchanged_plus_new_fields(get_as):
    data = get_as("owner", "/portfolio?recon=1").json()
    sources = [p.pop("priceSource") for p in data["positions"]]
    assert sources == ["databento", "databento", "databento", "snaptrade"]
    assert data["positions"] == OWNER_PORTFOLIO_BEFORE["positions"]
    assert data["recon"] == OWNER_PORTFOLIO_BEFORE["recon"]
    assert _without(data["summary"], NEW_SUMMARY) == OWNER_PORTFOLIO_BEFORE["summary"]
    s = data["summary"]
    assert s["assetBreakdownPct"] == {"crypto": 65.02, "equity": 33.1, "etf": 1.89}
    assert s["cryptoWeightPct"] == 65.02
    assert s["cryptoPnlPct"] == 18.0
    assert s["cashWeightPct"] == 5.22


def test_owner_movers_unchanged_plus_weight(get_as):
    data = get_as("owner", "/portfolio/movers?limit=10").json()
    weights = {}
    for side in ("topGainers", "topLosers"):
        for item in data[side]:
            weights[item["symbol"]] = item.pop("weightPct")
    assert data == OWNER_MOVERS_BEFORE
    # helper keys used to merge rows never reach a response
    assert not [k for side in ("topGainers", "topLosers") for i in data[side] for k in i if k.startswith("_")]
    # share of ALL positions, merged per ticker: matches portfolioDiversity
    assert weights == {"MSFT": 27.21, "BTC": 65.02, "AAPL": 5.88, "VOO": 1.89}


def test_owner_sees_sentinels(get_as):
    text = get_as("owner", "/portfolio?recon=1").text
    for s in SENTINELS:
        assert s in text, s
    assert "7.7777" in get_as("owner", "/portfolio/movers").text


# ---------------------------------------------------------------------------
# non-owners
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_positions_are_percent_only(get_as, role):
    owner = get_as("owner", "/portfolio").json()
    data = get_as(role, "/portfolio").json()
    assert len(data["positions"]) == len(owner["positions"]) == 4
    for pos, opos in zip(data["positions"], owner["positions"]):
        for k in POSITION_PRIVATE:
            assert k in pos and pos[k] is None, k
        for k in POSITION_PUBLIC:
            assert pos[k] == opos[k], k
    assert sum(p["portfolioDiversity"] for p in data["positions"]) == pytest.approx(100, abs=0.05)


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_summary_dollars_null_percents_equal(get_as, role):
    owner = get_as("owner", "/portfolio").json()["summary"]
    s = get_as(role, "/portfolio").json()["summary"]
    for k in SUMMARY_DOLLARS:
        assert k in s and s[k] is None, k
    for k in ("positionsCount", "unrealizedPLPercent", "dayChangePercent", *NEW_SUMMARY):
        assert s[k] == owner[k], k
    assert sum(s["assetBreakdownPct"].values()) == pytest.approx(100, abs=0.05)


def test_non_owner_ignores_account_id_and_recon(get_as):
    plain = get_as("guest", "/portfolio").json()
    calls: list = []
    filtered = get_as("guest", "/portfolio?account_id=ACC-SECRET-1", calls=calls).json()
    assert filtered == plain
    assert not any(p and "account_id" in p for _, p in calls)
    recon = get_as("guest", "/portfolio?recon=1").json()
    assert "recon" not in recon
    assert recon == plain
    # owners keep both
    assert "recon" in get_as("owner", "/portfolio?recon=1").json()
    owner_calls: list = []
    get_as("owner", "/portfolio?account_id=ACC-SECRET-1", calls=owner_calls)
    assert any(p and p.get("account_id") == "ACC-SECRET-1" for _, p in owner_calls)


def test_non_owner_asset_class_still_filters(get_as):
    s = get_as("guest", "/portfolio?asset_class=crypto").json()
    assert [p["symbol"] for p in s["positions"]] == ["BTC"]
    assert s["positions"][0]["portfolioDiversity"] == 100.0
    assert s["summary"]["assetBreakdownPct"] == {"crypto": 100.0}


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_movers(get_as, role):
    data = get_as(role, "/portfolio/movers?limit=10").json()
    portfolio = get_as(role, "/portfolio").json()["positions"]
    diversity = {p["symbol"]: p["portfolioDiversity"] for p in portfolio}
    items = data["topGainers"] + data["topLosers"]
    assert {i["symbol"] for i in items} == {"MSFT", "BTC", "AAPL", "VOO"}
    for i in items:
        for k in ("quantity", "equity", "dayChange"):
            assert k in i and i[k] is None, k
        assert i["weightPct"] == diversity[i["symbol"]]
        assert i["currentPrice"] and i["dayChangePct"] is not None


@pytest.mark.parametrize("role", ["guest", "family"])
@pytest.mark.parametrize(
    "url", ["/portfolio", "/portfolio?recon=1&account_id=ACC-SECRET-1", "/portfolio/movers"]
)
def test_sentinels_absent_for_non_owner(get_as, role, url):
    text = get_as(role, url).text
    for s in SENTINELS:
        assert s not in text, s


# ---------------------------------------------------------------------------
# positions_total_value
# ---------------------------------------------------------------------------


def test_positions_total_value_matches_route_total_equity(get_as):
    from app.portfolio_total import positions_total_value

    with patched("app.portfolio_total"):
        total = positions_total_value(None)
    assert total == get_as("owner", "/portfolio").json()["summary"]["totalEquity"] == 45371.22


def test_positions_total_value_empty_and_bucket():
    from app.portfolio_total import positions_total_value

    calls: list = []
    with patch("app.portfolio_total.execute_sql", side_effect=make_sql([], calls=calls)):
        assert positions_total_value("retirement") == 0.0
    assert calls[0][1] == {"bucket": "retirement"}


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_movers_merge_multi_account_ticker(get_as, role):
    portfolio = {p["symbol"]: p for p in get_as(role, "/portfolio").json()["positions"]}
    data = get_as(role, "/portfolio/movers?limit=10").json()
    movers = {i["symbol"]: i for i in data["topGainers"] + data["topLosers"]}
    # AAPL is held in two accounts: the per-account figure would be 18.67, the merged one 16.09
    assert movers["AAPL"]["openPnlPct"] == portfolio["AAPL"]["openPnlPercent"] == 16.09
    assert movers["AAPL"]["weightPct"] == portfolio["AAPL"]["portfolioDiversity"]
    for sym, m in movers.items():
        assert m["openPnlPct"] == portfolio[sym]["openPnlPercent"], sym
        assert m["dayChangePct"] == portfolio[sym]["dayChangePercent"], sym
        assert m["weightPct"] == portfolio[sym]["portfolioDiversity"], sym


# ---------------------------------------------------------------------------
# awkward rows: the total and the weights must follow the route's own filters
# ---------------------------------------------------------------------------

AWKWARD = [
    *POSITIONS,
    # deleted account: excluded everywhere
    _pos("DELD", 3, 50, 50, "ACC-GONE", "Common Stock", "Deleted Co", deleted=True),
    # zero quantity: excluded
    _pos("ZERO", 0, 10, 10, "ACC-SECRET-1", "Common Stock", "Zero Co"),
    # only a realtime quote prices it (no Databento, no SnapTrade price)
    _pos("RTONLY", 4, 10, 0, "ACC-SECRET-2", "Common Stock", "Realtime Co", bucket="swing"),
    # no price from any source and no cost: priced at 0
    _pos("NOPX", 2, 0, 0, "ACC-SECRET-2", "Common Stock", "No Price Co", bucket="swing"),
]
AWKWARD_YF = {**YF, "RTONLY": {"price": 25.0, "previousClose": 24.0, "dayChangePct": 4.17}}


@pytest.mark.parametrize("bucket", [None, "long_term", "swing"])
def test_total_matches_route_with_awkward_rows(get_as, bucket):
    from app.portfolio_total import positions_total_value

    with patched("app.portfolio_total", positions=AWKWARD, yf=AWKWARD_YF):
        total = positions_total_value(bucket)
    query = f"/portfolio?bucket={bucket}" if bucket else "/portfolio"
    route = get_as("owner", query, positions=AWKWARD, yf=AWKWARD_YF).json()
    assert total == route["summary"]["totalEquity"]
    if bucket is None:
        assert total == 45371.22 + 100.0  # RTONLY 4 x 25; DELD, ZERO and NOPX add nothing
        assert {p["symbol"] for p in route["positions"]} == {"AAPL", "MSFT", "VOO", "BTC", "RTONLY", "NOPX"}
    if bucket == "swing":
        assert total == 100.0


@pytest.mark.parametrize("role", ["owner", "guest"])
def test_movers_weight_matches_diversity_with_awkward_rows(get_as, role):
    portfolio = {
        p["symbol"]: p
        for p in get_as(role, "/portfolio", positions=AWKWARD, yf=AWKWARD_YF).json()["positions"]
    }
    data = get_as(role, "/portfolio/movers?limit=20", positions=AWKWARD, yf=AWKWARD_YF).json()
    movers = data["topGainers"] + data["topLosers"]
    assert {m["symbol"] for m in movers} >= {"RTONLY"}
    for m in movers:
        assert m["weightPct"] == portfolio[m["symbol"]]["portfolioDiversity"], m["symbol"]


# ---------------------------------------------------------------------------
# merged tickers: the guest's mover figures follow /portfolio's merge rules
# ---------------------------------------------------------------------------

_PREV_TWO = {**PREV, "TWOA": 90.0, "CAPD": 50.0}
_TWOA = [
    # different SnapTrade prices per account; the second account has no cost
    _pos("TWOA", 10, 40, 100, "ACC-SECRET-1", "Common Stock", "Two Accounts"),
    _pos("TWOA", 5, 0, 110, "ACC-SECRET-2", "Common Stock", "Two Accounts"),
]
_CAPD = [
    # 100 / 50 = +100% is kept; 400 / 50 = +700% breaches the 300% cap, so that row's day change is null
    _pos("CAPD", 10, 20, 100, "ACC-SECRET-1", "Common Stock", "Capped"),
    _pos("CAPD", 5, 30, 400, "ACC-SECRET-2", "Common Stock", "Capped"),
]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_movers_match_portfolio_merge_rules(get_as, role, reverse):
    rows = [*POSITIONS]
    for group in (_TWOA, _CAPD):
        rows += list(reversed(group)) if reverse else group
    seed = {"positions": rows, "prev": _PREV_TWO}
    portfolio = {
        p["symbol"]: p for p in get_as(role, "/portfolio", **seed).json()["positions"]
    }
    data = get_as(role, "/portfolio/movers?limit=20", **seed).json()
    movers = {i["symbol"]: i for i in data["topGainers"] + data["topLosers"]}
    assert "TWOA" in movers
    for sym, m in movers.items():
        assert m["openPnlPct"] == portfolio[sym]["openPnlPercent"], sym
        assert m["dayChangePct"] == portfolio[sym]["dayChangePercent"], sym
        assert m["weightPct"] == portfolio[sym]["portfolioDiversity"], sym
        assert m["currentPrice"] == portfolio[sym]["currentPrice"], sym
    # one account with cost 0 and one with a real cost: pnl over the summed cost
    assert movers["TWOA"]["openPnlPct"] == portfolio["TWOA"]["openPnlPercent"] != 0
    # the larger holding (then account id) decides the per-row fields, whatever the row
    # order: CAPD's 10-share row (+100%) wins, so the capped 5-share row no longer nulls it
    assert movers["CAPD"]["dayChangePct"] == portfolio["CAPD"]["dayChangePercent"] == 100.0


@pytest.mark.parametrize("role", ["guest", "family"])
def test_non_owner_merge_is_order_independent_across_endpoints(get_as, role):
    out = {}
    for reverse in (False, True):
        rows = [*POSITIONS]
        for group in (_TWOA, _CAPD):
            rows += list(reversed(group)) if reverse else group
        seed = {"positions": rows, "prev": _PREV_TWO}
        pf = get_as(role, "/portfolio", **seed).json()["positions"]
        mv = get_as(role, "/portfolio/movers?limit=20", **seed).json()
        out[reverse] = (pf, mv)
    assert out[False] == out[True]


def test_owner_per_account_view_keeps_query_order(get_as):
    rows = [*POSITIONS, *reversed(_TWOA)]
    accts = [p["accountId"] for p in get_as("owner", "/portfolio", positions=rows, prev=_PREV_TWO).json()["positions"] if p["symbol"] == "TWOA"]
    assert accts == ["ACC-SECRET-2,ACC-SECRET-1"]


# ---------------------------------------------------------------------------
# sub-cent prices, and the movers merge on the unrounded cost
# ---------------------------------------------------------------------------

PENY_POSITIONS = [
    _pos("PENY", 1_000_000_000, 0.0000051, 0.00000891, "ACC-SECRET-1", "Common Stock", "Shiba"),
    _pos("PENY", 500_000_000, 0.0000062, 0.00000891, "ACC-SECRET-2", "Common Stock", "Shiba"),
]
PENY_SEED = dict(positions=PENY_POSITIONS, latest={"PENY": 0.00000891}, prev={"PENY": 0.0000086}, yf={})


def test_sub_cent_prices_are_sent_not_zeroed(get_as):
    pos = get_as("owner", "/portfolio", **PENY_SEED).json()["positions"][0]
    assert pos["currentPrice"] == 0.00000891
    assert 0 < pos["averageBuyPrice"] < 0.00001
    # the percentage comes from the unrounded prices: (8.91 - 8.6) / 8.6 = 3.6047%
    assert pos["dayChangePercent"] == 3.6

    mover = get_as("owner", "/portfolio/movers", **PENY_SEED).json()["topGainers"][0]
    assert mover["currentPrice"] == 0.00000891
    assert mover["previousClose"] == 0.0000086
    assert mover["dayChangePct"] == 3.6


def test_non_owner_movers_merge_matches_portfolio_on_unrounded_cost(get_as):
    portfolio = get_as("guest", "/portfolio", **PENY_SEED).json()["positions"][0]
    mover = get_as("guest", "/portfolio/movers", **PENY_SEED).json()["topGainers"][0]
    assert mover["openPnlPct"] == portfolio["openPnlPercent"] != 0
    assert mover["dayChangePct"] == portfolio["dayChangePercent"]
    assert mover["currentPrice"] == portfolio["currentPrice"] == 0.00000891
