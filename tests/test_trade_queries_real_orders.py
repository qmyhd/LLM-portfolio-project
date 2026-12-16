"""query_trade_data now returns real orders (it used to read a nonexistent column and
return nothing), so position_analysis / the chart see data they never ran on:
NaN execution prices (267 live), partial fills (filled_quantity < total_quantity) and
windows that open with a SELL (a position bought before the window).
"""

from datetime import datetime
from unittest.mock import patch

from sqlalchemy.engine.result import IteratorResult, SimpleResultMetaData

from src.trade_queries import query_trade_data

COLS = ["symbol", "action", "execution_date", "execution_price", "total_quantity", "trade_value"]


def _rows(*values):
    return IteratorResult(SimpleResultMetaData(COLS), iter(values)).all()


def _row(action, day, price, qty):
    return ("AAPL", action, datetime(2026, 12, day), price, qty, price * qty)


WINDOW = (datetime(2026, 12, 1), datetime(2026, 12, 31))


def test_query_excludes_nan_prices_and_uses_filled_quantity():
    with patch("src.trade_queries.execute_sql", return_value=[]) as sql:
        query_trade_data("AAPL", *WINDOW)
    q = " ".join(sql.call_args.args[0].split())
    assert "<> 'NaN'" in q, "NaN sorts highest in Postgres, so it would pass >= :min_trade"
    assert "COALESCE(filled_quantity, total_quantity)" in q
    # the min_trade filter must use the same quantity the rows report
    assert "(execution_price * COALESCE(filled_quantity, total_quantity)) >= :min_trade" in q
    assert "execution_price * total_quantity" not in q


def test_query_includes_the_last_day_and_no_options():
    with patch("src.trade_queries.execute_sql", return_value=[]) as sql:
        query_trade_data("AAPL", *WINDOW)
    q = " ".join(sql.call_args.args[0].split())
    assert "time_executed < CAST(:end_date AS date) + 1" in q  # BETWEEN stopped at midnight of that day
    assert "option_ticker IS NULL" in q


def test_first_trade_a_sell_does_not_crash_position_analysis():
    from src.position_analysis import analyze_position_history

    df = query_trade_data.__globals__["pd"].DataFrame(
        _rows(_row("SELL", 2, 110.0, 5.0), _row("BUY", 3, 100.0, 10.0), _row("SELL", 4, 120.0, 4.0)),
        columns=COLS,
    )
    df["execution_date"] = df["execution_date"].astype("datetime64[ns]")
    with (
        patch("src.trade_queries.query_trade_data", return_value=df),
        patch("src.trade_story.prices.load_splits_by_symbol", return_value={}),
        patch("src.position_analysis.get_current_price", return_value=125.0),
    ):
        out = analyze_position_history("AAPL", *WINDOW)
    # the opening sell has no cost basis in the window: no P/L is booked for it
    assert out["timeline_data"]["pnl_evolution"][0]["trade_pnl"] == 0
    assert out["position_summary"]["realized_pnl"] == (120.0 - 100.0) * 4.0


def test_backfill_order_size_uses_filled_quantity():
    from pathlib import Path

    src = (Path(__file__).parent.parent / "scripts" / "backfill_stock_profiles.py").read_text(
        encoding="utf-8"
    )
    assert "AVG(COALESCE(filled_quantity, total_quantity)) AS avg_order_size" in src
