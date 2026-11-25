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
    with patch.object(bk, "existing_dates", return_value=set()):
        r = bk.process_recent("GONE", _days(9, 10), date(2026, 11, 9), date(2026, 11, 10), True)
    assert r["skipped"] == "no yahoo data"
    conn.execute.assert_not_called()


def test_recent_days_mode_never_fails_on_an_empty_symbol(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["x", "--all-traded", "--recent-days", "10", "--apply"])
    monkeypatch.setattr(bk._script_env, "bootstrap", lambda: None)
    monkeypatch.setattr(bk, "traded_symbols", lambda: ["GONE", "RKLB", "SPY"])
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
