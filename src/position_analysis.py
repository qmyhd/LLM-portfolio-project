"""
Enhanced position tracking analysis for chart.py integration.
Provides deeper insights into position management over time.
"""

import logging
from datetime import datetime
from typing import Dict, List

logger = logging.getLogger(__name__)


# Orders on record start well after this: the walk needs all of them to know the cost of what was held.
_HISTORY_START = datetime(2000, 1, 1)


def analyze_position_history(
    symbol: str, start_date: datetime, end_date: datetime
) -> Dict:
    """
    Analyze complete position history for a symbol including:
    - Position size evolution over time
    - Cost basis tracking
    - Unrealized vs realized P/L
    - Trade frequency and patterns

    Average cost, walked over every order on record up to `end_date`, so shares bought before
    `start_date` keep their cost. Timelines, activity and realized P/L cover the window only.
    Share counts and prices are on today's share count (splits applied), except each timeline
    point, which is on the count of its own day to sit on the raw price chart. Shares sold
    beyond the recorded purchases have no known cost and book no P/L.

    Args:
        symbol: Stock ticker symbol
        start_date: Analysis start date
        end_date: Analysis end date

    Returns:
        Dictionary containing comprehensive position analysis
    """

    # Get trade data using shared query module (not bot layer)
    from src.trade_queries import query_trade_data
    from src.trade_story.prices import adjust_factor, load_splits_by_symbol

    trade_data = query_trade_data(symbol, _HISTORY_START, end_date)
    if trade_data.empty:
        return {"error": "No trade data found"}

    splits = load_splits_by_symbol([symbol.upper()]).get(symbol.upper(), [])
    split_days = [s.ex_date for s in splits if s.ex_date <= end_date.date()]

    position_timeline = []
    cost_basis_timeline = []
    pnl_timeline = []

    shares_held = 0.0  # today's share count
    total_cost = 0.0
    total_realized_pnl = 0.0
    cost_of_sold = 0.0
    wins = sales = 0
    buys: list[tuple[float, float]] = []  # (shares, dollars) in the window, today's share count
    sells: list[tuple[float, float]] = []

    def cost_point(when, day) -> dict:
        factor = adjust_factor(splits, day)
        return {
            "date": when,
            "avg_cost_basis": total_cost / shares_held / factor if shares_held > 0 else 0,
            "total_cost": total_cost,
        }

    for _, trade in trade_data.iterrows():
        when = trade["execution_date"]
        day = when.date()
        while split_days and split_days[0] <= day:  # the cost per share moves on the split day
            cost_basis_timeline.append(cost_point(datetime.combine(split_days[0], datetime.min.time()), split_days[0]))
            split_days.pop(0)
        in_window = day >= start_date.date()
        factor = adjust_factor(splits, day)
        action = trade["action"].lower()
        shares = float(trade["total_quantity"]) / factor
        price = float(trade["execution_price"]) * factor
        realized_pnl = 0.0  # a sell with no known cost books no P/L

        if action == "buy":
            shares_held += shares
            total_cost += shares * price
            if in_window:
                buys.append((shares, shares * price))

        elif action == "sell":
            if in_window:
                sells.append((shares, shares * price))
            known = min(shares, shares_held)
            if known > 0:
                cost = total_cost * known / shares_held
                realized_pnl = known * price - cost
                total_cost -= cost
                shares_held -= known
                if shares_held < 1e-6:
                    shares_held = total_cost = 0.0
                if in_window:
                    total_realized_pnl += realized_pnl
                    cost_of_sold += cost
                    sales += 1
                    wins += realized_pnl > 0

        cost_basis_timeline.append(cost_point(when, day))
        if not in_window:
            continue
        position_timeline.append(
            {
                "date": when,
                "position_size": shares_held * factor,
                "action": action,
                "trade_price": float(trade["execution_price"]),
                "trade_shares": float(trade["total_quantity"]),
            }
        )
        pnl_timeline.append(
            {
                "date": when,
                "realized_pnl": total_realized_pnl,
                "trade_pnl": realized_pnl if action == "sell" else 0,
            }
        )
    for day in split_days:
        cost_basis_timeline.append(cost_point(datetime.combine(day, datetime.min.time()), day))

    # No price on record means an unknown value, not a value of zero
    current_price = get_current_price(symbol)
    known_price = current_price > 0 or shares_held == 0
    unrealized_pnl = shares_held * current_price - total_cost if known_price else None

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
            "current_cost_basis": total_cost / shares_held if shares_held > 0 else 0,
            "current_market_value": shares_held * current_price if known_price else None,
            "total_invested": sum(d for _, d in buys),
            "total_divested": sum(d for _, d in sells),
            "realized_pnl": total_realized_pnl,
            "unrealized_pnl": unrealized_pnl,
            "total_pnl": total_realized_pnl + (unrealized_pnl or 0),
            # what the P/L above was earned on: shares still held plus shares sold in the window
            "cost_of_pnl": total_cost + cost_of_sold,
            "win_rate_pct": wins / sales * 100 if sales else None,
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
        return "no price" if v is None else f"${v:.2f}"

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
