import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import check_price_health as cph  # noqa: E402


def _weekdays(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_missing_days_uses_spy_calendar():
    spy = _weekdays(date(2026, 3, 2), 10)  # Mon 3/2 .. Fri 3/13
    wed = date(2026, 3, 11)
    sym = [d for d in spy if d != wed and d >= date(2026, 3, 4)]
    out = cph.missing_days(spy, sym)
    assert out == [wed]
    assert all(d >= sym[0] for d in out)  # nothing before first bar


def test_unexplained_move_flagged_unless_split():
    bars = [(date(2026, 1, 5), 10.0), (date(2026, 1, 6), 1.0), (date(2026, 1, 7), 1.1)]
    assert cph.unexplained_moves(bars, set()) == [
        {"date": "2026-01-06", "prev_close": 10.0, "close": 1.0, "move": -0.9}
    ]
    assert cph.unexplained_moves(bars, {date(2026, 1, 6)}) == []
