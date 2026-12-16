"""
Portfolio API routes.

Endpoints:
- GET /portfolio - Get portfolio summary with positions
- POST /portfolio/sync - Trigger SnapTrade sync
- GET /portfolio/sparklines - Batch sparkline close prices for held symbols
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from datetime import date, timedelta
from functools import partial
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.price_round import round_price
from app.portfolio_total import (
    UNPRICED,
    equity_by_symbol,
    fetch_price_inputs,
    pick_price,
    positions_where,
)
from app.privacy import redact, viewer_of
from src.bucket import BucketQuery, bucket_filter_sql, validate_bucket
from src.db import execute_sql
from src.market_data_service import (
    _CRYPTO_SYMBOLS,
    CRYPTO_IDENTITY,
    get_crypto_price_series_batch,
    get_realtime_quotes_batch,
)
from src.portfolio_returns import compute_return_series, period_window
from src.price_service import get_closes_batch, get_latest_closes_batch, get_previous_closes_batch
from src.return_metrics import get_return_metrics_batch
from src.snaptrade_collector import SnapTradeCollector
from src.trade_story.prices import adjust_series, load_splits_by_symbol

logger = logging.getLogger(__name__)
router = APIRouter()

# Longest GET /portfolio/return-series waits, once, for crypto history nobody has fetched yet.
CRYPTO_HISTORY_WAIT = 1.0


def _canonical_row_order(rows: list[dict]) -> list[dict]:
    """Order-independent row order for non-owner merges: symbol (in first-seen order), then the larger holding
    first, then account id. The merge takes per-row fields (previous close, day change)
    from the first row of a ticker, so /portfolio and /portfolio/movers both sort with
    this and agree whatever order the database returned the rows in."""
    rank: dict[str, int] = {}
    for r in rows:
        rank.setdefault(str(r.get("symbol") or ""), len(rank))
    return sorted(
        rows,
        key=lambda r: (
            rank[str(r.get("symbol") or "")],
            -float(r.get("quantity") or 0),
            str(r.get("account_id") or ""),
        ),
    )


def _resolve_tv_symbol(symbol: str, exchange_code: str | None = None) -> str:
    """Resolve a TradingView-compatible symbol string."""
    # Crypto: use canonical tv_symbol from identity dict
    identity = CRYPTO_IDENTITY.get(symbol)
    if identity:
        return identity["tv_symbol"]
    # Equity: use exchange_code if available
    if exchange_code:
        ex = exchange_code.upper()
        if ex in ("XNAS", "NASDAQ"):
            return f"NASDAQ:{symbol}"
        if ex in ("XNYS", "NYSE"):
            return f"NYSE:{symbol}"
        if ex in ("ARCX", "ARCA", "NYSEARCA"):
            return f"AMEX:{symbol}"
    return symbol


def _round_finite(x: Any, places: int) -> float | None:
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return round(f, places) if math.isfinite(f) else None


def rp(x: Any, places: int = 2) -> float:
    """Per-share price for the wire: 2 decimals from $1 up, 4 significant digits below it
    (a sub-cent price never becomes 0). None, NaN and infinity become 0.0."""
    v = round_price(x, places)
    return 0.0 if v is None else v


def rpn(x: Any, places: int = 2) -> float | None:
    """Like `rp`, but None for None, NaN and infinity."""
    return round_price(x, places)


def r2(x: Any) -> float:
    """Round to 2 decimal places, coercing None, NaN and infinity to 0.0."""
    v = _round_finite(x, 2)
    return 0.0 if v is None else v


def r4(x: Any) -> float:
    """Round to 4 decimal places, coercing None, NaN and infinity to 0.0."""
    v = _round_finite(x, 4)
    return 0.0 if v is None else v


def r2n(x: Any) -> float | None:
    """Round to 2 decimal places; None for None and for NaN or infinity."""
    return _round_finite(x, 2)


def r4n(x: Any) -> float | None:
    """Round to 4 decimal places; None for None and for NaN or infinity."""
    return _round_finite(x, 4)


# Response models (match frontend types/api.ts)
class Position(BaseModel):
    """Individual portfolio position (matches api.ts Position).

    priceSource 'avgcost' means no source has a price: equity stands in at average cost, the
    P/L and day change fields are null (unknown), and non-owners get no currentPrice.
    """

    symbol: str
    accountId: str | None
    quantity: float | None
    averageBuyPrice: float
    currentPrice: float | None
    equity: float | None
    openPnl: float | None
    openPnlPercent: float | None
    dayChange: float | None
    dayChangePercent: float | None
    rawSymbol: str | None
    # Robinhood-style fields (optional, non-breaking)
    portfolioDiversity: float | None = None  # equity / totalEquity * 100
    companyName: str | None = None
    assetType: str | None = None  # 'equity' | 'etf' | 'crypto' | 'option'
    tvSymbol: str | None = None  # TradingView widget symbol (e.g. "COINBASE:BTCUSD", "NASDAQ:AAPL")
    weekChangePct: float | None = None  # 5-session return % (src/return_metrics.py)
    priceSource: str | None = None  # 'databento' | 'snaptrade' | 'yfinance' | 'avgcost'


class PortfolioSummary(BaseModel):
    """Portfolio summary metrics (matches api.ts PortfolioSummary).

    Values and totalCost cover every holding. The unrealized and crypto P/L leave out what is
    priced at cost, value and cost alike; P/L and day change are null when nothing is priced.
    """

    totalValue: float | None
    totalEquity: float | None  # Equity-only (positions market value, no cash)
    totalCost: float | None
    unrealizedPL: float | None
    unrealizedPLPercent: float | None
    dayChange: float | None
    dayChangePercent: float | None
    cashBalance: float | None
    positionsCount: int
    unpricedCount: int = 0  # holdings with no price from any source, valued at cost
    lastSync: str  # ISO timestamp
    source: str  # Data source: 'snaptrade' | 'cache'
    buyingPower: float | None = None  # From account_balances.buying_power
    assetBreakdown: dict[str, float] | None = None  # {assetType: totalEquity}
    cryptoValue: float | None = None  # Total crypto equity
    cryptoPnl: float | None = None  # Total crypto unrealized P/L
    connectionStatus: str | None = None  # 'connected' | 'disconnected' | 'error' | 'deleted'
    # Percentages only, sent to every role (computed before redaction)
    assetBreakdownPct: dict[str, float] = {}  # {assetType: share of total equity}, sums to 100
    cryptoWeightPct: float | None = None  # crypto equity / total equity
    cryptoPnlPct: float | None = None  # crypto unrealized P/L / crypto cost basis
    cashWeightPct: float | None = None  # positive cash / (equity + positive cash)


class ReconPositionMeta(BaseModel):
    """Debug metadata for a single position — only returned when ?recon=1."""

    symbol: str
    priceSource: str  # "databento" | "snaptrade" | "yfinance" | "avgcost"
    priceUsed: float
    databentoPrice: float | None = None
    snaptradePrice: float | None = None
    yfinancePrice: float | None = None
    prevCloseSource: str | None = None
    prevCloseValue: float | None = None


class ReconMeta(BaseModel):
    """Portfolio-level debug metadata — only returned when ?recon=1."""

    positions: list[ReconPositionMeta]
    cashRaw: float | None
    cashForTotal: float | None
    totalEquityComputed: float | None
    totalCostComputed: float | None
    priceSourceBreakdown: dict[str, int]


class PortfolioResponse(BaseModel):
    """Full portfolio response (matches api.ts PortfolioResponse)."""

    summary: PortfolioSummary
    positions: list[Position]
    recon: ReconMeta | None = None  # Only populated when ?recon=1


@router.get("", response_model=PortfolioResponse)
def get_portfolio(
    request: Request,
    recon: bool = Query(False, description="Include debug metadata for reconciliation"),
    asset_class: str | None = Query(
        None,
        description="Filter: 'equity' (stocks+ETFs), 'crypto', 'all', or omit for all",
    ),
    account_id: str | None = Query(
        None,
        description="Filter by account ID, or 'all' for all accounts",
    ),
    bucket: str | None = BucketQuery,
):
    """
    Get portfolio summary and all positions.

    Pass ?recon=1 to include per-position debug metadata (price sources, raw values).
    Pass ?asset_class=equity for stocks/ETFs only, or ?asset_class=crypto for crypto only.
    Pass ?account_id=<id> to filter to a single account.
    """
    viewer = viewer_of(request)
    if not viewer.sees_money:
        # Non-owners get the whole portfolio as percentages: no per-account view, no debug dollars.
        account_id = None
        recon = False
    try:
        # Normalize 'all' to None for simpler logic
        if asset_class and asset_class.lower() == "all":
            asset_class = None
        if account_id and account_id.lower() == "all":
            account_id = None
        bucket = validate_bucket(bucket)

        # Get positions from database (join symbols for asset_type + company name).
        # Exclude positions from accounts marked as 'deleted' (orphaned re-links)
        # unless a specific account_id is requested.
        pos_where, pos_params = positions_where(bucket, account_id)

        positions_data = execute_sql(
            f"""
            SELECT
                p.symbol,
                p.quantity,
                p.average_buy_price as average_cost,
                p.price as snaptrade_price,
                p.raw_symbol,
                p.account_id,
                p.exchange_code,
                COALESCE(s.asset_type, 'equity') as asset_type,
                s.description as company_name
            FROM positions p
            LEFT JOIN symbols s ON s.ticker = p.symbol
            WHERE {pos_where}
            ORDER BY p.symbol
            """,
            params=pos_params or None,
            fetch_results=True,
        )

        # Get account balances (DISTINCT ON prevents double-counting from
        # multiple snapshots for the same account+currency)
        bal_where = ""
        bal_params: dict[str, Any] = {}
        if account_id:
            bal_where = "WHERE account_id = :account_id"
            bal_params["account_id"] = account_id
        else:
            # Exclude balances from deleted (orphaned) accounts
            bal_where = (
                "WHERE account_id NOT IN ("
                "  SELECT id FROM accounts WHERE connection_status = 'deleted'"
                ")"
            )
        # Bucket filter — restrict to accounts in the selected bucket.
        if bucket:
            bal_where += (
                " AND account_id IN ("
                "  SELECT id FROM accounts WHERE bucket = :bucket"
                ")"
            )
            bal_params["bucket"] = bucket

        balances_data = execute_sql(
            f"""
            SELECT
                SUM(cash) as total_cash,
                SUM(buying_power) as total_buying_power
            FROM (
                SELECT DISTINCT ON (account_id, currency_code)
                    cash, buying_power
                FROM account_balances
                {bal_where}
                ORDER BY account_id, currency_code, sync_timestamp DESC
            ) latest
            """,
            params=bal_params if bal_params else None,
            fetch_results=True,
        )

        # Extract all symbols and batch fetch prices (single query instead of N queries)
        position_rows = []
        symbols_to_fetch = []
        company_names: dict[str, str] = {}
        for row in positions_data or []:
            row_dict: dict[str, Any] = dict(row._mapping) if hasattr(row, "_mapping") else dict(row)  # type: ignore[arg-type]
            # Normalize asset_type to frontend-friendly short names
            sym = row_dict["symbol"]
            if sym in _CRYPTO_SYMBOLS:
                row_dict["asset_type"] = "crypto"
            else:
                raw_at = (row_dict.get("asset_type") or "equity").lower()
                # Map verbose DB values to concise frontend tokens
                _AT_MAP = {
                    "cryptocurrency": "crypto",
                    "common stock": "equity",
                    "american depositary receipt": "adr",
                    "structured product": "structured",
                }
                row_dict["asset_type"] = _AT_MAP.get(raw_at, raw_at)
            # Company name from the joined symbols.description
            if row_dict.get("company_name"):
                company_names[sym] = row_dict["company_name"]
            position_rows.append(row_dict)
            symbols_to_fetch.append(sym)

        # ---- Phase 1B: Batch fetch prices ----
        # CRITICAL: crypto never goes to Databento (ticker collisions, see fetch_price_inputs).
        prices_map, prev_closes_map, yf_quotes = fetch_price_inputs(
            symbols_to_fetch,
            latest_closes=get_latest_closes_batch,
            previous_closes=get_previous_closes_batch,
            realtime_quotes=partial(get_realtime_quotes_batch, wait=0),
        )

        # Week change for every holding at once: stored bars, then whatever Yahoo has answered
        # so far. Never waits for Yahoo.
        returns = get_return_metrics_batch(symbols_to_fetch)

        positions = []
        total_value = 0.0
        total_cost = 0.0
        total_day_change = 0.0
        # Recon tracking
        recon_positions: list[ReconPositionMeta] = []
        source_counts: dict[str, int] = defaultdict(int)
        # Unrounded cost basis per (symbol, assetType): averageBuyPrice is rounded to cents,
        # which zeroes a sub-cent cost (SHIB, PEPE) and drifts the totals.
        raw_cost: dict[tuple[str, str | None], float] = defaultdict(float)
        # The part of each holding priced at cost: (value rounded as in equity, unrounded cost).
        unpriced_value: dict[tuple[str, str | None], float] = defaultdict(float)
        unpriced_cost: dict[tuple[str, str | None], float] = defaultdict(float)

        if not viewer.sees_money:
            position_rows = _canonical_row_order(position_rows)

        for row_dict in position_rows:
            symbol = row_dict["symbol"]
            quantity = float(row_dict["quantity"] or 0)
            avg_cost = float(row_dict["average_cost"] or 0)

            # Get current price: Databento → SnapTrade → yfinance → avg_cost → 0 (see pick_price)
            snaptrade_price = float(row_dict.get("snaptrade_price") or 0)
            databento_price = prices_map.get(symbol)
            yf_quote = yf_quotes.get(symbol)
            yf_price = yf_quote["price"] if yf_quote else None

            current_price, price_source = pick_price(
                symbol, avg_cost, snaptrade_price, databento_price, yf_price
            )

            source_counts[price_source] += 1

            # Calculate position metrics
            market_value = quantity * current_price
            cost_basis = quantity * avg_cost
            total_gain_loss = market_value - cost_basis
            total_gain_loss_pct = (
                (total_gain_loss / cost_basis * 100) if cost_basis > 0 else 0
            )

            # Day change calculation — separate logic for crypto vs equity
            is_crypto = symbol in _CRYPTO_SYMBOLS

            if is_crypto:
                # Crypto: ALWAYS use provider's 24h change (never compute from prev_close)
                if yf_quote and yf_quote.get("dayChangePct") is not None:
                    day_change_pct = yf_quote["dayChangePct"]
                    day_change = quantity * current_price * (day_change_pct / 100)
                else:
                    day_change_pct = None
                    day_change = None
                prev_close = yf_quote.get("previousClose") if yf_quote else None
                prev_close_source = "yfinance" if prev_close else None
            else:
                # Equity: compute from prev_close with guardrails
                prev_close = prev_closes_map.get(symbol)
                prev_close_source = "databento" if prev_close else None
                if not prev_close and yf_quote:
                    prev_close = yf_quote.get("previousClose")
                    if prev_close:
                        prev_close_source = "yfinance"

                if prev_close and prev_close > 0:
                    day_change_pct = ((current_price - prev_close) / prev_close) * 100
                    day_change = (current_price - prev_close) * quantity
                    # Guard: cap at 300% — treat as data error
                    if abs(day_change_pct) > 300:
                        logger.warning(
                            f"⚠️ {symbol}: day_change_pct={day_change_pct:.1f}% exceeds 300%% cap, "
                            f"nulling (current={current_price}, prev={prev_close})"
                        )
                        day_change_pct = None
                        day_change = None
                else:
                    day_change_pct = None
                    day_change = None

            week_change_pct = r2n(returns.get(symbol, {}).get("return1w"))

            priced = price_source != UNPRICED
            if not priced:
                day_change = day_change_pct = None
                key = (symbol, row_dict.get("asset_type", "equity"))
                unpriced_value[key] += r2(market_value)
                unpriced_cost[key] += cost_basis

            positions.append(
                Position(
                    symbol=symbol,
                    accountId=str(row_dict.get("account_id") or ""),
                    quantity=quantity,
                    averageBuyPrice=rp(avg_cost),
                    currentPrice=rp(current_price),
                    equity=r2(market_value),
                    openPnl=r2(total_gain_loss) if priced else None,
                    openPnlPercent=r2(total_gain_loss_pct) if priced else None,
                    dayChange=r2n(day_change),
                    dayChangePercent=r2n(day_change_pct),
                    rawSymbol=row_dict.get("raw_symbol"),
                    companyName=company_names.get(symbol),
                    assetType=row_dict.get("asset_type", "equity"),
                    tvSymbol=_resolve_tv_symbol(symbol, row_dict.get("exchange_code")),
                    weekChangePct=week_change_pct,
                    priceSource=price_source,
                )
            )

            total_value += market_value
            total_cost += cost_basis
            raw_cost[(symbol, row_dict.get("asset_type", "equity"))] += cost_basis
            total_day_change += day_change or 0.0

            if recon:
                recon_positions.append(
                    ReconPositionMeta(
                        symbol=symbol,
                        priceSource=price_source,
                        priceUsed=rp(current_price, 4),
                        databentoPrice=rpn(databento_price, 4),
                        snaptradePrice=rp(snaptrade_price, 4) if snaptrade_price > 0 else None,
                        yfinancePrice=rpn(yf_price, 4),
                        prevCloseSource=prev_close_source,
                        prevCloseValue=rpn(prev_close, 4),
                    )
                )

        # ---- Phase 1C: Group positions by (symbol, assetType) ----
        # If same ticker held in multiple accounts, merge into one row
        grouped: dict[tuple[str, str | None], list[Position]] = defaultdict(list)
        for pos in positions:
            grouped[(pos.symbol, pos.assetType)].append(pos)

        merged_positions: list[Position] = []
        for (_sym, _at), group in grouped.items():
            if len(group) == 1:
                merged_positions.append(group[0])
            else:
                # Merge: sum quantities, equities, P/L; weighted avg cost
                total_qty = sum(p.quantity for p in group)
                total_eq = sum(p.equity for p in group)
                # P/L, price and day change come from the rows that have a price.
                priced_rows = [p for p in group if p.priceSource != UNPRICED]
                total_pnl = sum(p.openPnl for p in priced_rows)
                total_dc = sum(p.dayChange or 0 for p in group)
                total_cost_basis = raw_cost[(_sym, _at)]
                w_avg_cost = (total_cost_basis / total_qty) if total_qty > 0 else 0
                priced_cost = total_cost_basis - unpriced_cost[(_sym, _at)]
                pnl_pct = (total_pnl / priced_cost * 100) if priced_cost > 0 else 0
                first = (priced_rows or group)[0]
                dc_pct = first.dayChangePercent  # same % for same ticker
                merged_positions.append(
                    Position(
                        symbol=first.symbol,
                        accountId=",".join(p.accountId for p in group if p.accountId),
                        quantity=total_qty,
                        averageBuyPrice=rp(w_avg_cost),
                        currentPrice=first.currentPrice,
                        equity=r2(total_eq),
                        openPnl=r2(total_pnl) if priced_rows else None,
                        openPnlPercent=r2(pnl_pct) if priced_rows else None,
                        dayChange=r2n(total_dc) if any(p.dayChange is not None for p in group) else None,
                        dayChangePercent=dc_pct,
                        rawSymbol=first.rawSymbol,
                        companyName=first.companyName,
                        assetType=first.assetType,
                        tvSymbol=first.tvSymbol,
                        weekChangePct=first.weekChangePct,
                        priceSource=first.priceSource,
                    )
                )
        positions = merged_positions

        # ---- Phase 1C-filter: Apply asset_class filter if requested ----
        if asset_class:
            ac = asset_class.lower()
            # Match both "crypto" (post-override) and "cryptocurrency" (raw DB value)
            _crypto_types = {"crypto", "cryptocurrency"}
            if ac == "equity":
                positions = [p for p in positions if (p.assetType or "").lower() not in _crypto_types]
            elif ac == "crypto":
                positions = [p for p in positions if (p.assetType or "").lower() in _crypto_types]

        # Recompute totals from merged positions
        total_value = sum(p.equity for p in positions)
        total_cost = sum(raw_cost[(p.symbol, p.assetType)] for p in positions)
        total_day_change = sum(p.dayChange or 0 for p in positions)
        unpriced_count = sum(p.priceSource == UNPRICED for p in positions)
        pnl_known = unpriced_count < len(positions) or not positions

        # total_value here is equity-only (sum of positions market values)
        total_equity = total_value

        # ---- Phase 1D: Asset breakdown ----
        asset_breakdown: dict[str, float] = defaultdict(float)
        crypto_value = 0.0
        crypto_pnl = 0.0
        crypto_cost = 0.0
        crypto_priced = False
        for pos in positions:
            at = pos.assetType or "equity"
            asset_breakdown[at] += pos.equity
            if at.lower() in ("crypto", "cryptocurrency"):
                crypto_value += pos.equity
                if pos.openPnl is not None:
                    key = (pos.symbol, pos.assetType)
                    crypto_priced = True
                    crypto_pnl += pos.openPnl
                    crypto_cost += raw_cost[key] - unpriced_cost[key]

        # Compute portfolio diversity for each position
        if total_equity > 0:
            for pos in positions:
                pos.portfolioDiversity = r2(pos.equity / total_equity * 100)

        # Get cash and buying power
        raw_cash = 0.0
        raw_buying_power: float | None = None
        if balances_data:
            bal_row = balances_data[0]
            bal_dict: dict[str, Any] = (
                dict(bal_row._mapping) if hasattr(bal_row, "_mapping") else dict(bal_row)  # type: ignore[arg-type]
            )
            raw_cash = float(bal_dict["total_cash"] or 0)
            bp = bal_dict.get("total_buying_power")
            if bp is not None:
                raw_buying_power = r2(bp)

        # For margin accounts, cash can be negative (debit balance).
        # Only add positive cash to total portfolio value; negative cash
        # represents margin borrowing already reflected in position values.
        cash_for_display = raw_cash
        cash_for_total = max(raw_cash, 0.0)

        # Total portfolio value = equity + positive cash
        total_portfolio_value = total_value + cash_for_total

        # Reconciliation check: equity from positions should match total_equity
        if total_cost > 0 and abs(total_equity - total_value) > total_cost * 0.05:
            logger.warning(
                f"⚠️ Portfolio reconciliation: equity=${total_equity:.2f} "
                f"positions_sum=${total_value:.2f} cost=${total_cost:.2f}"
            )

        # Calculate summary metrics
        keys = [(p.symbol, p.assetType) for p in positions]
        priced_cost = total_cost - sum(unpriced_cost[k] for k in keys)
        total_gain_loss = total_value - sum(unpriced_value[k] for k in keys) - priced_cost
        total_gain_loss_pct = (
            (total_gain_loss / priced_cost * 100) if priced_cost > 0 else 0
        )
        day_change_pct = (
            (total_day_change / (total_portfolio_value - total_day_change) * 100)
            if (total_portfolio_value - total_day_change) > 0
            else 0
        )

        # Get last update time
        last_updated = execute_sql(
            "SELECT MAX(sync_timestamp) as last_update FROM positions",
            fetch_results=True,
        )
        last_update_str = ""
        if last_updated:
            last_row = last_updated[0]
            last_dict: dict[str, Any] = (
                dict(last_row._mapping) if hasattr(last_row, "_mapping") else dict(last_row)  # type: ignore[arg-type]
            )
            if last_dict.get("last_update"):
                last_update_str = str(last_dict["last_update"])

        # Get connection status (worst status across non-deleted accounts)
        connection_status = None
        try:
            conn_rows = execute_sql(
                "SELECT COALESCE(connection_status, 'connected') as status "
                "FROM accounts WHERE connection_status != 'deleted'",
                fetch_results=True,
            )
            if conn_rows:
                statuses = [
                    (dict(r._mapping) if hasattr(r, "_mapping") else dict(r)).get("status", "connected")
                    for r in conn_rows
                ]
                # Priority: error > disconnected > connected
                priority = {"error": 0, "disconnected": 1, "connected": 2}
                connection_status = min(statuses, key=lambda s: priority.get(s, 2))
            else:
                # No non-deleted accounts — check if all accounts are deleted
                all_rows = execute_sql(
                    "SELECT COUNT(*) as cnt FROM accounts WHERE connection_status = 'deleted'",
                    fetch_results=True,
                )
                if all_rows:
                    cnt = (dict(all_rows[0]._mapping) if hasattr(all_rows[0], "_mapping") else dict(all_rows[0])).get("cnt", 0)
                    if cnt and cnt > 0:
                        connection_status = "deleted"
        except Exception:
            pass  # Column may not exist yet if migration hasn't run

        summary = PortfolioSummary(
            totalValue=r2(total_portfolio_value),
            totalEquity=r2(total_equity),
            totalCost=r2(total_cost),
            unrealizedPL=r2(total_gain_loss) if pnl_known else None,
            unrealizedPLPercent=r2(total_gain_loss_pct) if pnl_known else None,
            dayChange=r2(total_day_change) if pnl_known else None,
            dayChangePercent=r2(day_change_pct) if pnl_known else None,
            cashBalance=r2(cash_for_display),
            positionsCount=len(positions),
            unpricedCount=unpriced_count,
            lastSync=last_update_str,
            source="snaptrade",
            buyingPower=raw_buying_power,
            assetBreakdown={k: r2(v) for k, v in asset_breakdown.items()} if asset_breakdown else None,
            cryptoValue=r2(crypto_value) if crypto_value > 0 else None,
            cryptoPnl=r2(crypto_pnl) if crypto_value > 0 and crypto_priced else None,
            connectionStatus=connection_status,
            assetBreakdownPct=(
                {k: r2(v / total_equity * 100) for k, v in asset_breakdown.items()}
                if total_equity > 0
                else {}
            ),
            cryptoWeightPct=(
                r2(crypto_value / total_equity * 100) if crypto_value > 0 and total_equity > 0 else None
            ),
            cryptoPnlPct=r2(crypto_pnl / crypto_cost * 100) if crypto_cost > 0 else None,
            cashWeightPct=(
                r2(cash_for_total / total_portfolio_value * 100) if total_portfolio_value > 0 else None
            ),
        )

        recon_meta = None
        if recon:
            recon_meta = ReconMeta(
                positions=recon_positions,
                cashRaw=r2(raw_cash),
                cashForTotal=r2(cash_for_total),
                totalEquityComputed=r2(total_equity),
                totalCostComputed=r2(total_cost),
                priceSourceBreakdown=dict(source_counts),
            )

        response = PortfolioResponse(
            summary=summary,
            positions=positions,
            recon=recon_meta,
        )
        if viewer.sees_money:
            return response
        for pos in positions:
            if pos.priceSource == UNPRICED:
                pos.currentPrice = None  # it is the cost basis
        # `recon` is absent (not null) for non-owners.
        return JSONResponse(redact(response, viewer).model_dump(mode="json", exclude={"recon"}))

    except Exception as e:
        logger.error(f"Error fetching portfolio: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch portfolio") from e


class SyncResult(BaseModel):
    """Stable sync response model — always returned with HTTP 200."""

    status: str  # 'success' | 'partial' | 'error'
    message: str
    accounts: int
    balances: int
    positions: int
    orders: int
    activities: int
    errorCount: int
    errors: list[str]
    accountIdUsed: str | list[str] | None
    authError: bool


@router.post("/sync", response_model=SyncResult)
def sync_portfolio():
    """
    Trigger a SnapTrade sync to refresh portfolio data.

    Always returns HTTP 200 with a stable SyncResult shape.
    status='error' indicates the sync failed but the response is still valid JSON.
    Only truly fatal server crashes (unhandled exceptions) produce HTTP 500.
    """
    try:
        collector = SnapTradeCollector()
        results = collector.collect_all_data(write_parquet=False)

        error_list = results.get("errors", []) or []
        success = bool(results.get("success"))
        auth_error = bool(results.get("authError"))

        if auth_error:
            status = "error"
            message = "Brokerage authentication failed — please re-link your account"
        elif success:
            status = "success"
            message = "Portfolio sync completed"
        else:
            status = "partial"
            message = "Portfolio sync completed with some errors"

        return SyncResult(
            status=status,
            message=message,
            accounts=results.get("accounts", 0),
            balances=results.get("balances", 0),
            positions=results.get("positions", 0),
            orders=results.get("orders", 0),
            activities=results.get("activities", 0),
            errorCount=len(error_list),
            errors=[str(e) for e in error_list[:10]],
            accountIdUsed=results.get("accountIdUsed"),
            authError=auth_error,
        )
    except Exception as e:
        logger.error(f"Error syncing portfolio: {e}", exc_info=True)
        # Even fatal errors return 200 with a stable shape so the UI always gets parseable JSON
        return SyncResult(
            status="error",
            message="Sync failed; see the API log for details",
            accounts=0,
            balances=0,
            positions=0,
            orders=0,
            activities=0,
            errorCount=1,
            errors=[str(e)],
            accountIdUsed=None,
            authError=False,
        )


# ---------------------------------------------------------------------------
# Top Movers
# ---------------------------------------------------------------------------

class MoverItem(BaseModel):
    """Single mover item.

    dayChangePct: intraday price change % (null when no prev close available).
    openPnlPct: unrealized P/L % from cost basis (always present when cost > 0).
    """

    symbol: str
    currentPrice: float
    previousClose: float | None
    dayChange: float | None
    dayChangePct: float | None  # null = no intraday data
    openPnlPct: float  # always present (0.0 if no cost basis)
    quantity: float | None
    equity: float | None
    weightPct: float | None = None  # share of all positions' equity in the bucket (all roles)


class MoversResponse(BaseModel):
    """Top movers response.

    source: 'intraday' when ranking used dayChangePct, 'unrealized' when using openPnlPct.
    The frontend should display the metric matching source and label accordingly.
    """

    topGainers: list[MoverItem]
    topLosers: list[MoverItem]
    source: str  # 'intraday' | 'unrealized'


@router.get("/movers", response_model=MoversResponse)
def get_movers(
    request: Request,
    limit: int = Query(10, ge=1, le=50),
    bucket: str | None = BucketQuery,
):
    """
    Get top gainers and losers from current positions.

    Uses intraday day-change when available, falls back to unrealized P/L %.
    Holdings with no price from any source are left out (their P/L is unknown), but still
    count in the total the weights are taken against.
    """
    viewer = viewer_of(request)
    try:
        bucket = validate_bucket(bucket)
        movers_where, movers_params = positions_where(bucket)

        positions_data = execute_sql(
            f"""
            SELECT p.symbol, p.quantity, p.average_buy_price as average_cost,
                   p.price as snaptrade_price, p.account_id
            FROM positions p
            WHERE {movers_where}
            ORDER BY p.symbol
            """,
            params=movers_params or None,
            fetch_results=True,
        )

        if not positions_data:
            return redact(MoversResponse(topGainers=[], topLosers=[], source="intraday"), viewer)

        # Collect symbols and batch fetch prices
        position_rows = []
        symbols = []
        for row in positions_data:
            rd: dict = dict(row._mapping) if hasattr(row, "_mapping") else dict(row)
            position_rows.append(rd)
            symbols.append(rd["symbol"])

        if not viewer.sees_money:
            position_rows = _canonical_row_order(position_rows)

        # Crypto-safe price routing (same as GET /portfolio)
        prices_map, prev_closes_map, yf_quotes = fetch_price_inputs(
            symbols,
            latest_closes=get_latest_closes_batch,
            previous_closes=get_previous_closes_batch,
            realtime_quotes=partial(get_realtime_quotes_batch, wait=0),
        )

        # Build mover items with crypto-aware day change
        items: list[dict] = []

        for rd in position_rows:
            symbol = rd["symbol"]
            qty = float(rd["quantity"] or 0)
            avg_cost = float(rd["average_cost"] or 0)
            is_crypto = symbol in _CRYPTO_SYMBOLS

            # Price cascade (crypto never uses Databento)
            snaptrade_price = float(rd.get("snaptrade_price") or 0)
            databento_price = prices_map.get(symbol) if not is_crypto else None
            yf_quote = yf_quotes.get(symbol)

            # Same cascade as GET /portfolio, so the first row of a ticker agrees with it.
            current_price, price_source = pick_price(
                symbol,
                avg_cost,
                snaptrade_price,
                databento_price,
                yf_quote["price"] if yf_quote else None,
            )

            if price_source == UNPRICED:
                continue

            equity = qty * current_price

            # Day change — crypto vs equity (same guards as GET /portfolio)
            day_change = None
            day_change_pct = None

            if is_crypto:
                if yf_quote and yf_quote.get("dayChangePct") is not None:
                    day_change_pct = yf_quote["dayChangePct"]
                    day_change = qty * current_price * (day_change_pct / 100)
            else:
                prev_close = prev_closes_map.get(symbol)
                if not prev_close and yf_quote:
                    prev_close = yf_quote.get("previousClose")
                if prev_close and prev_close > 0:
                    day_change_pct = ((current_price - prev_close) / prev_close) * 100
                    day_change = (current_price - prev_close) * qty
                    if abs(day_change_pct) > 300:
                        day_change_pct = None
                        day_change = None

            open_pnl_pct = ((current_price - avg_cost) / avg_cost * 100) if avg_cost > 0 else 0.0

            items.append({
                "symbol": symbol,
                "currentPrice": rp(current_price),
                "previousClose": rpn(prev_closes_map.get(symbol) or (yf_quote.get("previousClose") if yf_quote else None)),
                "dayChange": r2n(day_change),
                "dayChangePct": r2n(day_change_pct),
                "quantity": qty,
                "equity": r2(equity),
                "openPnlPct": r2(open_pnl_pct),
                # raw parts for merging a ticker held in several accounts (non-owners)
                "_pnl": equity - qty * avg_cost,  # unrounded, like _cost
                "_cost": qty * avg_cost,  # unrounded, as GET /portfolio merges it
            })

        # Weight of each ticker in ALL current positions, merged across accounts: the same
        # equity and total as GET /portfolio, so it equals portfolioDiversity there.
        merged_equity = equity_by_symbol(position_rows, prices_map, yf_quotes)
        all_equity = round(sum(merged_equity.values()), 2)
        for i in items:
            i["weightPct"] = (
                r2(merged_equity[i["symbol"]] / all_equity * 100) if all_equity > 0 else None
            )

        if viewer.sees_money:
            # Deduplicate by symbol (keep entry with highest absolute change)
            seen: dict[str, dict] = {}
            for i in items:
                sym = i["symbol"]
                if sym not in seen:
                    seen[sym] = i
                else:
                    existing_abs = abs(seen[sym].get("dayChangePct") or seen[sym]["openPnlPct"])
                    new_abs = abs(i.get("dayChangePct") or i["openPnlPct"])
                    if new_abs > existing_abs:
                        seen[sym] = i
            items = list(seen.values())
        else:
            # Non-owners: one row per ticker computed from the ticker merged across accounts,
            # exactly as GET /portfolio merges it, so no figure reveals how many accounts hold it.
            groups: dict[str, list[dict]] = defaultdict(list)
            for i in items:
                groups[i["symbol"]].append(i)
            items = []
            for sym, group in groups.items():
                first = group[0]
                if len(group) == 1:
                    items.append(first)
                    continue
                total_cost = sum(g["_cost"] for g in group)
                total_pnl = sum(g["_pnl"] for g in group)
                changes = [g["dayChange"] for g in group if g["dayChange"] is not None]
                items.append({
                    **first,
                    "dayChange": r2(sum(changes)) if changes else None,
                    "quantity": sum(g["quantity"] for g in group),
                    "equity": merged_equity[sym],
                    "openPnlPct": r2(total_pnl / total_cost * 100) if total_cost > 0 else 0.0,
                })

        # Check if any items have day change data
        has_day_change = any(i["dayChangePct"] is not None for i in items)
        source = "intraday" if has_day_change else "unrealized"

        # Sort by the appropriate metric
        if has_day_change:
            with_change = [i for i in items if i["dayChangePct"] is not None]
            sorted_items = sorted(with_change, key=lambda x: x["dayChangePct"], reverse=True)
        else:
            sorted_items = sorted(items, key=lambda x: x["openPnlPct"], reverse=True)

        # Split into gainers/losers
        sort_key = "dayChangePct" if has_day_change else "openPnlPct"

        def _to_mover(i: dict) -> MoverItem:
            return MoverItem(
                symbol=i["symbol"],
                currentPrice=i["currentPrice"],
                previousClose=i["previousClose"],
                dayChange=i["dayChange"],
                dayChangePct=i.get("dayChangePct"),
                openPnlPct=i["openPnlPct"],
                quantity=i["quantity"],
                equity=i["equity"],
                weightPct=i["weightPct"],
            )

        gainers = [
            _to_mover(i) for i in sorted_items if (i[sort_key] or 0) > 0
        ][:limit]

        losers = [
            _to_mover(i) for i in reversed(sorted_items) if (i[sort_key] or 0) < 0
        ][:limit]

        return redact(MoversResponse(topGainers=gainers, topLosers=losers, source=source), viewer)

    except Exception as e:
        logger.error(f"Error fetching movers: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch movers") from e


# ---------------------------------------------------------------------------
# Sparklines — batch close prices for held symbols
# ---------------------------------------------------------------------------

PERIOD_DAYS = {"1W": 7, "1M": 30, "3M": 90}


class SparklineData(BaseModel):
    """Close-price array for a single symbol, suitable for sparkline rendering."""

    symbol: str
    closes: list[float]
    dates: list[str]


class SparklineResponse(BaseModel):
    """Batch sparkline data for all held symbols."""

    sparklines: list[SparklineData]
    period: str


@router.get("/sparklines", response_model=SparklineResponse)
def get_sparklines(
    period: str = Query("1M", description="Period: 1W, 1M, or 3M"),
    bucket: str | None = BucketQuery,
):
    """
    Get close-price arrays for all held symbols, suitable for sparkline charts.

    Uses ohlcv_daily data (Databento). Symbols without OHLCV data return empty arrays.
    """
    days = PERIOD_DAYS.get(period.upper(), 30)
    end_date = date.today()
    start_date = end_date - timedelta(days=days)
    bucket = validate_bucket(bucket)

    try:
        # Get held symbols — exclude positions from deleted (orphaned) accounts,
        # and restrict to the selected bucket when filtering.
        bucket_clause = ""
        held_params: dict[str, Any] = {}
        if bucket:
            bucket_clause = (
                " AND EXISTS ("
                "   SELECT 1 FROM accounts ab"
                "   WHERE ab.id = positions.account_id AND ab.bucket = :bucket"
                " )"
            )
            held_params["bucket"] = bucket

        held = execute_sql(
            f"SELECT DISTINCT symbol FROM positions WHERE quantity > 0"
            f" AND NOT EXISTS ("
            f"   SELECT 1 FROM accounts a"
            f"   WHERE a.id = account_id AND a.connection_status = 'deleted'"
            f" )"
            f" {bucket_clause}",
            params=held_params if held_params else None,
            fetch_results=True,
        )
        symbols = [
            (dict(r._mapping) if hasattr(r, "_mapping") else dict(r))["symbol"]
            for r in (held or [])
        ]

        if not symbols:
            return SparklineResponse(sparklines=[], period=period.upper())

        # Exclude crypto symbols — Databento ohlcv_daily is equity-only
        equity_symbols = [s for s in symbols if s not in _CRYPTO_SYMBOLS]
        if not equity_symbols:
            return SparklineResponse(sparklines=[], period=period.upper())

        # One query for every equity's closes.
        grouped = get_closes_batch(equity_symbols, start_date, end_date)

        # Raw closes -> today's share basis, so a split in the window is not a cliff.
        try:
            splits = load_splits_by_symbol([s for s in equity_symbols if grouped.get(s)])
        except Exception:
            logger.warning("Could not load stock splits; sparklines use raw closes", exc_info=True)
            splits = {}

        sparklines = []
        for sym in equity_symbols:
            closes = adjust_series(grouped.get(sym, {}), splits.get(sym, []))
            sparklines.append(
                SparklineData(symbol=sym, closes=list(closes.values()), dates=list(closes))
            )

        return SparklineResponse(sparklines=sparklines, period=period.upper())

    except Exception as e:
        logger.error(f"Error fetching sparklines: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch sparklines") from e


# ---------------------------------------------------------------------------
# Equity curve — daily portfolio value over time, optionally per-bucket
# ---------------------------------------------------------------------------


class EquityPoint(BaseModel):
    """One day's total portfolio equity for the active bucket scope."""

    date: str  # ISO date (YYYY-MM-DD)
    equity: float


class EquityCurveResponse(BaseModel):
    """Time-series of daily portfolio equity, optionally bucket-scoped."""

    points: list[EquityPoint]
    bucket: str  # 'all' or one of the bucket enum values
    days: int


class ReturnSeriesPoint(BaseModel):
    """One day's cumulative % return vs the window start."""

    date: str  # ISO date (YYYY-MM-DD)
    returnPct: float


class ReturnSeriesResponse(BaseModel):
    """Flow-free current-holdings price-performance series for a window."""

    period: str
    asOf: str
    periodReturnPct: float | None  # null when points is empty
    points: list[ReturnSeriesPoint]
    missing: list[str] = []  # held symbols with no price in the window: the curve is without them


@router.get("/return-series", response_model=ReturnSeriesResponse)
def get_return_series(
    period: str = Query("1M", description="One of: 1W, 1M, 3M, YTD, 1Y, ALL"),
    bucket: str | None = BucketQuery,
):
    """Flow-free % return curve for the current holdings over the window.

    Holds today's quantities constant and reprices them over the period, so a
    mid-window deposit or new buy cannot inflate the number. Equities are priced
    from ``ohlcv_daily``; crypto from ``get_crypto_price_series``. Normalized to
    0% at the window start. This is current-holdings performance, NOT actual
    account history.
    """
    bucket = validate_bucket(bucket)
    today = date.today()
    start = period_window(period, today)

    clause, bp = bucket_filter_sql(bucket, alias="acc")
    rows = execute_sql(
        f"""
        SELECT p.symbol AS symbol,
               SUM(p.quantity) AS quantity
        FROM positions p
        LEFT JOIN accounts acc ON acc.id = p.account_id
        WHERE p.quantity > 0
          AND COALESCE(acc.connection_status, 'connected') != 'deleted'
          {clause}
        GROUP BY p.symbol
        """,
        params={**bp},
        fetch_results=True,
    ) or []

    quantities: dict[str, float] = {}
    for r in rows:
        rd = dict(r._mapping) if hasattr(r, "_mapping") else dict(r)  # type: ignore[arg-type]
        sym = str(rd["symbol"]).upper().strip()
        qty = float(rd["quantity"] or 0)
        if qty > 0:
            quantities[sym] = qty

    # ohlcv_daily stores raw closes; today's quantities need today's share basis.
    try:
        splits = load_splits_by_symbol([s for s in quantities if s not in _CRYPTO_SYMBOLS])
    except Exception:
        logger.warning("Could not load stock splits; return series uses raw closes", exc_info=True)
        splits = {}

    # Equities: one query. Crypto: the cached Yahoo history; only the first load after a restart
    # can wait for it, and a coin still missing then is left out, as when Yahoo is down.
    crypto = [s for s in quantities if s in _CRYPTO_SYMBOLS]
    price_series = {
        sym: adjust_series(series, splits.get(sym, []))
        for sym, series in get_closes_batch(
            [s for s in quantities if s not in _CRYPTO_SYMBOLS], start, today, complete_only=True
        ).items()
    }
    if crypto:
        price_series |= {
            sym: series
            for sym, series in get_crypto_price_series_batch(
                crypto, start, today, wait=CRYPTO_HISTORY_WAIT
            ).items()
            if series
        }

    points, period_return = compute_return_series(quantities, price_series)
    # compute_return_series skips a symbol without a single positive close.
    missing = sorted(
        s for s in quantities if not any(math.isfinite(c) and c > 0 for c in price_series.get(s, {}).values())
    )
    return ReturnSeriesResponse(
        period=period.upper(),
        asOf=today.isoformat(),
        periodReturnPct=period_return if points else None,
        points=[ReturnSeriesPoint(date=p["date"], returnPct=p["returnPct"]) for p in points],
        missing=missing,
    )


@router.get("/equity-curve", response_model=EquityCurveResponse)
def get_equity_curve(
    days: int = Query(90, ge=7, le=730, description="Lookback window in days"),
    bucket: str | None = BucketQuery,
):
    """Daily portfolio equity time-series from `position_snapshots`.

    The nightly pipeline writes one row per (account, symbol, date) with
    the share's equity at close. We sum across symbols (and bucket-scoped
    accounts) to get the bucket's total equity per day, suitable for an
    equity-curve chart.

    Notes:
    - Historical correctness reflects today's bucket assignments
      (retroactive labeling, per the documented data-model decision).
    - Days with no snapshot row (e.g., before migration 068 shipped) are
      simply absent from the response. The frontend can interpolate or
      leave gaps as preferred.
    """
    bucket = validate_bucket(bucket)
    cutoff_date = (date.today() - timedelta(days=days)).isoformat()

    bucket_clause = ""
    params: dict[str, Any] = {"cutoff": cutoff_date}
    if bucket:
        bucket_clause = " AND acc.bucket = :bucket"
        params["bucket"] = bucket

    try:
        rows = execute_sql(
            f"""
            SELECT
                ps.snapshot_date AS date,
                SUM(ps.equity)   AS equity
            FROM position_snapshots ps
            LEFT JOIN accounts acc ON acc.id = ps.account_id
            WHERE ps.snapshot_date >= :cutoff
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {bucket_clause}
            GROUP BY ps.snapshot_date
            ORDER BY ps.snapshot_date ASC
            """,
            params=params,
            fetch_results=True,
        ) or []

        points: list[EquityPoint] = []
        for r in rows:
            rd = dict(r._mapping) if hasattr(r, "_mapping") else dict(r)  # type: ignore[arg-type]
            equity_val = rd.get("equity")
            if equity_val is None:
                continue
            points.append(EquityPoint(
                date=str(rd["date"]),
                equity=round(float(equity_val), 2),
            ))

        return EquityCurveResponse(
            points=points,
            bucket=bucket if bucket else "all",
            days=days,
        )

    except Exception as e:
        logger.error(f"Error fetching equity curve: {e}", exc_info=True)
        # Return empty series rather than 500 — the chart should degrade
        # gracefully if snapshots aren't populated yet.
        return EquityCurveResponse(points=[], bucket=bucket or "all", days=days)
