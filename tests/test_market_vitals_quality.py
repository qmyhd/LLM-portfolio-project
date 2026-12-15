"""Vitals on bad data: unrecorded splits, holes, stale symbols, NaN bars, and no-edge series."""

import math
import threading
import time
from dataclasses import replace
from datetime import date, timedelta

import pytest

from src.market import indicators as ix
from src.market.bars import MBar, clean_bars
from src.market.pullbacks import dot_stats, edge_against, find_dots, wilson
from src.market.quality import find_jumps, split_guess
from src.market.rs import rs_rank, rs_rating, rs_score
from src.market.vitals import compute_vitals
from tests._vitals_helpers import END, jump_at, ramp_bars, walk, weekdays, without

UNI = [i / 1000 for i in range(40)]


# ---- splits and jumps ------------------------------------------------------------------
@pytest.mark.parametrize(
    ("factor", "guess"),
    [
        (0.10, "10-for-1 split"),  # SNDK, NFLX
        (0.51, "2-for-1 split"),  # APH
        (0.48, "2-for-1 split"),  # SMST
        (0.25, "4-for-1 split"),  # CRWD
        (20.0, "1-for-20 reverse split"),  # GDXD
        (0.667, "3-for-2 split"),
        (3.0, "1-for-3 reverse split"),
        (0.36, None),  # MVST
        (0.30, None),  # ZURA
        (2.77, None),  # MRNA
        (2.54, None),  # OMER
        (0.70, None),
    ],
)
def test_split_guess(factor, guess):
    assert split_guess(factor) == guess


@pytest.mark.parametrize(("factor", "text"), [(0.1, "10-for-1 split"), (0.5, "2-for-1 split"), (20.0, "1-for-20 reverse split")])
def test_unrecorded_split_withholds_every_number(factor, text):
    bars = jump_at(walk(320), 300, factor)
    v = compute_vitals(bars, walk(320, 2), UNI)
    assert v["enough"] is False and v["status"] == "withheld"
    assert bars[300].d.isoformat() in v["reason"] and text in v["reason"]
    assert set(v) == {"enough", "status", "reason", "bars"}


def test_old_unrecorded_split_only_shortens_the_history():
    base = walk(700, 3)
    bars = jump_at(base, 200, 0.1)
    v = compute_vitals(bars, None, UNI)
    assert v["status"] == "ok" and v["bars"] == 500
    clean = compute_vitals(bars[200:], None, UNI)
    assert v == clean


def test_large_real_looking_jump_is_shown_with_a_caution():
    bars = jump_at(walk(320), 300, 2.77)
    v = compute_vitals(bars)
    assert v["status"] == "ok" and v["atr"]["pct"] > 0
    assert len(v["cautions"]) == 1 and bars[300].d.isoformat() in v["cautions"][0]


def test_ordinary_series_has_no_cautions():
    v = compute_vitals(walk(320), walk(320, 2), UNI, today=END)
    assert v["status"] == "ok" and v["cautions"] == [] and v["stale"] is False


def test_jump_detector_ignores_normal_moves():
    s = [(b.d, b.c) for b in jump_at(walk(100), 50, 0.75)]
    assert find_jumps(s) == []


# ---- bad bars --------------------------------------------------------------------------
def test_clean_bars_drops_unusable_rows():
    good = walk(5)
    nan, inf = float("nan"), float("inf")
    bad = [replace(good[0], c=0.0), replace(good[0], h=nan), replace(good[0], o=inf), replace(good[0], l=-1.0)]
    assert clean_bars(bad + good) == good
    assert clean_bars([replace(good[0], v=nan)])[0].v == 0.0


@pytest.mark.parametrize("field", ["c", "h", "o", "l"])
@pytest.mark.parametrize("value", [float("nan"), 0.0])
def test_bad_last_bar_is_ignored_not_fatal(field, value):
    bars = walk(320)
    broken = bars + [MBar(END + timedelta(days=3), 100, 101, 99, 100, 1000)]
    broken[-1] = replace(broken[-1], **{field: value})
    v = compute_vitals(broken)
    assert v["asOf"] == END.isoformat()
    assert all(math.isfinite(s["value"]) for s in v["sma"])


def test_missing_volume_gives_no_volume_numbers():
    bars = walk(320)
    bars[-1] = replace(bars[-1], v=0.0)
    vol = compute_vitals(bars)["volume"]
    assert vol["relative"] is None and vol["today"] is None and vol["dollarToday"] is None and vol["label"] is None


# ---- gaps ------------------------------------------------------------------------------
def test_period_anchors_are_calendar_dates():
    bars = ramp_bars(300)
    dates = [b.d for b in bars]
    i = ix.anchor_index(dates, 252)
    assert abs((dates[i] - (dates[-1] - timedelta(days=365))).days) <= 1
    # 180 days missing in the middle: 252 bars back would be about 18 months ago
    long = ramp_bars(600)
    holed = without(long, date(2026, 2, 1), date(2026, 7, 31))
    d2 = [b.d for b in holed]
    j = ix.anchor_index(d2, 252)
    assert abs((d2[j] - (END - timedelta(days=365))).days) <= 3
    assert d2[-253] < END - timedelta(days=500)
    # the anchor date itself is inside the hole
    assert ix.anchor_index([b.d for b in without(long, date(2025, 11, 1), date(2026, 1, 31))], 252) is None


def test_past_year_and_rs_are_withheld_when_no_bar_is_near_the_anchor():
    bars = without(walk(600), date(2025, 11, 1), date(2026, 1, 31))
    v = compute_vitals(bars, walk(600, 2), UNI)
    assert v["pastYear"]["ret"] is None and v["pastYear"]["vsMarket"] is None and v["rs"]["rating"] is None
    assert any("RS and returns that need prices from that gap are left out" in c for c in v["cautions"])


def test_moving_numbers_never_reach_across_a_gap():
    # 40 bars since a half-year hole: the 10 and 20 day averages are real, the 50 and 200 are not
    full = walk(600, sigma=0.005)
    start = full[-40].d
    bars = without(full, start - timedelta(days=180), start - timedelta(days=1))
    v = compute_vitals(bars)
    by = {s["n"]: s["value"] for s in v["sma"]}
    assert by[10] and by[20] and by[50] is None and by[200] is None
    assert v["trend"] is None
    assert v["pctFromHigh52w"] is None  # only 40 bars of known highs
    assert len(v["cautions"]) == 1 and start.isoformat() in v["cautions"][0]


def test_split_like_change_across_a_hole_drops_only_the_year_comparisons():
    full = walk(600, 2)
    old, new = full[:-130], full[-80:]  # 50 sessions missing
    k = 0.5 * old[-1].c / new[0].c  # the first close after the hole is exactly half the last one before
    holed = old + [replace(x, o=x.o * k, h=x.h * k, l=x.l * k, c=x.c * k) for x in new]
    v = compute_vitals(holed, walk(600, 3), UNI)
    assert v["status"] == "ok"
    assert v["pastYear"]["ret"] is None and v["rs"]["rating"] is None
    assert {s["n"] for s in v["sma"] if s["value"]} == {10, 20, 50}
    assert len(v["cautions"]) == 2 and "could be a split" in v["cautions"][1]


def test_dots_and_base_rate_never_resolve_across_a_gap():
    full = ramp_bars(200)
    i = 150
    s20 = sum(b.c for b in full[i - 19 : i + 1]) / 20
    full[i] = replace(full[i], l=s20 - 0.5)
    assert next(d for d in find_dots(full) if d.i == i).win is True
    # the next 2 bars exist, then 180 days are missing
    late = [replace(b, d=b.d + timedelta(days=180)) for b in full[i + 3 :]]
    holed = full[: i + 3] + late
    dot = next(d for d in find_dots(holed) if d.i == i)
    assert dot.win is None and dot.pending is False
    a, b = dot_stats(full), dot_stats(holed)
    assert b.base_count < a.base_count and b.pending == 0


def test_no_dot_when_its_averages_span_a_gap():
    full = ramp_bars(200)
    i = 150
    s20 = sum(b.c for b in full[i - 19 : i + 1]) / 20
    full[i] = replace(full[i], l=s20 - 0.5)
    early = [replace(b, d=b.d - timedelta(days=180)) for b in full[: i - 10]]
    assert not [d for d in find_dots(early + full[i - 10 :]) if d.i == i]


# ---- win rate against any day ----------------------------------------------------------
def test_wilson_interval():
    lo, hi = wilson(43, 100)
    assert lo == pytest.approx(0.3378, abs=1e-3) and hi == pytest.approx(0.5279, abs=1e-3)


def test_base_rate_is_every_eligible_bar():
    bars = walk(400)
    st = dot_stats(bars)
    idx = range(55, 395)
    assert st.base_count == len(idx)
    assert st.base_rate == pytest.approx(sum(bars[i + 5].c > bars[i].c for i in idx) / len(idx))


def test_no_edge_random_walks_almost_never_claim_an_edge():
    flagged = total = 0
    for seed in range(120):
        st = dot_stats(walk(1000, seed, mu=0.001))
        if st.win_rate is None:
            continue
        total += 1
        flagged += st.edge is not None
    assert total > 100 and flagged / total <= 0.06


def test_edge_needs_the_base_rate_outside_the_interval():
    ci = wilson(43, 100)  # 0.34 to 0.53
    assert edge_against(ci, 0.52) is None
    assert edge_against(ci, 0.60) == "below"
    assert edge_against(ci, 0.30) == "above"
    assert edge_against(ci, None) is None


def test_rates_under_20_signals_are_hidden():
    st = dot_stats(walk(320, 4, mu=0.001))
    assert 0 < st.count < 20
    assert st.win_rate is None and st.edge is None and st.ci is None and st.low_sample is True
    assert all(r is None for r in st.by_grade.values())
    assert sum(st.by_grade_count.values()) == st.count


def test_zero_volume_earns_no_grade_point():
    bars = ramp_bars(70)
    i = 60
    s20 = sum(b.c for b in bars[i - 19 : i + 1]) / 20
    bars[i] = replace(bars[i], l=s20 - 0.5, v=500.0)
    assert next(d for d in find_dots(bars) if d.i == i).grade == "A"
    bars[i] = replace(bars[i], v=0.0)
    assert next(d for d in find_dots(bars) if d.i == i).grade == "B"
    none = [replace(b, v=0.0) for b in bars]
    assert next(d for d in find_dots(none) if d.i == i).grade == "B"


# ---- stale symbols ---------------------------------------------------------------------
def dotted(end):
    """A ramp whose last bar is a dot."""
    bars = ramp_bars(320, end=end)
    s20 = sum(b.c for b in bars[-20:]) / 20
    bars[-1] = replace(bars[-1], l=s20 - 0.5)
    return bars


def test_stale_symbol_withholds_relative_numbers():
    spy = walk(400, 2)
    v = compute_vitals(dotted(spy[-3].d), spy, UNI)
    assert v["stale"] is True and v["status"] == "ok"
    assert v["rs"]["rating"] is None and v["rs"]["rank"] is None and v["rs"]["score"] is None
    assert v["pastYear"]["vsMarket"] is None and v["pastYear"]["spyRet"] is None
    assert v["pullbacks"]["today"] is None and v["market"] is None
    assert len(v["cautions"]) == 1 and spy[-3].d.isoformat() in v["cautions"][0]


def test_one_session_behind_is_not_stale_and_spy_is_aligned():
    spy = walk(400, 2)
    spy[-1] = replace(spy[-1], c=spy[-1].c * 1.2, h=spy[-1].h * 1.2)
    v = compute_vitals(dotted(spy[-2].d), spy, UNI)
    assert v["stale"] is False and v["pullbacks"]["today"] is not None
    want = compute_vitals(dotted(spy[-2].d), spy[:-1], UNI)
    assert v["pastYear"]["spyRet"] == want["pastYear"]["spyRet"]


def test_everything_old_is_stale_against_the_clock():
    v = compute_vitals(walk(320), walk(320, 2), UNI, today=END + timedelta(days=7))
    assert v["stale"] is True
    assert compute_vitals(walk(320), walk(320, 2), UNI, today=END + timedelta(days=5))["stale"] is False


# ---- 52-week high, RS ------------------------------------------------------------------
def test_high_since_is_set_only_on_a_short_history():
    assert compute_vitals(walk(320))["highSince"] is None
    short = walk(100)
    assert compute_vitals(short)["highSince"] == short[0].d.isoformat()


def test_rs_rank_and_rating():
    assert rs_rank(0.5, [0.9, 0.7] + [0.1] * 21) == (3, 24)
    assert rs_rank(None, UNI) is None
    assert rs_rank(0.5, UNI[:5]) is None  # 6 names, under the minimum
    v = compute_vitals(ramp_bars(320), None, UNI)
    assert v["rs"]["rank"] == 1 and v["rs"]["universe"] == 41


def test_rs_ignores_nan_scores():
    assert rs_rank(0.5, [float("nan")] * 10 + UNI) == (1, 41)
    assert rs_rating(0.5, [float("nan")] * 40) is None


def test_rs_tops_out_below_99_in_a_small_universe():
    assert rs_rating(5.0, UNI[:23]) == 97
    assert rs_rating(5.0, [i / 100 for i in range(150)]) == 99


# ---- universe --------------------------------------------------------------------------
def closes(bars):
    return [(b.d, b.c) for b in bars]


def test_universe_excludes_split_like_crypto_stale_and_nan():
    from src.market.data import universe_scores_from

    uni = {
        "SPY": closes(walk(290, 1)),
        "GOOD": closes(walk(290, 2)),
        "SPLIT": closes(jump_at(walk(290, 3), 250, 0.1)),
        "BTC": closes(walk(290, 4)),
        "OLD": closes(walk(290, 5, end=END - timedelta(days=4))),
        "NANS": [(d, float("nan")) for d, _ in closes(walk(290, 6))],
        "ONEBAD": closes(walk(290, 7))[:-1] + [(END, 0.0)],
        "SHORT": closes(walk(100, 8)),
    }
    got = universe_scores_from(uni, {})
    assert set(got) == {"SPY", "GOOD", "ONEBAD"}
    assert got["GOOD"] == pytest.approx(rs_score([d for d, _ in uni["GOOD"]], [c for _, c in uni["GOOD"]]))


def test_universe_cache_is_single_flight(monkeypatch):
    from src.market import data

    calls = []

    def slow():
        calls.append(1)
        time.sleep(0.05)
        return {"A": 1.0}

    monkeypatch.setattr(data, "_query_universe_scores", slow)
    monkeypatch.setattr(data, "_uni", None)
    out = []
    ts = [threading.Thread(target=lambda: out.append(data.load_universe_scores())) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(calls) == 1 and out == [{"A": 1.0}] * 8
    data._uni = None


# ---- route -----------------------------------------------------------------------------
@pytest.mark.parametrize("answers", [{"to_regclass": False}, {"to_regclass": True, "EXISTS": False}])
def test_route_is_unavailable_without_split_data(monkeypatch, answers):
    from types import SimpleNamespace

    from app.routes import vitals as route
    from src.market import data

    def fake(sql, *a, **k):
        for key, val in answers.items():
            if key in sql:
                return [SimpleNamespace(_mapping={"ok": val})]
        raise AssertionError(f"must not read further: {sql}")

    monkeypatch.setattr(data, "execute_sql", fake)
    route.clear_vitals_cache()
    v = route.cached_vitals("AAPL")
    assert v.enough is False and v.status == "unavailable" and "split data" in v.reason
    assert not route._cache  # the next request looks again


def test_spy_page_has_no_comparison_with_itself(monkeypatch):
    from app.routes import vitals as route

    end = date.today()
    while end.weekday() > 4:
        end -= timedelta(days=1)
    monkeypatch.setattr(route, "splits_loaded", lambda: True)
    monkeypatch.setattr(route, "load_bars", lambda s: walk(320, end=end))
    monkeypatch.setattr(route, "load_universe_scores", lambda: {"SPY": 0.1, **{f"S{i}": i / 100 for i in range(30)}})
    route.clear_vitals_cache()
    v = route.cached_vitals("SPY")
    assert v.market is None and v.pastYear.vsMarket is None and v.pastYear.ret is not None
    assert v.rs.universe == 31  # itself plus 30 others, not counted twice


def test_weekday_helper():
    assert weekdays(3) == [date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11)]
