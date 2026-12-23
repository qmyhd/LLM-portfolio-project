from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.trade_story import trades
from src.trade_story.prices import Bar
from src.trade_story.trades import (
    LotMatch,
    LotUse,
    StoryOrder,
    default_note_id,
    in_scope,
    load_orders,
    match_lots_fifo,
    min_usd,
    trade_outcome,
)
from src.yahoo_history import Split


def _t(day, hour=15):
    return datetime(2025, 1, day, hour, 0, tzinfo=timezone.utc)


def _o(id, acct, day, action, qty, price):
    return StoryOrder(id, acct, _t(day), action, qty, price)


def _series(start, closes, pad=0.5):
    d, out = start, []
    for c in closes:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(Bar(d, c, c + pad, c - pad))
        d += timedelta(days=1)
    return out


def test_fifo_partial_and_unknown_lots():
    orders = [
        _o("a1", "A", 2, "BUY", 1, 10.0),
        _o("a2", "A", 3, "BUY", 1, 12.0),
        _o("as", "A", 6, "SELL", 1.5, 15.0),
        _o("bs", "B", 7, "SELL", 2, 15.0),
    ]
    m = match_lots_fifo(orders, [])
    a = m["as"]
    assert not a.unknown
    assert [(u.buy_order_id, u.quantity) for u in a.lots] == [("a1", 1.0), ("a2", 0.5)]
    assert m["bs"].unknown and m["bs"].lots == []


def test_fifo_second_sell_uses_remainder_and_oversell_is_unknown():
    orders = [
        _o("b1", "A", 2, "BUY", 2, 10.0),
        _o("s1", "A", 3, "SELL", 1.5, 11.0),
        _o("s2", "A", 6, "SELL", 1, 11.0),
    ]
    m = match_lots_fifo(orders, [])
    assert [u.quantity for u in m["s1"].lots] == [1.5]
    assert m["s2"].unknown and [u.quantity for u in m["s2"].lots] == [0.5]


def test_fifo_quantities_split_adjusted():
    splits = [Split(date(2025, 1, 4), 0.1)]
    orders = [_o("b", "A", 2, "BUY", 10, 1.0), _o("s", "A", 6, "SELL", 1, 11.0)]
    m = match_lots_fifo(orders, splits)["s"]
    assert not m.unknown
    assert len(m.lots) == 1
    assert m.lots[0].quantity == pytest.approx(1.0)
    assert m.lots[0].buy_price == pytest.approx(10.0)


def test_threshold_per_order():
    assert not in_scope(_o("x", "A", 2, "BUY", 1, 4.99), 5.0)
    assert in_scope(_o("x", "A", 2, "BUY", 1, 5.00), 5.0)
    assert in_scope(_o("x", "A", 2, "BUY", 0.5, 10.0), 5.0)
    assert not in_scope(_o("x", "A", 2, "BUY", 1, None), 5.0)


def _rows(*rows):
    return [MagicMock(_mapping=r) for r in rows]


def test_unpriced_orders_excluded_and_counted():
    base = {"account_id": "A", "executed_at": _t(2), "action": "BUY", "quantity": 1}
    rows = _rows(
        {**base, "id": "rec", "price": 20.0},  # SQL already COALESCEd the recovered price
        {**base, "id": "nan", "price": float("nan")},
        {**base, "id": "none", "price": None},
    )
    with patch.object(trades, "execute_sql", return_value=rows) as ex:
        orders = load_orders("RKLB", "swing")
    sql, params = ex.call_args.args[0], ex.call_args.args[1]
    assert "order_price_recovery" in sql and "option_ticker IS NULL" in sql
    assert "acc.bucket = :bucket" in sql and params["bucket"] == "swing"
    assert [o.price for o in orders] == [20.0, None, None]
    scoped = [o for o in orders if in_scope(o, 5.0)]
    assert [o.id for o in scoped] == ["rec"]
    assert len(orders) - len(scoped) == 2


def test_load_orders_no_bucket_has_no_filter():
    with patch.object(trades, "execute_sql", return_value=[]) as ex:
        load_orders("RKLB", None)
    assert "bucket" not in ex.call_args.args[1]


def test_min_usd_default_and_setting():
    with patch.object(trades, "execute_sql", return_value=[]):
        assert min_usd() == 5.0
    with patch.object(trades, "execute_sql", return_value=_rows({"value": 25})):
        assert min_usd() == 25.0


def test_outcome_buy_checkpoints_today_and_not_yet():
    bars = _series(date(2025, 1, 6), [10 + i for i in range(10)])  # fill on bar 0
    o = _o("b", "A", 6, "BUY", 1, 10.0)
    out = trade_outcome(o, bars, [], None)
    wk, mo, q = out["checkpoints"]
    assert wk["label"] == "1 week" and wk["ret"] == pytest.approx(0.5) and wk["close"] == 15
    assert wk["date"] == bars[5].d.isoformat()
    assert mo["ret"] is None and mo["why"] == "not yet" and q["why"] == "not yet"
    assert out["today"]["ret"] == pytest.approx(0.9) and out["today"]["close"] == 19
    assert "lotReturn" not in out


def test_outcome_sell_lot_return_and_range_position():
    bars = _series(date(2025, 1, 6), [10, 12, 14, 16, 18, 20, 22], pad=1)
    o = _o("s", "A", 8, "SELL", 2, 15.0)  # fill bar index 2 (Jan 8)
    lot = LotMatch([LotUse("b1", date(2025, 1, 2), 10.0, 1.0), LotUse("b2", date(2025, 1, 3), 12.0, 1.0)], False)
    out = trade_outcome(o, bars, [], lot)
    assert "today" not in out
    assert out["lotReturn"] == pytest.approx(15.0 / 11.0 - 1)
    lo, hi = 9.0, 23.0
    assert out["rangePosition"] == pytest.approx((15 - lo) / (hi - lo))
    assert trade_outcome(o, bars, [], LotMatch([], True)).get("lotReturn") is None


def test_outcome_no_bars_and_flat_range():
    o = _o("b", "A", 6, "BUY", 1, 10.0)
    out = trade_outcome(o, [], [], None)
    assert out["rangePosition"] is None
    assert all(c["ret"] is None for c in out["checkpoints"])
    flat = [Bar(date(2025, 1, 6), 10, 10, 10)]
    assert trade_outcome(o, flat, [], None)["rangePosition"] is None


def test_outcome_across_reverse_split_is_flat():
    # raw fill $1 before a 1-for-10 reverse split; bars are already adjusted ($10)
    o = StoryOrder("b", "A", datetime(2025, 1, 3, 15, tzinfo=timezone.utc), "BUY", 10, 1.0)
    bars = _series(date(2025, 1, 3), [10.0] * 7, pad=0.0)
    out = trade_outcome(o, bars, [Split(date(2025, 1, 4), 0.1)], None)
    assert out["checkpoints"][0]["ret"] == pytest.approx(0.0)
    assert out["today"]["ret"] == pytest.approx(0.0)


def test_default_note_latest_scored_within_120_days():
    o = StoryOrder("t", "A", datetime(2025, 6, 1, 15, tzinfo=timezone.utc), "BUY", 1, 10.0)

    def n(id, posted, relayed=False, scored=True):
        return {"id": id, "postedAt": posted, "relayed": relayed, "scored": scored}

    z = timezone.utc
    notes = [
        n("old", datetime(2025, 3, 1, tzinfo=z)),  # 92 days
        n("best", datetime(2025, 5, 20, tzinfo=z)),
        n("relayed", datetime(2025, 5, 25, tzinfo=z), relayed=True),
        n("unscored", datetime(2025, 5, 28, tzinfo=z), scored=False),
        n("after", datetime(2025, 6, 2, tzinfo=z)),
        n("tooold", datetime(2024, 12, 1, tzinfo=z)),
    ]
    assert default_note_id(o, notes) == "best"
    assert default_note_id(o, [notes[-1], notes[3], notes[2], notes[4]]) is None
    edge = n("edge", o.executed_at - timedelta(days=120))
    assert default_note_id(o, [edge]) == "edge"
    assert default_note_id(o, [n("late", o.executed_at - timedelta(days=120, seconds=1))]) is None


def test_outcome_lot_return_is_cost_weighted():
    bars = _series(date(2025, 1, 6), [30, 30, 30])
    o = _o("s", "A", 6, "SELL", 2, 30.0)
    lot = LotMatch([LotUse("b1", date(2025, 1, 2), 10.0, 1.0), LotUse("b2", date(2025, 1, 3), 20.0, 1.0)], False)
    assert trade_outcome(o, bars, [], lot)["lotReturn"] == pytest.approx(1.0)  # 30/15 - 1, not 1.25


def test_load_orders_status_includes_partially_filled_case_insensitive():
    with patch.object(trades, "execute_sql", return_value=[]) as ex:
        load_orders("RKLB", None)
    sql = ex.call_args.args[0]
    assert "UPPER(o.status)" in sql and "'PARTIALLY_FILLED'" in sql
    assert "o.filled_quantity > 0" in sql


def test_zero_priced_buy_lot_is_unknown_not_a_crash():
    """F6: a $0 BUY (reward stock, a transfer booked as an order) is a lot with no usable price."""
    orders = [_o("free", "A", 2, "BUY", 1, 0.0), _o("s", "A", 6, "SELL", 1, 15.0)]
    m = match_lots_fifo(orders, [])
    assert m["s"].unknown is True
    out = trade_outcome(orders[1], _series(date(2025, 1, 2), [10] * 10), [], m["s"])
    assert "lotReturn" not in out


def test_zero_priced_buy_in_story_route_is_200():
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from app.auth import require_api_key
    from app.identity import OWNER_VIEWER, resolve_viewer
    from app.main import app
    from app.routes import trade_story as ts

    def fake(sql, params=None, fetch_results=False, **_):
        s = " ".join(str(sql).split())
        rows = []
        if "FROM orders o" in s:
            rows = [
                {"id": "free", "account_id": "A", "executed_at": _t(2), "action": "BUY", "quantity": 1.0, "price": 0.0},
                {"id": "s", "account_id": "A", "executed_at": _t(6), "action": "SELL", "quantity": 1.0, "price": 15.0},
            ]
        elif "FROM owner_settings" in s:
            rows = [{"value": "0"}]
        return [SimpleNamespace(_mapping=m) for m in rows]

    saved = dict(app.dependency_overrides)
    app.dependency_overrides[resolve_viewer] = lambda: OWNER_VIEWER
    app.dependency_overrides[require_api_key] = lambda: None
    ts.clear_story_cache()
    try:
        with patch.object(ts, "execute_sql", fake), patch("src.trade_story.prices.execute_sql", fake), \
             patch.object(trades, "execute_sql", fake):
            r = TestClient(app).get("/stocks/ZZZ/story")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
        ts.clear_story_cache()
    assert r.status_code == 200, r.text
    sell = next(t for t in r.json()["trades"] if t["id"] == "s")
    assert sell["lotUnknown"] is True and sell["lotReturn"] is None and sell["lots"] == []


def test_outcome_range_position_is_clamped_for_a_fill_outside_the_bars():
    """An extended-hours fill (or a recovered price) can sit outside every daily high/low."""
    bars = _series(date(2025, 1, 6), [10, 12, 14, 16, 18, 20, 22], pad=1)
    above = trade_outcome(_o("s", "A", 8, "BUY", 1, 40.0), bars, [], None)
    below = trade_outcome(_o("s", "A", 8, "BUY", 1, 1.0), bars, [], None)
    assert above["rangePosition"] == 1.0
    assert below["rangePosition"] == 0.0
