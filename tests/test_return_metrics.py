"""Returns and volatility from stored bars, and when Yahoo is asked instead."""

from datetime import date, timedelta
from unittest.mock import patch

import pytest

from src import return_metrics as rm
from src.yahoo_history import Split
from tests._budget_world import Row

TODAY = date(2026, 12, 15)


def weekdays(count, last=date(2026, 12, 14)):
    out, d = [], last
    while len(out) < count:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def series(closes, last=date(2026, 12, 14)):
    return list(zip(weekdays(len(closes), last), closes, strict=False))


def stored(bars, splits=None):
    rows = [Row(symbol=s, date=d, close=c) for s, b in bars.items() for d, c in b]
    with (
        patch.object(rm, "execute_sql", return_value=rows) as sql,
        patch.object(rm, "load_splits_by_symbol", return_value=splits or {}),
    ):
        out = rm.stored_return_metrics(list(bars), today=TODAY)
    assert sql.call_count == 1
    return out


def test_returns_count_sessions_back_from_the_last_close():
    closes = [100.0 + i * 0.1 for i in range(253)]
    got = stored({"AAPL": series(closes)})["AAPL"]
    for field, n in (("return1w", 5), ("return1m", 21), ("return3m", 63), ("return1y", 252)):
        assert got[field] == round((closes[-1] / closes[-1 - n] - 1) * 100, 2)


def test_volatility_matches_the_pandas_formula_it_replaces():
    import numpy as np
    import pandas as pd

    closes = [100 + 5 * np.sin(i / 3) + i * 0.05 for i in range(120)]
    got = rm.metrics_from_closes(series(closes))
    for field, n in (("volatility30d", 30), ("volatility90d", 90)):
        daily = pd.Series(closes).iloc[-n:].pct_change().dropna()
        assert got[field] == round(float(daily.std() * np.sqrt(252) * 100), 2)


def test_a_short_history_answers_only_what_it_can():
    got = stored({"IPO": series([10.0, 11, 12, 13, 14, 15]), "NEW": series([10.0, 11, 12])})
    assert got["IPO"]["return1w"] == 50.0
    assert got["IPO"]["return1m"] is None and got["IPO"]["volatility30d"] is None
    assert got["NEW"] is None


def test_a_recorded_split_is_not_a_crash():
    bars = series([1000.0, 1000, 1000, 1000, 100, 101, 102])
    ex = bars[4][0]
    assert stored({"NVDA": bars}, {"NVDA": [Split(ex, 10.0)]})["NVDA"]["return1w"] == 2.0


def test_an_unrecorded_split_like_jump_is_left_to_yahoo():
    assert stored({"NVDA": series([1000.0, 1000, 1000, 1000, 100, 101, 102])})["NVDA"] is None


def test_a_window_with_missing_bars_is_none():
    old = series([100.0] * 60, last=date(2026, 11, 20))
    # every window reaches back over the hole, so nothing is left and Yahoo is asked
    assert stored({"GAP": old + series([100.0, 101, 102], last=date(2026, 12, 14))})["GAP"] is None
    old = series([100.0] * 60, last=date(2026, 12, 2))
    assert stored({"OK": old + series([100.0, 101, 102], last=date(2026, 12, 14))})["OK"]["return1w"] == 2.0


def test_a_feed_that_stopped_is_left_to_yahoo():
    assert stored({"OLD": series([100.0 + i for i in range(30)], last=date(2026, 12, 8))})["OLD"] is None
    assert stored({"OK": series([100.0 + i for i in range(30)], last=date(2026, 12, 9))})["OK"] is not None


def test_bad_closes_are_skipped():
    bars = series([100.0, 100, 100, float("nan"), 0.0, 100, 100, 110])
    assert stored({"X": bars})["X"]["return1w"] == 10.0


YAHOO = {"return1w": 9.0, "return1m": 8.0, "return3m": 7.0, "return1y": None, "volatility30d": 6.0, "volatility90d": 5.0}


def test_stored_numbers_win_and_yahoo_fills_the_rest():
    mine = {"return1w": 1.0, "return1m": None, "return3m": None, "return1y": None, "volatility30d": None, "volatility90d": None}
    with (
        patch.object(rm, "stored_return_metrics", return_value={"IPO": mine, "GONE": None}),
        patch.object(rm, "get_yahoo_return_metrics", side_effect=lambda syms, wait: dict.fromkeys(syms, YAHOO)) as yahoo,
    ):
        week = rm.get_return_metrics_batch(["IPO", "GONE", "BTC"])
        assert yahoo.call_args.args == (["BTC", "GONE"], 0)  # IPO's week is stored: not asked
        assert week == {"IPO": mine, "GONE": YAHOO, "BTC": YAHOO}

        page = rm.get_return_metrics_batch(["IPO"], need=("return1w", "return1m"), wait=1.0)
        assert yahoo.call_args.args == (["IPO"], 1.0)
        assert page["IPO"] == {**YAHOO, "return1w": 1.0}


def test_crypto_is_never_looked_up_in_the_bars():
    with patch.object(rm, "execute_sql", side_effect=AssertionError("no SQL for crypto")), patch.object(
        rm, "get_yahoo_return_metrics", return_value={"BTC": YAHOO}
    ):
        assert rm.get_return_metrics_batch(["BTC"]) == {"BTC": YAHOO}


def test_a_database_error_is_no_returns_and_not_a_yahoo_call_per_holding():
    with patch.object(rm, "execute_sql", side_effect=RuntimeError("db")), patch.object(
        rm, "get_yahoo_return_metrics", return_value={}
    ) as yahoo:
        assert rm.get_return_metrics_batch(["AAPL", "BTC"]) == {}
    yahoo.assert_called_once_with(["BTC"], 0)


@pytest.mark.parametrize("split_like", [0.5, 2.0])
def test_a_real_halving_or_doubling_is_also_checked_with_yahoo(split_like):
    """Stored bars alone cannot tell it from a 2-for-1; Yahoo's adjusted history can."""
    assert stored({"X": series([100.0] * 10 + [100 * split_like] * 3)})["X"] is None
