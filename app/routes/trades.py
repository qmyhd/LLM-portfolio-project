"""
Trades API routes.

Endpoints:
- GET /stocks/{ticker}/trades - Per-stock trade history merging orders + activities with P/L enrichment
- GET /trades/recent - Dashboard recent trades across all stocks

Merges data from both the `activities` and `orders` tables, deduplicating
rows that appear in both (preferring activities because they contain fee data).
Enriches each trade with current position metrics for P/L calculation.
"""

import logging
import math
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Path, Query, Request
from pydantic import BaseModel, Field

from app.portfolio_total import needs_total, positions_total_value
from app.privacy import (
    guest_activity_clause,
    guest_order_filter,
    OPTION_DESC_MARKERS,
    opaque_ids,
    redact,
    trade_pct,
    viewer_of,
)
from app.price_round import round_price
from src.bucket import BucketQuery, bucket_filter_sql, validate_bucket
from src.db import execute_sql
from src.market_data_service import _CRYPTO_SYMBOLS
from src.trade_story.prices import ET, adjust_factor, load_splits_by_symbol
from src.yahoo_history import Split

logger = logging.getLogger(__name__)
router = APIRouter()


# ---------------------------------------------------------------------------
# Safe float helpers
# ---------------------------------------------------------------------------
def _safe_float(value: Any, default: float = 0.0) -> float:
    """Convert value to float, returning default if None or NaN."""
    if value is None:
        return default
    try:
        f = float(value)
        return default if math.isnan(f) or math.isinf(f) else f
    except (ValueError, TypeError):
        return default


def _safe_float_optional(value: Any) -> float | None:
    """Convert value to float, returning None if None, NaN, or invalid."""
    if value is None:
        return None
    try:
        f = float(value)
        return None if math.isnan(f) or math.isinf(f) else f
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------
class EnrichedTrade(BaseModel):
    """Single trade record merged from activities + orders with P/L enrichment."""

    id: str
    symbol: str
    type: str  # BUY, SELL, DIVIDEND, etc. (maps from DB side/action)
    price: float | None = None
    units: float | None = None
    amount: float | None = 0.0
    fee: float | None = 0.0
    tradeDate: str | None = None  # ISO timestamp
    source: str  # "activity" or "order"
    description: str | None = None

    # Position enrichment
    currentPrice: float | None = None
    avgCost: float | None = None
    totalShares: float | None = None
    marketValue: float | None = None
    portfolioPct: float | None = None

    # P/L enrichment
    realizedPnl: float | None = None  # For SELL: (salePrice - avgCost) * units
    realizedPnlPct: float | None = None  # For SELL: percentage gain/loss
    unrealizedPnl: float | None = None  # For BUY: (currentPrice - avgCost) * units
    unrealizedPnlPct: float | None = None  # For BUY: percentage gain/loss

    # Trade size as a percentage of the positions total (sent to every role)
    tradePct: float | None = None


class TradesResponse(BaseModel):
    """Response for per-stock trade history."""

    ticker: str
    trades: list[EnrichedTrade] = Field(default_factory=list)
    total: int = 0


class RecentTradesResponse(BaseModel):
    """Response for dashboard recent trades across all stocks."""

    trades: list[EnrichedTrade] = Field(default_factory=list)
    total: int = 0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _row_to_dict(row: Any) -> dict:
    """Convert a SQLAlchemy row to a dictionary."""
    if hasattr(row, "_mapping"):
        return dict(row._mapping)
    return dict(row)


def _round_minute(dt_str: str | None) -> str | None:
    """Round a datetime string to the nearest minute for dedup matching."""
    if not dt_str:
        return None
    try:
        # Handle various timestamp formats
        raw = str(dt_str).replace("T", " ").split("+")[0].split(".")[0]
        # Return truncated to minute precision: "YYYY-MM-DD HH:MM"
        return raw[:16]
    except Exception:
        return None


def _dedup_key(
    symbol: str,
    executed_at: str | None,
    side: str | None,
    units: Any,
    amount: float,
    account_id: Any = None,
) -> str:
    """Generate a deduplication key.

    Activities store fee-inclusive net amounts while orders store gross
    (price * filled_quantity), so amount-based dedup misses real duplicates
    that differ by a few cents. Units match exactly across both sources, so
    use them when present. Falls back to amount for non-share rows
    (DIVIDEND/FEE/etc.). Side is included to prevent collisions between a
    DIVIDEND and a BUY at the same minute/notional. The account is included so
    the same trade made in two accounts stays two trades.
    """
    minute = _round_minute(executed_at) or "none"
    side_key = (side or "").upper() or "?"
    units_f = _safe_float_optional(units)
    if units_f is not None and units_f != 0:
        qty_key = f"u:{abs(round(units_f, 4))}"
    else:
        qty_key = f"a:{round(amount, 2)}"
    return f"{symbol.upper()}|{minute}|{side_key}|{qty_key}|{account_id or ''}"


def _build_position_map(rows: list) -> dict[str, dict]:
    """
    Build aggregated position data per symbol across accounts.

    Returns: {symbol: {quantity, avg_cost, current_price, market_value}}
    Weighted average cost is computed when symbol is held in multiple accounts, over the
    shares whose cost is known: an account with no cost on record is not a cost of $0.
    """
    symbol_data: dict[str, dict] = {}

    for row in rows:
        rd = _row_to_dict(row)
        sym = rd["symbol"]
        qty = _safe_float(rd.get("quantity"))
        avg_cost = _safe_float_optional(rd.get("average_buy_price"))
        costed = qty if avg_cost is not None else 0.0
        cost = qty * avg_cost if avg_cost is not None else 0.0
        current_price = _safe_float(rd.get("current_price") or rd.get("price"))

        if sym not in symbol_data:
            symbol_data[sym] = {
                "quantity": qty,
                "costed_quantity": costed,
                "total_cost_basis": cost,
                "current_price": current_price,
            }
        else:
            existing = symbol_data[sym]
            existing["quantity"] += qty
            existing["costed_quantity"] += costed
            existing["total_cost_basis"] += cost
            # Use latest non-zero current_price
            if current_price > 0:
                existing["current_price"] = current_price

    # Compute weighted avg cost and market value
    result: dict[str, dict] = {}
    for sym, data in symbol_data.items():
        qty = data["quantity"]
        avg_cost = (data["total_cost_basis"] / data["costed_quantity"]) if data["costed_quantity"] > 0 else 0.0
        cp = data["current_price"]
        result[sym] = {
            "quantity": qty,
            "avg_cost": avg_cost,  # unrounded: P/L is derived from it; rounded when sent
            "current_price": cp,
            "market_value": round(qty * cp, 2),
        }

    return result


def _compute_total_portfolio_value(position_map: dict[str, dict]) -> float:
    """Sum market values across all symbols."""
    return sum(p["market_value"] for p in position_map.values())


def _trade_sort_key(t: dict) -> str:
    """Sort key for chronological ordering. None/missing sort last."""
    return str(t.get("executed_at") or "")


# Option-contract description markers. SnapTrade rolls option trades into
# the same activities table as shares with `symbol = <underlying>` and
# `activity_type IN ('BUY', 'SELL')`; the only reliable signal that a row
# is an option (not 1 share of stock) is the description text, which
# looks like:
#   "2024-05-17 00:00:00 LONG CALL 1.000 units of NVDA @ $123.00 (OPEN)"
# Without this filter, every option contract gets credited to the
# underlying's running stock basis as 1 share at the contract premium,
# tanking qty_held and producing nonsensical realized P/L.
_OPTION_DESC_MARKERS = OPTION_DESC_MARKERS


def _is_option_row(trade: dict) -> bool:
    """True when an activity row looks like an option contract (not stock).

    Used to keep option trades out of the per-symbol stock basis walk. Orders have no
    description; theirs is the option columns.
    """
    if trade.get("option_ticker") or trade.get("option_type"):
        return True
    desc = (trade.get("description") or "").upper()
    if not desc:
        return False
    return any(marker in desc for marker in _OPTION_DESC_MARKERS)


def _drop_option_rows(rows: list[dict], viewer: Any) -> list[dict]:
    """Second layer for non-owners: drop rows whose description text marks an option contract."""
    if viewer.sees_money:
        return rows
    return [r for r in rows if not _is_option_row(r)]


def _safe_positions_total(bucket: str | None) -> float:
    """The positions total for `tradePct`; 0.0 (so `tradePct` is None) when it can't be computed."""
    try:
        return positions_total_value(bucket)
    except Exception:
        logger.warning("Could not compute the positions total for tradePct", exc_info=True)
        return 0.0


def _page_total(bucket: str | None, page: list[dict]) -> float:
    """The positions total, fetched only when a row on the page needs it."""
    if not needs_total([(_safe_float_optional(t.get("amount")), t.get("side")) for t in page]):
        return 0.0
    return _safe_positions_total(bucket)


def _load_splits(symbols: set[str]) -> dict[str, list[Split]]:
    """{symbol: splits} for stocks; {} when they can't be read (the ratio guard still applies)."""
    stocks = sorted(s for s in symbols if s and s not in _CRYPTO_SYMBOLS)
    try:
        return load_splits_by_symbol(stocks)
    except Exception:
        logger.warning("Could not load splits for trade P/L", exc_info=True)
        return {}


def _trade_day(value: Any) -> date | None:
    """The New York date of a fill. A timestamp of exactly midnight UTC is a bare trade date
    (converting it would move a split-day trade to the day before)."""
    if not isinstance(value, datetime):
        if isinstance(value, date):
            return value
        try:
            value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is None:
        return value.date()
    utc = value.astimezone(UTC)
    if (utc.hour, utc.minute, utc.second) == (0, 0, 0):
        return utc.date()
    return value.astimezone(ET).date()


# A sale with more than this share of its stock missing from the recorded purchases has no known basis.
_UNKNOWN_SHARE = 0.01


def _compute_historical_basis(
    trades: list[dict], splits: dict[str, list[Split]] | None = None
) -> None:
    """Annotate each trade in-place by walking BUY/SELL trades oldest first, separately for each
    symbol and account (a sale uses the cost of the account it was made in).

    Average cost: a BUY adds its cost and shares; a SELL takes shares out at the average cost
    just before it, so the rest keep the same average. The walk runs on today's share count
    (`splits`); what it writes is on the share count of the trade itself, like its own price:

        - `split_factor`: today's price scale / the trade's (0.1 before a 10-for-1 split)
        - `basis_at_trade`: average cost per share after a BUY, before a SELL
        - `opened_at`: when the holding this trade belongs to was opened from zero
        - `basis_unknown`: True for a SELL whose cost can't be known, because over 1% of the
          shares were never recorded as bought, or it has no purchase before it but one after
          (so today's average cost describes different shares)

    Options, and rows without units, are skipped. A BUY without a price can't be counted; a
    SELL without one still takes its shares out.
    """
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for t in trades:
        sym = (t.get("symbol") or "").upper()
        if sym:
            groups[(sym, str(t.get("account_id") or ""))].append(t)

    for (sym, _account), group in groups.items():
        group.sort(key=_trade_sort_key)
        sym_splits = (splits or {}).get(sym, [])
        held = cost = 0.0
        opened_at = None
        no_basis: list[dict] = []  # sells so far with no purchase before them
        for t in group:
            side = (t.get("side") or "").upper()
            day = _trade_day(t.get("executed_at")) if sym_splits else None
            factor = adjust_factor(sym_splits, day) if day else 1.0
            t["split_factor"] = factor
            units = _safe_float_optional(t.get("units"))
            price = _safe_float_optional(t.get("price"))
            if not units or side not in ("BUY", "SELL") or _is_option_row(t):
                continue
            units = abs(units) / factor
            if side == "BUY":
                if price is None:
                    continue
                for s in no_basis:
                    s["basis_unknown"] = True
                no_basis = []
                if held == 0:
                    opened_at = t.get("executed_at")
                held += units
                cost += units * price * factor
                t["basis_at_trade"] = cost / held / factor
                t["opened_at"] = opened_at
                continue
            if held == 0:
                t["basis_at_trade"] = None
                no_basis.append(t)
                continue
            t["basis_at_trade"] = cost / held / factor
            t["opened_at"] = opened_at
            if units - held > _UNKNOWN_SHARE * units:
                t["basis_unknown"] = True
            left = held - units
            if left <= held * 1e-6:  # flat, allowing for rounding
                held = cost = 0.0
            else:
                cost *= left / held
                held = left


def _enrich_trade(
    trade: dict,
    position_map: dict[str, dict],
    total_portfolio_value: float,
    trade_total: float | None = None,
) -> EnrichedTrade:
    """Enrich a raw trade dict with position + P/L data.

    P/L uses the **historical** basis from `_compute_historical_basis` when
    available (weighted-avg cost at the moment of the trade), falling back
    to the current positions-table avg_cost only if the historical walk
    didn't annotate this trade (no prior buys for the symbol).
    """
    symbol = trade["symbol"]
    pos = position_map.get(symbol.upper(), {})

    current_price = _safe_float_optional(pos.get("current_price")) if pos else None
    avg_cost = _safe_float_optional(pos.get("avg_cost")) if pos else None
    total_shares = _safe_float_optional(pos.get("quantity")) if pos else None
    market_value = _safe_float_optional(pos.get("market_value")) if pos else None

    portfolio_pct = None
    if market_value and total_portfolio_value > 0:
        portfolio_pct = round(market_value / total_portfolio_value * 100, 2)

    # P/L calculation — prefer historical basis (basis_at_trade) over the
    # current avg_cost. Current avg_cost is only meaningful for trades on
    # actively held positions; historical basis is correct for everything.
    realized_pnl = None
    realized_pnl_pct = None
    unrealized_pnl = None
    unrealized_pnl_pct = None
    side = (trade.get("side") or "").upper()
    trade_price = _safe_float_optional(trade.get("price"))
    trade_units = _safe_float_optional(trade.get("units"))
    historical_basis = _safe_float_optional(trade.get("basis_at_trade"))
    is_option = _is_option_row(trade)
    # Today's price and average cost, on the share count of the day of the trade.
    factor = trade.get("split_factor") or 1.0
    then_price = current_price / factor if current_price is not None else None
    then_avg_cost = avg_cost / factor if avg_cost is not None else None
    if side == "SELL" and trade.get("basis_unknown"):
        historical_basis = then_avg_cost = None

    if side == "SELL" and trade_price is not None and trade_units is not None and not is_option:
        # Pick the basis. Prefer the historical walk; fall back to the positions table's
        # current average cost. The ratio check stays for splits missing from `stock_splits`:
        # rather than publish a phantom +900% or -90%, omit it.
        basis = historical_basis if (historical_basis is not None and historical_basis > 0) else None
        if basis is None and then_avg_cost is not None and then_avg_cost > 0:
            basis = then_avg_cost
        if basis is not None and basis > 0:
            ratio = trade_price / basis
            if 0.1 <= ratio <= 10:
                realized_pnl = round((trade_price - basis) * abs(trade_units), 2)
                realized_pnl_pct = round((trade_price - basis) / basis * 100, 2)
    elif side == "BUY" and trade_units is not None and then_price and not is_option:
        # For BUY, "unrealized P/L on this lot" uses the trade's own price
        # as the cost basis (this lot was bought at this price). Note this
        # assumes the lot is still held — fully-or-partially-sold lots
        # would need per-lot FIFO tracking to be precise, which we don't
        # do. Treating each BUY's unrealized P/L as "as if still held" is
        # informative but not strictly accurate when followed by SELLs.
        lot_basis = trade_price
        if lot_basis is not None and lot_basis > 0:
            unrealized_pnl = round((then_price - lot_basis) * abs(trade_units), 2)
            unrealized_pnl_pct = round((then_price - lot_basis) / lot_basis * 100, 2)

    return EnrichedTrade(
        id=trade["id"],
        symbol=symbol,
        type=side or trade.get("side", "UNKNOWN"),
        price=_safe_float_optional(trade.get("price")),
        units=_safe_float_optional(trade.get("units")),
        amount=_safe_float(trade.get("amount")),
        fee=_safe_float(trade.get("fee")),
        tradeDate=str(trade["executed_at"]) if trade.get("executed_at") else None,
        source=trade.get("source", "unknown"),
        description=trade.get("description"),
        currentPrice=round_price(current_price) if current_price and not is_option else None,
        # On option rows, the underlying's avg_cost is misleading — omit.
        avgCost=(
            None
            if is_option
            else (
                round_price(historical_basis)
                if historical_basis is not None
                else (round_price(then_avg_cost) if then_avg_cost else None)
            )
        ),
        totalShares=round(total_shares, 4) if total_shares and not is_option else None,
        marketValue=round(market_value, 2) if market_value else None,
        portfolioPct=portfolio_pct,
        realizedPnl=realized_pnl,
        realizedPnlPct=realized_pnl_pct,
        unrealizedPnl=unrealized_pnl,
        unrealizedPnlPct=unrealized_pnl_pct,
        tradePct=trade_pct(_safe_float_optional(trade.get("amount")), trade_total, side),
    )


def _merge_and_dedup(
    activities: list[dict],
    orders: list[dict],
) -> list[dict]:
    """
    Merge activities + orders, dropping each order that an activity already reports.

    The activity is kept (it has the fee). Every activity is its own trade, so two equal
    purchases in the same minute stay two, and one activity cancels one order. An order also
    counts as reported when its fills in that minute are separate activities adding up to it.
    """

    def key(t: dict) -> str:
        return _dedup_key(
            t["symbol"], t.get("executed_at"), t.get("side"), t.get("units"),
            t.get("amount", 0), t.get("account_id"),
        )

    def slot(t: dict) -> tuple:
        return (
            t["symbol"].upper(), _round_minute(t.get("executed_at")),
            (t.get("side") or "").upper(), str(t.get("account_id") or ""),
        )

    unmatched = Counter(key(a) for a in activities)
    fills: dict[tuple, float] = defaultdict(float)  # units of activities not matched yet
    for a in activities:
        fills[slot(a)] += abs(_safe_float(a.get("units")))

    rest = []
    for o in orders:
        if unmatched[key(o)] > 0:
            unmatched[key(o)] -= 1
            fills[slot(o)] -= abs(_safe_float(o.get("units")))
        else:
            rest.append(o)

    merged = list(activities)
    for o in rest:
        units = abs(_safe_float(o.get("units")))
        if units and math.isclose(fills[slot(o)], units, rel_tol=1e-4):
            fills[slot(o)] = 0.0
        else:
            merged.append(o)

    # Sort by executed_at descending (most recent first)
    merged.sort(
        key=lambda t: t.get("executed_at") or "",
        reverse=True,
    )
    return merged


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/stocks/{ticker}/trades", response_model=TradesResponse)
def get_stock_trades(
    request: Request,
    ticker: str = Path(..., description="Stock ticker symbol"),
    limit: int = Query(50, ge=1, le=200, description="Number of trades to return"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
    bucket: str | None = BucketQuery,
):
    """
    Get per-stock trade history merging orders + activities with P/L enrichment.

    Merges from both `activities` and `orders` tables, deduplicates rows
    that appear in both (preferring activities for fee data), and enriches
    each trade with current position metrics and P/L calculations.

    Pass ``?bucket=<name>`` to restrict to a single strategy bucket.
    """
    symbol = ticker.strip().upper()
    bucket = validate_bucket(bucket)
    bucket_clause, bucket_params = bucket_filter_sql(bucket, alias="acc")
    viewer = viewer_of(request)
    # Non-owners: allowed types and no options, in SQL so total/offset stay consistent.
    guest_act, guest_params = ("", {}) if viewer.sees_money else guest_activity_clause("a")
    guest_ord = "" if viewer.sees_money else f"AND {guest_order_filter('o')}"
    # Historical-basis computation needs the *full* per-symbol trade history,
    # not just the paginated window. 5000 is a generous ceiling for any
    # realistic retail trader; if anyone has more than that on a single
    # symbol the oldest trades will get an approximate basis.
    HISTORICAL_FETCH_LIMIT = 5000

    try:
        # 1. Fetch activities for this symbol (exclude deleted accounts)
        activities_rows = execute_sql(
            f"""
            SELECT
                a.id,
                a.symbol,
                UPPER(a.activity_type) AS side,
                a.price,
                a.units,
                COALESCE(a.amount, 0) AS amount,
                COALESCE(a.fee, 0) AS fee,
                a.trade_date AS executed_at,
                a.description,
                a.account_id,
                a.option_type
            FROM activities a
            JOIN accounts acc ON acc.id = a.account_id
            WHERE UPPER(a.symbol) = :symbol
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {guest_act}
              {bucket_clause}
            ORDER BY a.trade_date DESC
            LIMIT :fetch_limit
            """,
            params={
                "symbol": symbol,
                "fetch_limit": HISTORICAL_FETCH_LIMIT,
                **bucket_params,
                **guest_params,
            },
            fetch_results=True,
        ) or []

        activities = []
        for row in activities_rows:
            rd = _row_to_dict(row)
            rd["source"] = "activity"
            activities.append(rd)

        # 2. Fetch orders for this symbol (exclude deleted accounts)
        orders_rows = execute_sql(
            f"""
            SELECT
                o.brokerage_order_id AS id,
                o.symbol,
                UPPER(o.action) AS side,
                o.execution_price AS price,
                o.filled_quantity AS units,
                COALESCE(o.execution_price * o.filled_quantity, 0) AS amount,
                0 AS fee,
                o.time_executed AS executed_at,
                NULL AS description,
                o.account_id,
                o.option_ticker
            FROM orders o
            JOIN accounts acc ON acc.id = o.account_id
            WHERE UPPER(o.symbol) = :symbol
              AND o.status IN ('EXECUTED', 'FILLED')
              AND o.time_executed IS NOT NULL
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {guest_ord}
              {bucket_clause}
            ORDER BY o.time_executed DESC
            LIMIT :fetch_limit
            """,
            params={"symbol": symbol, "fetch_limit": HISTORICAL_FETCH_LIMIT, **bucket_params},
            fetch_results=True,
        ) or []

        orders = []
        for row in orders_rows:
            rd = _row_to_dict(row)
            rd["source"] = "order"
            orders.append(rd)

        # 3. Merge and deduplicate (non-owners: description-text option check as a second layer)
        merged = _merge_and_dedup(
            _drop_option_rows(activities, viewer), _drop_option_rows(orders, viewer)
        )
        total = len(merged)

        # 3b. Compute historical (weighted-avg-at-time) cost basis for each
        #     trade by walking the full chronologically-ordered history
        #     once. Annotates each trade with `basis_at_trade` which the
        #     enrichment step uses to compute meaningful realized P/L on
        #     closed-out and sold-then-rebought positions.
        _compute_historical_basis(merged, _load_splits({symbol}))

        # 4. Apply pagination (merged is sorted newest-first by _merge_and_dedup)
        page = merged[offset: offset + limit]

        # 5. Fetch position data for enrichment (bucket-scoped if requested)
        position_rows = execute_sql(
            f"""
            SELECT p.symbol, p.quantity, p.average_buy_price,
                   COALESCE(p.current_price, p.price) AS current_price
            FROM positions p
            JOIN accounts acc ON acc.id = p.account_id
            WHERE UPPER(p.symbol) = :symbol
              AND p.quantity > 0
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {bucket_clause}
            """,
            params={"symbol": symbol, **bucket_params},
            fetch_results=True,
        ) or []

        position_map = _build_position_map(position_rows)

        # Get total portfolio value for portfolioPct — also bucket-scoped so
        # the percentage stays meaningful in a bucket-filtered view.
        all_positions = execute_sql(
            f"""
            SELECT p.symbol, p.quantity, p.average_buy_price,
                   COALESCE(p.current_price, p.price) AS current_price
            FROM positions p
            JOIN accounts acc ON acc.id = p.account_id
            WHERE p.quantity > 0
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {bucket_clause}
            """,
            params=bucket_params if bucket_params else None,
            fetch_results=True,
        ) or []

        all_position_map = _build_position_map(all_positions)
        total_portfolio_value = _compute_total_portfolio_value(all_position_map)

        # 6. Enrich trades
        trade_total = _page_total(bucket, page)
        enriched = [
            _enrich_trade(t, position_map, total_portfolio_value, trade_total)
            for t in page
        ]

        return redact(
            TradesResponse(
                ticker=symbol, trades=opaque_ids(enriched, "id", viewer), total=total
            ),
            viewer,
        )

    except Exception as e:
        logger.error(f"Error fetching trades for {symbol}: {e}", exc_info=True)
        return redact(TradesResponse(ticker=symbol, trades=[], total=0), viewer)


@router.get("/trades/recent", response_model=RecentTradesResponse)
def get_recent_trades(
    request: Request,
    limit: int = Query(20, ge=1, le=100, description="Number of recent trades"),
    days: int = Query(30, ge=1, le=365, description="Lookback window in days"),
    types: str | None = Query(
        None,
        description=(
            "Comma-separated activity types to include, e.g. 'BUY,SELL' "
            "(default), 'BUY,SELL,DIVIDEND,FEE,SPLIT', or 'all' for every "
            "activity type. Orders are always BUY/SELL by definition; this "
            "filter primarily affects which activities rows surface."
        ),
    ),
    bucket: str | None = BucketQuery,
):
    """
    Get recent trades across all stocks for the dashboard / activity feed.

    Merges activities + orders from the lookback window, deduplicates,
    and enriches with position data. Pass ``?bucket=<name>`` to scope
    the feed to a single strategy bucket. Pass ``?types=all`` to include
    dividends, fees, splits etc. — useful for the dedicated Activity page.
    """
    viewer = viewer_of(request)
    try:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        bucket = validate_bucket(bucket)
        bucket_clause, bucket_params = bucket_filter_sql(bucket, alias="acc")
        # Non-owners: allowed types and no options, in SQL so total stays consistent. A
        # request for a hidden type (or types=all) just returns the allowed rows that match.
        guest_act, guest_params = ("", {}) if viewer.sees_money else guest_activity_clause("a")
        guest_ord = "" if viewer.sees_money else f"AND {guest_order_filter('o')}"

        # Parse the types filter. 'all' or empty list (after splitting) means
        # no activity_type restriction. Default to BUY,SELL for back-compat
        # with the dashboard widget.
        if types is None:
            type_filter_sql = " AND UPPER(a.activity_type) IN ('BUY', 'SELL')"
            type_params: dict[str, str] = {}
            order_type_filter_sql = " AND UPPER(o.action) IN ('BUY', 'SELL')"
        elif types.strip().lower() == "all":
            # No filter on activity_type — everything goes through. Orders
            # only have BUY/SELL/etc. actions so they always pass.
            type_filter_sql = ""
            type_params = {}
            order_type_filter_sql = ""
        else:
            wanted = [t.strip().upper() for t in types.split(",") if t.strip()]
            if not wanted:
                type_filter_sql = ""
                type_params = {}
                order_type_filter_sql = ""
            else:
                placeholders = ",".join(f":atype_{i}" for i in range(len(wanted)))
                type_filter_sql = f" AND UPPER(a.activity_type) IN ({placeholders})"
                type_params = {f"atype_{i}": v for i, v in enumerate(wanted)}
                # Orders only have BUY/SELL meaningfully — include only when
                # the caller asked for them.
                buy_sell_wanted = [w for w in wanted if w in ("BUY", "SELL")]
                if buy_sell_wanted:
                    order_placeholders = ",".join(
                        f":otype_{i}" for i in range(len(buy_sell_wanted))
                    )
                    order_type_filter_sql = (
                        f" AND UPPER(o.action) IN ({order_placeholders})"
                    )
                    for i, v in enumerate(buy_sell_wanted):
                        type_params[f"otype_{i}"] = v
                else:
                    # Caller wants DIVIDEND/FEE only — no orders should match
                    order_type_filter_sql = " AND FALSE"

        # 1. Fetch recent activities (exclude deleted accounts)
        activities_rows = execute_sql(
            f"""
            SELECT
                a.id,
                a.symbol,
                UPPER(a.activity_type) AS side,
                a.price,
                a.units,
                COALESCE(a.amount, 0) AS amount,
                COALESCE(a.fee, 0) AS fee,
                a.trade_date AS executed_at,
                a.description,
                a.account_id,
                a.option_type
            FROM activities a
            JOIN accounts acc ON acc.id = a.account_id
            WHERE a.trade_date >= :cutoff
              AND a.symbol IS NOT NULL
              {type_filter_sql}
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {guest_act}
              {bucket_clause}
            ORDER BY a.trade_date DESC
            LIMIT :fetch_limit
            """,
            params={
                "cutoff": cutoff,
                "fetch_limit": limit + 100,
                **bucket_params,
                **type_params,
                **guest_params,
            },
            fetch_results=True,
        ) or []

        activities = []
        for row in activities_rows:
            rd = _row_to_dict(row)
            rd["source"] = "activity"
            activities.append(rd)

        # 2. Fetch recent orders (exclude deleted accounts). Orders are
        #    always BUY/SELL semantically; the `types` filter only excludes
        #    them when the caller specifically asked for non-trade types.
        orders_rows = execute_sql(
            f"""
            SELECT
                o.brokerage_order_id AS id,
                o.symbol,
                UPPER(o.action) AS side,
                o.execution_price AS price,
                o.filled_quantity AS units,
                COALESCE(o.execution_price * o.filled_quantity, 0) AS amount,
                0 AS fee,
                o.time_executed AS executed_at,
                NULL AS description,
                o.account_id,
                o.option_ticker
            FROM orders o
            JOIN accounts acc ON acc.id = o.account_id
            WHERE o.time_executed >= :cutoff
              AND o.status IN ('EXECUTED', 'FILLED')
              AND o.time_executed IS NOT NULL
              {order_type_filter_sql}
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {guest_ord}
              {bucket_clause}
            ORDER BY o.time_executed DESC
            LIMIT :fetch_limit
            """,
            params={
                "cutoff": cutoff,
                "fetch_limit": limit + 100,
                **bucket_params,
                **type_params,
            },
            fetch_results=True,
        ) or []

        orders = []
        for row in orders_rows:
            rd = _row_to_dict(row)
            rd["source"] = "order"
            orders.append(rd)

        # 3. Merge and deduplicate
        merged = _merge_and_dedup(
            _drop_option_rows(activities, viewer), _drop_option_rows(orders, viewer)
        )

        # 3b. Annotate each trade with its average cost at that moment. That needs every BUY and
        #     SELL of the symbols on the page, from both tables and whatever the window, the type
        #     filter or the fetch limit left out; this gives the same P/L as the stock page.
        symbols_in_page = {(t.get("symbol") or "").upper() for t in merged}
        symbols_in_page.discard("")
        if symbols_in_page:
            placeholders = ",".join(f":sym_{i}" for i in range(len(symbols_in_page)))
            sym_params = {f"sym_{i}": s for i, s in enumerate(sorted(symbols_in_page))}
            history_activities = execute_sql(
                f"""
                SELECT
                    a.id, a.symbol, UPPER(a.activity_type) AS side, a.price, a.units,
                    COALESCE(a.amount, 0) AS amount, a.trade_date AS executed_at,
                    a.description, a.account_id, a.option_type
                FROM activities a
                JOIN accounts acc ON acc.id = a.account_id
                WHERE UPPER(a.symbol) IN ({placeholders})
                  AND UPPER(a.activity_type) IN ('BUY', 'SELL')
                  AND COALESCE(acc.connection_status, 'connected') != 'deleted'
                  {guest_act}
                  {bucket_clause}
                """,
                params={**sym_params, **bucket_params, **guest_params},
                fetch_results=True,
            ) or []
            history_orders = execute_sql(
                f"""
                SELECT
                    o.brokerage_order_id AS id, o.symbol, UPPER(o.action) AS side,
                    o.execution_price AS price, o.filled_quantity AS units,
                    COALESCE(o.execution_price * o.filled_quantity, 0) AS amount,
                    o.time_executed AS executed_at,
                    NULL AS description, o.account_id, o.option_ticker
                FROM orders o
                JOIN accounts acc ON acc.id = o.account_id
                WHERE UPPER(o.symbol) IN ({placeholders})
                  AND UPPER(o.action) IN ('BUY', 'SELL')
                  AND o.status IN ('EXECUTED', 'FILLED')
                  AND o.time_executed IS NOT NULL
                  AND COALESCE(acc.connection_status, 'connected') != 'deleted'
                  {guest_ord}
                  {bucket_clause}
                """,
                params={**sym_params, **bucket_params},
                fetch_results=True,
            ) or []
            on_page = {(t["source"], str(t["id"])) for t in merged}
            history = [{**_row_to_dict(r), "source": "activity"} for r in history_activities]
            history += [{**_row_to_dict(r), "source": "order"} for r in history_orders]
            history = _drop_option_rows(
                [h for h in history if (h["source"], str(h["id"])) not in on_page], viewer
            )
            # The walk annotates in place, so the rows of `merged` go in as they are.
            everything = merged + history
            _compute_historical_basis(
                _merge_and_dedup(
                    [t for t in everything if t["source"] == "activity"],
                    [t for t in everything if t["source"] == "order"],
                ),
                _load_splits(symbols_in_page),
            )

        # 4. Trim to limit
        page = merged[:limit]
        total = len(merged)

        # 5. Fetch position data for enrichment — bucket-scoped so
        # portfolio % stays accurate inside a filtered view.
        position_rows = execute_sql(
            f"""
            SELECT p.symbol, p.quantity, p.average_buy_price,
                   COALESCE(p.current_price, p.price) AS current_price
            FROM positions p
            JOIN accounts acc ON acc.id = p.account_id
            WHERE p.quantity > 0
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {bucket_clause}
            """,
            params=bucket_params if bucket_params else None,
            fetch_results=True,
        ) or []

        position_map = _build_position_map(position_rows)
        total_portfolio_value = _compute_total_portfolio_value(position_map)

        # 6. Enrich trades
        trade_total = _page_total(bucket, page)
        enriched = [
            _enrich_trade(t, position_map, total_portfolio_value, trade_total)
            for t in page
        ]

        return redact(
            RecentTradesResponse(trades=opaque_ids(enriched, "id", viewer), total=total),
            viewer,
        )

    except Exception as e:
        logger.error(f"Error fetching recent trades: {e}", exc_info=True)
        return redact(RecentTradesResponse(trades=[], total=0), viewer)
