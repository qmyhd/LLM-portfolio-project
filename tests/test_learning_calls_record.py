import json
from datetime import date

import pytest

from src.learning.calls_record import (
    aggregate,
    badge,
    outcomes,
    time_split,
    verdict_counts,
)


def _dir(call_id, d, rets, posted="2025-04-01", **extra):
    cps = []
    labels = ("1 day", "1 week", "1 month", "3 months")
    dates = ("2025-04-02", "2025-04-08", "2025-05-01", "2025-07-01")
    for label, dt, r in zip(labels, dates, rets, strict=False):
        cps.append({"label": label, "ret": r, "why": None if r is not None else "not yet", "date": dt})
    return {
        "call_id": call_id,
        "symbol": "RKLB",
        "kind": "direction",
        "dir": d,
        "verdict": "right",
        "posted_at": posted,
        "result": {"checkpoints": cps},
        **extra,
    }


ROWS = [
    _dir(1, 1, [0.01, 0.03, 0.10, -0.05], trend="bullish"),
    _dir(2, 1, [-0.01, 0.02, 0.05, 0.20], trend="bullish"),
    _dir(3, -1, [-0.02, -0.04, 0.03, None], trend="bearish"),
    {
        "call_id": 4,
        "kind": "target",
        "verdict": "right",
        "posted_at": "2025-04-01",
        "result": json.dumps({"hitDate": "2025-04-20", "days": 19}),
    },
    {"call_id": 5, "kind": "target", "verdict": "wrong", "posted_at": "2025-01-01", "result": {}},
    {
        "call_id": 6,
        "kind": "zone",
        "verdict": "right",
        "posted_at": "2025-04-01",
        "result": {"touchDate": "2025-04-03", "m1": {"ret": 0.04}, "m3": {"ret": None}},
    },
    {"call_id": 7, "kind": "support", "verdict": "pending", "posted_at": "2026-12-01", "result": {}},
    {"call_id": 8, "kind": "stop", "verdict": "neutral", "posted_at": "2025-04-01", "result": {}},
    {"call_id": 9, "kind": "target", "verdict": "neutral", "posted_at": "2025-04-01", "result": {}},
]


def test_direction_outcomes_per_checkpoint():
    o = outcomes(ROWS[0])
    assert [x.horizon for x in o] == ["1 day", "1 week", "1 month", "3 months"]
    assert [x.hit for x in o] == [True, True, True, False]
    assert [x.rose for x in o] == [True, True, True, False]


def test_direction_skips_missing_returns_and_bearish_hits_on_falls():
    o = outcomes(ROWS[2])
    assert len(o) == 3
    assert [x.hit for x in o] == [True, True, False]


def test_flat_return_is_a_miss():
    o = outcomes(_dir(10, 1, [0.0, None, None, None]))
    assert o[0].hit is False and o[0].rose is False


def test_level_kinds_one_outcome_and_neutral_pending_none():
    assert [(x.horizon, x.hit) for x in outcomes(ROWS[3])] == [("6 months", True)]
    assert [(x.horizon, x.hit) for x in outcomes(ROWS[4])] == [("6 months", False)]
    assert outcomes(ROWS[6]) == [] and outcomes(ROWS[7]) == [] and outcomes(ROWS[8]) == []


def test_aggregate_by_kind_and_horizon():
    groups = {g.key: g for g in aggregate(ROWS, min_n=2)}
    one_month = groups[("direction", "1 month")]
    assert (one_month.n, one_month.hits, one_month.calls) == (3, 2, 3)
    assert one_month.always_long_rate == pytest.approx(1.0)  # every stock rose at 1 month
    assert one_month.interval.low < one_month.rate < one_month.interval.high
    assert groups[("target", "6 months")].n == 2
    assert groups[("target", "6 months")].always_long_rate is None
    # Checkpoints sort in time order, not alphabetically.
    dir_keys = [k[1] for k in groups if k[0] == "direction"]
    assert dir_keys == ["1 day", "1 week", "1 month", "3 months"]


def test_aggregate_by_setup_column():
    groups = {g.key: g for g in aggregate(ROWS, by=("trend", "horizon"))}
    assert groups[("bullish", "1 month")].hits == 2
    assert groups[("bearish", "1 month")].hits == 0


def test_as_of_blocks_look_ahead():
    # On 2025-04-10 only the 1-day and 1-week checkpoints of the April calls had happened,
    # the target hit on 4/20 had not, and the zone's 1-month return was not known yet.
    groups = {g.key: g for g in aggregate(ROWS, as_of=date(2025, 4, 10))}
    assert ("direction", "1 month") not in groups
    assert groups[("direction", "1 week")].n == 3
    assert ("zone", "1 month after touch") not in groups
    # The January target miss has no decision date; it counts only once its window surely passed.
    assert ("target", "6 months") not in groups
    later = {g.key: g for g in aggregate(ROWS, as_of=date(2025, 7, 15))}
    assert later[("target", "6 months")].n == 2
    assert later[("zone", "1 month after touch")].n == 1


def test_badge_hidden_below_min_n():
    small = aggregate(ROWS, min_n=20)
    assert all(badge(g) is None for g in small)
    shown = [g for g in aggregate(ROWS, min_n=3) if g.key == ("direction", "1 month")][0]
    assert badge(shown).startswith("67% of 3 (likely ")


def test_verdict_counts_keep_everything_visible():
    vc = verdict_counts(ROWS)
    assert vc["target"] == {"right": 1, "wrong": 1, "neutral": 1}
    assert vc["support"] == {"pending": 1}


def test_time_split_is_by_post_date():
    before, after = time_split(ROWS, date(2025, 3, 1))
    assert [r["call_id"] for r in before] == [5]
    assert len(after) == len(ROWS) - 1
