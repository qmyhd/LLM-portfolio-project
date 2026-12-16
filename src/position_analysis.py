"""
Enhanced position tracking analysis for chart.py integration.
Provides deeper insights into position management over time.
"""

import logging
from datetime import datetime
from typing import Dict, List

logger = logging.getLogger(__name__)


def _load_share_history(symbol: str, end_date: datetime) -> list[dict]:
    """Every row up to the end of `end_date` that moved shares of `symbol`, in any live account:
    purchases, sales, reinvested dividends and transfers, each trade once."""
    from src.cost_basis import SHARE_TYPES_SQL, merge_and_dedup
    from src.db import execute_sql

    params = {"symbol": symbol.upper(), "end_date": end_date.strftime("%Y-%m-%d")}
    activities = execute_sql(
        f"""
        SELECT a.id, a.symbol, UPPER(a.activity_type) AS side, a.price, a.units,
               COALESCE(a.amount, 0) AS amount, a.trade_date AS executed_at,
               a.description, a.account_id, a.option_type
        FROM activities a
        LEFT JOIN accounts acc ON acc.id = a.account_id
        WHERE UPPER(a.symbol) = :symbol
          AND UPPER(a.activity_type) IN ({SHARE_TYPES_SQL})
          AND a.trade_date < CAST(:end_date AS date) + 1
          AND COALESCE(acc.connection_status, 'connected') != 'deleted'
        """,
        params,
        fetch_results=True,
    )
    orders = execute_sql(
        """
        SELECT o.brokerage_order_id AS id, o.symbol, UPPER(o.action) AS side,
               o.execution_price AS price, o.filled_quantity AS units, 0 AS amount,
               o.time_executed AS executed_at, NULL AS description, o.account_id, o.option_ticker
        FROM orders o
        LEFT JOIN accounts acc ON acc.id = o.account_id
        WHERE UPPER(o.symbol) = :symbol
          AND UPPER(o.action) IN ('BUY', 'SELL')
          AND o.status IN ('EXECUTED', 'FILLED')
          AND o.time_executed < CAST(:end_date AS date) + 1
          AND COALESCE(acc.connection_status, 'connected') != 'deleted'
        """,
        params,
        fetch_results=True,
    )
    return merge_and_dedup([dict(r._mapping) for r in activities], [dict(r._mapping) for r in orders])


def analyze_position_history(
    symbol: str, start_date: datetime, end_date: datetime
) -> Dict:
    """
    Analyze complete position history for a symbol including:
    - Position size evolution over time
    - Cost basis tracking
    - Unrealized vs realized P/L
    - Trade frequency and patterns

    Costs come from the same walk as the trade pages (`src.cost_basis`), over everything on record
    up to `end_date`, so shares bought before `start_date` keep their cost. Timelines, activity and
    realized P/L cover the window only. Share counts and prices are on today's share count, except
    each timeline point, which is on the count of its own day to sit on the raw price chart.

    Args:
        symbol: Stock ticker symbol
        start_date: Analysis start date
        end_date: Analysis end date

    Returns:
        Dictionary containing comprehensive position analysis
    """
    from src.cost_basis import TRADE_SIDES, realized_sales, side_of, trade_day, walk_cost_basis
    from src.trade_story.prices import adjust_factor, load_splits_by_symbol

    history = _load_share_history(symbol, end_date)
    splits = load_splits_by_symbol([symbol.upper()]).get(symbol.upper(), [])
    walk_cost_basis(history, {symbol.upper(): splits})
    history = sorted((t for t in history if "held_after" in t), key=lambda t: str(t["executed_at"]))
    if not history:
        return {"error": "No trade data found"}

    split_days = [s.ex_date for s in splits if s.ex_date <= end_date.date()]
    window_sales = {
        id(s.trade): s
        for s in realized_sales([t for t in history if trade_day(t["executed_at"]) >= start_date.date()])
    }

    position_timeline = []
    cost_basis_timeline = []
    pnl_timeline = []
    accounts: dict = {}  # account -> (shares held, of unknown cost, cost of the others)
    total_realized_pnl = 0.0
    buys: list[tuple[float, float]] = []  # (shares, dollars) in the window, today's share count
    sells: list[tuple[float, float]] = []

    def totals() -> tuple[float, float, float]:
        return tuple(sum(a[i] for a in accounts.values()) for i in range(3))

    def cost_point(when, day) -> dict:
        held, unknown, cost = totals()
        known = held - unknown
        return {
            "date": when,
            "avg_cost_basis": cost / known / adjust_factor(splits, day) if known > 0 else 0,
            "total_cost": cost,
        }

    for trade in history:
        when, day = trade["executed_at"], trade_day(trade["executed_at"])
        while split_days and split_days[0] <= day:  # the cost per share moves on the split day
            cost_basis_timeline.append(cost_point(datetime.combine(split_days[0], datetime.min.time()), split_days[0]))
            split_days.pop(0)
        accounts[trade.get("account_id")] = (trade["held_after"], trade["unknown_after"], trade["cost_after"])
        cost_basis_timeline.append(cost_point(when, day))
        if day < start_date.date() or side_of(trade) not in TRADE_SIDES:
            continue

        action = side_of(trade).lower()
        units, price = abs(float(trade["units"])), float(trade["price"] or 0)
        (buys if action == "buy" else sells).append((units / trade["split_factor"], units * price))
        sale = window_sales.get(id(trade))  # none when its cost is not known: no P/L is booked
        total_realized_pnl += sale.pnl if sale else 0.0
        position_timeline.append(
            {
                "date": when,
                "position_size": totals()[0] * trade["split_factor"],
                "action": action,
                "trade_price": price,
                "trade_shares": units,
            }
        )
        pnl_timeline.append(
            {
                "date": when,
                "realized_pnl": total_realized_pnl,
                "trade_pnl": sale.pnl if sale else 0,
            }
        )
    for day in split_days:
        cost_basis_timeline.append(cost_point(datetime.combine(day, datetime.min.time()), day))

    shares_held, unknown, total_cost = totals()
    current_price = get_current_price(symbol)
    # No price on record means an unknown value, not a value of zero; the same goes for cost
    known_price = current_price > 0 or shares_held == 0
    known_cost = unknown <= shares_held * 0.001
    unrealized_pnl = shares_held * current_price - total_cost if known_price and known_cost else None
    wins = sum(s.pnl >= 0.005 for s in window_sales.values())
    losses = sum(s.pnl <= -0.005 for s in window_sales.values())

    def average(trades: list[tuple[float, float]]) -> float:
        shares = sum(q for q, _ in trades)
        return sum(d for _, d in trades) / shares if shares else 0

    return {
        "symbol": symbol,
        "analysis_period": {
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
        },
        "position_summary": {
            "current_shares": shares_held,
            "current_cost_basis": total_cost / (shares_held - unknown) if shares_held > unknown else 0,
            "current_market_value": shares_held * current_price if known_price else None,
            "total_invested": sum(d for _, d in buys),
            "total_divested": sum(d for _, d in sells),
            "realized_pnl": total_realized_pnl,
            "unrealized_pnl": unrealized_pnl,
            "total_pnl": total_realized_pnl + (unrealized_pnl or 0),
            # what the P/L above was earned on: shares still held plus shares sold in the window
            "cost_of_pnl": total_cost + sum(s.cost for s in window_sales.values()),
            "win_rate_pct": wins / (wins + losses) * 100 if wins + losses else None,
        },
        "trading_activity": {
            "total_trades": len(buys) + len(sells),
            "buy_trades": len(buys),
            "sell_trades": len(sells),
            "avg_buy_price": average(buys),
            "avg_sell_price": average(sells),
            "largest_buy": max((q for q, _ in buys), default=0),
            "largest_sell": max((q for q, _ in sells), default=0),
        },
        "timeline_data": {
            "position_evolution": position_timeline,
            "cost_basis_evolution": cost_basis_timeline,
            "pnl_evolution": pnl_timeline,
        },
    }


def get_current_position_size(symbol: str) -> float:
    """Get current position size for a symbol from positions table."""
    try:
        from src.db import execute_sql

        result = execute_sql(
            """
            SELECT quantity FROM positions
            WHERE symbol = :symbol AND sync_timestamp = (SELECT MAX(sync_timestamp) FROM positions WHERE symbol = :symbol)
        """,
            {"symbol": symbol},
            fetch_results=True,
        )

        if result:
            try:
                return float(result[0][0])  # type: ignore
            except (IndexError, TypeError):
                return 0.0
        return 0.0
    except Exception as e:
        logger.error(f"Error getting current position for {symbol}: {e}")
        return 0.0


def get_current_price(symbol: str) -> float:
    """Latest close from ohlcv_daily; 0.0 when there is none. That table holds stocks only, and
    a coin's ticker can be an unrelated stock's."""
    try:
        from src.db import execute_sql
        from src.market_data_service import _CRYPTO_SYMBOLS

        if symbol.upper() in _CRYPTO_SYMBOLS:
            return 0.0

        result = execute_sql(
            """
            SELECT close FROM ohlcv_daily
            WHERE symbol = :symbol ORDER BY date DESC LIMIT 1
        """,
            {"symbol": symbol},
            fetch_results=True,
        )

        if result:
            try:
                return float(result[0][0])  # type: ignore
            except (IndexError, TypeError):
                return 0.0
        return 0.0
    except Exception as e:
        logger.error(f"Error getting current price for {symbol}: {e}")
        return 0.0


def get_stored_positions():
    """Get all stored positions from the positions table."""
    try:
        from src.db import execute_sql

        result = execute_sql(
            """
            SELECT symbol, quantity, price, equity, average_buy_price,
                   open_pnl, account_id, sync_timestamp
            FROM positions
            ORDER BY symbol
        """,
            fetch_results=True,
        )

        if result:
            # Convert to list of dictionaries for easier handling
            columns = [
                "symbol",
                "quantity",
                "price",
                "equity",
                "average_buy_price",
                "open_pnl",
                "account_id",
                "sync_timestamp",
            ]
            return [dict(zip(columns, row, strict=False)) for row in result]
        return []
    except Exception as e:
        logger.error(f"Error getting stored positions: {e}")
        return []


def create_enhanced_chart_annotations(position_analysis: Dict) -> List[Dict]:
    """
    Create enhanced annotations for charts based on position analysis.

    Args:
        position_analysis: Output from analyze_position_history

    Returns:
        List of annotation objects for chart overlay
    """
    annotations = []

    # Add position size annotations at key points
    timeline = position_analysis.get("timeline_data", {}).get("position_evolution", [])

    for i, point in enumerate(timeline):
        # Add annotation for significant position changes
        if (
            i == 0
            or abs(point["position_size"] - timeline[i - 1]["position_size"]) > 50
        ):  # Threshold for "significant"
            annotations.append(
                {
                    "date": point["date"],
                    "text": f"Position: {point['position_size']:.0f} shares",
                    "type": "position_size",
                    "value": point["position_size"],
                }
            )

    # Add cost basis annotations
    cost_timeline = position_analysis.get("timeline_data", {}).get(
        "cost_basis_evolution", []
    )
    if cost_timeline:
        final_cost_basis = cost_timeline[-1]["avg_cost_basis"]
        if final_cost_basis > 0:
            annotations.append(
                {
                    "date": cost_timeline[-1]["date"],
                    "text": f"Avg Cost: ${final_cost_basis:.2f}",
                    "type": "cost_basis",
                    "value": final_cost_basis,
                }
            )

    # Add P/L milestones
    summary = position_analysis.get("position_summary", {})
    if summary.get("total_pnl", 0) != 0:
        annotations.append(
            {
                "date": timeline[-1]["date"] if timeline else None,
                "text": f"Total P/L: ${summary['total_pnl']:.2f}",
                "type": "total_pnl",
                "value": summary["total_pnl"],
            }
        )

    return annotations


def generate_position_report(
    symbol: str, start_date: datetime, end_date: datetime
) -> str:
    """
    Generate a comprehensive text report of position management.

    Args:
        symbol: Stock ticker symbol
        start_date: Analysis start date
        end_date: Analysis end date

    Returns:
        Formatted text report
    """
    analysis = analyze_position_history(symbol, start_date, end_date)

    if "error" in analysis:
        return f"❌ {analysis['error']}"

    summary = analysis["position_summary"]
    activity = analysis["trading_activity"]

    def money(v) -> str:
        return "unknown" if v is None else f"${v:.2f}"

    win_rate = summary["win_rate_pct"]
    win_text = "no sales with a known cost" if win_rate is None else f"{win_rate:.0f}% of sales"
    cost = summary["cost_of_pnl"]

    report = f"""
📊 **Position Analysis Report: ${symbol}**

**Position Summary:**
• Current Shares: {summary['current_shares']:.0f}
• Avg Cost Basis: ${summary['current_cost_basis']:.2f}
• Market Value: {money(summary['current_market_value'])}
• Total Invested: ${summary['total_invested']:.2f}
• Realized P/L: ${summary['realized_pnl']:.2f}
• Unrealized P/L: {money(summary['unrealized_pnl'])}
• **Total P/L: ${summary['total_pnl']:.2f}**

**Trading Activity:**
• Total Trades: {activity['total_trades']}
• Buy Trades: {activity['buy_trades']} (Avg: ${activity['avg_buy_price']:.2f})
• Sell Trades: {activity['sell_trades']} (Avg: ${activity['avg_sell_price']:.2f})
• Largest Buy: {activity['largest_buy']:.0f} shares
• Largest Sell: {activity['largest_sell']:.0f} shares

**Performance Metrics:**
• Win Rate: {win_text}
• ROI: {(summary['total_pnl'] / cost * 100) if cost > 0 else 0:.1f}%
"""

    return report.strip()
