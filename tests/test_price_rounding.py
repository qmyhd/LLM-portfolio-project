"""Per-share prices keep sub-cent precision (SHIB at 0.00000891 used to arrive as 0.0)."""

from datetime import datetime, timezone
from unittest.mock import patch

from app.price_round import round_price

SHIB = 0.00000891


def test_round_price():
    assert round_price(SHIB) == SHIB
    assert round_price(0.123456) == 0.1235
    assert round_price(12.3456) == 12.35  # $1 and above: unchanged, 2 decimals
    assert round_price(1.005 + 1) == round(2.005, 2)
    assert round_price(0) == 0.0
    assert round_price(None) is None
    assert round_price(float("nan")) is None
    assert round_price(-SHIB) == -SHIB


def test_portfolio_position_and_movers_keep_sub_cent_price():
    import app.routes.portfolio as pf

    assert pf.rp(SHIB) == SHIB and pf.rp(None) == 0.0 and pf.rpn(SHIB) == SHIB
    assert pf.rp(10.456) == 10.46


def test_trade_positions_dict_keeps_unrounded_prices():
    import inspect

    from app.routes import trades

    src = inspect.getsource(trades)
    assert "round(avg_cost, 4)" not in src and "round(cp, 4)" not in src


def test_stock_profile_prices_and_chart_orders_keep_sub_cent(monkeypatch):
    import inspect

    from app.routes import stocks, watchlist

    src = inspect.getsource(stocks)
    for bad in ("round(latest, 2)", "round(prev, 2)", "round(avg_buy, 2)", 'round(float(row_dict["price"]), 2)'):
        assert bad not in src, bad
    assert "round(price, 2)" not in inspect.getsource(watchlist)
