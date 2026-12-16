"""A stock sold completely stops showing as held, and nothing else does."""

import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from src import sold_positions
from src.snaptrade_collector import SnapTradeCollector
from src.sold_positions import SoldPosition

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import repair_sold_positions as repair  # noqa: E402

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(days=13)


def _rows(*dicts):
    return [SimpleNamespace(_mapping=d) for d in dicts]


@pytest.fixture
def collector():
    with patch.object(SnapTradeCollector, "_initialize_client"):
        return SnapTradeCollector()


def _reconcile(collector, *, held, fresh, sold, enabled=False, status="connected", last_sync=NOW, incomplete=False):
    """Symbols set to 0 when SnapTrade answers `fresh`, we hold `held` and `sold` have a sell."""
    df = pd.DataFrame({"symbol": fresh})
    df.attrs["incomplete"] = incomplete
    zeroed = []

    def sql(query, params=None, fetch_results=False):
        if "FROM accounts" in query:
            return [(status, last_sync)]
        return [(s, OLD) for s in held]

    def zero(rows, conn=None):
        zeroed.extend(p.symbol for p in rows)
        return len(rows)

    with (
        patch("src.db.execute_sql", sql),
        patch.object(sold_positions, "find_sold", lambda account_id: [SoldPosition("acct", s, OLD) for s in sold]),
        patch.object(sold_positions, "zero_positions", zero),
        patch.object(SnapTradeCollector, "_RECONCILE_ENABLED", enabled),
    ):
        collector._reconcile_stale_positions(df, "acct")
    return sorted(zeroed)


def test_selling_most_of_the_account_in_one_day_is_cleared_without_any_setting(collector):
    held = [f"S{i}" for i in range(211)]
    assert _reconcile(collector, held=held, fresh=held[:19], sold=held[19:]) == sorted(held[19:])


def test_missing_without_a_sell_is_kept(collector):
    assert _reconcile(collector, held=["A", "B", "PSKY"], fresh=["A"], sold=["B"]) == ["B"]


def test_unexplained_ones_need_the_setting_and_the_30_percent_limit(collector):
    held = ["A", "B", "C", "D"]
    assert _reconcile(collector, held=held, fresh=["A", "B", "C"], sold=[], enabled=True) == ["D"]
    assert _reconcile(collector, held=held, fresh=["A", "B"], sold=[], enabled=True) == []


def test_a_stock_still_in_the_answer_is_never_cleared(collector):
    # Sold once and bought back: there is a sell, but SnapTrade lists it.
    assert _reconcile(collector, held=["A", "B"], fresh=["A", "B"], sold=["B"]) == []


@pytest.mark.parametrize(
    "bad", [{"status": "disconnected"}, {"last_sync": None}, {"last_sync": NOW - timedelta(days=8)}, {"incomplete": True}]
)
def test_nothing_is_cleared_on_a_doubtful_sync(collector, bad):
    assert _reconcile(collector, held=["A", "B"], fresh=["A"], sold=["B"], **bad) == []


def test_orders_and_activities_are_stored_before_clearing(collector):
    df = pd.DataFrame([{"symbol": "AAPL", "account_id": "acct"}])
    results = dict.fromkeys(("balances", "positions", "orders", "activities", "symbols"), 0) | {"errors": []}
    calls = []
    with (
        patch.object(collector, "get_balances", return_value=df),
        patch.object(collector, "get_positions", return_value=df),
        patch.object(collector, "get_orders", return_value=df),
        patch.object(collector, "get_activities", return_value=df),
        patch.object(collector, "write_to_database", side_effect=lambda d, table, **k: calls.append(table) or True),
        patch.object(collector, "_extract_symbols_from_positions", return_value=[]),
        patch.object(collector, "_extract_symbols_from_orders", return_value=[]),
        patch.object(collector, "_reconcile_stale_positions", side_effect=lambda *a: calls.append("clear")),
    ):
        collector._collect_for_account("acct", results, write_parquet=False)
    assert calls[-1] == "clear" and {"orders", "activities"} < set(calls)


def test_zeroing_keeps_the_day_it_was_last_seen_and_skips_rows_synced_since():
    conn = MagicMock()
    conn.execute.return_value.rowcount = 1
    assert sold_positions.zero_positions([SoldPosition("acct", "AMD", OLD)], conn) == 1
    sql, params = conn.execute.call_args.args
    assert "sync_timestamp =" not in str(sql).split("WHERE")[0]
    assert "sync_timestamp = :last_seen" in str(sql) and params["last_seen"] == OLD


def _run(monkeypatch, capsys, argv, missing=("AMD", "PSKY"), sold=("AMD",)):
    conn = MagicMock()
    conn.execute.return_value.rowcount = 1
    conn.execute.return_value.scalar.return_value = 7

    @contextmanager
    def transaction():
        yield conn

    def sql(query, params=None, fetch_results=False):
        if "quantity = 0" in query:
            return []
        return _rows(*({"account_id": "acct-1", "symbol": s, "last_seen": OLD} for s in missing))

    monkeypatch.setattr(repair, "execute_sql", sql)
    monkeypatch.setattr(repair, "transaction", transaction)
    monkeypatch.setattr(repair, "find_sold", lambda gap_hours: [SoldPosition("acct-1", s, OLD) for s in sold])
    code = repair.main(argv)
    return code, capsys.readouterr().out, [str(c.args[0]) for c in conn.execute.call_args_list]


def test_preview_writes_nothing_and_names_what_it_keeps(monkeypatch, capsys):
    code, out, sqls = _run(monkeypatch, capsys, [])
    assert code == 0 and all(s.startswith("SELECT") for s in sqls)
    assert "to set to 0 1, snapshot rows to delete 7, kept 1" in out and "PSKY (last seen" in out


def test_apply_clears_positions_and_their_later_snapshots(monkeypatch, capsys):
    _, out, sqls = _run(monkeypatch, capsys, ["--apply"])
    assert [s.split()[0] for s in sqls] == ["UPDATE", "DELETE"]
    assert "set to 0 1, snapshot rows deleted 1, kept 1" in out


def test_also_clears_a_named_stock_and_refuses_a_held_one(monkeypatch, capsys):
    _, out, _ = _run(monkeypatch, capsys, ["--also", "psky", "--apply"])
    assert "set to 0 2" in out
    code, out, sqls = _run(monkeypatch, capsys, ["--also", "NVDA", "--apply"])
    assert code == 1 and not sqls and "NVDA" in out
