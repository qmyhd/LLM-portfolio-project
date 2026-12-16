"""
Stocks API routes.

Endpoints:
- GET /stocks/{ticker} - Get stock profile with current data
- GET /stocks/{ticker}/ideas - Get trading ideas for a stock
- GET /stocks/{ticker}/ohlcv - Get OHLCV chart data

Response models match frontend TypeScript interfaces in types/api.ts.
"""

import logging
import math
import re
from datetime import date, datetime, timedelta
from functools import partial
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.portfolio_total import (
    UNPRICED,
    equity_by_symbol,
    fetch_price_inputs,
    needs_total,
    pick_price,
    positions_total_value,
    positions_where,
)
from app.paging import known_total
from app.privacy import (
    guest_activity_clause,
    guest_human_message_clause,
    guest_order_filter,
    opaque_ids,
    redact,
    trade_pct,
    viewer_of,
)
from src.bucket import BucketQuery, bucket_filter_sql, validate_bucket
from app.price_round import round_price
from src.db import execute_sql, row_to_dict
from src.sql_clauses import sentiment_source_clause
from src.market_data_service import (
    _CRYPTO_SYMBOLS,
    get_company_info,
    get_realtime_quotes_batch,
    yahoo_stale_since,
)
from src.price_service import (
    get_latest_close,
    get_latest_closes_batch,
    get_ohlcv,
    get_previous_close,
)
from src.return_metrics import get_return_metrics_batch

logger = logging.getLogger(__name__)
router = APIRouter()

# Longest GET /stocks/{ticker} waits for Yahoo about a ticker it has never been asked for. The
# page loads this once and does not poll, so it is worth a moment; after that the last good
# answer is served at once.
YAHOO_WAIT = 1.0
_RETURN_FIELDS = ("return1w", "return1m", "return3m")


# ---------------------------------------------------------------------------
# Safe float helpers
# ---------------------------------------------------------------------------
def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        f = float(value)
        return default if math.isnan(f) or math.isinf(f) else f
    except (ValueError, TypeError):
        return default


def _safe_float_optional(value: Any) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)
        return None if math.isnan(f) or math.isinf(f) else f
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Ticker validation helper
# ---------------------------------------------------------------------------
_TICKER_RE = re.compile(r"^[A-Z0-9]{1,10}([.\-][A-Z0-9]{1,5})?$")


def _validate_ticker(raw: str) -> str:
    """Normalise and validate a ticker symbol. Raises 400 on invalid input."""
    symbol = raw.strip().upper()
    if not _TICKER_RE.match(symbol):
        raise HTTPException(status_code=400, detail=f"Invalid ticker: {raw}")
    return symbol


# ---------------------------------------------------------------------------
# Stock profile models  (matches api.ts StockProfileCurrent)
# ---------------------------------------------------------------------------
class StockProfileCurrent(BaseModel):
    """Current stock profile with price data.

    Matches frontend ``types/api.ts`` StockProfileCurrent.
    Fields not yet computed are returned as ``null``.
    """

    ticker: str
    lastUpdated: str | None = None

    # Price metrics (from ohlcv_daily)
    latestClosePrice: float | None = None
    previousClosePrice: float | None = None
    dailyChangePct: float | None = None
    return1wPct: float | None = None
    return1mPct: float | None = None
    return3mPct: float | None = None
    return1yPct: float | None = None
    volatility30d: float | None = None
    volatility90d: float | None = None
    yearHigh: float | None = None
    yearLow: float | None = None
    avgVolume30d: int | None = None

    # Position metrics. With no price from any source the value stands in at cost and the P/L is null.
    currentPositionQty: float | None = None
    currentPositionValue: float | None = None
    avgBuyPrice: float | None = None
    unrealizedPnl: float | None = None
    unrealizedPnlPct: float | None = None
    totalOrdersCount: int = 0
    buyOrdersCount: int = 0
    sellOrdersCount: int = 0
    avgOrderSize: float | None = None
    # Whole-portfolio view, sent to every role: held across all accounts (no bucket filter)
    # and that ticker's share of the positions total, in percent.
    held: bool = False
    positionWeightPct: float | None = None
    firstTradeDate: str | None = None
    lastTradeDate: str | None = None

    # Sentiment metrics
    totalMentionCount: int = 0
    mentionCount30d: int = 0
    mentionCount7d: int = 0
    avgSentimentScore: float | None = None       # all-time avg of discord_messages.sentiment_score
    avgSentimentScore30d: float | None = None
    avgSentimentScore7d: float | None = None
    bullishMentionPct: float | None = None
    bearishMentionPct: float | None = None
    neutralMentionPct: float | None = None
    mixedMentionPct: float | None = None  # new in addition to the three above; all four sum to 100
    firstMentionedAt: str | None = None
    lastMentionedAt: str | None = None

    # Label counts
    labelTradeExecutionCount: int = 0
    labelTradePlanCount: int = 0
    labelTechnicalAnalysisCount: int = 0
    labelOptionsCount: int = 0
    labelCatalystNewsCount: int = 0

    # Company metadata (from yfinance)
    companyName: str | None = None
    sector: str | None = None
    industry: str | None = None
    marketCap: int | None = None


# ---------------------------------------------------------------------------
# Trading idea models  (matches api.ts StockIdea / PriceLevel)
# ---------------------------------------------------------------------------
class PriceLevel(BaseModel):
    """Price level from parsed idea (matches api.ts PriceLevel)."""

    kind: str  # entry, target, stop, support, resistance
    value: float | None = None
    qualifier: str | None = None


class StockIdea(BaseModel):
    """Trading idea from Discord messages (matches api.ts StockIdea)."""

    id: str  # discord_parsed_ideas.id is a uuid
    messageId: str
    primarySymbol: str
    symbols: list[str] = Field(default_factory=list)
    direction: str  # bullish, bearish, neutral, mixed
    action: str | None = None
    confidence: float
    labels: list[str]  # TradingLabel enum values
    levels: list[PriceLevel] = Field(default_factory=list)
    ideaText: str
    ideaSummary: str | None = None
    author: str
    sourceChannel: str
    sourceCreatedAt: str  # ISO timestamp
    parsedAt: str  # ISO timestamp


class IdeasResponse(BaseModel):
    """Ideas list response (matches api.ts IdeasResponse)."""

    ticker: str
    ideas: list[StockIdea]
    total: int


class IdeaContextMessage(BaseModel):
    """Single Discord message in context window."""

    messageId: str
    content: str
    author: str
    sentAt: str
    channel: str
    isParent: bool = False


class StockIdeaContextResponse(BaseModel):
    """Context window around a Discord message."""

    messageId: str
    contextMessages: list[IdeaContextMessage] = []


# ---------------------------------------------------------------------------
# OHLCV models  (matches api.ts OHLCVBar / ChartOrder / OHLCVSeries)
# ---------------------------------------------------------------------------
class OHLCVBar(BaseModel):
    """Single OHLCV bar (matches api.ts OHLCVBar)."""

    date: str  # YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float
    volume: int


class ChartOrder(BaseModel):
    """Order for chart overlay (matches api.ts ChartOrder)."""

    date: str
    action: str  # BUY or SELL
    price: float
    quantity: float | None


class OHLCVSeries(BaseModel):
    """OHLCV time series data (matches api.ts OHLCVSeries)."""

    ticker: str
    period: str
    data: list[OHLCVBar]
    orders: list[ChartOrder]


# ---------------------------------------------------------------------------
# Stock activity models  (matches api.ts StockActivity)
# ---------------------------------------------------------------------------
class StockActivity(BaseModel):
    """Activity record for a specific stock."""

    id: str
    activityType: str | None = None
    tradeDate: str | None = None
    price: float | None = None
    units: float | None = None
    amount: float | None = 0.0
    fee: float | None = 0.0
    description: str | None = None
    tradePct: float | None = None


class StockActivitiesResponse(BaseModel):
    """Activities for a specific stock."""

    ticker: str
    activities: list[StockActivity]
    total: int


def _position_rows(symbol: str, bucket: str | None = None) -> list[dict[str, Any]]:
    """The ticker's holding in each account, the rows `GET /portfolio` would price."""
    where, params = positions_where(bucket)
    rows = execute_sql(
        f"""
        SELECT p.symbol, p.quantity, p.average_buy_price as average_cost,
               p.price as snaptrade_price
        FROM positions p
        WHERE {where} AND UPPER(p.symbol) = :sym
        """,
        params={**params, "sym": symbol},
        fetch_results=True,
    )
    return [
        {**(dict(r._mapping) if hasattr(r, "_mapping") else dict(r)), "symbol": symbol} for r in rows or []
    ]


def _price_inputs(symbol: str) -> tuple[dict, dict]:
    """(stored closes, Yahoo quotes) for the ticker. A coin only ever gets its coin quote, and
    Yahoo is never waited for."""
    prices_map, _, yf_quotes = fetch_price_inputs(
        [symbol],
        latest_closes=get_latest_closes_batch,
        previous_closes=None,
        realtime_quotes=partial(get_realtime_quotes_batch, wait=0),
    )
    return prices_map, yf_quotes


def _position_metrics(symbol: str, rows: list[dict[str, Any]]) -> dict[str, float | None]:
    """quantity, average cost, value and P/L of a holding, priced and merged as `GET /portfolio` does.

    An account no source has a price for is valued at cost and left out of the P/L, which is
    None when that is all of them.
    """
    if not rows:
        return dict.fromkeys(("quantity", "avg_cost", "value", "pnl", "pnl_pct"))
    prices_map, yf_quotes = _price_inputs(symbol)
    quote = yf_quotes.get(symbol)
    quantity = cost = value = priced_cost = priced_value = 0.0
    priced = False
    for r in rows:
        qty, avg = float(r["quantity"] or 0), float(r["average_cost"] or 0)
        price, source = pick_price(
            symbol, avg, float(r.get("snaptrade_price") or 0), prices_map.get(symbol), quote["price"] if quote else None
        )
        quantity += qty
        cost += qty * avg
        value += qty * price
        if source != UNPRICED:
            priced = True
            priced_cost += qty * avg
            priced_value += qty * price
    pnl = priced_value - priced_cost
    return {
        "quantity": quantity,
        "avg_cost": cost / quantity if quantity else 0.0,
        "value": round(value, 2),
        "pnl": round(pnl, 2) if priced else None,
        "pnl_pct": round(pnl / priced_cost * 100, 2) if priced and priced_cost else None,
    }


def _position_weight(symbol: str, rows: list[dict[str, Any]] | None = None) -> tuple[bool, float | None]:
    """(held, weight in percent) for a ticker across all accounts, no bucket filter.

    Same position rows, price cascade and total as `GET /portfolio`, so the weight equals
    that route's `portfolioDiversity` for the ticker. Weight is None when not held or when
    the total is 0 (or cannot be computed). Pass `rows` when `_position_rows(symbol)` is
    already at hand.
    """
    position_rows = _position_rows(symbol) if rows is None else rows
    if not position_rows:
        return False, None
    try:
        equity = round(sum(equity_by_symbol(position_rows, *_price_inputs(symbol)).values()), 2)
        total = positions_total_value(None)
    except Exception:
        logger.warning("Could not compute the position weight for %s", symbol, exc_info=True)
        return True, None
    return True, (round(equity / total * 100, 2) if total else None)


@router.get("/{ticker}", response_model=StockProfileCurrent)
def get_stock_profile(
    request: Request,
    ticker: str = Path(..., description="Stock ticker symbol"),
    bucket: str | None = BucketQuery,
):
    """
    Get stock hub profile with price, position, sentiment and label metrics.

    Returns the rich ``StockProfileCurrent`` shape expected by the frontend
    stock hub page. Fields that cannot be computed yet are returned as null.

    Pass ``?bucket=<name>`` to scope position metrics and order counts to
    a single strategy bucket. Sentiment, mention counts, label counts, and
    company metadata are stock-wide and unaffected by the bucket filter.
    """
    symbol = _validate_ticker(ticker)
    bucket = validate_bucket(bucket)
    bucket_clause, bucket_params = bucket_filter_sql(bucket, alias="acc")
    viewer = viewer_of(request)
    # Non-owners count only what they may see as orders: stock BUY and SELL, no options.
    order_guest_clause = "" if viewer.sees_money else f"AND {guest_order_filter('o')}"

    try:
        # ---- 1. Current / previous close -----------------------------------
        current_price = get_latest_close(symbol)
        previous_close = get_previous_close(symbol)

        # If absolutely no data exists, 404
        if current_price is None:
            # Check if symbol exists at all
            sym_row = execute_sql(
                "SELECT 1 FROM symbols WHERE UPPER(ticker) = :s LIMIT 1",
                params={"s": symbol},
                fetch_results=True,
            )
            if not sym_row:
                raise HTTPException(
                    status_code=404, detail=f"Symbol {symbol} not found"
                )

        # Start Yahoo now; the answers are collected after the queries below.
        get_company_info(symbol, wait=0)
        get_return_metrics_batch([symbol], need=_RETURN_FIELDS, wait=0)

        latest = current_price or 0.0
        prev = previous_close or latest
        daily_chg_pct = round(((latest - prev) / prev) * 100, 2) if prev else None
        # Guard: cap at 300% — treat as data error (same as portfolio endpoint)
        if daily_chg_pct is not None and abs(daily_chg_pct) > 300:
            logger.warning(
                f"⚠️ {symbol}: daily_chg_pct={daily_chg_pct:.1f}% exceeds 300%% cap, nulling"
            )
            daily_chg_pct = None

        # ---- 2. 52-week high/low & avg volume (30d) from ohlcv_daily -------
        # Databento ohlcv_daily is equity-only; skip for crypto symbols
        if symbol in _CRYPTO_SYMBOLS:
            stats_dict = {}
        else:
            stats = execute_sql(
                """
                SELECT
                    MAX(high)  AS year_high,
                    MIN(low)   AS year_low,
                    AVG(volume) FILTER (WHERE date >= CURRENT_DATE - 30)  AS avg_vol_30d
                FROM ohlcv_daily
                WHERE symbol = :s AND date >= CURRENT_DATE - 365
                """,
                params={"s": symbol},
                fetch_results=True,
            )
            stats_dict = (
                dict(stats[0]._mapping)  # type: ignore[arg-type]
                if stats and hasattr(stats[0], "_mapping")
                else {}
            )

        # ---- 3. Position metrics -------------------------------------------
        # Aggregate across all accounts (or across bucket-scoped accounts) so
        # quantity and average cost reflect the whole position, not a single
        # account row. The weight below always covers all accounts.
        all_rows = _position_rows(symbol)
        position = _position_metrics(symbol, _position_rows(symbol, bucket) if bucket else all_rows)

        # ---- 4. Order counts -----------------------------------------------
        ord_stats = execute_sql(
            f"""
            SELECT
                COUNT(*)                                  AS total,
                COUNT(*) FILTER (WHERE UPPER(o.action)='BUY')  AS buys,
                COUNT(*) FILTER (WHERE UPPER(o.action)='SELL') AS sells,
                AVG(o.filled_quantity)                        AS avg_size,
                MIN(o.time_executed)                         AS first_trade,
                MAX(o.time_executed)                         AS last_trade
            FROM orders o
            LEFT JOIN accounts acc ON acc.id = o.account_id
            WHERE UPPER(o.symbol) = :s
              AND UPPER(o.status) IN ('EXECUTED', 'FILLED')
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {order_guest_clause}
              {bucket_clause}
            """,
            params={"s": symbol, **bucket_params},
            fetch_results=True,
        )
        od = (
            dict(ord_stats[0]._mapping)  # type: ignore[arg-type]
            if ord_stats and hasattr(ord_stats[0], "_mapping")
            else {}
        )

        # ---- 5. Sentiment / mention metrics --------------------------------
        # Same ideas as /sentiment/summary: no bots, slash commands, parser noise or
        # market-sims, and only ideas whose message has a post time, for every viewer.
        # Buckets are bullish / bearish / mixed / neutral (any other direction reads as
        # neutral) and sum to 100. Non-owners also get human-written messages only. The
        # all-time counts here are not windowed; the summary's are (30d by default).
        sent_guest = (
            "" if viewer.sees_money else f"\n              AND {guest_human_message_clause('dm')}"
        )
        sent = execute_sql(
            f"""
            SELECT
                COUNT(*)                                                  AS total_mentions,
                COUNT(*) FILTER (WHERE dm."timestamp"::timestamptz >= NOW() - INTERVAL '30 days') AS m30d,
                COUNT(*) FILTER (WHERE dm."timestamp"::timestamptz >= NOW() - INTERVAL '7 days')  AS m7d,
                COUNT(*) FILTER (WHERE dpi.direction = 'bullish')         AS bull,
                COUNT(*) FILTER (WHERE dpi.direction = 'bearish')         AS bear,
                COUNT(*) FILTER (WHERE dpi.direction = 'mixed')           AS mixed,
                COUNT(*) FILTER (
                    WHERE COALESCE(dpi.direction, 'neutral') NOT IN ('bullish', 'bearish', 'mixed')
                )                                                         AS neut,
                AVG(dm.sentiment_score)                                   AS sent_all,
                AVG(dm.sentiment_score) FILTER (WHERE dm."timestamp"::timestamptz >= NOW() - INTERVAL '30 days') AS sent_30d,
                AVG(dm.sentiment_score) FILTER (WHERE dm."timestamp"::timestamptz >= NOW() - INTERVAL '7 days')  AS sent_7d,
                MIN(dm."timestamp"::timestamptz) AS first_at,
                MAX(dm."timestamp"::timestamptz) AS last_at
            FROM discord_parsed_ideas dpi
            LEFT JOIN discord_messages dm ON dpi.message_id::text = dm.message_id
            WHERE UPPER(dpi.primary_symbol) = :s
              AND {sentiment_source_clause("dm", "dpi")}
              AND dm."timestamp"::timestamptz IS NOT NULL{sent_guest}
            """,
            params={"s": symbol},
            fetch_results=True,
        )
        sd = (
            dict(sent[0]._mapping)  # type: ignore[arg-type]
            if sent and hasattr(sent[0], "_mapping")
            else {}
        )
        total_ment = int(sd.get("total_mentions") or 0)

        def _pct(n: int) -> float | None:
            return round(n / total_ment * 100, 1) if total_ment else None

        # ---- 6. Label counts -----------------------------------------------
        if viewer.sees_money:
            label_from = "discord_parsed_ideas\n            WHERE UPPER(primary_symbol) = :s"
        else:
            label_from = (
                "discord_parsed_ideas dpi\n"
                "            LEFT JOIN discord_messages dm ON dpi.message_id::text = dm.message_id\n"
                "            WHERE UPPER(dpi.primary_symbol) = :s\n"
                f"              AND {guest_human_message_clause('dm')}"
            )
        label_counts = execute_sql(
            f"""
            SELECT
                COUNT(*) FILTER (WHERE 'TRADE_EXECUTION'     = ANY(labels)) AS exec,
                COUNT(*) FILTER (WHERE 'TRADE_PLAN'           = ANY(labels)) AS plan,
                COUNT(*) FILTER (WHERE 'TECHNICAL_ANALYSIS'   = ANY(labels)) AS ta,
                COUNT(*) FILTER (WHERE 'OPTIONS'              = ANY(labels)) AS opt,
                COUNT(*) FILTER (WHERE 'CATALYST_NEWS'        = ANY(labels)) AS cat
            FROM {label_from}
            """,
            params={"s": symbol},
            fetch_results=True,
        )
        lc = (
            dict(label_counts[0]._mapping)  # type: ignore[arg-type]
            if label_counts and hasattr(label_counts[0], "_mapping")
            else {}
        )

        now_str = datetime.utcnow().isoformat() + "Z"

        held, position_weight_pct = _position_weight(symbol, all_rows)

        # ---- 7. Return metrics (stored bars, then Yahoo) + company info (Yahoo) --------
        returns = get_return_metrics_batch([symbol], need=_RETURN_FIELDS, wait=YAHOO_WAIT).get(symbol, {})
        company = get_company_info(symbol, wait=YAHOO_WAIT) or {}
        stale_since = yahoo_stale_since(symbol)
        if stale_since:  # part of the profile is an older Yahoo answer: say how old
            now_str = stale_since.replace(tzinfo=None).isoformat() + "Z"

        profile = StockProfileCurrent(
            ticker=symbol,
            lastUpdated=now_str,
            latestClosePrice=round_price(latest) if latest else None,
            previousClosePrice=round_price(prev) if prev else None,
            dailyChangePct=daily_chg_pct,
            # Return metrics
            return1wPct=returns.get("return1w"),
            return1mPct=returns.get("return1m"),
            return3mPct=returns.get("return3m"),
            return1yPct=returns.get("return1y"),
            volatility30d=returns.get("volatility30d"),
            volatility90d=returns.get("volatility90d"),
            yearHigh=(
                float(stats_dict["year_high"]) if stats_dict.get("year_high") else None
            ),
            yearLow=(
                float(stats_dict["year_low"]) if stats_dict.get("year_low") else None
            ),
            avgVolume30d=(
                int(stats_dict["avg_vol_30d"])
                if stats_dict.get("avg_vol_30d")
                else None
            ),
            # Position
            currentPositionQty=position["quantity"],
            currentPositionValue=position["value"],
            avgBuyPrice=round_price(position["avg_cost"]) if position["avg_cost"] else None,
            unrealizedPnl=position["pnl"],
            unrealizedPnlPct=position["pnl_pct"],
            # Orders
            totalOrdersCount=int(od.get("total") or 0),
            buyOrdersCount=int(od.get("buys") or 0),
            sellOrdersCount=int(od.get("sells") or 0),
            avgOrderSize=(
                round(float(od["avg_size"]), 2) if od.get("avg_size") else None
            ),
            held=held,
            positionWeightPct=position_weight_pct,
            firstTradeDate=str(od["first_trade"]) if od.get("first_trade") else None,
            lastTradeDate=str(od["last_trade"]) if od.get("last_trade") else None,
            # Sentiment
            totalMentionCount=total_ment,
            mentionCount30d=int(sd.get("m30d") or 0),
            mentionCount7d=int(sd.get("m7d") or 0),
            avgSentimentScore=(
                round(float(sd["sent_all"]), 4) if sd.get("sent_all") is not None else None
            ),
            avgSentimentScore30d=(
                round(float(sd["sent_30d"]), 4) if sd.get("sent_30d") is not None else None
            ),
            avgSentimentScore7d=(
                round(float(sd["sent_7d"]), 4) if sd.get("sent_7d") is not None else None
            ),
            bullishMentionPct=_pct(int(sd.get("bull") or 0)),
            bearishMentionPct=_pct(int(sd.get("bear") or 0)),
            neutralMentionPct=_pct(int(sd.get("neut") or 0)),
            mixedMentionPct=_pct(int(sd.get("mixed") or 0)),
            firstMentionedAt=str(sd["first_at"]) if sd.get("first_at") else None,
            lastMentionedAt=str(sd["last_at"]) if sd.get("last_at") else None,
            # Labels
            labelTradeExecutionCount=int(lc.get("exec") or 0),
            labelTradePlanCount=int(lc.get("plan") or 0),
            labelTechnicalAnalysisCount=int(lc.get("ta") or 0),
            labelOptionsCount=int(lc.get("opt") or 0),
            labelCatalystNewsCount=int(lc.get("cat") or 0),
            # Company metadata from yfinance
            companyName=company.get("name"),
            sector=company.get("sector") or None,
            industry=company.get("industry") or None,
            marketCap=company.get("marketCap") or None,
        )
        return redact(profile, viewer)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching stock profile for {symbol}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch stock profile") from e


@router.get("/{ticker}/ideas", response_model=IdeasResponse)
def get_stock_ideas(
    request: Request,
    ticker: str = Path(..., description="Stock ticker symbol"),
    direction: str | None = Query(
        None, description="Filter by direction (bullish, bearish, neutral)"
    ),
    limit: int = Query(50, ge=1, le=100, description="Number of ideas to return"),
):
    """
    Get trading ideas for a stock from Discord parsed messages.

    Returns the ``IdeasResponse`` shape matching frontend ``types/api.ts``.
    """
    symbol = _validate_ticker(ticker)
    viewer = viewer_of(request)

    try:
        # Build query — search both primary_symbol and symbols[] array
        conditions = ["(UPPER(dpi.primary_symbol) = :symbol OR :symbol = ANY(dpi.symbols))"]
        if not viewer.sees_money:
            # Non-owners see only ideas parsed from human-written messages (no bot fills).
            conditions.append(guest_human_message_clause("dm"))
        params: dict = {"symbol": symbol, "limit": limit}

        if direction:
            conditions.append("dpi.direction = :direction")
            params["direction"] = direction.lower()

        where_clause = " AND ".join(conditions)

        query = f"""
            SELECT
                dpi.id,
                dpi.message_id,
                dpi.primary_symbol,
                dpi.symbols,
                dpi.direction,
                dpi.labels,
                dpi.confidence,
                dpi.levels,
                dpi.idea_text,
                dpi.idea_summary,
                dpi.parsed_at,
                dm.author,
                dm."timestamp"::timestamptz AS created_at,
                dm.channel
            FROM discord_parsed_ideas dpi
            LEFT JOIN discord_messages dm ON dpi.message_id::text = dm.message_id
            WHERE {where_clause}
            ORDER BY dm."timestamp"::timestamptz DESC NULLS LAST
            LIMIT :limit
        """

        ideas_data = execute_sql(query, params=params, fetch_results=True)

        ideas = []
        skipped = 0
        for row in ideas_data or []:
            try:
                row_dict = row_to_dict(row)

                # Build levels list (matches api.ts PriceLevel[])
                levels: list[PriceLevel] = []
                for lvl in row_dict.get("levels") or []:
                    if isinstance(lvl, dict):
                        levels.append(
                            PriceLevel(
                                kind=lvl.get("kind") or "entry",
                                value=(
                                    float(v)
                                    if (
                                        v := lvl.get("value")
                                        or lvl.get("price")
                                        or lvl.get("high")
                                    )
                                    else None
                                ),
                                qualifier=lvl.get("qualifier") or lvl.get("label"),
                            )
                        )

                # primary_symbol is nullable: the row can match through symbols[] alone.
                primary = row_dict.get("primary_symbol") or symbol
                symbols = list(row_dict.get("symbols") or []) or [primary]

                ideas.append(
                    StockIdea(
                        id=str(row_dict["id"]),
                        messageId=str(row_dict["message_id"]),
                        primarySymbol=primary,
                        symbols=symbols,
                        direction=row_dict.get("direction") or "neutral",
                        action=None,
                        confidence=float(row_dict.get("confidence") or 0.5),
                        labels=row_dict.get("labels") or [],
                        levels=levels,
                        ideaText=row_dict.get("idea_text") or "",
                        ideaSummary=row_dict.get("idea_summary"),
                        author=row_dict.get("author") or "",
                        sourceChannel=row_dict.get("channel") or "",
                        sourceCreatedAt=(
                            str(row_dict["created_at"])
                            if row_dict.get("created_at")
                            else ""
                        ),
                        parsedAt=(
                            str(row_dict["parsed_at"]) if row_dict.get("parsed_at") else ""
                        ),
                    )
                )
            except Exception:
                skipped += 1
        if skipped:
            logger.warning(f"Skipped {skipped} unparseable idea row(s) for {symbol}", exc_info=True)

        # Total (may be more than returned due to limit); counted only when the page is full
        count_join = (
            ""
            if viewer.sees_money
            else "\n            LEFT JOIN discord_messages dm ON dpi.message_id::text = dm.message_id"
        )
        count_guest = (
            "" if viewer.sees_money else f"\n            AND {guest_human_message_clause('dm')}"
        )
        count_q = f"""
            SELECT COUNT(*) as cnt FROM discord_parsed_ideas dpi{count_join}
            WHERE (UPPER(dpi.primary_symbol) = :symbol OR :symbol = ANY(dpi.symbols)){count_guest}
        """
        if direction:
            count_q += " AND dpi.direction = :direction"
        total = known_total(0, len(ideas_data or []), limit)
        if total is None:
            count_rows = execute_sql(count_q, params=params, fetch_results=True)
            total = int(row_to_dict(count_rows[0])["cnt"]) if count_rows else len(ideas)

        return IdeasResponse(
            ticker=symbol,
            ideas=ideas,
            total=total,
        )

    except HTTPException:
        raise
    except Exception as e:
        # A real failure must not look like "no ideas".
        logger.error(f"Error fetching ideas for {symbol}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch ideas") from e


@router.get("/{ticker}/ideas/{message_id}/context", response_model=StockIdeaContextResponse)
def get_stock_idea_context(
    request: Request,
    ticker: str = Path(..., description="Stock ticker symbol"),
    message_id: str = Path(..., description="Discord message snowflake ID"),
    context_window: int = Query(5, ge=1, le=20, description="Messages before/after parent"),
):
    """
    Get surrounding Discord context for a parsed idea.

    Uses the Discord message_id (snowflake string) — NOT the discord_parsed_ideas UUID.
    Returns ±context_window messages from the same channel, with the parent flagged isParent=True.
    """
    _validate_ticker(ticker)  # validate + normalize ticker (consistent with all sibling endpoints)

    viewer = viewer_of(request)
    # Non-owners get a bot-written message exactly as if it did not exist, and never see
    # bot messages among the surrounding ones.
    if viewer.sees_money:
        dm_alias, parent_guest, ctx_guest = "", "", ""
    else:
        human = guest_human_message_clause("dm")
        dm_alias, parent_guest, ctx_guest = " dm", f" AND {human}", f"\n           AND {human}"

    # 1. Fetch the parent message
    msg_rows = execute_sql(
        "SELECT message_id, content, author, timestamp, channel "
        f"FROM discord_messages{dm_alias} WHERE message_id = :msg_id{parent_guest}",
        params={"msg_id": message_id},
        fetch_results=True,
    )
    if not msg_rows and not viewer.sees_money:
        raise HTTPException(status_code=404, detail="Message not found")
    if not msg_rows:
        # Message not found — return empty context rather than 404
        return StockIdeaContextResponse(messageId=message_id, contextMessages=[])

    mr = dict(msg_rows[0]._mapping)

    # 2. Fetch surrounding messages from same channel
    # Filter out bot responses and commands for cleaner context
    # timestamp is stored as text (ISO 8601) — text comparison works correctly for ISO strings
    bot_filter = (
        " AND LOWER(author) NOT IN ('qbot')"
        " AND content NOT LIKE '!%'"
        " AND content NOT LIKE '/%'"
        " AND LENGTH(COALESCE(content, '')) >= 5"
    )
    ctx_rows = execute_sql(
        f"""
        (SELECT message_id, content, author, timestamp, channel
         FROM discord_messages{dm_alias}
         WHERE channel = :channel AND timestamp <= :ts
           {bot_filter}{ctx_guest}
         ORDER BY timestamp DESC
         LIMIT :before)
        UNION ALL
        (SELECT message_id, content, author, timestamp, channel
         FROM discord_messages{dm_alias}
         WHERE channel = :channel AND timestamp > :ts
           {bot_filter}{ctx_guest}
         ORDER BY timestamp ASC
         LIMIT :after)
        ORDER BY timestamp ASC
        """,
        params={
            "channel": mr["channel"],
            "ts": mr["timestamp"],
            "before": context_window + 1,  # +1 to include parent itself
            "after": context_window,
        },
        fetch_results=True,
    )

    context_msgs: list[IdeaContextMessage] = []
    for cr in (ctx_rows or []):
        cd = dict(cr._mapping)
        context_msgs.append(IdeaContextMessage(
            messageId=cd["message_id"],
            content=cd["content"],
            author=cd["author"],
            sentAt=str(cd["timestamp"]),
            channel=cd["channel"],
            isParent=cd["message_id"] == message_id,
        ))

    # Ensure the parent message is always included even if it was filtered
    parent_ids = {cm.messageId for cm in context_msgs}
    if message_id not in parent_ids:
        context_msgs.append(IdeaContextMessage(
            messageId=mr["message_id"],
            content=mr["content"],
            author=mr["author"],
            sentAt=str(mr["timestamp"]),
            channel=mr["channel"],
            isParent=True,
        ))
        context_msgs.sort(key=lambda cm: cm.sentAt)

    return StockIdeaContextResponse(messageId=message_id, contextMessages=context_msgs)


@router.get("/{ticker}/ohlcv", response_model=OHLCVSeries)
def get_stock_ohlcv(
    request: Request,
    ticker: str = Path(..., description="Stock ticker symbol"),
    period: str = Query(
        "1M",
        description="Time period: 1W, 2W, 1M, 3M, 6M, 1Y, 2Y, YTD, MAX",
    ),
    bucket: str | None = BucketQuery,
):
    """
    Get OHLCV chart data for a stock.

    Returns deterministic, date-ascending bars suitable for TradingView /
    lightweight-charts. Bars always sorted oldest → newest.

    Pass ``?bucket=<name>`` to restrict trade-marker overlays to a single
    strategy bucket. The price bars themselves are stock-wide.

    Response shape matches frontend ``types/api.ts`` ``OHLCVSeries``.
    """
    symbol = _validate_ticker(ticker)
    bucket = validate_bucket(bucket)
    bucket_clause, bucket_params = bucket_filter_sql(bucket, alias="acc")
    viewer = viewer_of(request)
    # Non-owners see stock BUY/SELL markers only, in SQL so option orders never leave the database.
    order_guest_clause = "" if viewer.sees_money else f"AND {guest_order_filter('o')}"

    # Validate period
    today = date.today()
    period_upper = period.strip().upper()

    period_days = {
        "1W": 7,
        "2W": 14,
        "1M": 30,
        "3M": 90,
        "6M": 180,
        "1Y": 365,
        "2Y": 730,
        "YTD": (today - date(today.year, 1, 1)).days or 1,
        "MAX": 365 * 10,  # ~10 years
    }

    days = period_days.get(period_upper)
    if days is None:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid period '{period}'. Use: {', '.join(period_days.keys())}",
        )

    start_date = today - timedelta(days=days)

    try:
        # get_ohlcv expects date objects, returns mplfinance-compatible DataFrame
        ohlcv_df = get_ohlcv(symbol, start_date, today)

        bars: list[OHLCVBar] = []
        if ohlcv_df is not None and not ohlcv_df.empty:
            for idx, row in ohlcv_df.iterrows():
                # Index is DatetimeIndex from price_service
                bar_date = str(idx.date()) if hasattr(idx, "date") else str(idx)
                bars.append(
                    OHLCVBar(
                        date=bar_date[:10],  # Ensure YYYY-MM-DD
                        open=round_price(row.get("Open", row.get("open", 0))),
                        high=round_price(row.get("High", row.get("high", 0))),
                        low=round_price(row.get("Low", row.get("low", 0))),
                        close=round_price(row.get("Close", row.get("close", 0))),
                        volume=int(row.get("Volume", row.get("volume", 0))),
                    )
                )

        # Guarantee ascending date order
        bars.sort(key=lambda b: b.date)

        # Get orders for chart overlay (bucket-filtered when requested).
        orders_data = execute_sql(
            f"""
            SELECT
                DATE(o.time_executed) as date,
                o.action as side,
                o.execution_price as price,
                o.filled_quantity as quantity
            FROM orders o
            LEFT JOIN accounts acc ON acc.id = o.account_id
            WHERE UPPER(o.symbol) = :symbol
              AND o.time_executed >= :start_date
              AND UPPER(o.status) IN ('EXECUTED', 'FILLED')
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {order_guest_clause}
              {bucket_clause}
            ORDER BY o.time_executed
            """,
            params={"symbol": symbol, "start_date": start_date.isoformat(), **bucket_params},
            fetch_results=True,
        )

        orders: list[ChartOrder] = []
        for row in orders_data or []:
            row_dict = dict(row._mapping) if hasattr(row, "_mapping") else dict(row)  # type: ignore[arg-type]
            orders.append(
                ChartOrder(
                    date=str(row_dict["date"]),
                    action=(row_dict["side"] or "BUY").upper(),
                    price=(
                        round_price(row_dict["price"]) if row_dict["price"] else 0
                    ),
                    quantity=(
                        round(float(row_dict["quantity"]), 4)
                        if row_dict["quantity"]
                        else 0
                    ),
                )
            )

        payload = OHLCVSeries(
            ticker=symbol,
            period=period_upper,
            data=bars,
            orders=orders,
        )

        # JSONResponse bypasses response_model, so redact here: marker sizes are private.
        # The body depends on who asks: the owner's copy may sit in the browser cache for
        # five minutes, a non-owner's is never stored.
        return JSONResponse(
            content=redact(payload, viewer).model_dump(),
            headers={"Cache-Control": "private, max-age=300" if viewer.sees_money else "no-store"},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching OHLCV for {symbol}: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to fetch OHLCV for {symbol}"
        ) from e


@router.get("/{ticker}/activities", response_model=StockActivitiesResponse)
def get_stock_activities(
    request: Request,
    ticker: str = Path(..., description="Stock ticker symbol"),
    limit: int = Query(50, ge=1, le=200, description="Number of activities"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
    bucket: str | None = BucketQuery,
):
    """Get trade and dividend activity history for a specific stock.

    Pass ``?bucket=<name>`` to restrict to a single strategy bucket.
    """
    clean = _validate_ticker(ticker)
    bucket = validate_bucket(bucket)
    bucket_clause, bucket_params = bucket_filter_sql(bucket, alias="acc")
    viewer = viewer_of(request)
    # Non-owners: allowed types and no options, in SQL so total/offset stay consistent.
    guest_clause, guest_params = ("", {}) if viewer.sees_money else guest_activity_clause("a")

    try:
        count_q = f"""
            SELECT COUNT(*) as cnt
            FROM activities a
            LEFT JOIN accounts acc ON acc.id = a.account_id
            WHERE UPPER(a.symbol) = UPPER(:ticker)
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {guest_clause}
              {bucket_clause}
        """
        query = f"""
            SELECT a.id, a.activity_type, a.trade_date, a.price, a.units, a.amount, a.fee, a.description
            FROM activities a
            LEFT JOIN accounts acc ON acc.id = a.account_id
            WHERE UPPER(a.symbol) = UPPER(:ticker)
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {guest_clause}
              {bucket_clause}
            ORDER BY a.trade_date DESC, a.created_at DESC
            LIMIT :limit OFFSET :offset
        """
        rows = execute_sql(
            query,
            params={
                "ticker": clean,
                "limit": limit,
                "offset": offset,
                **bucket_params,
                **guest_params,
            },
            fetch_results=True,
        ) or []
        total = known_total(offset, len(rows), limit)
        if total is None:
            count_rows = execute_sql(
                count_q, params={"ticker": clean, **bucket_params, **guest_params}, fetch_results=True
            )
            total = int(row_to_dict(count_rows[0])["cnt"]) if count_rows else 0

        total_value = 0.0
        if needs_total(
            [
                (_safe_float_optional((d := dict(r._mapping) if hasattr(r, "_mapping") else dict(r)).get("amount")), d.get("activity_type"))
                for r in rows
            ]
        ):
            try:
                total_value = positions_total_value(bucket)
            except Exception:
                logger.warning("Could not compute the positions total for tradePct", exc_info=True)

        activities = []
        for r in rows:
            row = dict(r._mapping) if hasattr(r, "_mapping") else dict(r)
            activities.append(
                StockActivity(
                    id=str(row.get("id", "")),
                    activityType=row.get("activity_type"),
                    tradeDate=str(row["trade_date"]) if row.get("trade_date") else None,
                    price=_safe_float_optional(row.get("price")),
                    units=_safe_float_optional(row.get("units")),
                    amount=_safe_float(row.get("amount")),
                    fee=_safe_float(row.get("fee")),
                    description=row.get("description"),
                    tradePct=trade_pct(
                        _safe_float_optional(row.get("amount")), total_value, row.get("activity_type")
                    ),
                )
            )

        return redact(
            StockActivitiesResponse(
                ticker=clean, activities=opaque_ids(activities, "id", viewer), total=total
            ),
            viewer,
        )

    except Exception as e:
        logger.error(f"Error fetching activities for {clean}: {e}", exc_info=True)
        return redact(StockActivitiesResponse(ticker=clean, activities=[], total=0), viewer)
