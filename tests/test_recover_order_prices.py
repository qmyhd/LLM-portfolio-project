import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import recover_order_prices as rop  # noqa: E402

ORDER = {
    "account_id": "a1",
    "symbol": "ABC",
    "action": "BUY",
    "filled_quantity": 100.0,
    "time_executed": datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc),
}


def act(**kw):
    base = {
        "id": "x1",
        "account_id": "a1",
        "symbol": "ABC",
        "activity_type": "BUY",
        "trade_date": datetime(2026, 3, 2, 5, 0, tzinfo=timezone.utc),
        "units": 100.0,
        "price": 12.5,
    }
    base.update(kw)
    return base


def test_match_activity_unique_only():
    assert rop.match_activity(ORDER, [act()]) == "x1"
    assert rop.match_activity(ORDER, [act(), act(id="x2")]) is None
    assert rop.match_activity(ORDER, [act(units=101.0)]) is None
    assert rop.match_activity(ORDER, [act(units=100.4)]) == "x1"
    assert rop.match_activity(ORDER, [act(units=-100.0)]) == "x1"  # abs(units)
    assert rop.match_activity(ORDER, [act(price=0)]) is None
    assert rop.match_activity(ORDER, [act(symbol="ZZZ")]) is None
    assert rop.match_activity(ORDER, [act(account_id="a2")]) is None
    assert rop.match_activity(ORDER, [act(activity_type="SELL")]) is None


def test_match_activity_uses_et_date():
    late = dict(ORDER, time_executed=datetime(2026, 3, 2, 1, 30, tzinfo=timezone.utc))  # 3/1 ET
    assert rop.match_activity(late, [act()]) is None
    assert rop.match_activity(late, [act(trade_date=datetime(2026, 3, 1, 5, tzinfo=timezone.utc))]) == "x1"


def test_one_activity_never_prices_two_orders():
    """Two NaN orders on the same day and size both 'uniquely' match the one activity:
    neither may take its price. An activity already used by an earlier run is spent too."""
    o1 = {**ORDER, "brokerage_order_id": "o1"}
    o2 = {**ORDER, "brokerage_order_id": "o2"}
    o3 = {**ORDER, "brokerage_order_id": "o3", "symbol": "XYZ"}
    cands = {
        "o1": [act(id="x1")],
        "o2": [act(id="x1")],
        "o3": [act(id="x3", symbol="XYZ", price=7.0)],
    }
    assert rop.assign([o1, o2, o3], cands, used=set()) == [("o3", "x3", 7.0)]
    assert rop.assign([o3], cands, used={"x3"}) == []
