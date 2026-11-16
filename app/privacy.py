"""
Privacy: which response fields a non-owner may not see, and how to remove them.

Private = dollar sizes, share counts, balances, account ids and names, broker
description text. Public = per-share price levels, percentages, counts, market
data. `PRIVATE` and `PUBLIC` list every numeric field (and every string field that
can carry a size or an account identity) of every response model a guest may reach,
keyed by the model's class name (`"<module>.<ClassName>"` when two modules share a
class name; `redact` looks up both forms). A test walks the real app and fails when
a numeric field on a guest route is in neither table.

`redact` is the single removal point: private fields become `None`, never 0 or "".
"""

import hashlib
import os
from typing import Any

from fastapi import Request
from pydantic import BaseModel

from app.identity import PENDING_VIEWER, Viewer

# Non-owners only ever see these activity types (everything else is owner-only).
GUEST_ACTIVITY_TYPES = frozenset({"BUY", "SELL", "DIVIDEND", "REI"})


def _fs(*names: str) -> frozenset[str]:
    return frozenset(names)


PRIVATE: dict[str, frozenset[str]] = {
    # GET /portfolio
    "Position": _fs("accountId", "quantity", "equity", "openPnl", "dayChange"),
    "PortfolioSummary": _fs(
        "totalValue",
        "totalEquity",
        "totalCost",
        "unrealizedPL",
        "dayChange",
        "cashBalance",
        "buyingPower",
        "assetBreakdown",
        "cryptoValue",
        "cryptoPnl",
    ),
    "ReconMeta": _fs("cashRaw", "cashForTotal", "totalEquityComputed", "totalCostComputed"),
    # GET /portfolio/movers
    "MoverItem": _fs("dayChange", "quantity", "equity"),
    # GET /activities
    "Activity": _fs("accountId", "amount", "units", "description", "fee", "institution"),
    # GET /orders
    "Order": _fs("totalQuantity"),
    # GET /stocks/{t}
    "StockProfileCurrent": _fs(
        "currentPositionQty", "currentPositionValue", "unrealizedPnl", "avgOrderSize"
    ),
    # GET /stocks/{t}/ohlcv
    "ChartOrder": _fs("quantity"),
    # GET /stocks/{t}/activities
    "StockActivity": _fs("units", "amount", "fee", "description"),
    # GET /stocks/{t}/trades, /trades/recent
    "EnrichedTrade": _fs(
        "units",
        "amount",
        "fee",
        "description",
        "totalShares",
        "marketValue",
        "realizedPnl",
        "unrealizedPnl",
    ),
}

PUBLIC: dict[str, frozenset[str]] = {
    "AuthConfigStatus": _fs("ownerEmailsCount", "appUsersCount"),
    "ActivitiesResponse": _fs("total"),
    "Activity": _fs("price", "fxRate"),
    "IdeaOut": _fs("attributedPersonId"),
    "IdeasListResponse": _fs("total"),
    "ParsedIdeaReviewItem": _fs("confidence", "attributedPersonId"),
    "ParsedIdeasListResponse": _fs("total"),
    "TimelineResponse": _fs("total"),
    "ExecutiveItem": _fs("pay", "yearBorn"),
    "FilingsResponse": _fs("total"),
    "FundamentalsResponse": _fs(
        "marketCap",
        "peRatio",
        "pegRatio",
        "epsActual",
        "revenuePerShare",
        "debtToEquity",
        "currentRatio",
        "returnOnEquity",
        "returnOnAssets",
        "dividendYield",
        "priceToBook",
        "priceToSales",
        "bookValuePerShare",
        "freeCashFlowPerShare",
    ),
    "NewsResponse": _fs("total"),
    "TranscriptItem": _fs("quarter", "year"),
    "Order": _fs("executionPrice", "limitPrice", "stopPrice"),
    "OrdersResponse": _fs("total"),
    "MoverItem": _fs("currentPrice", "previousClose", "dayChangePct", "openPnlPct"),
    "PortfolioSummary": _fs("unrealizedPLPercent", "dayChangePercent", "positionsCount"),
    "Position": _fs(
        "averageBuyPrice",
        "currentPrice",
        "openPnlPercent",
        "dayChangePercent",
        "portfolioDiversity",
        "weekChangePct",
    ),
    "ReconMeta": _fs("priceSourceBreakdown"),
    "ReconPositionMeta": _fs(
        "priceUsed", "databentoPrice", "snaptradePrice", "yfinancePrice", "prevCloseValue"
    ),
    "ReturnSeriesPoint": _fs("returnPct"),
    "ReturnSeriesResponse": _fs("periodReturnPct"),
    "SparklineData": _fs("closes"),
    "ThesisProfile": _fs("conviction"),
    "SearchResponse": _fs("total"),
    "FeedItem": _fs("confidence", "sentimentScore"),
    "FeedLevel": _fs("value", "low", "high"),
    "FeedResponse": _fs("parsedCount", "rawCount", "nextCursor"),
    "MessageItem": _fs("id"),
    "MessagesResponse": _fs("total"),
    "PipelineStatus": _fs(
        "pending", "ok", "error", "skipped", "noise", "parsedIdeas", "backlogDays"
    ),
    "SentimentSummary": _fs("totalMentions", "bullishPct", "bearishPct", "neutralPct"),
    "ChartOrder": _fs("price"),
    "OHLCVBar": _fs("open", "high", "low", "close", "volume"),
    "PriceLevel": _fs("value"),
    "StockActivitiesResponse": _fs("total"),
    "StockActivity": _fs("price"),
    "StockIdea": _fs("id", "confidence"),
    "IdeasResponse": _fs("total"),
    "StockProfileCurrent": _fs(
        "latestClosePrice",
        "previousClosePrice",
        "dailyChangePct",
        "return1wPct",
        "return1mPct",
        "return3mPct",
        "return1yPct",
        "volatility30d",
        "volatility90d",
        "yearHigh",
        "yearLow",
        "avgVolume30d",
        "avgBuyPrice",
        "unrealizedPnlPct",
        "totalOrdersCount",
        "buyOrdersCount",
        "sellOrdersCount",
        "totalMentionCount",
        "mentionCount30d",
        "mentionCount7d",
        "avgSentimentScore",
        "avgSentimentScore30d",
        "avgSentimentScore7d",
        "bullishMentionPct",
        "bearishMentionPct",
        "neutralMentionPct",
        "labelTradeExecutionCount",
        "labelTradePlanCount",
        "labelTechnicalAnalysisCount",
        "labelOptionsCount",
        "labelCatalystNewsCount",
        "marketCap",
    ),
    "EnrichedTrade": _fs(
        "price",
        "currentPrice",
        "avgCost",
        "portfolioPct",
        "realizedPnlPct",
        "unrealizedPnlPct",
    ),
    "RecentTradesResponse": _fs("total"),
    "TradesResponse": _fs("total"),
    "WatchlistItem": _fs("price", "change", "changePercent", "volume"),
}


def viewer_of(request: Request) -> Viewer:
    """The caller `enforce_access` stored on the request; pending when absent."""
    return getattr(request.state, "viewer", None) or PENDING_VIEWER


def opaque_id(value: str | None) -> str | None:
    """A stable, non-reversible stand-in for a broker id."""
    if value is None:
        return None
    digest = hashlib.sha256((os.getenv("API_SECRET_KEY", "") + value).encode()).hexdigest()
    return "x" + digest[:16]


def _private_fields(model: BaseModel) -> frozenset[str]:
    cls = type(model)
    qualified = f"{cls.__module__}.{cls.__name__}"
    return PRIVATE.get(qualified, frozenset()) | PRIVATE.get(cls.__name__, frozenset())


def _scrub(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        private = _private_fields(obj)
        update: dict[str, Any] = {}
        for name in type(obj).model_fields:
            update[name] = None if name in private else _scrub(getattr(obj, name))
        return obj.model_copy(update=update)
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(_scrub(v) for v in obj)
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items()}
    return obj


def redact(obj: Any, viewer: Viewer) -> Any:
    """Return `obj` untouched for an owner, else a copy with every private field None."""
    if viewer.sees_money:
        return obj
    return _scrub(obj)
