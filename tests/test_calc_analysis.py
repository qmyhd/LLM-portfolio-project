"""Analysis agents: standard formulas, and confidence that falls when data is missing."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from src.analysis import fundamental, risk, technical, valuation
from src.analysis.indicators import calculate_hurst_exponent
from src.analysis.models import AnalysisInput, OHLCVBar


def _input(closes, **kw):
    days = pd.bdate_range("2025-06-02", periods=len(closes))
    bars = [OHLCVBar(date=str(d.date()), open=c, high=c, low=c, close=c, volume=1000) for d, c in zip(days, closes)]
    return AnalysisInput(ticker="T", ohlcv=bars, **kw)


def _run(agent, inp):
    return asyncio.run(agent.run(inp))


def _prices(phi, seed, n=280):
    """Prices whose daily returns follow r[t] = phi * r[t-1] + noise."""
    noise = np.random.default_rng(seed).normal(0, 0.02, n)
    r = np.zeros(n)
    for i in range(1, n):
        r[i] = phi * r[i - 1] + noise[i]
    return pd.Series(100 * np.exp(np.cumsum(r)))


def test_hurst_of_a_random_walk_is_one_half():
    mean = {phi: np.mean([calculate_hurst_exponent(_prices(phi, s)) for s in range(60)]) for phi in (-0.4, 0.0, 0.4)}
    assert mean[0.0] == pytest.approx(0.5, abs=0.03)  # was 1.00
    assert mean[-0.4] < 0.4 and mean[0.4] > 0.6


def test_technical_confidence_counts_only_the_strategies_that_ran():
    # 40 bars: momentum (weight .25) and volatility (.15) can run, so at most 40%.
    out = _run(technical, _input([100 * 1.01**i for i in range(40)]))
    assert set(out.metrics["strategies"]) == {"momentum", "volatility"}
    assert out.signal == "bullish" and out.confidence <= 0.40 + 1e-9  # was 100%


def test_unknown_volatility_is_not_zero():
    out = _run(technical, _input([100.0 + i for i in range(21)]))
    assert out.metrics["strategies"]["volatility"]["annualized_vol"] is None


def test_risk_with_unusable_prices_is_not_low_risk():
    out = _run(risk, _input([100.0] * 39 + [float("nan"), float("nan")] + [0.0] * 3 + [5.0] * 5))
    assert out.signal == "neutral" and out.confidence == 0.0


def test_drawdown_counts_a_fall_on_the_first_day():
    # 100 -> 80 on day 2, then flat: -20% (was 0%).
    out = _run(risk, _input([100.0] + [80.0] * 40))
    assert out.metrics["max_drawdown"] == -0.2


def test_a_losing_company_is_not_cheap():
    # P/E -8, PEG -0.5, negative free cash flow and earnings: every old test read these as good.
    f = {"peRatio": -8.0, "pegRatio": -0.5, "epsActual": -2.0, "freeCashFlowPerShare": -3.0,
         "returnOnEquity": -0.3, "returnOnAssets": -0.2}
    out = _run(fundamental, AnalysisInput(ticker="T", fundamentals=f))
    assert out.metrics["valuation"]["signal"] == "neutral"
    assert out.metrics["growth"]["signal"] == "neutral"
    assert out.metrics["financial_health"]["signal"] == "neutral"
    assert out.signal == "bearish"


def test_negative_equity_is_not_low_debt():
    f = {"debtToEquity": -3.0, "returnOnEquity": 0.6, "priceToBook": -5.0}
    out = _run(fundamental, AnalysisInput(ticker="T", fundamentals=f))
    assert out.metrics["financial_health"]["signal"] == "bearish"
    assert out.metrics["profitability"]["signal"] == "neutral"  # a loss over negative equity
    assert out.metrics["valuation"]["signal"] == "neutral"


def test_fundamental_confidence_is_out_of_all_four_pillars():
    out = _run(fundamental, AnalysisInput(ticker="T", fundamentals={"peRatio": 10.0}))
    assert (out.signal, out.confidence) == ("bullish", 0.25)  # was 100% on one number


def test_valuation_confidence_counts_the_models_that_ran():
    # EV/EBITDA (weight 20%) and residual income (10%), both far under the price: 30%.
    f = {"bookValuePerShare": 10.0, "returnOnEquity": 0.1, "ebitda": 1e6, "sharesOutstanding": 1e6}
    out = _run(valuation, _input([100.0], fundamentals=f))
    assert out.signal == "bearish" and out.confidence == pytest.approx(0.30)


def test_valuation_on_one_model_is_not_shown():
    out = _run(valuation, _input([100.0], fundamentals={"bookValuePerShare": 10.0, "returnOnEquity": 0.1}))
    assert (out.signal, out.confidence) == ("neutral", 0.0)
    assert out.metrics["weighted_gap_pct"] is None
    assert out.metrics["hidden_reason"] == (
        "Not shown: only 1 of 4 valuation models (residual income) had the data it needs")
    assert "residual_income" not in out.metrics  # nor its number
    from app.privacy import guest_metrics

    assert guest_metrics("valuation", out.metrics) == out.metrics


def test_technical_confidence_scales_with_signal_strength():
    # One bullish strategy (weight 25%) at 20% of its own confidence, nothing else: 5%, not 100%.
    combine = technical._weighted_signal_combination
    nothing = {n: ("neutral", 0.0, {}) for n in ("mean_reversion", "momentum", "volatility", "stat_arb")}
    assert combine({"trend": ("bullish", 0.2, {}), **nothing}) == ("bullish", pytest.approx(0.05))
    assert combine({n: ("bearish", 1.0, {}) for n in technical.STRATEGY_WEIGHTS}) == ("bearish", pytest.approx(1.0))


def test_wacc_of_a_company_without_debt_is_its_cost_of_equity():
    assert valuation._calculate_wacc({"debtToEquity": 0.0, "beta": 1.0}) == pytest.approx(0.105)  # was 9%
    assert valuation._calculate_wacc({"debtToEquity": -1.0}) > 0  # divided by zero


def test_foreign_currency_book_value_is_not_compared_with_dollars():
    f = {"bookValuePerShare": 170.0, "returnOnEquity": 0.3, "reportedCurrency": "TWD"}
    out = _run(valuation, _input([190.0], fundamentals=f))
    assert out.confidence == 0.0 and "TWD" in out.reasoning


def test_fundamentals_come_from_the_fields_the_provider_has():
    """Real provider models, so a field FMP does not return can't be asked for."""
    pytest.importorskip("openbb_fmp")
    from openbb_fmp.models.financial_ratios import FMPFinancialRatiosData
    from openbb_fmp.models.key_metrics import FMPKeyMetricsData

    from src.openbb_service import _fetch_fundamentals

    metrics = FMPKeyMetricsData.model_validate({
        "symbol": "T", "marketCap": 1e9, "currentRatioTTM": 1.6, "returnOnEquityTTM": 0.2,
        "returnOnAssetsTTM": 0.1, "reportedCurrency": "USD"})
    ratios = FMPFinancialRatiosData.model_validate({
        "symbol": "T", "priceToEarningsRatioTTM": 20.0, "priceToEarningsGrowthRatioTTM": 1.4,
        "netIncomePerShareTTM": 5.0, "revenuePerShareTTM": 25.0, "debtToEquityRatioTTM": 0.4,
        "dividendYieldTTM": 0.01, "priceToBookRatioTTM": 4.0, "priceToSalesRatioTTM": 4.1,
        "bookValuePerShareTTM": 25.0, "freeCashFlowPerShareTTM": 4.5})
    obb = MagicMock()
    obb.equity.fundamental.metrics.return_value = SimpleNamespace(results=[metrics])
    obb.equity.fundamental.ratios.return_value = SimpleNamespace(results=[ratios])
    with patch("src.openbb_service._get_obb", return_value=obb):
        out = _fetch_fundamentals("T")
        assert [k for k, v in out.items() if v is None] == []
        assert (out["peRatio"], out["debtToEquity"], out["epsActual"]) == (20.0, 0.4, 5.0)
        obb.equity.fundamental.ratios.side_effect = RuntimeError("limit reached")
        assert _fetch_fundamentals("T")["returnOnEquity"] == 0.2
