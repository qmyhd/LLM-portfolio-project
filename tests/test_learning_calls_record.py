import json
import random
from datetime import date, timedelta

import pytest

from src.learning.calls_record import (
    FLAT,
    NEVER_TOUCHED,
    PENDING,
    SCORED,
    UNSCORED,
    aggregate,
    badge,
    data_through,
    outcomes,
    time_split,
    verdict_counts,
)
from src.learning.stats import wilson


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


LATE = date(2026, 12, 31)  # every window below has finished


def _scored(row, through=LATE):
    return [(x.horizon, x.hit) for x in outcomes(row, through) if x.status == SCORED]


def _statuses(row, through=LATE):
    return [x.status for x in outcomes(row, through)]


def test_direction_outcomes_per_checkpoint():
    assert _scored(ROWS[0]) == [("1 day", True), ("1 week", True), ("1 month", True), ("3 months", False)]
    assert [x.rose for x in outcomes(ROWS[0], LATE)] == [True, True, True, False]


def test_direction_bearish_hits_on_falls_and_a_missing_return_is_not_scored():
    assert _scored(ROWS[2]) == [("1 day", True), ("1 week", True), ("1 month", False)]
    assert _statuses(ROWS[2])[3] == UNSCORED
    assert _statuses(ROWS[2], date(2025, 6, 1))[3] == PENDING


@pytest.mark.parametrize("d", [1, -1])
def test_flat_return_is_undecided_not_a_miss_either_way(d):
    row = _dir(10, d, [0.0, 0.01 * d, None, None])
    assert _statuses(row)[:2] == [FLAT, SCORED]
    g = {g.key: g for g in aggregate([row], as_of=LATE)}[("direction", "1 day")]
    assert (g.n, g.hits, g.rate, g.flat) == (0, 0, None, 1)


def test_level_kinds_one_outcome_and_neutral_none():
    assert _scored(ROWS[3]) == [("6 months", True)]
    assert _scored(ROWS[4]) == [("6 months", False)]
    assert outcomes(ROWS[7], LATE) == [] and outcomes(ROWS[8], LATE) == []
    assert _statuses(ROWS[6]) == [PENDING]


# ---- a call counts only once its whole window has passed -----------------------------------
def _first_passage(kind, early, late):
    """20 calls posted on one day: ten resolve by day 19 as `early`, ten only at the window end."""
    key = "hitDate" if kind == "target" else "breakDate"
    base = {"kind": kind, "posted_at": "2025-01-01"}
    return [
        {**base, "call_id": i, "symbol": f"S{i}", "verdict": early, "result": {key: f"2025-01-{10 + i}"}}
        for i in range(10)
    ] + [{**base, "call_id": 10 + i, "symbol": f"S{10 + i}", "verdict": late, "result": {}} for i in range(10)]


@pytest.mark.parametrize(
    "kind,early,late,still_open",
    [("target", "right", "wrong", 59), ("support", "wrong", "right", 59), ("resistance", "wrong", "right", 59)],
)
def test_early_results_do_not_count_before_the_slow_ones_can(kind, early, late, still_open):
    # The reviewer's demo: this read 100% (n=10) on day 59 and 50% (n=20) on day 212.
    rows = _first_passage(kind, early, late)
    posted = date(2025, 1, 1)
    (g,) = aggregate(rows, as_of=posted + timedelta(days=still_open))
    assert (g.n, g.rate, g.pending) == (0, None, 20)
    (g,) = aggregate(rows, as_of=posted + timedelta(days=212))
    assert (g.n, g.rate, g.pending) == (20, 0.5, 0)
    # The rate never takes any other value on the way.
    seen = {aggregate(rows, as_of=posted + timedelta(days=k))[0].rate for k in range(0, 260)}
    assert seen == {None, 0.5}


def test_without_as_of_the_cut_is_the_latest_price_date_in_the_rows():
    rows = _first_passage("target", "right", "wrong")
    assert data_through(rows) == date(2025, 1, 19)
    (g,) = aggregate(rows)
    assert (g.n, g.pending) == (0, 20)
    assert data_through([{"posted_at": "2025-01-01", "result": {}}]) is None


def test_scored_through_caps_as_of():
    # Prices for this symbol stop on 1/31, so asking "as of" a later day cannot finish the window.
    rows = [{**r, "scored_through": "2025-01-31"} for r in _first_passage("target", "right", "pending")]
    (g,) = aggregate(rows, as_of=date(2025, 12, 31))
    assert (g.n, g.pending, g.unscored) == (0, 20, 0)


def test_a_finished_window_with_no_verdict_is_reported_and_blocks_the_badge():
    rows = _first_passage("target", "right", "pending")  # the misses never got a verdict
    (g,) = aggregate(rows, as_of=date(2025, 12, 31), min_n=1)
    assert (g.n, g.unscored) == (10, 10)
    assert badge(g) is None and "no verdict" in g.why_hidden


def test_calls_posted_after_as_of_do_not_exist_yet():
    assert aggregate(ROWS, as_of=date(2024, 12, 1)) == []


# ---- zones -----------------------------------------------------------------------------------
def _zone(touch="2025-04-03", ret=0.04, verdict="right"):
    result = {"touchDate": touch, "m1": {"ret": ret}} if touch else {"lowest": 9.5, "lowestDate": "2025-05-01"}
    return {
        "call_id": 1,
        "symbol": "X",
        "kind": "zone",
        "verdict": verdict,
        "posted_at": "2025-04-01",
        "result": result,
    }


def test_zone_month_waits_for_the_longest_a_month_of_bars_can_take():
    touch = date(2025, 4, 3)
    # 21 bars have taken up to 34 calendar days; the scorer accepts up to 39.
    assert _statuses(_zone(), touch + timedelta(days=34)) == [PENDING]
    assert _statuses(_zone(), touch + timedelta(days=39)) == [SCORED]


def test_zone_never_touched_is_counted_apart_from_the_month_after_touch():
    rows = [_zone(), {**_zone(touch=None, verdict="wrong"), "call_id": 2}]
    (g,) = aggregate(rows, as_of=LATE)
    assert g.key == ("zone", "1 month after touch")
    assert (g.n, g.hits, g.never_touched) == (1, 1, 1)
    assert _statuses(rows[1]) == [NEVER_TOUCHED]
    assert _statuses(rows[1], date(2025, 5, 1)) == [PENDING]


def test_zone_flat_month_is_undecided():
    assert _statuses(_zone(ret=0.0, verdict="wrong")) == [FLAT]


def test_aggregate_by_kind_and_horizon():
    groups = {g.key: g for g in aggregate(ROWS, as_of=LATE, min_n=2)}
    one_month = groups[("direction", "1 month")]
    assert (one_month.n, one_month.hits, one_month.calls) == (3, 2, 3)
    assert (one_month.bullish, one_month.bearish) == (2, 1)
    assert one_month.chance_rate == pytest.approx(2 / 3)  # every stock rose at 1 month
    assert one_month.interval.low < one_month.rate < one_month.interval.high
    assert groups[("target", "6 months")].n == 2
    assert groups[("target", "6 months")].chance_rate is None
    # Checkpoints sort in time order, not alphabetically.
    dir_keys = [k[1] for k in groups if k[0] == "direction"]
    assert dir_keys == ["1 day", "1 week", "1 month", "3 months"]


def test_aggregate_by_setup_column():
    groups = {g.key: g for g in aggregate(ROWS, by=("trend", "horizon"), as_of=LATE)}
    assert groups[("bullish", "1 month")].hits == 2
    assert groups[("bearish", "1 month")].hits == 0


def test_as_of_blocks_look_ahead():
    # On 2025-04-10 only the 1-day and 1-week checkpoints of the April calls had happened.
    groups = {g.key: g for g in aggregate(ROWS, as_of=date(2025, 4, 10))}
    assert groups[("direction", "1 week")].n == 3
    for key in (("direction", "1 month"), ("zone", "1 month after touch"), ("target", "6 months")):
        assert groups[key].n == 0 and groups[key].rate is None and groups[key].pending > 0
    # By 7/15 the January target's window is over; the April one hit on 4/20 but is still open.
    later = {g.key: g for g in aggregate(ROWS, as_of=date(2025, 7, 15))}
    assert (later[("target", "6 months")].n, later[("target", "6 months")].pending) == (1, 1)
    assert later[("zone", "1 month after touch")].n == 1


# ---- calls on one stock in one week are not independent evidence --------------------------------
def _month(call_id, symbol, posted, ret, d=1):
    cps = [{"label": "1 month", "ret": ret, "date": (posted + timedelta(days=31)).isoformat()}]
    return {
        "call_id": call_id,
        "symbol": symbol,
        "kind": "direction",
        "dir": d,
        "verdict": "right",
        "posted_at": posted.isoformat(),
        "result": {"checkpoints": cps},
    }


MONDAY = date(2025, 4, 7)


def test_thirty_notes_on_one_stock_in_one_week_are_one_piece_of_evidence():
    rows = [_month(i, "NVDA", MONDAY + timedelta(days=i % 5), 0.05) for i in range(30)]
    (g,) = aggregate(rows, as_of=LATE, min_n=20)
    assert (g.n, g.clusters, g.n_eff) == (30, 1, 1.0)
    assert badge(g) is None and "1 separate stock-week, needs 20" in g.why_hidden
    assert g.interval.low < 0.25  # 30 of 30 proves next to nothing here; Wilson on n=30 says 0.89


def test_min_n_applies_to_stock_weeks_and_a_new_week_is_a_new_one():
    rows = [_month(i, "NVDA", MONDAY + timedelta(weeks=i // 2), 0.05 * (-1) ** (i // 2)) for i in range(40)]
    (g,) = aggregate(rows, as_of=LATE, min_n=20)
    assert (g.n, g.clusters, g.n_eff) == (40, 20, 20.0)
    assert g.why_hidden is None
    naive, honest = wilson(g.hits, g.n), g.interval
    assert honest.low < naive.low and honest.high > naive.high
    # ISO weeks run Monday to Sunday and do not merge across years.
    pair = [_month(1, "NVDA", date(2025, 4, 13), 0.1), _month(2, "NVDA", date(2025, 4, 14), 0.1)]
    assert aggregate(pair, as_of=LATE)[0].clusters == 2


def test_one_busy_week_lowers_the_effective_number():
    busy = [_month(i, "NVDA", MONDAY, 0.05) for i in range(20)]
    single = [_month(100 + i, f"S{i}", MONDAY, 0.05) for i in range(20)]
    (g,) = aggregate(busy + single, as_of=LATE)
    assert (g.n, g.clusters) == (40, 21)
    assert g.n_eff == pytest.approx(40**2 / (20**2 + 20))


def test_interval_covers_the_truth_when_calls_in_a_week_move_together():
    rng = random.Random(1)
    naive_ok = cluster_ok = 0
    for _ in range(300):
        rows = []
        for week in range(30):
            ret = 0.05 if rng.random() < 0.55 else -0.05
            rows += [
                _month(len(rows) + j, "NVDA", MONDAY + timedelta(weeks=week), ret) for j in range(rng.randint(1, 8))
            ]
        (g,) = aggregate(rows, as_of=date(2027, 1, 1))
        naive = wilson(g.hits, g.n)
        naive_ok += naive.low <= 0.55 <= naive.high
        cluster_ok += g.interval.low <= 0.55 <= g.interval.high
    assert naive_ok / 300 < 0.80  # what "95%" used to mean on this data
    assert cluster_ok / 300 >= 0.92


# ---- the comparison rate matches the group's own mix of bullish and bearish calls ---------------
def _calls(d, rose, fell, start=0):
    return [_month(start + i, f"S{start + i}", MONDAY, 0.05 if i < rose else -0.05, d) for i in range(rose + fell)]


def test_chance_rate_uses_rises_for_bullish_and_falls_for_bearish_calls():
    # 60 bullish + 40 bearish calls; 70 of the 100 stocks rose.
    rows = _calls(1, 45, 15) + _calls(-1, 25, 15, start=60)
    (g,) = aggregate(rows, as_of=LATE)
    assert (g.bullish, g.bearish, g.rate) == (60, 40, 0.60)
    assert g.chance_rate == pytest.approx(0.6 * 0.7 + 0.4 * 0.3)  # 54%, not the 70% that rose
    assert g.chance_note is None and "chance rate 54%" in badge(g)


def test_bearish_group_is_compared_with_falls_never_with_rises():
    rows = _calls(1, 45, 15) + _calls(-1, 25, 15, start=60)
    groups = {g.key: g for g in aggregate(rows, by=("dir",), as_of=LATE)}
    assert groups[(-1,)].chance_rate == pytest.approx(0.30)
    assert groups[(-1,)].rate == pytest.approx(15 / 40)


def test_a_group_is_not_compared_with_itself():
    # The first report's numbers: 481 bullish (57.2% right) and 85 bearish (38.8% right). Its
    # "57.8% always-long" is the rise rate of all 566 calls, 85% of them the same bullish calls.
    rows = _calls(1, 275, 206) + _calls(-1, 52, 33, start=481)
    groups = {g.key: g for g in aggregate(rows, by=("dir",), as_of=LATE)}
    bullish, bearish = groups[(1,)], groups[(-1,)]
    assert bullish.rate == pytest.approx(0.572, abs=5e-4)
    assert bullish.chance_rate is None and "85% of the calls" in bullish.chance_note
    assert "no fair comparison" in badge(bullish)
    assert bearish.chance_rate == pytest.approx(1 - 0.578, abs=5e-4)
    (both,) = aggregate(rows, as_of=LATE)
    assert both.rate == pytest.approx(0.544, abs=5e-4) and both.chance_rate == pytest.approx(0.554, abs=5e-4)


def test_no_chance_rate_when_every_call_points_the_same_way():
    (g,) = aggregate(_calls(1, 20, 10), as_of=LATE)
    assert g.chance_rate is None and "how often these stocks rose" in g.chance_note


def test_no_chance_rate_for_levels_or_for_mixed_kinds():
    rows = _calls(1, 20, 10) + _calls(-1, 10, 10, start=30) + _first_passage("target", "right", "wrong")
    by_kind = {g.key: g for g in aggregate(rows, by=("kind",), as_of=LATE)}
    assert by_kind[("target",)].chance_rate is None and "price levels" in by_kind[("target",)].chance_note
    (mixed,) = aggregate(rows, by=("channel",), as_of=LATE)
    assert mixed.chance_rate is None and "add kind" in mixed.chance_note


def test_badge_hidden_below_min_n():
    small = aggregate(ROWS, as_of=LATE, min_n=20)
    assert all(badge(g) is None for g in small)
    rows = [_month(i, f"S{i}", MONDAY, 0.05 if i % 3 else -0.05) for i in range(30)]
    rows += [_month(99, "S99", date(2026, 12, 20), None)]
    (g,) = aggregate(rows, as_of=LATE, min_n=20)
    assert badge(g).startswith("67% of 30 (likely 49–81%, 30 independent at most), 1 pending")


def test_verdict_counts_keep_everything_visible():
    vc = verdict_counts(ROWS)
    assert vc["target"] == {"right": 1, "wrong": 1, "neutral": 1}
    assert vc["support"] == {"pending": 1}


def test_time_split_is_by_post_date():
    before, after = time_split(ROWS, date(2025, 3, 1))
    assert [r["call_id"] for r in before] == [5]
    assert len(after) == len(ROWS) - 1
