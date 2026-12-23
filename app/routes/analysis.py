"""API routes for multi-agent stock analysis system.

Routes:
    GET /stocks/{ticker}/analysis           → ConsensusReport
    GET /stocks/{ticker}/analysis/technical  → AnalystSignal (technical only)
    GET /stocks/{ticker}/analysis/risk       → AnalystSignal (per-stock risk)
    GET /portfolio/risk                      → PortfolioRiskReport
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from app.privacy import guest_analysis, guest_risk, viewer_of
from app.routes.stocks import _validate_ticker
from src.analysis.orchestrator import get_portfolio_risk, get_stock_analysis
from src.bucket import BucketQuery, validate_bucket

logger = logging.getLogger(__name__)

router = APIRouter()


MAX_AGENTS_LEN = 200
MAX_AGENTS_ITEMS = 10


def _parse_agents(agents: str | None) -> list[str] | None:
    """Split the comma-separated subset; 400 when over 200 characters or 10 items."""
    if not agents:
        return None
    items = [a.strip() for a in agents.split(",")]
    if len(agents) > MAX_AGENTS_LEN or len(items) > MAX_AGENTS_ITEMS:
        raise HTTPException(status_code=400, detail="Invalid agents")
    return items


def _stock_body(report: dict | None, symbol: str, is_owner: bool) -> dict:
    """Owner: the stored report plus available. Non-owner: the allowlisted report, or not available."""
    if report is None:
        return {"available": False, "ticker": symbol}
    if isinstance(report, BaseModel):
        report = report.model_dump(mode="json")
    body = report if is_owner else guest_analysis(report)
    return {**body, "available": True}


@router.get("/stocks/{ticker}/analysis")
async def stock_analysis(
    request: Request,
    ticker: str,
    refresh: bool = Query(False, description="Force fresh analysis bypassing cache"),
    agents: str | None = Query(None, description="Comma-separated agent subset, e.g. 'technical,sentiment'"),
    bucket: str | None = BucketQuery,
):
    """Full multi-agent stock analysis with consensus report.

    Pass ``?bucket=<name>`` to scope the position context and portfolio
    value fed to the risk agent. Each bucket has its own cache entry.
    Non-owners only read a saved row; nothing is computed for them.
    """
    symbol = _validate_ticker(ticker)
    is_owner = viewer_of(request).is_owner
    agent_list = _parse_agents(agents)
    report = await get_stock_analysis(
        symbol,
        refresh=refresh,
        agents=agent_list,
        bucket=validate_bucket(bucket),
        allow_compute=is_owner,
    )
    return _stock_body(report, symbol, is_owner)


@router.get("/stocks/{ticker}/analysis/technical")
async def stock_analysis_technical(
    request: Request,
    ticker: str,
    refresh: bool = Query(False),
    bucket: str | None = BucketQuery,
):
    """Technical analysis only (single agent). Technical signals are
    stock-wide but the cache is bucket-keyed for consistency with the
    full-analysis route."""
    symbol = _validate_ticker(ticker)
    is_owner = viewer_of(request).is_owner
    report = await get_stock_analysis(
        symbol,
        refresh=refresh,
        agents=["technical"],
        bucket=validate_bucket(bucket),
        allow_compute=is_owner,
    )
    return _stock_body(report, symbol, is_owner)


@router.get("/stocks/{ticker}/analysis/risk")
async def stock_analysis_risk(
    request: Request,
    ticker: str,
    refresh: bool = Query(False),
    bucket: str | None = BucketQuery,
):
    """Per-stock risk analysis only. Bucket scopes the position-sizing
    inputs (current holdings + portfolio value)."""
    symbol = _validate_ticker(ticker)
    is_owner = viewer_of(request).is_owner
    report = await get_stock_analysis(
        symbol,
        refresh=refresh,
        agents=["risk"],
        bucket=validate_bucket(bucket),
        allow_compute=is_owner,
    )
    return _stock_body(report, symbol, is_owner)


@router.get("/portfolio/risk")
async def portfolio_risk(
    request: Request,
    refresh: bool = Query(False, description="Force fresh risk computation"),
    bucket: str | None = BucketQuery,
):
    """Portfolio-wide risk analysis (VaR, concentration, correlation).

    Pass ``?bucket=<name>`` to scope risk to a single strategy bucket.
    Each bucket has its own cache entry. Non-owners only read a saved row,
    without the dollar VaR fields.
    """
    is_owner = viewer_of(request).is_owner
    report = await get_portfolio_risk(
        refresh=refresh, bucket=validate_bucket(bucket), allow_compute=is_owner
    )
    if report is None:
        return {"available": False}
    return {**(report if is_owner else guest_risk(report)), "available": True}
