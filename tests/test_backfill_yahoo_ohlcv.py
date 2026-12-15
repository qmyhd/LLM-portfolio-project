import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import backfill_yahoo_ohlcv as bk  # noqa: E402
from src.yahoo_history import NoYahooData, Split, YahooHistory, fetch_raw_daily_bars, last_completed_session_date  # noqa: E402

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
def test_traded_symbols_are_the_orders_plus_spy():
    rows = [MagicMock(_mapping={"symbol": s}) for s in ("RKLB", "SOL", "BTC", "LINK", "GDXD")]
    with patch.object(bk, "execute_sql", return_value=rows):
        assert bk.traded_symbols() == ["BTC", "GDXD", "LINK", "RKLB", "SOL", "SPY"]  # main() leaves the coins out


def test_symbols_flag_refuses_crypto(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["x", "--symbols", "SOL,RKLB"])
    monkeypatch.setattr(bk, "position_symbols", lambda: (set(), set()))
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
    monkeypatch.setattr(bk, "position_symbols", lambda: (set(), set()))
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


# --- split checks (vitals review 1a; round 2 N3, N4) --------------------------------------
NOV = [date(2026, 11, d) for d in (2, 3, 4, 5, 6, 9, 10, 11, 12, 13)]


def _row(**kw):
    return MagicMock(_mapping=kw)


def closes(*values, days=NOV):
    return list(zip(days, values, strict=False))


def halved_at(i, n=10):
    return closes(*[100.0] * i, *[50.0] * (n - i))


def writes(conn, table):
    return [c.args[1] for c in conn.execute.call_args_list if f"INTO {table}" in str(c.args[0])]


@pytest.fixture
def db(env):
    """The tables exist, nothing is recorded, and stored prices halve on 2026-11-06."""
    conn, fb, _ = env
    with patch.object(bk, "stored_splits", return_value=set()), \
         patch.object(bk, "checks_table_exists", return_value=True), \
         patch.object(bk, "stored_closes", return_value=halved_at(4)) as sc, \
         patch.object(bk, "fetch_splits", return_value=[Split(NOV[4], 2.0)]), \
         patch.object(bk, "fetch_history", return_value=YahooHistory([Split(NOV[4], 2.0)], [])) as fh:
        yield conn, fb, sc, fh


def test_recent_mode_records_a_split_when_no_bars_are_missing(db):
    conn, fb, _, _ = db
    with patch.object(bk, "existing_dates", return_value=set(NOV)):
        r = bk.process_recent("X", NOV, NOV[0], NOV[-1], True)
    fb.assert_not_called()
    assert r["skipped"] == "complete" and r["splits_to_write"] == 1
    assert writes(conn, "stock_splits") == [[{"symbol": "X", "ex": NOV[4], "ratio": 2.0}]]
    assert not writes(conn, "ohlcv_daily")
    [check] = writes(conn, "split_checks")
    assert check["symbol"] == "X" and check["listed"] == 1
    assert abs((datetime.now(ET) - check["at"]).total_seconds()) < 60


def test_recent_mode_records_a_split_when_yahoo_has_no_bars_yet(db):
    conn, fb, _, _ = db
    fb.return_value = pd.DataFrame(columns=["symbol", "date", "open", "high", "low", "close", "volume"])
    r = bk.process_recent("X", NOV, NOV[0], NOV[-1], True)
    assert r["skipped"] == "no yahoo data" and r["splits_to_write"] == 1
    assert len(writes(conn, "stock_splits")) == 1


@pytest.mark.parametrize("apply", [False, True])
def test_bars_filled_by_the_same_run_can_confirm_a_split(db, apply):
    conn, fb, sc, _ = db
    sc.return_value = closes(100.0, 100.0, 100.0, 100.0)
    fb.return_value = pd.DataFrame({"symbol": "X", "date": NOV[4:6], "open": 50.0, "high": 50.0, "low": 50.0,
                                    "close": 50.0, "volume": 1.0})
    with patch.object(bk, "existing_dates", return_value=set(NOV[:4])):
        r = bk.process_recent("X", NOV[:6], NOV[0], NOV[5], apply)
    assert r["splits_to_write"] == 1 and r["unconfirmed"] == [] and r["to_insert"] == 2
    assert bool(conn.execute.call_args_list) is apply


def test_dry_runs_write_nothing(db):
    conn, fb, _, _ = db
    assert bk.refresh_splits("X", False)["splits_to_write"] == 1
    bk.process_recent("X", NOV, NOV[0], NOV[-1], False)
    fb.return_value = pd.DataFrame(columns=["symbol", "date", "open", "high", "low", "close", "volume"])
    bk.process_recent("X", NOV, NOV[0], NOV[-1], False)
    conn.execute.assert_not_called()


def test_empty_yahoo_history_writes_nothing_not_even_a_check(db):
    conn, _, _, fh = db
    fh.side_effect = NoYahooData("empty")
    with pytest.raises(NoYahooData):
        bk.refresh_splits("X", True)
    conn.execute.assert_not_called()


def test_a_history_without_splits_is_a_check(db):
    conn, _, _, fh = db
    fh.return_value = YahooHistory([], [])
    bk.refresh_splits("X", True)
    assert not writes(conn, "stock_splits") and writes(conn, "split_checks")[0]["listed"] == 0


def test_without_the_splits_table_yahoo_is_not_called(db):
    conn, _, _, fh = db
    with patch.object(bk, "stored_splits", return_value=None):
        r = bk.refresh_splits("X", True)
    assert r["splits_skipped"] and "splits" not in r
    fh.assert_not_called()
    conn.execute.assert_not_called()


def test_without_the_checks_table_splits_are_still_recorded(db):
    conn, _, _, _ = db
    with patch.object(bk, "checks_table_exists", return_value=False):
        bk.refresh_splits("X", True)
    assert writes(conn, "stock_splits") and not writes(conn, "split_checks")


def test_an_unconfirmed_split_is_printed_and_never_written(db, capsys):
    conn, _, sc, _ = db
    sc.return_value = closes(*[100.0] * 10)  # e.g. LTC the coin against Yahoo's LTC Properties
    r = bk.refresh_splits("LTC", True)
    assert r["unconfirmed"] == [(str(NOV[4]), 2.0)] and r["splits_to_write"] == 0
    assert not writes(conn, "stock_splits")
    assert "unconfirmed: LTC 2026-11-06 ratio 2.0" in capsys.readouterr().out


HOLE = [date(2026, 5, d) for d in (4, 5, 6)] + NOV


@pytest.mark.parametrize(
    ("stored", "split", "want"),
    [
        (halved_at(4), Split(NOV[4], 2.0), "confirmed"),
        (halved_at(4), Split(NOV[6], 2.0), "confirmed"),  # two sessions late
        (halved_at(4), Split(NOV[2], 2.0), "confirmed"),  # two sessions early
        (halved_at(4), Split(NOV[7], 2.0), "unconfirmed"),  # three
        (halved_at(4), Split(NOV[4], 10.0), "unconfirmed"),  # wrong size
        (halved_at(4), Split(NOV[4], 0.5), "unconfirmed"),  # wrong way
        (closes(10.0, 10.0, 10.0, 200.0, 200.0), Split(NOV[3], 0.05), "confirmed"),  # 1-for-20 reverse
        (closes(*[100.0] * 4, *[66.0] * 6), Split(NOV[4], 1.5), "confirmed"),
        (closes(*[100.0] * 10), Split(NOV[4], 1.5), "unconfirmed"),
        (halved_at(4), Split(NOV[0], 3.0), "ignored"),  # on the first stored bar
        (halved_at(4), Split(date(2020, 1, 1), 3.0), "ignored"),
        (halved_at(4), Split(date(2026, 11, 20), 3.0), "pending"),  # no bar after it yet
        ([], Split(NOV[4], 2.0), "ignored"),
        # 100 before a six-month hole, then 35: nearer to a quarter than to no change; 80 is not
        (closes(100.0, 100.0, 100.0, *[35.0] * 10, days=HOLE), Split(date(2026, 8, 3), 4.0), "confirmed"),
        (closes(100.0, 100.0, 100.0, *[80.0] * 10, days=HOLE), Split(date(2026, 8, 3), 4.0), "unconfirmed"),
    ],
)
def test_split_support(stored, split, want):
    assert bk.split_support(stored, split) == want


def moves(conn):
    return writes(conn, "split_checks")[0]["moves"]


def test_a_move_yahoo_shows_too_is_recorded_as_real(db):
    conn, _, _, fh = db
    fh.return_value = YahooHistory([], halved_at(4))
    bk.refresh_splits("X", True)
    assert moves(conn) == [NOV[4]]


def test_ten_for_one_split_on_a_ticker_yahoo_maps_elsewhere_is_not_a_real_move(db):
    """The other company has its own quiet prices and no splits."""
    from src.market.quality import SplitCheck
    from src.market.vitals import compute_vitals
    from tests._vitals_helpers import END, jump_at, walk

    conn, _, sc, fh = db
    bars = jump_at(walk(320), 300, 0.1)
    sc.return_value = [(b.d, b.c) for b in bars]
    fh.return_value = YahooHistory([], [(b.d, b.c) for b in walk(320, 9)])
    bk.refresh_splits("X", True)
    assert moves(conn) == []
    check = SplitCheck(END + timedelta(days=1), (), frozenset(moves(conn)))
    assert compute_vitals(bars, check=check)["status"] == "withheld"


@pytest.mark.parametrize(
    ("yahoo", "real"),
    [
        (halved_at(4), True),
        (closes(*[300.0] * 4, *[150.0] * 6), True),  # only the change counts, not the level
        (halved_at(6), True),  # two sessions apart
        (halved_at(7), False),  # three
        (closes(*[100.0] * 10), False),
        (closes(*[50.0] * 4, *[100.0] * 6), False),  # the other way
        (closes(*[100.0] * 4, *[80.0] * 6), False),  # a 20% drop does not vouch for a 50% one
        ([], False),
        (halved_at(4)[5:], False),  # Yahoo's history starts later
    ],
)
def test_real_moves_need_the_same_move_at_yahoo(yahoo, real):
    assert bk.real_moves(halved_at(4), yahoo, [], []) == ([NOV[4]] if real else [])


def test_real_moves_are_judged_after_the_recorded_splits():
    """2-for-1 on the day the price really halved: raw x0.25, Yahoo x0.5, and x0.5 on our page."""
    ours = closes(*[100.0] * 4, *[25.0] * 6)
    assert bk.real_moves(ours, halved_at(4), [Split(NOV[4], 2.0)], []) == [NOV[4]]
    assert bk.real_moves(ours, halved_at(4), [], []) == []
    assert bk.real_moves(halved_at(4), closes(*[50.0] * 10), [Split(NOV[4], 2.0)], []) == []


def test_small_moves_and_holes_are_not_listed():
    assert bk.real_moves(closes(*[100.0] * 4, *[75.0] * 6), closes(*[100.0] * 4, *[75.0] * 6), [], []) == []
    holed = closes(100.0, 100.0, 100.0, *[35.0] * 10, days=HOLE)
    assert bk.real_moves(holed, holed, [], []) == []


def test_an_unconfirmed_split_holds_back_only_the_jump_it_resembles(db):
    """Yahoo's prices show both moves, but it also lists a 2-for-1 five sessions after the first."""
    conn, _, sc, fh = db
    days = NOV + [date(2026, 12, d) for d in (1, 2, 3)]
    fill = [NOV[-1] + timedelta(days=i) for i in (3, 5, 7, 10, 12, 14)]
    days = sorted({*days, *fill})
    ours = [(d, 100.0 if d < NOV[4] else 50.0 if d < date(2026, 12, 2) else 25.0) for d in days]
    sc.return_value = ours
    fh.return_value = YahooHistory([Split(NOV[9], 2.0)], ours)
    bk.refresh_splits("X", True)
    assert not writes(conn, "stock_splits")
    assert moves(conn) == [date(2026, 12, 2)]
    assert (datetime.now(ET) - writes(conn, "split_checks")[0]["at"]).total_seconds() < 60


def test_full_history_mode_still_writes_what_yahoo_lists(db):
    conn, _, sc, _ = db
    sc.return_value = closes(*[100.0] * 10)
    bk.process("X", NOV[0], NOV[-1], True, None)
    assert writes(conn, "stock_splits") and not writes(conn, "split_checks")


def test_positions_are_split_into_held_and_crypto_by_type_and_name():
    rows = [_row(symbol="NVDA", asset_type="Common Stock", quantity=3), _row(symbol="BTC", asset_type=None, quantity=1),
            _row(symbol="LTC", asset_type="Cryptocurrency", quantity=2), _row(symbol="UNI", asset_type="crypto", quantity=0),
            _row(symbol="SOLD", asset_type="Common Stock", quantity=0), _row(symbol="SHRT", asset_type=None, quantity=-5)]
    with patch.object(bk, "execute_sql", return_value=rows):
        assert bk.position_symbols() == ({"NVDA", "SHRT"}, {"LTC", "UNI", "BTC"})


def test_moved_symbols_over_30_percent_including_the_window_edge():
    def s(sym, *values):
        return [_row(symbol=sym, date=d, close=c) for d, c in zip(_days(6, 9, 10), values, strict=True)]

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
    monkeypatch.setattr(bk, "traded_symbols", lambda: ["AAA", "LTC", "MOVE", "SPY"])
    monkeypatch.setattr(bk, "position_symbols", lambda: ({"AAA", "HELD"}, {"LTC"}))
    monkeypatch.setattr(bk, "moved_symbols", lambda start: {"MOVE", "OTHER", "LTC"})
    monkeypatch.setattr(bk, "stored_symbols", lambda: ["AAA", "LTC", "OLD", "SPY"])
    monkeypatch.setattr(bk, "stored_splits", lambda s: set())
    monkeypatch.setattr(bk, "checks_table_exists", lambda: True)
    monkeypatch.setattr(bk, "trading_calendar", lambda start, end: _days(9, 10))
    monkeypatch.setattr(bk, "last_completed_session_date", lambda: date(2026, 11, 10))
    monkeypatch.setattr(bk, "process", lambda sym, *a: seen.append(("full", sym)) or {"symbol": sym})
    monkeypatch.setattr(bk, "process_recent", lambda sym, *a: seen.append(("recent", sym)) or {"symbol": sym})
    monkeypatch.setattr(bk, "refresh_splits", lambda sym, apply: seen.append(("splits", sym, apply)) or {"symbol": sym})

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["x", *argv])
        return bk.main()

    return run, seen


def test_nightly_covers_held_and_moved_symbols_movers_first_without_crypto(cli):
    run, seen = cli
    assert run("--all-traded", "--recent-days", "10", "--apply") == 0
    assert seen == [("recent", "MOVE"), ("splits", "OTHER", True),
                    ("recent", "AAA"), ("splits", "HELD", True), ("recent", "SPY")]


def test_nightly_with_named_symbols_touches_only_those(cli):
    run, seen = cli
    assert run("--symbols", "AAA,LTC", "--recent-days", "10") == 0
    assert seen == [("recent", "AAA")]


def test_full_history_mode_fetches_traded_stocks_only(cli, capsys):
    run, seen = cli
    assert run("--all-traded", "--apply") == 0
    assert seen == [("full", "AAA"), ("full", "MOVE"), ("full", "SPY")]  # LTC is a coin by type
    assert "SPLIT CHECK" not in capsys.readouterr().out


def test_splits_only_covers_every_stored_symbol_and_is_dry_by_default(cli):
    run, seen = cli
    assert run("--splits-only") == 0
    assert seen == [("splits", "AAA", False), ("splits", "OLD", False), ("splits", "SPY", False)]
    seen.clear()
    assert run("--splits-only", "--symbols", "OLD,BTC,LTC", "--apply") == 0
    assert seen == [("splits", "OLD", True)]


@pytest.mark.parametrize(("splits", "checks", "named"), [(None, True, "082"), (set(), False, "083")])
def test_splits_only_needs_both_tables(cli, monkeypatch, capsys, splits, checks, named):
    run, seen = cli
    monkeypatch.setattr(bk, "stored_splits", lambda s: splits)
    monkeypatch.setattr(bk, "checks_table_exists", lambda: checks)
    assert run("--splits-only", "--apply") == 1
    assert seen == [] and named in capsys.readouterr().out


def outcomes(monkeypatch, n, failed=0, no_data=0):
    """`n` stored symbols: the first `failed` raise, the next `no_data` have no Yahoo history."""
    names = [f"S{i:02d}" for i in range(n)]
    monkeypatch.setattr(bk, "stored_symbols", lambda: names)
    monkeypatch.setattr(bk, "traded_symbols", lambda: names)
    monkeypatch.setattr(bk, "position_symbols", lambda: (set(), set()))
    monkeypatch.setattr(bk, "moved_symbols", lambda start: set())

    def one(sym, *a):
        i = names.index(sym)
        if i < failed:
            raise ValueError("boom")
        if i < failed + no_data:
            raise NoYahooData("empty")
        return {"symbol": sym, "splits": [], "unconfirmed": [("2026-01-02", 3.0)] if i == n - 1 else [],
                "splits_to_write": 2 if i == n - 2 else 0}

    monkeypatch.setattr(bk, "process_recent", one)
    monkeypatch.setattr(bk, "refresh_splits", one)


MODES = [("--splits-only",), ("--all-traded", "--recent-days", "10")]


@pytest.mark.parametrize("args", MODES)
@pytest.mark.parametrize(("failed", "no_data", "code"), [(0, 0, 0), (2, 0, 0), (1, 1, 0), (0, 2, 0), (2, 1, 1), (0, 3, 1), (19, 0, 1)])
def test_exit_code_is_1_above_10_percent_failed_or_no_data(cli, monkeypatch, capsys, args, failed, no_data, code):
    run, _ = cli
    outcomes(monkeypatch, 20, failed, no_data)
    monkeypatch.setattr(bk, "mark_no_data", lambda sym: None)
    assert run(*args, "--apply") == code
    last = capsys.readouterr().out.strip().splitlines()[-1]
    written = 0 if failed == 19 else 2
    assert last == (f"SPLIT CHECK: checked {20 - failed - no_data}, no data {no_data}, failed {failed}, "
                    f"unconfirmed 1, written {written}")


def test_last_line_of_a_dry_run_says_nothing_was_written(cli, monkeypatch, capsys):
    run, _ = cli
    outcomes(monkeypatch, 20, 1, 1)
    assert run("--splits-only") == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert out[-1] == "SPLIT CHECK: checked 18, no data 1, failed 1, unconfirmed 1, written 0 (dry run, 2 to write)"
    assert "FAILED symbols: S00" in out and "NO DATA symbols: S01" in out


def test_some_symbol_selection_is_still_required(cli):
    run, _ = cli
    with pytest.raises(SystemExit) as e:
        run("--apply")
    assert e.value.code == 2


@pytest.mark.parametrize("mode", [(), ("--only-missing-since", "5"), ("--recent-days", "10"), ("--splits-only",)])
@pytest.mark.parametrize("pick", [("--all-traded",), ("--symbols", "AAA,BTC,LTCX,MOVE,SPY")])
def test_every_mode_leaves_coins_out_by_name_and_type_and_says_which(cli, monkeypatch, capsys, mode, pick):
    """BTC is on the name list; LTCX is a coin only by its position's asset type."""
    run, seen = cli
    monkeypatch.setattr(bk, "traded_symbols", lambda: ["AAA", "BTC", "LTCX", "MOVE", "SPY"])
    monkeypatch.setattr(bk, "position_symbols", lambda: (set(), {"BTC", "LTCX", "HELDCOIN"}))
    monkeypatch.setattr(bk, "moved_symbols", lambda start: {"LTCX"})
    assert run(*pick, *mode, "--apply") == 0
    assert {s[1] for s in seen} == {"AAA", "MOVE", "SPY"}
    assert "left out as crypto: BTC, LTCX" in capsys.readouterr().out.splitlines()


def test_no_coins_no_line(cli, monkeypatch, capsys):
    run, _ = cli
    assert run("--symbols", "AAA", "--apply") == 0
    assert "left out as crypto" not in capsys.readouterr().out


@pytest.mark.parametrize("mode", [(), ("--recent-days", "10"), ("--splits-only",)])
def test_hype_ltc_and_uni_write_nothing_with_ltc_and_uni_sold(env, monkeypatch, capsys, mode):
    """The owner's orders hold three coins; only HYPE still has a position, so only the name list
    knows LTC (also LTC Properties) and UNI."""
    conn, fb, sql = env

    def fake(query, *a, **k):
        if "FROM orders" in query:
            return [_row(symbol=s) for s in ("HYPE", "LTC", "RKLB", "UNI")]
        if "FROM positions" in query:
            return [_row(symbol="HYPE", asset_type="Cryptocurrency", quantity=4), _row(symbol="RKLB", asset_type="Common Stock", quantity=1)]
        if "DISTINCT symbol FROM ohlcv_daily" in query:
            return [_row(symbol=s) for s in ("HYPE", "LTC", "RKLB", "UNI")]
        return [_row(ok=True)] if "to_regclass" in query else []

    sql.side_effect = fake
    history = MagicMock(return_value=YahooHistory([], []))
    monkeypatch.setattr(bk, "fetch_history", history)
    monkeypatch.setattr(bk, "stored_splits", lambda s: set())
    monkeypatch.setattr(bk._script_env, "bootstrap", lambda: None)
    pick = () if mode == ("--splits-only",) else ("--all-traded",)
    monkeypatch.setattr(sys, "argv", ["x", *pick, *mode, "--apply"])
    assert bk.main() == 0
    coins = {"HYPE", "LTC", "UNI"}
    asked = {c.args[0] for c in (*fb.call_args_list, *history.call_args_list, *bk.fetch_splits.call_args_list)}
    written = {row["symbol"] for c in conn.execute.call_args_list
               for row in (c.args[1] if isinstance(c.args[1], list) else [c.args[1]])}
    assert "RKLB" in asked and not asked & coins
    assert "RKLB" in written and not written & coins
    assert "left out as crypto: HYPE, LTC, UNI" in capsys.readouterr().out


def test_stored_symbols():
    with patch.object(bk, "execute_sql", return_value=[_row(symbol="OLD"), _row(symbol="AAA")]):
        assert bk.stored_symbols() == ["AAA", "OLD"]


def test_stored_closes_skips_unusable_prices():
    rows = [_row(date=d, close=c) for d, c in zip(NOV, (1.0, float("nan"), 0, 2.0), strict=False)]
    with patch.object(bk, "execute_sql", return_value=rows):
        assert bk.stored_closes("X") == [(NOV[0], 1.0), (NOV[3], 2.0)]


def test_calendar_falls_back_to_stored_days_when_yahoo_is_down():
    with patch.object(bk, "fetch_raw_daily_bars", side_effect=NoYahooData("empty")), \
         patch.object(bk, "existing_dates", return_value=set(_days(9, 10))):
        assert bk.trading_calendar(date(2026, 11, 9), date(2026, 11, 11)) == _days(9, 10)


# --- full-history mode says what it could not get (F2) ------------------------------------
def full_outcomes(monkeypatch, n, empty=0, raises=0, failed=0):
    """`n` traded symbols: `empty` with no Yahoo bars, `raises` with no Yahoo history, `failed`, then good ones."""
    names = [f"S{i:02d}" for i in range(n)]
    monkeypatch.setattr(bk, "traded_symbols", lambda: names)

    def one(sym, *a):
        i = names.index(sym)
        if i < empty:
            return {"symbol": sym, "yahoo_bars": 0, "to_insert": 0, "splits": [], "splits_to_write": 0}
        if i < empty + raises:
            raise NoYahooData("empty")
        if i < empty + raises + failed:
            raise ValueError("boom")
        return {"symbol": sym, "yahoo_bars": 9, "to_insert": 5, "splits": [], "splits_to_write": 1}

    monkeypatch.setattr(bk, "process", one)


def test_full_history_names_symbols_without_data_on_the_last_line(cli, monkeypatch, capsys):
    run, _ = cli
    full_outcomes(monkeypatch, 20, empty=1, raises=1)
    assert run("--all-traded", "--apply") == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == (
        "BACKFILL: fetched 18, skipped 0, no data 2 (S00, S01), failed 0, bars written 90, splits written 18")
    assert run("--all-traded") == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == (
        "BACKFILL: fetched 18, skipped 0, no data 2 (S00, S01), failed 0, bars written 0 (dry run, 90 to write), "
        "splits written 0 (dry run, 18 to write)")


@pytest.mark.parametrize(("empty", "raises", "failed", "code"), [(0, 0, 0, 0), (2, 0, 0, 0), (3, 0, 0, 1), (2, 1, 0, 1), (0, 0, 1, 1), (20, 0, 0, 1)])
def test_full_history_exit_code(cli, monkeypatch, empty, raises, failed, code):
    """1 above 10% without data, and, as before, for any symbol that failed."""
    run, _ = cli
    full_outcomes(monkeypatch, 20, empty, raises, failed)
    assert run("--all-traded", "--apply") == code


def test_full_history_counts_up_to_date_symbols_as_skipped(cli, monkeypatch, capsys):
    run, _ = cli
    monkeypatch.setattr(bk, "traded_symbols", lambda: ["A"])
    monkeypatch.setattr(bk, "process", lambda sym, *a: {"symbol": sym, "skipped": "recent", "to_insert": 0, "splits": []})
    assert run("--all-traded", "--only-missing-since", "5") == 0
    assert "fetched 0, skipped 1, no data 0" in capsys.readouterr().out


# --- what the withheld sentence needs to know (F4) ---------------------------------------
def test_a_check_records_how_far_our_bars_went(db):
    conn, _, _, _ = db
    bk.refresh_splits("X", True)
    assert writes(conn, "split_checks")[0]["through"] == NOV[-1]


@pytest.mark.parametrize(
    ("mode", "apply", "table"),
    [(MODES[0], True, True), (MODES[0], False, True), (MODES[1], True, True), (MODES[1], False, True), (MODES[1], True, False)],
)
def test_no_data_is_marked_without_counting_as_a_check(env, cli, monkeypatch, mode, apply, table):
    run, _ = cli
    conn, _, _ = env
    outcomes(monkeypatch, 20, failed=1, no_data=1)
    monkeypatch.setattr(bk, "checks_table_exists", lambda: table)
    assert run(*mode, *(["--apply"] if apply else [])) == 0
    if not (apply and table):
        conn.execute.assert_not_called()
        return
    [call] = conn.execute.call_args_list  # S01 only: a failure says nothing about Yahoo's data
    assert call.args[1]["symbol"] == "S01"
    assert "no_data_at" in str(call.args[0]) and "checked_at" not in str(call.args[0])


def test_a_mark_that_cannot_be_written_does_not_stop_the_run(cli, monkeypatch, capsys):
    run, _ = cli
    outcomes(monkeypatch, 20, no_data=1)

    def boom(sym):
        raise RuntimeError("db is busy")

    monkeypatch.setattr(bk, "mark_no_data", boom)
    assert run("--splits-only", "--apply") == 0
    assert "checked 19, no data 1, failed 0" in capsys.readouterr().out


def test_a_successful_check_removes_the_no_data_mark():
    assert "no_data_at = NULL" in bk.UPSERT_CHECK_SQL


def test_full_history_mode_marks_nothing(env, cli, monkeypatch):
    run, _ = cli
    conn, _, _ = env
    full_outcomes(monkeypatch, 20, raises=1)
    assert run("--all-traded", "--apply") == 0
    conn.execute.assert_not_called()
