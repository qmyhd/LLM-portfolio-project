"""A bad read or a failed write must not turn a held position into a sold one, and an option
order keeps its strike, expiry and side."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from src.snaptrade_collector import SnapTradeCollector


@pytest.fixture
def collector():
    with patch.object(SnapTradeCollector, "_initialize_client"):
        c = SnapTradeCollector()
    c.client = MagicMock()
    c._get_user_credentials = lambda: ("u", "s")
    c.resolve_account_id = lambda a=None: a
    return c


def _position(symbol, units=1.0, price=10.0):
    return {"symbol": {"symbol": {"symbol": symbol, "id": symbol}}, "units": units, "price": price}


def _respond(collector, method, body):
    getattr(collector.client.account_information, method).return_value = SimpleNamespace(body=body)


def test_unreadable_position_blocks_reconciling(collector):
    # MSFT comes back with a price that can't be read. It is still held.
    _respond(collector, "get_user_account_positions",
             [_position("AAPL"), _position("NVDA"), _position("TSLA"), _position("MSFT", price="n/a")])
    df = collector.get_positions("acct")
    assert sorted(df["symbol"]) == ["AAPL", "NVDA", "TSLA"]
    with patch("src.db.execute_sql") as sql, patch.object(SnapTradeCollector, "_RECONCILE_ENABLED", True):
        collector._reconcile_stale_positions(df, "acct")
    sql.assert_not_called()


def test_position_that_really_left_is_zeroed(collector):
    from datetime import datetime, timezone

    _respond(collector, "get_user_account_positions", [_position(s) for s in ("AAPL", "NVDA", "TSLA")])
    df = collector.get_positions("acct")
    updates = []

    def sql(query, params=None, fetch_results=False):
        if "UPDATE positions" in query:
            updates.append(params["sym"])
        if "connection_status" in query:
            return [("connected",)]
        if "SELECT symbol" in query:
            return [("AAPL",), ("NVDA",), ("TSLA",), ("MSFT",)]
        if "last_successful_sync" in query:
            return [(datetime.now(timezone.utc),)]

    with patch("src.db.execute_sql", sql), patch.object(SnapTradeCollector, "_RECONCILE_ENABLED", True):
        collector._reconcile_stale_positions(df, "acct")
    assert updates == ["MSFT"]


def test_failed_write_is_reported_and_not_reconciled(collector):
    df = pd.DataFrame([{"symbol": "AAPL", "account_id": "acct"}])
    results = {k: 0 for k in ("balances", "positions", "orders", "activities", "symbols")} | {"errors": []}
    with (
        patch.object(collector, "get_balances", return_value=df),
        patch.object(collector, "get_positions", return_value=df),
        patch.object(collector, "get_orders", return_value=df),
        patch.object(collector, "get_activities", return_value=df),
        patch.object(collector, "write_to_database", return_value=False),
        patch.object(collector, "_extract_symbols_from_positions", return_value=[]),
        patch.object(collector, "_extract_symbols_from_orders", return_value=[]),
        patch.object(collector, "_reconcile_stale_positions") as reconcile,
    ):
        collector._collect_for_account("acct", results, write_parquet=False)
    reconcile.assert_not_called()
    assert results["positions"] == results["orders"] == results["activities"] == results["balances"] == 0
    assert len(results["errors"]) == 4


def test_option_order_details_are_read(collector):
    _respond(collector, "get_user_account_orders", [{
        "brokerage_order_id": "o1", "status": "EXECUTED", "action": "BUY_OPEN", "symbol": "NVDA",
        "option_symbol": {"ticker": "NVDA  261218C00200000", "option_type": "CALL", "strike_price": 200,
                          "expiration_date": "2026-12-18"},
    }])
    o = collector.get_orders("acct").iloc[0]
    assert (o["option_strike"], o["option_expiry"], o["option_right"]) == (200.0, "2026-12-18", "CALL")
