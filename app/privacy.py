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
from src.sql_clauses import guest_human_message_clause  # noqa: F401  (re-export)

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
    # GET /ideas, /ideas/timeline, /ideas/{id}/context: the Discord author id of the note
    # Also the owner's review and curation notes, thread/message ids and import metadata
    # (rows from iMessage/X imports are removed in SQL; these cover what is left).
    "IdeaOut": _fs("authorId", "reviewNotes", "threadKey", "platformMessageId", "sourceMetadata"),
    # GET /ideas/discord-parsed: the owner's review notes
    "ParsedIdeaReviewItem": _fs("reviewNotes"),
    # GET /quotes, /quotes/{id}: the owner's person link and private notes (personName stays:
    # the speaker of a public video is shown on the quote card)
    "QuoteOut": _fs("personId", "notes", "thesisNote"),
    # GET /stocks/{t}/story: dollar sizes, share counts and the owner's minimum-trade setting
    "StoryTrade": _fs("usd", "quantity"),
    "StoryLot": _fs("quantity"),
    "TradeStory": _fs("minUsd"),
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
    "QuoteOut": _fs("id", "startSeconds", "endSeconds", "stockThesisProfileId"),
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
        "unpricedCount",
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
    "MessagesResponse": _fs("total", "nextCursor"),
    "PipelineStatus": _fs(
        "pending", "ok", "error", "skipped", "noise", "parsedIdeas", "backlogDays"
    ),
    "SentimentSummary": _fs(
        "totalMentions", "bullishPct", "bearishPct", "neutralPct", "mixedPct", "messageCount",
        "bullishCount", "bearishCount", "neutralCount", "mixedCount", "score", "evidenceWeight",
        "halfLifeDays", "change7d", "change30d",
    ),
    "SentimentSide": _fs("score", "evidenceWeight", "ideaCount"),
    "SentimentMover": _fs("points", "ideaCount"),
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
        "mixedMentionPct",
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
    # GET /stocks/{t}/story: split-adjusted per-share prices, returns, dates-as-strings, counts
    "StoryBar": _fs("c", "h", "l"),
    "StoryCheckpoint": _fs("ret", "close"),
    "StoryClaim": _fs("id", "dir", "low", "high", "value"),
    "StoryNote": _fs("refClose", "splitFactor"),
    "StoryLot": _fs("buyPrice"),
    "StoryTrade": _fs("price", "lotReturn", "rangePosition"),
    "TradeStory": _fs("unpricedCount"),
    "RecentTradesResponse": _fs("total"),
    "TradesResponse": _fs("total"),
    "WatchlistItem": _fs("price", "change", "changePercent", "volume"),
    # GET /stocks/{t}/vitals: ratios, percentages and counts computed from market bars only
    "Vitals": _fs("bars", "close", "pctFromHigh52w"),
    "VTrend": _fs("strength", "ageBars"),
    "VSma": _fs("n", "value", "pctAbove"),
    "VAtr": _fs("value", "pct"),
    "VStretch": _fs("atrMultiple"),
    "VRange": _fs("avgPct", "todayPct", "ratio"),
    "VVolume": _fs("relative", "today", "avg", "dollarToday", "dollarAvg", "closeLocation"),
    "VPastYear": _fs("ret", "spyRet", "vsMarket"),
    "VRs": _fs("rating", "score", "rank", "universe"),
    "VGrade": _fs("count", "winRate"),
    "VDotToday": _fs("level"),
    "VPullbacks": _fs(
        "horizonBars", "count", "pending", "winRate", "ciLow", "ciHigh", "baseRate", "baseCount"
    ),
    "VStrike": _fs("barsAgo"),
    "VEarnings": _fs("days"),
}


# Fields on guest-route models typed Any, bare dict or list: the exhaustiveness test cannot
# see inside them, so each is reviewed by hand. A new untyped field fails the test until
# it is added here with a decision.
OPAQUE_REVIEWED: dict[str, frozenset[str]] = {
    # also PRIVATE: import metadata is nulled for non-owners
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
    raw_key = os.getenv("API_SECRET_KEY", "")
    if not raw_key and os.getenv("ENVIRONMENT", "").strip().lower() == "production":
        # An unkeyed hash of a broker id is guessable offline; never serve one in production.
        raise RuntimeError("API_SECRET_KEY must be set in production to derive opaque ids")
    key = raw_key.encode() or b"no-key"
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

# ---------------------------------------------------------------------------
# Cached analysis and risk JSON (no response model): explicit allowlists.
# A key not listed here is dropped for non-owners, so a field added later stays
# hidden until someone allows it. Nested objects each have their own set.
# ---------------------------------------------------------------------------
GUEST_ANALYSIS_KEYS = _fs(
    "ticker",
    "overall_signal",
    "overall_confidence",
    "bull_bear_score",
    "agent_signals",
    "summary",
    "data_sources",
    "computed_at",
    "model_used",
)
# One AnalystSignal. `metrics` is filtered per agent by GUEST_METRICS_KEYS / GUEST_METRICS_NESTED.
GUEST_SIGNAL_KEYS = _fs("agent_id", "signal", "confidence", "reasoning", "metrics")

# Top-level keys of `metrics` a non-owner may see, by agent id (built from what each agent in
# src/analysis writes). An agent id not listed gets empty metrics. A key that holds a dict is
# kept only when it also has an entry in GUEST_METRICS_NESTED; otherwise it is dropped.
GUEST_METRICS_KEYS: dict[str, frozenset[str]] = {
    "technical": _fs(
        "bars_available", "strategies", "rsi_14", "bb_position", "ema_8", "ema_21", "ema_55",
        "adx", "momentum_1m", "hurst_exponent", "macd_histogram", "macd_signal",
    ),
    "fundamental": _fs("profitability", "growth", "financial_health", "valuation"),
    "valuation": _fs(
        "current_price", "weighted_gap_pct", "models_used",
        "owner_earnings", "dcf", "ev_ebitda", "residual_income",
    ),
    "sentiment": _fs("discord_ideas", "discord_sentiment", "news", "credibility"),
    "risk": _fs(
        "annualized_volatility", "volatility_percentile", "max_drawdown",
        "position_size_recommendation_pct", "bars_available",
    ),
}

# Allowed keys of the dict-valued `metrics` entries. A frozenset is a leaf set (scalars and
# lists of scalars only); a dict is a branch: key -> None (scalar) | frozenset | dict.
_SIG = ("signal", "confidence")
GUEST_METRICS_NESTED: dict[str, dict[str, Any]] = {
    "technical": {
        "strategies": {
            "trend": _fs(*_SIG, "ema_8", "ema_21", "ema_55", "adx"),
            "mean_reversion": _fs(*_SIG, "z_score", "rsi_14", "rsi_28", "bb_position"),
            "momentum": _fs(
                *_SIG, "momentum_1m", "momentum_3m", "momentum_6m", "volume_ratio", "momentum_score"
            ),
            "volatility": _fs(*_SIG, "annualized_vol", "vol_regime", "vol_z_score", "atr_ratio"),
            "stat_arb": _fs(*_SIG, "hurst_exponent", "skewness", "kurtosis"),
        },
    },
    "fundamental": {
        "profitability": {
            **dict.fromkeys((*_SIG, "roe", "net_margin", "roa")),
            "scores": _fs("roe", "net_margin", "roa"),
        },
        "growth": _fs(*_SIG, "peg_ratio", "dividend_yield"),
        "financial_health": _fs(*_SIG, "current_ratio", "debt_to_equity", "fcf_to_eps"),
        "valuation": _fs(*_SIG, "pe_ratio", "price_to_book", "price_to_sales"),
    },
    "valuation": {
        "owner_earnings": _fs("model", "owner_earnings", "intrinsic_value", "gap_pct"),
        "dcf": {
            **dict.fromkeys(("model", "wacc", "intrinsic_value", "gap_pct")),
            "scenarios": _fs("bear", "base", "bull"),
        },
        "ev_ebitda": _fs("model", "ebitda", "ev_multiple", "intrinsic_value", "gap_pct"),
        "residual_income": _fs("model", "book_value_ps", "roe", "intrinsic_value", "gap_pct"),
    },
    "sentiment": {
        "discord_ideas": {
            **dict.fromkeys((
                *_SIG, "idea_count", "bullish_count", "bearish_count", "bullish_pct",
                "avg_confidence", "weighted_score",
            )),
            "credibility": _fs("baseline_score", "adjusted_score", "delta"),  # no contributors
        },
        "discord_sentiment": _fs(*_SIG, "message_count", "compound_score"),
        "news": _fs(*_SIG, "article_count", "avg_sentiment"),
        "credibility": _fs("baseline_score", "adjusted_score", "delta"),
    },
}

# Belt and braces: no key containing one of these survives at any depth, whatever the sets say.
_IDENTITY_MARKERS = ("author", "person", "name", "contributor", "user")
# PortfolioRiskReport without var_95_1d and var_95_5d (dollars).
GUEST_RISK_KEYS = _fs(
    "var_95_1d_pct",
    "var_95_5d_pct",
    "concentration_hhi",
    "diversification_ratio",
    "correlation_matrix",
    "top_risk_contributors",
    "sector_exposure",
    "computed_at",
    "data_sources",
)
# One entry of top_risk_contributors.
GUEST_RISK_CONTRIBUTOR_KEYS = _fs("ticker", "weight_pct", "annualized_vol", "contribution_pct")


def _keep(obj: Any, allowed: frozenset[str]) -> dict[str, Any]:
    return {k: v for k, v in obj.items() if k in allowed} if isinstance(obj, dict) else {}


def _clean_sources(sources: Any) -> Any:
    """`Portfolio positions (...)` becomes plain `Portfolio positions` (old rows carried a share count)."""
    if not isinstance(sources, list):
        return sources
    return [
        "Portfolio positions"
        if isinstance(s, str) and s.strip().lower().startswith("portfolio positions")
        else s
        for s in sources
    ]


def _filter_metrics(value: Any, spec: Any) -> Any:
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key, v in value.items():
        if any(m in key.lower() for m in _IDENTITY_MARKERS):
            continue
        if isinstance(spec, frozenset):
            if key in spec and not isinstance(v, dict):
                out[key] = v
        elif key in spec:
            sub = spec[key]
            if sub is None:
                if not isinstance(v, dict):
                    out[key] = v
            elif isinstance(v, dict):
                out[key] = _filter_metrics(v, sub)
    return out


def guest_metrics(agent_id: Any, metrics: Any) -> dict[str, Any]:
    """A signal's `metrics` for a non-owner: per-agent allowlist, empty for an unknown agent."""
    top = GUEST_METRICS_KEYS.get(agent_id) if isinstance(agent_id, str) else None
    if top is None or not isinstance(metrics, dict):
        return {}
    nested = GUEST_METRICS_NESTED.get(agent_id, {})
    spec: dict[str, Any] = {k: nested.get(k) for k in top}
    return _filter_metrics(metrics, spec)


def _guest_signal(sig: Any) -> dict[str, Any]:
    out = _keep(sig, GUEST_SIGNAL_KEYS)
    if "metrics" in out:
        out["metrics"] = guest_metrics(out.get("agent_id"), out["metrics"])
    return out


def guest_analysis(report: dict[str, Any]) -> dict[str, Any]:
    """A cached ConsensusReport as a non-owner may see it."""
    out = _keep(report, GUEST_ANALYSIS_KEYS)
    if "agent_signals" in out:
        signals = out["agent_signals"]
        out["agent_signals"] = (
            [_guest_signal(s) for s in signals] if isinstance(signals, list) else signals
        )
    if "data_sources" in out:
        out["data_sources"] = _clean_sources(out["data_sources"])
    return out


def guest_risk(report: dict[str, Any]) -> dict[str, Any]:
    """A cached PortfolioRiskReport as a non-owner may see it."""
    out = _keep(report, GUEST_RISK_KEYS)
    if "top_risk_contributors" in out:
        rows = out["top_risk_contributors"]
        out["top_risk_contributors"] = (
            [_keep(r, GUEST_RISK_CONTRIBUTOR_KEYS) for r in rows] if isinstance(rows, list) else rows
        )
    if "data_sources" in out:
        out["data_sources"] = _clean_sources(out["data_sources"])
    return out
