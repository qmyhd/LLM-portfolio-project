"""query_trade_data now returns real orders (it used to read a nonexistent column and
return nothing), so position_analysis / the chart see data they never ran on:
NaN execution prices (267 live), partial fills (filled_quantity < total_quantity) and
windows that open with a SELL (a position bought before the window).
"""

from datetime import datetime
from unittest.mock import patch

from src.trade_queries import query_trade_data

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


def test_backfill_order_size_uses_filled_quantity():
    from pathlib import Path

    src = (Path(__file__).parent.parent / "scripts" / "backfill_stock_profiles.py").read_text(
        encoding="utf-8"
    )
    assert "AVG(COALESCE(filled_quantity, total_quantity)) AS avg_order_size" in src
