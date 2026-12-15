import sys
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import backfill_yahoo_ohlcv as bk  # noqa: E402
from src.yahoo_history import Split, fetch_raw_daily_bars, last_completed_session_date  # noqa: E402

ET = ZoneInfo("America/New_York")


def _bars(volume=100.0, close=1.0):
    return pd.DataFrame(
        {
            "symbol": ["X", "X"],
            "date": [date(2026, 1, 5), date(2026, 1, 6)],
            "open": [1.0, close],
            "high": [1.0, 1.0],
            "low": [1.0, 1.0],
            "close": [1.0, close],
            "volume": [100.0, volume],
        }
    )


@pytest.fixture
def env():
    conn = MagicMock()

    @contextmanager
    def tx():
        yield conn

    with patch.object(bk, "fetch_raw_daily_bars") as fb, patch.object(
        bk, "fetch_splits", return_value=[Split(date(2026, 1, 6), 0.1)]
    ), patch.object(bk, "existing_dates", return_value=set()), patch.object(
        bk, "stored_splits", return_value=None
    ), patch.object(bk, "transaction", tx), patch.object(bk, "execute_sql") as ex:
        fb.return_value = _bars()
        yield conn, fb, ex


def test_dry_run_writes_nothing(env):
    conn, _, ex = env
    r = bk.process("X", date(2026, 1, 1), date(2026, 1, 10), False, None)
    assert r["to_insert"] == 2 and r["splits_to_write"] == 1
    conn.execute.assert_not_called()
    assert not any("INSERT" in str(c) for c in ex.call_args_list)


def test_apply_writes_bars_and_splits_in_one_transaction(env):
    conn, _, _ = env
    r = bk.process("X", date(2026, 1, 1), date(2026, 1, 10), True, None)
    assert r["inserted"] == 2
    assert conn.execute.call_count == 2  # bars + splits, same connection


def test_nan_volume_is_zero_and_nan_price_skipped(env):
    conn, fb, _ = env
    df = _bars(volume=float("nan"))
    df.loc[0, "close"] = float("nan")
    fb.return_value = df
    bk.process("X", date(2026, 1, 1), date(2026, 1, 10), True, None)
    rows = conn.execute.call_args_list[0].args[1]
    assert len(rows) == 1 and rows[0]["volume"] == 0 and rows[0]["date"] == date(2026, 1, 6)


def test_failing_symbol_gives_nonzero_exit(env, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["x", "--symbols", "A,B", "--apply"])
    monkeypatch.setattr(bk._script_env, "bootstrap", lambda: None)
    calls = []

    def fake(sym, *a):
        calls.append(sym)
        if sym == "A":
            raise ValueError("boom")
        return {"symbol": sym}

    monkeypatch.setattr(bk, "process", fake)
    assert bk.main() == 1
    assert calls == ["A", "B"]  # keeps going
    assert "FAILED symbols: A" in capsys.readouterr().out


def test_last_completed_session_date():
    during = datetime(2026, 11, 20, 11, 0, tzinfo=ET)
    after = datetime(2026, 11, 20, 16, 30, tzinfo=ET)
    assert last_completed_session_date(during) == date(2026, 11, 19)
    assert last_completed_session_date(after) == date(2026, 11, 20)


def test_fetch_drops_in_progress_session():
    idx = pd.DatetimeIndex(["2026-11-19", "2026-11-20"], tz=ET)
    hist = pd.DataFrame(
        {"Open": [1.0, 2.0], "High": [1.0, 2.0], "Low": [1.0, 2.0],
         "Close": [1.0, 2.0], "Volume": [10, 5], "Stock Splits": [0.0, 0.0]},
        index=idx,
    )
    tk = MagicMock()
    tk.history.return_value = hist
    with patch("src.yahoo_history.yf.Ticker", return_value=tk):
        out = fetch_raw_daily_bars(
            "X", date(2026, 11, 1), date(2026, 11, 21),
            now=datetime(2026, 11, 20, 12, 0, tzinfo=ET),
        )
    assert list(out["date"]) == [date(2026, 11, 19)]


# --- crypto exclusion (final review F3) ----------------------------------------------
def test_traded_symbols_excludes_crypto():
    rows = [MagicMock(_mapping={"symbol": s}) for s in ("RKLB", "SOL", "BTC", "LINK", "GDXD")]
    with patch.object(bk, "execute_sql", return_value=rows):
        assert bk.traded_symbols() == ["GDXD", "RKLB", "SPY"]


def test_symbols_flag_refuses_crypto(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["x", "--symbols", "SOL,RKLB"])
    monkeypatch.setattr(bk._script_env, "bootstrap", lambda: None)
    seen = []
    monkeypatch.setattr(bk, "process", lambda sym, *a: seen.append(sym) or {"symbol": sym})
    assert bk.main() == 0
    assert seen == ["RKLB"]


# --- nightly recent-days gap-fill (final review F4) ------------------------------------
def _days(*ds):
    return [date(2026, 11, d) for d in ds]


def test_recent_gaps_finds_interior_hole_even_when_last_bar_is_recent():
    calendar = _days(9, 10, 11, 12, 13, 16, 17)
    with patch.object(bk, "existing_dates", return_value=set(_days(9, 10, 16, 17))):
        assert bk.recent_gaps("X", calendar, date(2026, 11, 9)) == _days(11, 12, 13)


def test_process_recent_inserts_only_the_missing_days(env):
    conn, fb, _ = env
    fb.return_value = pd.DataFrame(
        {
            "symbol": ["X"] * 4,
            "date": _days(10, 11, 12, 13),
            "open": [1.0] * 4, "high": [1.0] * 4, "low": [1.0] * 4, "close": [1.0] * 4,
            "volume": [1.0] * 4,
        }
    )
    with patch.object(bk, "existing_dates", return_value=set(_days(9, 10, 16, 17))):
        r = bk.process_recent("X", _days(9, 10, 11, 12, 13, 16, 17), date(2026, 11, 9), date(2026, 11, 17), True)
    assert fb.call_args.args[1] == date(2026, 11, 11)  # from the first missing day, not 2020
    rows = conn.execute.call_args_list[0].args[1]
    assert [x["date"] for x in rows] == _days(11, 12, 13)
    assert r["inserted"] == 3


def test_process_recent_skips_complete_symbols_without_calling_yahoo(env):
    _, fb, _ = env
    with patch.object(bk, "existing_dates", return_value=set(_days(9, 10))):
        r = bk.process_recent("X", _days(9, 10), date(2026, 11, 9), date(2026, 11, 10), True)
    assert r["skipped"] == "complete"
    fb.assert_not_called()


def test_process_recent_skips_symbol_yahoo_has_nothing_for(env):
    conn, fb, _ = env
    fb.return_value = pd.DataFrame(columns=["symbol", "date", "open", "high", "low", "close", "volume"])
    with patch.object(bk, "existing_dates", return_value=set()), patch.object(bk, "fetch_splits", return_value=[]):
        r = bk.process_recent("GONE", _days(9, 10), date(2026, 11, 9), date(2026, 11, 10), True)
    assert r["skipped"] == "no yahoo data"
    conn.execute.assert_not_called()


def test_recent_days_mode_never_fails_on_an_empty_symbol(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["x", "--all-traded", "--recent-days", "10", "--apply"])
    monkeypatch.setattr(bk._script_env, "bootstrap", lambda: None)
    monkeypatch.setattr(bk, "traded_symbols", lambda: ["GONE", "RKLB", "SPY"])
    monkeypatch.setattr(bk, "held_symbols", set)
    monkeypatch.setattr(bk, "moved_symbols", lambda start: set())
    monkeypatch.setattr(bk, "trading_calendar", lambda start, end: _days(9, 10))
    monkeypatch.setattr(bk, "last_completed_session_date", lambda: date(2026, 11, 10))
    seen = []

    def fake(sym, calendar, start, end, apply):
        seen.append((sym, start, apply))
        return {"symbol": sym, "skipped": "no yahoo data"} if sym == "GONE" else {"symbol": sym}

    monkeypatch.setattr(bk, "process_recent", fake)
    assert bk.main() == 0
    assert [s for s, _, _ in seen] == ["GONE", "RKLB", "SPY"]
    assert {st for _, st, _ in seen} == {date(2026, 10, 31)}  # 10 days back, never 2020


def test_trading_calendar_is_spy_from_yahoo_and_stored():
    yahoo = pd.DataFrame({"date": _days(10, 11)})
    with patch.object(bk, "fetch_raw_daily_bars", return_value=yahoo), \
         patch.object(bk, "existing_dates", return_value=set(_days(9, 10))):
        assert bk.trading_calendar(date(2026, 11, 9), date(2026, 11, 11)) == _days(9, 10, 11)


# --- split refresh (vitals review, finding 1a) -------------------------------------------
def _row(**kw):
    return MagicMock(_mapping=kw)


def _split_writes(conn):
    return [c.args[1] for c in conn.execute.call_args_list if "stock_splits" in str(c.args[0])]


def test_recent_mode_records_a_split_when_no_bars_are_missing(env):
    conn, fb, _ = env
    with patch.object(bk, "existing_dates", return_value=set(_days(9, 10))), \
         patch.object(bk, "stored_splits", return_value=set()):
        r = bk.process_recent("X", _days(9, 10), date(2026, 11, 9), date(2026, 11, 10), True)
    fb.assert_not_called()
    assert r["skipped"] == "complete" and r["splits_to_write"] == 1
    assert _split_writes(conn) == [[{"symbol": "X", "ex": date(2026, 1, 6), "ratio": 0.1}]]


def test_recent_mode_records_a_split_when_yahoo_has_no_bars_yet(env):
    conn, fb, _ = env
    fb.return_value = pd.DataFrame(columns=["symbol", "date", "open", "high", "low", "close", "volume"])
    with patch.object(bk, "stored_splits", return_value=set()):
        r = bk.process_recent("X", _days(9, 10), date(2026, 11, 9), date(2026, 11, 10), True)
    assert r["skipped"] == "no yahoo data" and r["splits_to_write"] == 1
    assert len(_split_writes(conn)) == 1


def test_refresh_splits_dry_run_writes_nothing(env):
    conn, _, _ = env
    with patch.object(bk, "stored_splits", return_value=set()):
        r = bk.refresh_splits("X", False)
    assert r == {"symbol": "X", "splits": [("2026-01-06", 0.1)], "splits_to_write": 1}
    conn.execute.assert_not_called()


def test_refresh_splits_without_the_table_does_not_call_yahoo(env):
    conn, _, _ = env
    r = bk.refresh_splits("X", True)  # env: stored_splits returns None
    assert r["splits_skipped"] and "splits" not in r
    bk.fetch_splits.assert_not_called()
    conn.execute.assert_not_called()


def test_held_symbols_are_open_positions_without_crypto():
    with patch.object(bk, "execute_sql", return_value=[_row(symbol="NVDA"), _row(symbol="BTC")]) as ex:
        assert bk.held_symbols() == {"NVDA"}
    assert "positions" in ex.call_args.args[0] and "quantity" in ex.call_args.args[0]


def test_moved_symbols_over_30_percent_including_the_window_edge():
    def s(sym, *closes):
        return [_row(symbol=sym, date=d, close=c) for d, c in zip(_days(6, 9, 10), closes, strict=True)]

    nan = float("nan")
    rows = (s("EDGE", 100, 50, 50) + s("UP", 10, 10, 200) + s("CALM", 100, 71, 90) + s("BTC", 100, 10, 10)
            + s("BAD", 100, nan, 100) + s("ZERO", 100, 0, 101) + s("SKIP", 100, nan, 10))
    with patch.object(bk, "execute_sql", return_value=rows) as ex:
        assert bk.moved_symbols(date(2026, 11, 9)) == {"EDGE", "UP", "SKIP"}
    assert ex.call_args.kwargs["params"]["d"] < date(2026, 11, 9)  # reads the close before the window


@pytest.fixture
def cli(monkeypatch):
    """main() with every database read and every Yahoo call replaced."""
    seen = []
    monkeypatch.setattr(bk._script_env, "bootstrap", lambda: None)
    monkeypatch.setattr(bk, "traded_symbols", lambda: ["AAA", "MOVE", "SPY"])
    monkeypatch.setattr(bk, "held_symbols", lambda: {"AAA", "HELD"})
    monkeypatch.setattr(bk, "moved_symbols", lambda start: {"MOVE", "OTHER"})
    monkeypatch.setattr(bk, "stored_symbols", lambda: ["AAA", "OLD", "SPY"])
    monkeypatch.setattr(bk, "stored_splits", lambda s: set())
    monkeypatch.setattr(bk, "trading_calendar", lambda start, end: _days(9, 10))
    monkeypatch.setattr(bk, "last_completed_session_date", lambda: date(2026, 11, 10))
    monkeypatch.setattr(bk, "process", lambda sym, *a: seen.append(("full", sym)) or {"symbol": sym})
    monkeypatch.setattr(bk, "process_recent", lambda sym, *a: seen.append(("recent", sym)) or {"symbol": sym})
    monkeypatch.setattr(bk, "refresh_splits", lambda sym, apply: seen.append(("splits", sym, apply)) or {"symbol": sym})

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["x", *argv])
        return bk.main()

    return run, seen


def test_nightly_covers_held_and_moved_symbols_movers_first(cli):
    run, seen = cli
    assert run("--all-traded", "--recent-days", "10", "--apply") == 0
    assert seen == [("recent", "MOVE"), ("splits", "OTHER", True),
                    ("recent", "AAA"), ("splits", "HELD", True), ("recent", "SPY")]


def test_nightly_with_named_symbols_touches_only_those(cli):
    run, seen = cli
    assert run("--symbols", "AAA", "--recent-days", "10") == 0
    assert seen == [("recent", "AAA")]


def test_full_history_mode_is_unchanged(cli):
    run, seen = cli
    assert run("--all-traded", "--apply") == 0
    assert seen == [("full", "AAA"), ("full", "MOVE"), ("full", "SPY")]


def test_splits_only_covers_every_stored_symbol_and_is_dry_by_default(cli):
    run, seen = cli
    assert run("--splits-only") == 0
    assert seen == [("splits", "AAA", False), ("splits", "OLD", False), ("splits", "SPY", False)]
    seen.clear()
    assert run("--splits-only", "--symbols", "OLD,BTC", "--apply") == 0
    assert seen == [("splits", "OLD", True)]


def test_splits_only_apply_needs_the_table(cli, monkeypatch, capsys):
    run, seen = cli
    monkeypatch.setattr(bk, "stored_splits", lambda s: None)
    assert run("--splits-only", "--apply") == 1
    assert seen == [] and "082" in capsys.readouterr().out


@pytest.mark.parametrize("args", [("--splits-only",), ("--all-traded", "--recent-days", "10")])
def test_one_failing_symbol_never_fails_the_nightly_or_splits_run(cli, monkeypatch, capsys, args):
    run, seen = cli

    def flaky(sym, *a):
        if sym == "AAA":
            raise ValueError("boom")
        seen.append(sym)
        return {"symbol": sym}

    monkeypatch.setattr(bk, "process_recent", flaky)
    monkeypatch.setattr(bk, "refresh_splits", flaky)
    assert run(*args) == 0
    assert "SPY" in seen and "FAILED symbols: AAA" in capsys.readouterr().out


def test_splits_run_where_everything_fails_is_an_error(cli, monkeypatch):
    run, _ = cli

    def boom(*a):
        raise ValueError("yahoo is down")

    monkeypatch.setattr(bk, "refresh_splits", boom)
    assert run("--splits-only") == 1


def test_some_symbol_selection_is_still_required(cli):
    run, _ = cli
    with pytest.raises(SystemExit) as e:
        run("--apply")
    assert e.value.code == 2


def test_stored_symbols_excludes_crypto():
    with patch.object(bk, "execute_sql", return_value=[_row(symbol="OLD"), _row(symbol="SOL")]):
        assert bk.stored_symbols() == ["OLD"]
