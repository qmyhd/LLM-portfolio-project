"""A stock sold completely stops showing as held, and nothing else does."""

import csv
import sys
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from src import sold_positions
from src.snaptrade_collector import SnapTradeCollector
from src.sold_positions import Held, SoldPosition, Trade, sold_completely

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import repair_sold_positions as repair  # noqa: E402

NOW = datetime.now(UTC)
SEEN = datetime(2026, 12, 1, 6, 1, tzinfo=UTC)  # 1:01 AM in New York


def _held(symbol="MSFT", qty=100.0, account="a1", seen=SEEN):
    return Held(account, symbol, qty, seen)


def _t(side, units, days=1.5, source="order", symbol="MSFT", account="a1"):
    return Trade(source, account, symbol, side, units, SEEN + timedelta(days=days))


# --- what counts as sold -----------------------------------------------------------------------


def test_a_full_sale_counts_and_keeps_snapshots_through_the_day_it_was_sold():
    # Seen Dec 1, syncs failed, sold Dec 4: the snapshots of Dec 2, 3 and 4 were right.
    assert sold_completely(_held(), [_t("SELL", 100, days=3.5)]) == SoldPosition("a1", "MSFT", SEEN, date(2026, 12, 4))


@pytest.mark.parametrize(
    "trades",
    [
        [],
        [_t("SELL", 10)],  # a trim
        [_t("SELL", 99)],
        [_t("SELL", 100, days=-2)],  # before it was last seen
        [_t("SELL", 100, account="a2")],
        [_t("SELL", 100, symbol="MSF")],
        [_t("SELL", 100), _t("BUY", 100, days=2)],  # bought back
        [_t("SELL", float("nan"))],
        [_t("SELL", 60), _t("SELL", 60, source="activity")],  # one sale seen twice is not two
    ],
)
def test_anything_less_is_not_a_full_sale(trades):
    assert sold_completely(_held(), trades) is None


def test_fills_rounding_and_purchases_while_unseen():
    assert sold_completely(_held(qty=100), [_t("SELL", 60, days=-0.5), _t("SELL", 40)])
    assert sold_completely(_held(qty=0.0097), [_t("SELL", 0.00966)])
    assert sold_completely(_held(qty=5), [_t("BUY", 3), _t("SELL", 8, days=2)])


def test_activities_alone_are_enough():
    assert sold_completely(_held(), [_t("SELL", 100, source="activity")]).last_held == date(2026, 12, 2)


def test_a_sale_before_the_sync_never_cuts_snapshots_before_the_last_seen_day():
    assert sold_completely(_held(), [_t("SELL", 100, days=-0.5)]).last_held == date(2026, 12, 1)


def test_the_queries_leave_options_and_unfilled_orders_out():
    sql = sold_positions.TRADES_SQL
    for part in ("('BUY', 'SELL', 'DRIP') AND option_ticker IS NULL", "('EXECUTED', 'FILLED', 'PARTIAL')",
                 "COALESCE(option_type, '') = ''", "(LONG|SHORT) (CALL|PUT)"):
        assert part in sql
    assert "SELL%" not in sql


# --- the sync ----------------------------------------------------------------------------------


@pytest.fixture
def collector():
    with patch.object(SnapTradeCollector, "_initialize_client"):
        return SnapTradeCollector()


def _reconcile(collector, *, held, fresh, sold, enabled=False, status="connected", last_sync=NOW,
               incomplete=False, seen=None, account="a1"):
    """Symbols set to 0 when SnapTrade answers `fresh`, we hold `held` and `sold` were sold."""
    df = pd.DataFrame({"symbol": fresh, "sync_timestamp": [NOW] * len(fresh)}) if fresh else pd.DataFrame()
    df.attrs["incomplete" if fresh else "empty_list"] = incomplete if fresh else not incomplete
    zeroed = []

    def zero(rows, conn=None):
        zeroed.extend(p.symbol for p in rows)
        return len(zeroed)

    with (
        patch("src.db.execute_sql", lambda *a, **k: [(status, last_sync)]),
        patch.object(sold_positions, "load_held",
                     lambda acct: [_held(s, 10, seen=(seen or {}).get(s, SEEN)) for s in held]),
        patch.object(sold_positions, "find_sold", lambda missing, acct: [p for p in missing if p.symbol in sold]),
        patch.object(sold_positions, "zero_positions", zero),
        patch.object(SnapTradeCollector, "_RECONCILE_ENABLED", enabled),
    ):
        collector._reconcile_stale_positions(df, account)
    return sorted(zeroed)


def test_selling_most_of_the_account_in_one_day_is_cleared_without_any_setting(collector):
    held = [f"S{i}" for i in range(211)]
    assert _reconcile(collector, held=held, fresh=held[:19], sold=held[19:]) == sorted(held[19:])


def test_missing_without_a_full_sale_is_kept(collector):
    assert _reconcile(collector, held=["A", "B", "PSKY"], fresh=["A"], sold=["B"]) == ["B"]


def test_selling_everything_is_cleared_but_an_unreadable_empty_answer_is_not(collector):
    assert _reconcile(collector, held=["A", "B"], fresh=[], sold=["A"], enabled=True) == ["A"]
    assert _reconcile(collector, held=["A", "B"], fresh=[], sold=["A"], incomplete=True) == []


def test_unexplained_ones_need_the_setting_and_the_30_percent_limit(collector):
    held = ["A", "B", "C", "D"]
    assert _reconcile(collector, held=held, fresh=["A", "B", "C"], sold=[], enabled=True) == ["D"]
    assert _reconcile(collector, held=held, fresh=["A", "B"], sold=[], enabled=True) == []


def test_a_stock_in_the_answer_or_bought_back_meanwhile_is_never_cleared(collector):
    assert _reconcile(collector, held=["A", "B"], fresh=["A", "B"], sold=["B"]) == []
    later = {"B": NOW + timedelta(seconds=5)}  # written by the webhook while this sync was running
    assert _reconcile(collector, held=["A", "B"], fresh=["A"], sold=["B"], seen=later) == []


@pytest.mark.parametrize("bad", [{"status": "disconnected"}, {"last_sync": None}, {"account": None},
                                 {"last_sync": NOW - timedelta(days=8)}, {"incomplete": True}])
def test_nothing_is_cleared_on_a_doubtful_sync(collector, bad):
    assert _reconcile(collector, held=["A", "B"], fresh=["A"], sold=["B"], **bad) == []


def test_orders_and_activities_are_stored_before_clearing(collector):
    df = pd.DataFrame([{"symbol": "AAPL", "account_id": "a1"}])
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
        collector._collect_for_account("a1", results, write_parquet=False)
    assert calls[-1] == "clear" and {"orders", "activities"} < set(calls)


@pytest.mark.parametrize("saved, cleared", [(True, True), (False, False)])
def test_the_webhook_stores_orders_first_and_clears_only_after_a_saved_answer(saved, cleared):
    from app.routes import webhook

    calls, c = [], MagicMock()
    c.get_positions.return_value = pd.DataFrame([{"symbol": "AAPL", "account_id": "a1"}])
    c.write_to_database.side_effect = lambda df, table, *a, **k: calls.append(table) or saved
    c._reconcile_stale_positions.side_effect = lambda *a: calls.append("clear")
    with patch.object(webhook, "SnapTradeCollector", return_value=c), patch.object(webhook, "execute_sql"):
        webhook._handle_event("ACCOUNT_HOLDINGS_UPDATED", "a1", {})
    assert ("clear" in calls) is cleared
    if cleared:
        assert calls.index("clear") > calls.index("orders")


def test_zeroing_keeps_the_day_it_was_last_seen_and_skips_rows_synced_since():
    conn = MagicMock()
    conn.execute.return_value.rowcount = 1
    assert sold_positions.zero_positions([_held()], conn) == 1
    sql, params = conn.execute.call_args.args
    assert "sync_timestamp" not in str(sql).split("WHERE")[0]
    assert "sync_timestamp = :last_seen" in str(sql) and params["last_seen"] == SEEN


# --- the repair script -------------------------------------------------------------------------


def _run(monkeypatch, capsys, tmp_path, argv, held=("AMD", "PSKY", "NVDA"), cleared=()):
    """AMD was sold on Dec 2; NVDA is in the newest sync; PSKY vanished without a sell."""
    newest = datetime(2026, 12, 16, 6, 1, tzinfo=UTC)
    conn = MagicMock()
    conn.execute.return_value.rowcount = 1
    conn.execute.return_value.scalar.return_value = 7
    conn.execute.return_value.mappings.return_value = [{"symbol": "AMD", "quantity": 100}]

    @contextmanager
    def transaction():
        yield conn

    def row(**m):
        return SimpleNamespace(_mapping=m)

    def sql(query, params=None, fetch_results=False):
        if query == repair.NEWEST_SQL:
            return [row(account_id="a1", at=newest)]
        if query == repair.CLEARED_SQL:
            return [row(account_id="a1", symbol=s, quantity=100, last_seen=SEEN) for s in cleared]
        if query == sold_positions.HELD_SQL:
            return [row(account_id="a1", symbol=s, quantity=100, last_seen=newest if s == "NVDA" else SEEN) for s in held]
        assert query == sold_positions.TRADES_SQL
        return [row(source="order", account_id="a1", symbol=s, side="SELL", units=100, at=SEEN + timedelta(days=1.5))
                for s in ("AMD", "NVDA")]

    monkeypatch.setattr(repair, "execute_sql", sql)
    monkeypatch.setattr(sold_positions, "execute_sql", sql)
    monkeypatch.setattr(repair, "transaction", transaction)
    monkeypatch.setattr(repair, "BACKUP_DIR", tmp_path)
    monkeypatch.setattr(repair._script_env, "bootstrap", lambda: None)
    code = repair.main(argv)
    return code, capsys.readouterr().out, [c.args for c in conn.execute.call_args_list]


def test_preview_writes_nothing_and_names_what_it_keeps(monkeypatch, capsys, tmp_path):
    code, out, calls = _run(monkeypatch, capsys, tmp_path, [])
    assert code == 0 and all(str(sql).startswith("SELECT") for sql, _ in calls) and not list(tmp_path.iterdir())
    assert "to set to 0 1, snapshot rows to delete 7, kept 1" in out and "PSKY (last seen" in out and "NVDA" not in out


def test_apply_backs_up_then_clears_only_what_came_after_the_sale(monkeypatch, capsys, tmp_path):
    _, out, calls = _run(monkeypatch, capsys, tmp_path, ["--apply"])
    assert [str(sql).split()[0] for sql, _ in calls] == ["SELECT", "SELECT", "UPDATE", "DELETE"]
    delete, params = calls[-1]
    assert "ps.snapshot_date > :last_held" in str(delete) and "p.sync_timestamp = :last_seen" in str(delete)
    assert params["last_held"] == date(2026, 12, 2) and params["symbol"] == "AMD"
    assert "set to 0 1, snapshot rows deleted 1, kept 1" in out
    (backup,) = tmp_path.iterdir()
    assert next(csv.reader(backup.open()))[0] == "positions"


def test_also_clears_a_named_stock_and_refuses_a_held_one(monkeypatch, capsys, tmp_path):
    _, out, calls = _run(monkeypatch, capsys, tmp_path, ["--also", "psky", "--apply"])
    assert "set to 0 2" in out and {p["last_held"] for _, p in calls if p["symbol"] == "PSKY" and "last_held" in p} == {date(2026, 12, 1)}
    code, out, calls = _run(monkeypatch, capsys, tmp_path, ["--also", "NVDA", "--apply"])
    assert code == 1 and not calls and "NVDA" in out


def test_snapshots_go_even_when_the_nightly_sync_cleared_the_position_first(monkeypatch, capsys, tmp_path):
    _, out, calls = _run(monkeypatch, capsys, tmp_path, ["--apply"], held=("NVDA",), cleared=("AMD",))
    assert "set to 0 0, snapshot rows deleted 1" in out and str(calls[-1][0]).startswith("DELETE")
