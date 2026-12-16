"""A holding nobody has a price for is valued at its average cost. Its P/L is unknown, not 0.00%."""

import pytest

from tests.test_guest_portfolio import POSITIONS, _pos, get_as  # noqa: F401  (get_as is a fixture)

NOPX = _pos("NOPX", 10, 50, 0, "ACC-SECRET-1", "Common Stock", "No Price")  # $500 at cost
HALF = [  # one account has a broker price, the other none
    _pos("HALF", 10, 50, 60, "ACC-SECRET-1", "Common Stock", "Half"),
    _pos("HALF", 30, 40, 0, "ACC-SECRET-2", "Common Stock", "Half"),
]
COIN = _pos("SOL", 2, 100, 0, "ACC-SECRET-1", "Cryptocurrency", "Solana")
PNL_FIELDS = ("openPnl", "openPnlPercent", "dayChange", "dayChangePercent")


def load(get_as, role, positions, url="/portfolio", **seed):  # noqa: F811
    data = get_as(role, url, positions=positions, **seed).json()
    return data["summary"], {p["symbol"]: p for p in data["positions"]}


def movers(get_as, role, positions, **seed):  # noqa: F811
    data = get_as(role, "/portfolio/movers?limit=50", positions=positions, **seed).json()
    return {m["symbol"]: m for m in data["topGainers"] + data["topLosers"]}


def test_a_holding_priced_at_cost_has_no_pnl(get_as):  # noqa: F811
    # a previous close is on file, so a day change could be (wrongly) computed from the cost
    _, pos = load(get_as, "owner", [*POSITIONS, NOPX], prev={"NOPX": 45.0})
    assert pos["NOPX"]["priceSource"] == "avgcost"
    assert [pos["NOPX"][f] for f in PNL_FIELDS] == [None] * 4
    assert (pos["NOPX"]["equity"], pos["NOPX"]["currentPrice"]) == (500.0, 50.0)
    assert {s: p["priceSource"] for s, p in pos.items() if s != "NOPX"} == {
        "AAPL": "databento", "MSFT": "databento", "VOO": "databento", "BTC": "snaptrade"
    }


def test_the_summary_keeps_its_value_and_leaves_it_out_of_pnl(get_as):  # noqa: F811
    base, _ = load(get_as, "owner", POSITIONS)
    with_it, _ = load(get_as, "owner", [*POSITIONS, NOPX])
    assert base["unpricedCount"] == 0 and with_it["unpricedCount"] == 1
    for field in ("totalEquity", "totalValue", "totalCost"):
        assert with_it[field] == pytest.approx(base[field] + 500)
    for field in ("unrealizedPL", "unrealizedPLPercent", "dayChange", "cryptoPnl", "cryptoPnlPct"):
        assert with_it[field] == base[field], field


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("role", ["owner", "guest"])
def test_a_ticker_priced_in_one_account_only(get_as, role, reverse):  # noqa: F811
    rows = HALF[::-1] if reverse else HALF
    summary, pos = load(get_as, role, rows, prev={"HALF": 55.0})
    half = pos["HALF"]
    assert half["priceSource"] == "snaptrade" and half["currentPrice"] == 60.0
    assert half["averageBuyPrice"] == 42.5  # (500 + 1200) / 40: the whole holding
    assert half["openPnlPercent"] == summary["unrealizedPLPercent"] == 20.0  # 600 vs 500, the priced account
    assert half["dayChangePercent"] == 9.09
    assert summary["unpricedCount"] == 0
    if role == "owner":
        assert (half["quantity"], half["equity"], half["openPnl"], half["dayChange"]) == (40, 1800.0, 100.0, 50.0)
        assert summary["totalEquity"] == 1800.0 and summary["unrealizedPL"] == 100.0


def test_a_ticker_unpriced_in_every_account_counts_once(get_as):  # noqa: F811
    rows = [NOPX, {**NOPX, "account_id": "ACC-SECRET-2", "average_cost": 70}]
    summary, pos = load(get_as, "owner", [*POSITIONS, *rows])
    assert summary["unpricedCount"] == 1
    assert pos["NOPX"]["priceSource"] == "avgcost" and pos["NOPX"]["equity"] == 1200.0
    assert [pos["NOPX"][f] for f in PNL_FIELDS] == [None] * 4


def test_nothing_priced_means_no_pnl_rather_than_zero(get_as):  # noqa: F811
    summary, _ = load(get_as, "owner", [NOPX, COIN], yf={})
    assert summary["unpricedCount"] == 2 and summary["totalEquity"] == 700.0
    for field in ("unrealizedPL", "unrealizedPLPercent", "dayChange", "dayChangePercent", "cryptoPnl", "cryptoPnlPct"):
        assert summary[field] is None, field
    assert summary["cryptoValue"] == 200.0


def test_the_count_follows_the_asset_filter(get_as):  # noqa: F811
    for url, count in (("/portfolio?asset_class=crypto", 1), ("/portfolio?asset_class=equity", 1), ("/portfolio", 2)):
        assert load(get_as, "owner", [*POSITIONS, NOPX, COIN], url)[0]["unpricedCount"] == count


def test_an_empty_portfolio_still_reads_zero(get_as):  # noqa: F811
    summary, _ = load(get_as, "owner", [])
    assert summary["unpricedCount"] == 0
    assert summary["unrealizedPL"] == summary["unrealizedPLPercent"] == summary["dayChangePercent"] == 0.0


@pytest.mark.parametrize("role", ["guest", "family"])
def test_a_guest_gets_no_price_for_it(get_as, role):  # noqa: F811
    summary, pos = load(get_as, role, [*POSITIONS, NOPX])
    assert pos["NOPX"]["currentPrice"] is None and pos["NOPX"]["priceSource"] == "avgcost"
    assert all(pos["NOPX"][f] is None for f in (*PNL_FIELDS, "equity", "quantity"))
    assert pos["NOPX"]["portfolioDiversity"] > 0 and pos["AAPL"]["currentPrice"] == 178.0
    assert summary["unpricedCount"] == 1 and summary["unrealizedPL"] is None
    assert summary["unrealizedPLPercent"] == load(get_as, "owner", [*POSITIONS, NOPX])[0]["unrealizedPLPercent"]


@pytest.mark.parametrize("role", ["owner", "guest"])
def test_movers_leave_it_out_but_weigh_the_others_against_it(get_as, role):  # noqa: F811
    rows = [*POSITIONS, NOPX, *HALF]
    prev = {"AAPL": 176.0, "MSFT": 120.0, "VOO": 109.0, "NOPX": 45.0, "HALF": 55.0}
    _, pos = load(get_as, role, rows, prev=prev)
    got = movers(get_as, role, rows, prev=prev)
    assert set(got) == {"AAPL", "MSFT", "VOO", "BTC", "HALF"}
    for sym, m in got.items():
        assert m["weightPct"] == pos[sym]["portfolioDiversity"], sym
        assert m["currentPrice"] == pos[sym]["currentPrice"], sym
    assert got["HALF"]["openPnlPct"] == 20.0 and got["HALF"]["dayChangePct"] == 9.09


@pytest.mark.parametrize("role", ["owner", "guest"])
def test_movers_with_nothing_priced_are_empty(get_as, role):  # noqa: F811
    assert movers(get_as, role, [NOPX, COIN], yf={}) == {}
