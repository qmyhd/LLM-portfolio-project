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
import hmac
import os
from typing import Any

from fastapi import Request
from pydantic import BaseModel

from app.identity import PENDING_VIEWER, Viewer

# Non-owners only ever see these activity types (everything else is owner-only).
GUEST_ACTIVITY_TYPES = frozenset({"BUY", "SELL", "DIVIDEND", "REI"})
# Non-owners only ever see these order actions (BUY_OPEN, SELL_CLOSE, DRIP, ... are option or reinvestment orders).
GUEST_ORDER_ACTIONS = frozenset({"BUY", "SELL"})

# Option-contract description markers. SnapTrade rolls option trades into `activities` with
# the underlying as `symbol`; the description text ("LONG CALL 1.000 units of NVDA @ $123.00
# (OPEN)") is the reliable signal when `option_type` is empty.
OPTION_DESC_MARKERS = (
    "LONG CALL",
    "SHORT CALL",
    "LONG PUT",
    "SHORT PUT",
    "(OPEN)",
    "(CLOSE)",
)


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
    "Activity": _fs("price", "fxRate", "tradePct"),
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
    "Order": _fs("executionPrice", "limitPrice", "stopPrice", "tradePct"),
    "OrdersResponse": _fs("total"),
    "MoverItem": _fs("currentPrice", "previousClose", "dayChangePct", "openPnlPct", "weightPct"),
    "PortfolioSummary": _fs(
        "unrealizedPLPercent",
        "dayChangePercent",
        "positionsCount",
        "assetBreakdownPct",
        "cryptoWeightPct",
        "cryptoPnlPct",
        "cashWeightPct",
    ),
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
    "StockActivity": _fs("price", "tradePct"),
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
        "held",
        "positionWeightPct",
    ),
    "EnrichedTrade": _fs(
        "price",
        "currentPrice",
        "avgCost",
        "portfolioPct",
        "realizedPnlPct",
        "unrealizedPnlPct",
        "tradePct",
    ),
    "RecentTradesResponse": _fs("total"),
    "TradesResponse": _fs("total"),
    "WatchlistItem": _fs("price", "change", "changePercent", "volume"),
}


# Fields on guest-route models typed Any, bare dict or list: the exhaustiveness test cannot
# see inside them, so each is reviewed by hand. A new untyped field fails the test until
# it is added here with a decision.
OPAQUE_REVIEWED: dict[str, frozenset[str]] = {
    # no keys in live data (inventory 2c); passed through
    "IdeaOut": _fs("sourceMetadata"),
    "ThesisProfile": _fs(
        "catalysts",  # free-text catalyst entries, no numeric sizes; passed through
        "risks",  # free-text risk entries, no numeric sizes; passed through
        "levels",  # entry/target/stop price levels, public; passed through
        "trackRecord",  # contains currentQty (share count); cleared in Task 6
    ),
}


def guest_activity_filter(alias: str = "a") -> str:
    """SQL condition (no leading AND) a non-owner's `activities` query must carry.

    Only the allowed types, compared case-insensitively, and no option trades. The
    condition goes in the WHERE of the count query and the page query alike, so `total`,
    `limit` and `offset` never show that hidden rows exist.
    """
    types = ", ".join(f"'{t}'" for t in sorted(GUEST_ACTIVITY_TYPES))
    return f"(UPPER({alias}.activity_type) IN ({types}) AND COALESCE({alias}.option_type, '') = '')"


def guest_order_filter(alias: str = "o") -> str:
    """SQL condition (no leading AND) a non-owner's `orders` query must carry.

    Only BUY and SELL, and no option orders (some option orders carry BUY_OPEN or
    SELL_CLOSE with no `option_ticker`, so both tests are needed).
    """
    actions = ", ".join(f"'{a}'" for a in sorted(GUEST_ORDER_ACTIONS))
    return f"(UPPER({alias}.action) IN ({actions}) AND {alias}.option_ticker IS NULL)"


def guest_option_desc_filter(alias: str = "a") -> tuple[str, dict[str, str]]:
    """SQL condition (no leading AND) and bound params excluding option-style descriptions."""
    parts: list[str] = []
    params: dict[str, str] = {}
    for i, marker in enumerate(OPTION_DESC_MARKERS):
        parts.append(f"UPPER(COALESCE({alias}.description, '')) NOT LIKE :optdesc_{i}")
        params[f"optdesc_{i}"] = f"%{marker}%"
    return "(" + " AND ".join(parts) + ")", params


def guest_activity_clause(alias: str = "a") -> tuple[str, dict[str, str]]:
    """The full non-owner `activities` condition (with leading AND) and its bound params.

    Allowed types, no `option_type`, and no option-style description text.
    """
    desc, params = guest_option_desc_filter(alias)
    return f"AND {guest_activity_filter(alias)} AND {desc}", params


def trade_pct(size: float | None, total: float | None, activity_type: str | None = None) -> float | None:
    """A row's dollar size as a percentage of the positions total, rounded to 2 places.

    None when the size or the total is missing or zero, and always None for dividends and
    reinvestments (a dividend against the portfolio is the account's yield, not a trade size).
    """
    kind = (activity_type or "").upper()
    if kind == "DRIP" or "DIV" in kind or "REI" in kind:
        return None
    if not size or not total:
        return None
    return round(abs(size) / total * 100, 2)


def opaque_ids(items: list[Any], field: str, viewer: Viewer) -> list[Any]:
    """Replace the broker id in `field` of each model with `opaque_id` for non-owners."""
    if viewer.sees_money:
        return items
    return [i.model_copy(update={field: opaque_id(getattr(i, field))}) for i in items]


def viewer_of(request: Request) -> Viewer:
    """The caller `enforce_access` stored on the request; pending when absent."""
    return getattr(request.state, "viewer", None) or PENDING_VIEWER


def opaque_id(value: str | None) -> str | None:
    """A stable, non-reversible stand-in for a broker id."""
    if value is None:
        return None
    key = os.getenv("API_SECRET_KEY", "").encode() or b"no-key"
    return "x" + hmac.new(key, value.encode(), hashlib.sha256).hexdigest()[:16]


def _private_fields(model: BaseModel) -> frozenset[str]:
    found: frozenset[str] = frozenset()
    for cls in type(model).__mro__:  # a subclass under a new name inherits its parents' fields
        found |= PRIVATE.get(f"{cls.__module__}.{cls.__name__}", frozenset())
        found |= PRIVATE.get(cls.__name__, frozenset())
    return found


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