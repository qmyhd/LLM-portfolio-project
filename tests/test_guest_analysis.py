"""Guest view of the cached analysis and risk JSON: allowlisted, and a non-owner never starts a run."""

import json
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.identity import OWNER_VIEWER, Viewer, resolve_viewer
from app.main import app

FRESH = datetime.now(timezone.utc) + timedelta(hours=2)
STALE = datetime.now(timezone.utc) - timedelta(hours=2)
SENTINELS = ("7.7777", "12345.67", "23456.78", "99.99", "future_field")

# A row in the shape stored before this plan, plus unknown keys at the top level and in a signal.
OLD_STOCK_ROW = {
    "ticker": "NVDA",
    "overall_signal": "buy",
    "overall_confidence": 0.7,
    "bull_bear_score": 0.4,
    "agent_signals": [
        {
            "agent_id": "risk",
            "signal": "neutral",
            "confidence": 0.5,
            "reasoning": "neutral (50%): vol=30.0%",
            "metrics": {"annualized_volatility": 0.3},
            "future_field": 99.99,
        }
    ],
    "summary": "Balanced setup.",
    "data_sources": ["Databento OHLCV (250 days)", "Portfolio positions (7.7777 shares, all buckets)"],
    "computed_at": "2026-11-01T12:00:00+00:00",
    "model_used": "gpt-5-mini",
    "future_field": 99.99,
}
OLD_RISK_ROW = {
    "var_95_1d": 12345.67,
    "var_95_5d": 23456.78,
    "var_95_1d_pct": 1.5,
    "var_95_5d_pct": 3.35,
    "concentration_hhi": 0.2,
    "diversification_ratio": 1.4,
    "correlation_matrix": {"AAPL": {"AAPL": 1.0}},
    "top_risk_contributors": [
        {"ticker": "AAPL", "weight_pct": 50.0, "annualized_vol": 0.3, "contribution_pct": 60.0, "future_field": 99.99}
    ],
    "sector_exposure": {"Tech": 1.0},
    "computed_at": "2026-11-01T12:00:00+00:00",
    "data_sources": ["ohlcv", "Portfolio positions (7.7777 shares, all buckets)"],
    "future_field": 99.99,
}


def _row(data):
    r = MagicMock()
    r._mapping = data
    return r


def make_sql(stock_rows=None, risk_rows=None, calls=None):
    """execute_sql stand-in. stock_rows: {(ticker, analysis_type, bucket): (result, expires)}; risk_rows: {bucket: ...}."""
    stock_rows = stock_rows or {}
    risk_rows = risk_rows or {}

    def fake(query, params=None, fetch_results=False, **_):
        q = " ".join(query.split())
        if calls is not None:
            calls.append(q)
        if "FROM stock_analysis_cache" in q:
            hit = stock_rows.get((params["ticker"], params["analysis_type"], params["bucket"]))
            return [_row({"result": json.dumps(hit[0]), "agent_signals": [], "expires_at": hit[1]})] if hit else []
        if "FROM portfolio_risk_cache" in q:
            hit = risk_rows.get(params["bucket"])
            return [_row({"result": json.dumps(hit[0]), "expires_at": hit[1]})] if hit else []
        raise AssertionError(f"unexpected SQL: {q[:80]}")

    return fake


@pytest.fixture
def run():
    """call(role, url, ...) -> (response, mocks); every compute path is a recording mock."""
    saved = dict(app.dependency_overrides)

    def call(role, url, stock_rows=None, risk_rows=None, compute_result=None):
        viewer = OWNER_VIEWER if role == "owner" else Viewer(f"{role}-id", role)
        app.dependency_overrides[resolve_viewer] = lambda: viewer
        app.dependency_overrides[require_api_key] = lambda: None
        sql_calls: list[str] = []
        with ExitStack() as stack:
            stack.enter_context(
                patch("src.analysis.orchestrator.execute_sql", side_effect=make_sql(stock_rows, risk_rows, sql_calls))
            )
            mocks = {
                "compute": stack.enter_context(
                    patch(
                        "src.analysis.orchestrator._compute_analysis",
                        new_callable=AsyncMock,
                        return_value=compute_result,
                    )
                ),
                "refresh": stack.enter_context(
                    patch("src.analysis.orchestrator._refresh_analysis", new_callable=MagicMock)
                ),
                "assemble": stack.enter_context(patch("src.analysis.orchestrator._assemble_input")),
                "agents": stack.enter_context(patch("src.analysis.orchestrator._run_agents", new_callable=AsyncMock)),
                "model": stack.enter_context(
                    patch("src.analysis.orchestrator.consensus_run", new_callable=AsyncMock)
                ),
                "ohlcv": stack.enter_context(patch("src.price_service.get_ohlcv")),
                "sql": sql_calls,
            }
            resp = TestClient(app).get(url)
        return resp, mocks

    yield call
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


WORK = ("compute", "refresh", "assemble", "agents", "model", "ohlcv")


def assert_nothing_started(mocks):
    for name in WORK:
        assert not mocks[name].called, f"{name} was called for a non-owner"
    assert all(q.lstrip().upper().startswith("SELECT") for q in mocks["sql"])


def assert_clean(resp):
    for s in SENTINELS:
        assert s not in resp.text, s


KEY = ("NVDA", "full", "all")


# --- non-owner: saved rows ------------------------------------------------------------------


@pytest.mark.parametrize("role", ["guest", "family"])
@pytest.mark.parametrize("expires", [FRESH, STALE], ids=["fresh", "stale"])
def test_guest_gets_old_row_redacted_and_no_run(run, role, expires):
    resp, mocks = run(role, "/stocks/NVDA/analysis", stock_rows={KEY: (OLD_STOCK_ROW, expires)})
    assert resp.status_code == 200
    assert_clean(resp)
    body = resp.json()
    assert body["available"] is True
    assert body["data_sources"] == ["Databento OHLCV (250 days)", "Portfolio positions"]
    assert set(body) == {
        "ticker", "overall_signal", "overall_confidence", "bull_bear_score", "agent_signals",
        "summary", "data_sources", "computed_at", "model_used", "available",
    }
    assert set(body["agent_signals"][0]) == {"agent_id", "signal", "confidence", "reasoning", "metrics"}
    assert body["summary"] == "Balanced setup."
    assert_nothing_started(mocks)


@pytest.mark.parametrize(
    "url,agents",
    [
        ("/stocks/NVDA/analysis/technical", "technical"),
        ("/stocks/NVDA/analysis/risk", "risk"),
        ("/stocks/NVDA/analysis?agents=sentiment,technical", "sentiment,technical"),
    ],
)
def test_guest_agent_subset_rows_redacted(run, url, agents):
    resp, mocks = run("guest", url, stock_rows={("NVDA", agents, "all"): (OLD_STOCK_ROW, STALE)})
    assert resp.status_code == 200 and resp.json()["available"] is True
    assert_clean(resp)
    assert_nothing_started(mocks)


def test_guest_refresh_flag_is_refused_before_the_handler(run):
    resp, mocks = run("guest", "/stocks/NVDA/analysis?refresh=true")
    assert resp.status_code == 403
    assert_nothing_started(mocks)


SENTIMENT_ROW = {
    **OLD_STOCK_ROW,
    "agent_signals": [
        {
            "agent_id": "sentiment",
            "signal": "bullish",
            "confidence": 0.6,
            "reasoning": "bullish (60%)",
            "metrics": {
                "discord_ideas": {
                    "signal": "bullish", "confidence": 0.6, "idea_count": 4, "bullish_pct": 75.0,
                    "weighted_score": 0.5,
                    "credibility": {
                        "baseline_score": 0.4, "adjusted_score": 0.5, "delta": 0.1,
                        "contributors": [
                            {"author_id": "123456789012345678", "person": "Secret Person",
                             "tiers": ["a"], "effective_mult": 1.2}
                        ],
                    },
                },
                "credibility": {
                    "adjusted_score": 0.5,
                    "contributors": [{"author_id": "123456789012345678", "person": "Secret Person"}],
                },
                "news": {"signal": "neutral", "confidence": 0.0, "article_count": 2, "avg_sentiment": 0.1},
            },
        },
        {
            "agent_id": "technical",
            "signal": "neutral",
            "confidence": 0.5,
            "reasoning": "neutral",
            "metrics": {"rsi_14": 55.5, "strategies": {"trend": {"signal": "bullish", "adx": 20.0, "future_metric": 77.77}},
                        "future_metric": 77.77},
        },
        {"agent_id": "mystery", "signal": "neutral", "confidence": 0.1, "reasoning": "x", "metrics": {"rsi_14": 1.0}},
    ],
}
METRIC_SENTINELS = ("123456789012345678", "Secret Person", "77.77", "future_metric", "contributors")


def test_guest_metrics_are_allowlisted_per_agent(run):
    resp, mocks = run("guest", "/stocks/NVDA/analysis", stock_rows={KEY: (SENTIMENT_ROW, FRESH)})
    for s in METRIC_SENTINELS:
        assert s not in resp.text, s
    sig = {x["agent_id"]: x for x in resp.json()["agent_signals"]}
    assert sig["sentiment"]["metrics"]["discord_ideas"]["idea_count"] == 4
    assert sig["sentiment"]["metrics"]["discord_ideas"]["credibility"] == {
        "baseline_score": 0.4, "adjusted_score": 0.5, "delta": 0.1,
    }
    assert sig["sentiment"]["metrics"]["credibility"] == {"adjusted_score": 0.5}
    assert sig["technical"]["metrics"]["rsi_14"] == 55.5
    assert sig["technical"]["metrics"]["strategies"] == {"trend": {"signal": "bullish", "adx": 20.0}}
    assert sig["mystery"]["metrics"] == {}
    assert_nothing_started(mocks)


def test_owner_metrics_unchanged(run):
    resp, _ = run("owner", "/stocks/NVDA/analysis", stock_rows={KEY: (SENTIMENT_ROW, FRESH)})
    assert resp.json() == {**SENTIMENT_ROW, "available": True}
    for s in METRIC_SENTINELS:
        assert s in resp.text


@pytest.mark.parametrize("role", ["guest", "owner"])
@pytest.mark.parametrize("agents", ["a" * 201, ",".join(["risk"] * 11)])
def test_agents_param_is_capped(run, role, agents):
    resp, mocks = run(role, f"/stocks/NVDA/analysis?agents={agents}")
    assert resp.status_code == 400
    for name in WORK:
        assert not mocks[name].called
    assert mocks["sql"] == []


def test_agents_param_at_the_cap_is_accepted(run):
    resp, _ = run("guest", "/stocks/NVDA/analysis?agents=" + ",".join(["risk"] * 10))
    assert resp.status_code == 200


# --- non-owner: nothing saved for this exact key ---------------------------------------------


def test_guest_no_row_is_unavailable(run):
    resp, mocks = run("guest", "/stocks/NVDA/analysis")
    assert resp.status_code == 200
    assert resp.json() == {"available": False, "ticker": "NVDA"}
    assert_nothing_started(mocks)


def test_guest_new_agents_value_unavailable_even_if_other_subset_saved(run):
    rows = {KEY: (OLD_STOCK_ROW, FRESH), ("NVDA", "technical", "all"): (OLD_STOCK_ROW, FRESH)}
    resp, mocks = run("guest", "/stocks/NVDA/analysis?agents=valuation", stock_rows=rows)
    assert resp.json() == {"available": False, "ticker": "NVDA"}
    assert_nothing_started(mocks)


def test_guest_new_bucket_unavailable_even_if_all_saved(run):
    resp, mocks = run("guest", "/stocks/NVDA/analysis?bucket=day", stock_rows={KEY: (OLD_STOCK_ROW, FRESH)})
    assert resp.json() == {"available": False, "ticker": "NVDA"}
    assert_nothing_started(mocks)


@pytest.mark.parametrize("url", ["/stocks/NVDA/analysis/technical", "/stocks/NVDA/analysis/risk"])
def test_guest_subset_routes_without_row(run, url):
    resp, mocks = run("guest", url, stock_rows={KEY: (OLD_STOCK_ROW, FRESH)})
    assert resp.json() == {"available": False, "ticker": "NVDA"}
    assert_nothing_started(mocks)


def test_guest_ticker_is_normalised(run):
    resp, mocks = run("guest", "/stocks/nvda/analysis", stock_rows={KEY: (OLD_STOCK_ROW, FRESH)})
    assert resp.json()["ticker"] == "NVDA"
    assert_nothing_started(mocks)


@pytest.mark.parametrize("suffix", ["", "/technical", "/risk"])
@pytest.mark.parametrize("role", ["guest", "owner"])
def test_invalid_ticker_is_400_and_does_no_work(run, role, suffix):
    resp, mocks = run(role, f"/stocks/TOOLONGTICKER1/analysis{suffix}")
    assert resp.status_code == 400
    for name in WORK:
        assert not mocks[name].called
    assert mocks["sql"] == []


# --- portfolio risk ------------------------------------------------------------------------


@pytest.mark.parametrize("expires", [FRESH, STALE], ids=["fresh", "stale"])
def test_guest_risk_drops_dollars(run, expires):
    resp, mocks = run("guest", "/portfolio/risk", risk_rows={"all": (OLD_RISK_ROW, expires)})
    assert resp.status_code == 200
    assert_clean(resp)
    body = resp.json()
    assert body["available"] is True
    assert body["var_95_1d_pct"] == 1.5 and body["var_95_5d_pct"] == 3.35
    assert "var_95_1d" not in body and "var_95_5d" not in body
    assert body["data_sources"] == ["ohlcv", "Portfolio positions"]
    assert set(body["top_risk_contributors"][0]) == {"ticker", "weight_pct", "annualized_vol", "contribution_pct"}
    assert_nothing_started(mocks)


def test_guest_risk_no_row_and_other_bucket(run):
    resp, mocks = run("guest", "/portfolio/risk")
    assert resp.status_code == 200 and resp.json() == {"available": False}
    assert_nothing_started(mocks)
    resp, mocks = run("guest", "/portfolio/risk?bucket=day", risk_rows={"all": (OLD_RISK_ROW, FRESH)})
    assert resp.json() == {"available": False}
    assert_nothing_started(mocks)


# --- owner: unchanged plus available ---------------------------------------------------------

# Owner responses recorded from the unmodified handlers for the seeded rows: the stored JSON as is.
OWNER_STOCK_BEFORE = OLD_STOCK_ROW
OWNER_RISK_BEFORE = OLD_RISK_ROW


def test_owner_gets_stored_row_unchanged_plus_available(run):
    resp, mocks = run("owner", "/stocks/NVDA/analysis", stock_rows={KEY: (OLD_STOCK_ROW, FRESH)})
    assert resp.json() == {**OWNER_STOCK_BEFORE, "available": True}
    for s in ("7.7777", "99.99", "future_field"):
        assert s in resp.text
    assert not mocks["compute"].called


def test_owner_risk_unchanged_plus_available(run):
    resp, _ = run("owner", "/portfolio/risk", risk_rows={"all": (OLD_RISK_ROW, FRESH)})
    assert resp.json() == {**OWNER_RISK_BEFORE, "available": True}
    for s in ("7.7777", "12345.67", "23456.78", "99.99", "future_field"):
        assert s in resp.text


def test_owner_missing_row_still_computes(run):
    computed = {**OLD_STOCK_ROW, "summary": "fresh"}
    resp, mocks = run("owner", "/stocks/NVDA/analysis", compute_result=computed)
    assert mocks["compute"].await_count == 1
    assert resp.json() == {**computed, "available": True}


def test_owner_stale_row_still_refreshes_in_background(run):
    with patch("src.analysis.orchestrator.asyncio.create_task") as create_task:
        resp, mocks = run("owner", "/stocks/NVDA/analysis", stock_rows={KEY: (OLD_STOCK_ROW, STALE)})
    assert resp.json()["summary"] == "Balanced setup."
    assert mocks["refresh"].called
    create_task.assert_called_once()


# --- write path ------------------------------------------------------------------------------


def test_new_rows_carry_no_share_count():
    from src.analysis import orchestrator

    qty_row = _row({"quantity": 7.7777, "avg_cost": 10.0, "current_price": 11.0, "market_value": 85.5})
    total_row = _row({"total": 85.5})
    answers = iter([[qty_row], [total_row]])

    def fake(query, params=None, fetch_results=False, **_):
        if "FROM discord_parsed_ideas" in query:
            return []
        return next(answers)

    with (
        patch.object(orchestrator, "execute_sql", side_effect=fake),
        patch.object(orchestrator, "_is_crypto", return_value=True),
        patch("src.openbb_service.get_fundamentals", return_value=None),
        patch("src.openbb_service.get_company_news", return_value=[]),
    ):
        _, sources = orchestrator._assemble_input("NVDA")
    assert "Portfolio positions" in sources
    assert not any("7.7777" in s or "shares" in s for s in sources)
