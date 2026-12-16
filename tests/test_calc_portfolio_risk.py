"""Portfolio risk and the bars behind it: real columns, one row per symbol, split-adjusted
prices, returns matched by date, and a VaR that is a loss."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import src.analysis.orchestrator as orch
from src.analysis.risk import compute_portfolio_risk
from src.expected_schemas import EXPECTED_SCHEMAS
from src.yahoo_history import Split


def _bars(closes, end=date(2026, 12, 11)):
    idx = pd.bdate_range(end=end, periods=len(closes))
    return pd.DataFrame(
        {"Open": closes, "High": closes, "Low": closes, "Close": closes, "Volume": [100] * len(closes)},
        index=idx,
    )


def test_positions_query_uses_real_columns_and_one_row_per_symbol():
    seen = []

    def sql(query, params=None, fetch_results=False):
        seen.append(query)
        return []

    with patch.object(orch, "execute_sql", sql):
        orch._get_portfolio_risk_sync(refresh=True)
    q = next(s for s in seen if "FROM positions p" in s)
    columns = set(EXPECTED_SCHEMAS["positions"]["required_fields"])
    used = {w.strip("(),") .split(".")[1].rstrip("),") for w in q.split() if w.lstrip("(SUMCOALE").startswith("p.")}
    assert used <= columns, used - columns
    assert "GROUP BY p.symbol" in q


def test_split_day_is_not_a_crash():
    # 10-for-1 on day 40: raw 1000 -> 100 is a flat day on today's shares.
    raw = [1000.0] * 40 + [100.0] * 40
    df = _bars(raw)
    split = Split(df.index[40].date(), 10.0)
    with (
        patch("src.price_service.get_ohlcv", return_value=df),
        patch("src.trade_story.prices.load_splits_by_symbol", return_value={"NVDA": [split]}),
    ):
        out = orch._load_adjusted_ohlcv("NVDA")
    assert out["Close"].tolist() == pytest.approx([100.0] * 80)
    assert out["Volume"].iloc[0] == pytest.approx(1000)  # 100 old shares = 1,000 new ones


def test_zero_close_is_not_a_price():
    df = _bars([10.0, 0.0, 11.0])
    with (
        patch("src.price_service.get_ohlcv", return_value=df),
        patch("src.trade_story.prices.load_splits_by_symbol", return_value={}),
    ):
        assert orch._load_adjusted_ohlcv("FLX")["Close"].tolist() == [10.0, 11.0]


def _run(rows, bars):
    def sql(query, params=None, fetch_results=False):
        return [SimpleNamespace(_mapping=r) for r in rows] if "FROM positions p" in query else []

    with (
        patch.object(orch, "execute_sql", sql),
        patch("src.price_service.get_ohlcv", side_effect=lambda s, a, b: bars.get(s)),
        patch("src.trade_story.prices.load_splits_by_symbol", return_value={}),
        patch("src.market_data_service.get_company_info", return_value=None),
    ):
        return orch._get_portfolio_risk_sync(refresh=True)


def test_returns_are_matched_by_date():
    # The same stock under two names, one starting later and missing one middle day. Matched by
    # position from the end, every day before the hole pairs with the wrong day.
    rng = np.random.default_rng(1)
    a = _bars(100 * np.cumprod(1 + rng.normal(0, 0.02, 100)))
    rows = [{"symbol": s, "market_value": 5000} for s in "AB"]
    out = _run(rows, {"A": a, "B": a.drop(a.index[90])})
    assert out["correlation_matrix"]["A"]["B"] > 0.95


def test_var_is_zero_when_even_the_bad_days_gain():
    # Every day +1%: the 5th percentile is +1%, so there is no loss to report (was $10).
    r = compute_portfolio_risk({"A": np.full(50, 0.01)}, {"A": 1.0}, {}, 1000.0)
    assert r.var_95_1d == 0.0 and r.var_95_1d_pct == 0.0


def test_one_stock_has_a_diversification_ratio_of_one():
    r = compute_portfolio_risk({"A": np.array([0.01, -0.01, 0.02, -0.03] * 3)}, {"A": 1.0}, {}, 1000.0)
    assert r.diversification_ratio == 1.0


def test_a_stock_in_two_accounts_keeps_its_full_weight():
    # The grouped query returns one row: A $6,000, B $4,000 -> 60/40, HHI .36 + .16 = .52
    rng = np.random.default_rng(2)
    bars = {s: _bars(100 * np.cumprod(1 + rng.normal(0, 0.01, 80))) for s in "AB"}
    out = _run([{"symbol": "A", "market_value": 6000}, {"symbol": "B", "market_value": 4000}], bars)
    assert out["concentration_hhi"] == 0.52
    assert out["var_95_1d"] == pytest.approx(out["var_95_1d_pct"] / 100 * 10000, abs=1)


def test_the_report_says_what_it_covers():
    # $10,000: 16 stocks at $500, NEW at $400 without prices, BTC at $1,600. The 15 largest
    # stocks count: 15 x $500 = 75%.
    rng = np.random.default_rng(3)
    names = [f"S{i}" for i in range(16)]
    bars = {s: _bars(100 * np.cumprod(1 + rng.normal(0, 0.01, 80))) for s in names}
    rows = [{"symbol": "BTC", "market_value": 1600}, *({"symbol": s, "market_value": 500} for s in names),
            {"symbol": "NEW", "market_value": 400}]
    out = _run(rows, bars)
    assert out["coverage"] == {
        "stocks_counted": 15, "holdings_total": 18, "portfolio_pct": 75.0, "coins_left_out": ["BTC"]
    }
    assert len(out["top_risk_contributors"]) == 15  # the coin no longer takes a place


def test_guest_sees_the_coverage_without_dollars():
    from app.privacy import guest_risk

    cov = {"stocks_counted": 3, "holdings_total": 4, "portfolio_pct": 80.0, "coins_left_out": ["BTC"]}
    assert guest_risk({"coverage": {**cov, "portfolio_value": 9.0}})["coverage"] == cov
    assert guest_risk({"coverage": None})["coverage"] is None
