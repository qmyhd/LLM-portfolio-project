from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from src.trade_story import prices
from src.trade_story.prices import (
    Bar,
    adjust_factor,
    adjust_price,
    adjust_quantity,
    et_parts,
    fill_index,
    forward,
    gaps,
    load_bars,
    ref_index,
)
from src.yahoo_history import Split

ET = ZoneInfo("America/New_York")


def _week_bars():
    days = [date(2026, 3, 2) + timedelta(days=k) for k in (0, 1, 2, 3, 4, 7, 8, 9, 10, 11)]
    return [Bar(d, 10.0 + i, 11.0 + i, 9.0 + i) for i, d in enumerate(days)]


def test_ref_index_weekend_after_close_and_dst():
    bars = _week_bars()
    idx = {b.d: i for i, b in enumerate(bars)}
    assert ref_index(bars, datetime(2026, 3, 7, 12, 0, tzinfo=ET)) == idx[date(2026, 3, 6)]
    assert ref_index(bars, datetime(2026, 3, 11, 16, 5, tzinfo=ET)) == idx[date(2026, 3, 11)]
    assert ref_index(bars, datetime(2026, 3, 11, 15, 59, tzinfo=ET)) == idx[date(2026, 3, 10)]
    # DST change day: 03:30 ET on Sunday 3/8 (UTC-4 already)
    assert ref_index(bars, datetime(2026, 3, 8, 3, 30, tzinfo=ET)) == idx[date(2026, 3, 6)]
    assert ref_index(bars, datetime(2026, 3, 2, 9, 0, tzinfo=ET)) is None


def test_ref_index_none_when_in_gap():
    bars = [Bar(date(2026, 1, 5), 1, 1, 1), Bar(date(2026, 3, 5), 1, 1, 1)]
    assert ref_index(bars, datetime(2026, 2, 20, 12, 0, tzinfo=ET)) is None


def test_et_parts_converts_utc():
    assert et_parts(datetime(2026, 3, 8, 7, 30, tzinfo=ZoneInfo("UTC"))) == (date(2026, 3, 8), 3)


def test_adjust_helpers():
    sp = [Split(date(2026, 1, 6), 0.1)]
    assert adjust_factor(sp, date(2026, 1, 5)) == 10
    assert adjust_factor(sp, date(2026, 1, 6)) == 1
    assert adjust_price(1.0, date(2026, 1, 5), sp) == 10
    assert adjust_quantity(10, date(2026, 1, 5), sp) == 1


def _rows(data):
    return [SimpleNamespace(_mapping=m) for m in data]


def test_returns_across_reverse_split_are_flat():
    raw = [
        {"date": date(2026, 1, 5), "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0},
        {"date": date(2026, 1, 6), "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0},
    ]
    splits = [{"ex_date": date(2026, 1, 6), "ratio": 0.1}]

    def fake(sql, params=None, fetch_results=False):
        return _rows(splits if "stock_splits" in sql else raw)

    with patch.object(prices, "execute_sql", side_effect=fake):
        bars = load_bars("GDXD")
    assert [round(b.c, 6) for b in bars] == [10.0, 10.0]
    assert round(bars[0].h, 6) == 10.0
    assert forward(bars, 0, 1, bars[0].c).ret == 0


def test_forward_gap_and_not_yet():
    start = date(2026, 1, 1)
    bars = [Bar(start + timedelta(days=3 * k), 1.0, 1.0, 1.0) for k in range(21)]
    f = forward(bars, 0, 20, 1.0)
    assert f.why == "price gap" and f.ret is None
    assert forward(bars, 15, 10, 1.0).why == "not yet"
    ok = forward(bars, 0, 2, 0.5)
    assert ok.ret == 1.0 and ok.j == 2 and ok.why is None


def test_gaps():
    bars = [Bar(date(2026, 1, 1), 1, 1, 1), Bar(date(2026, 1, 7), 1, 1, 1), Bar(date(2026, 1, 14), 1, 1, 1)]
    assert gaps(bars) == [(date(2026, 1, 7), date(2026, 1, 14))]


def test_fill_index_after_hours_same_day():
    bars = _week_bars()
    idx = {b.d: i for i, b in enumerate(bars)}
    # 20:30 ET Wednesday, which is already the next UTC day
    ts = datetime(2026, 3, 11, 20, 30, tzinfo=ET).astimezone(ZoneInfo("UTC"))
    assert fill_index(bars, ts) == idx[date(2026, 3, 11)]
    assert fill_index(bars, datetime(2026, 3, 1, 12, 0, tzinfo=ET)) is None


def test_load_bars_is_empty_for_crypto():
    """F3: Yahoo maps crypto tickers to unrelated equities; the story shows "no price data"."""
    from unittest.mock import patch as _patch

    from src.trade_story import prices as _prices

    with _patch.object(_prices, "execute_sql", side_effect=AssertionError("no SQL for crypto")):
        assert _prices.load_bars("SOL") == []
        assert _prices.load_bars("BTC") == []


def _mrow(**kw):
    return SimpleNamespace(_mapping=kw)


def test_load_splits_by_symbol_groups_and_skips_a_missing_table():
    calls = []

    def fake(sql, params=None, fetch_results=False):
        calls.append(sql)
        if "to_regclass" in sql:
            return [_mrow(ok=True)]
        return [
            _mrow(symbol="NVDA", ex_date=date(2024, 6, 10), ratio=10),
            _mrow(symbol="AVGO", ex_date=date(2024, 7, 15), ratio=10),
        ]

    with patch.object(prices, "execute_sql", side_effect=fake):
        got = prices.load_splits_by_symbol(["NVDA", "AVGO", "AAPL"])
    assert got == {"NVDA": [Split(date(2024, 6, 10), 10.0)], "AVGO": [Split(date(2024, 7, 15), 10.0)]}

    with patch.object(prices, "execute_sql", side_effect=AssertionError("remembered")):
        assert prices.load_splits_by_symbol(["NVDA", "AAPL"]) == {"NVDA": got["NVDA"]}

    prices._splits_cache.clear()
    with patch.object(prices, "execute_sql", return_value=[_mrow(ok=False)]) as sql:
        assert prices.load_splits_by_symbol(["NVDA"]) == {}
    assert sql.call_count == 1  # migration 082 not applied: no query on the missing table

    with patch.object(prices, "execute_sql", side_effect=fake):  # and not remembered as "no splits"
        assert prices.load_splits_by_symbol(["NVDA"]) == {"NVDA": got["NVDA"]}

    with patch.object(prices, "execute_sql") as sql:
        assert prices.load_splits_by_symbol([]) == {}
    sql.assert_not_called()


def test_adjust_series_puts_old_closes_on_todays_share_basis():
    splits = [Split(date(2024, 6, 10), 10.0)]
    raw = {"2024-06-07": 1200.0, "2024-06-10": 121.0}
    assert prices.adjust_series(raw, splits) == {"2024-06-07": 120.0, "2024-06-10": 121.0}
    assert prices.adjust_series(raw, []) is raw


def test_load_bars_skips_nan_closes_and_fills_missing_high_low():
    """ohlcv_daily high/low are nullable and numeric can hold NaN; either made /story 500."""
    raw = [
        {"date": date(2026, 1, 5), "high": None, "low": None, "close": 10.0},
        {"date": date(2026, 1, 6), "high": 11.0, "low": 9.0, "close": float("nan")},
        {"date": date(2026, 1, 7), "high": 12.0, "low": float("nan"), "close": 11.0},
    ]

    def fake(sql, params=None, fetch_results=False):
        return _rows([] if "stock_splits" in sql else raw)

    with patch.object(prices, "execute_sql", side_effect=fake):
        bars = load_bars("ABC")
    assert bars == [Bar(date(2026, 1, 5), 10.0, 10.0, 10.0), Bar(date(2026, 1, 7), 11.0, 12.0, 11.0)]
