"""Pure-function tests for src/market (synthetic bars, hand-checked numbers)."""

from datetime import date, timedelta

import pytest

from src.market import indicators as ix
from src.market.bars import MBar, monthly, weekly
from src.market.earnings import countdown
from src.market.patterns import strat_tags, strat_type, three_line_strike_at
from src.market.pullbacks import dot_stats, find_dots
from src.market.quality import SplitCheck
from src.market.regime import classify_quad, parse_fred_csv
from src.market.rs import rs_rating, rs_score
from src.market.stretch import stretch, stretch_label
from src.market.trend import BEARISH, BULLISH, CHOPPY, trend, trend_states
from src.market.vitals import compute_vitals, range_label, rel_volume_label
from tests._vitals_helpers import ramp_bars, weekdays

D0 = date(2025, 1, 6)  # a Monday


def mk(closes, spread=1.0, vol=1000.0, opens=None):
    out = []
    for i, c in enumerate(closes):
        o = opens[i] if opens else (closes[i - 1] if i else c)
        out.append(MBar(D0 + timedelta(days=i), o, max(o, c) + spread / 2, min(o, c) - spread / 2, c, vol))
    return out


def ramp(n, start=100.0, step=1.0):
    return [start + step * i for i in range(n)]


def test_sma():
    assert ix.sma_at([1, 2, 3, 4], 3, 3) == 3.0
    assert ix.sma_at([1, 2], 3, 1) is None
    s = ix.sma_series([1, 2, 3, 4, 5], 2)
    assert s == [None, 1.5, 2.5, 3.5, 4.5]
    assert ix.pct_above(110, 100) == pytest.approx(0.10)


def test_atr_constant_range():
    bars = [MBar(D0 + timedelta(days=i), 10, 11, 9, 10, 1) for i in range(30)]
    assert ix.atr_series(bars)[-1] == pytest.approx(2.0)
    assert ix.atr_series(bars)[13] is None and ix.atr_series(bars)[14] == pytest.approx(2.0)


def test_atr_uses_gap():
    bars = [MBar(D0, 10, 11, 9, 10, 1)] + [MBar(D0 + timedelta(days=i + 1), 20, 21, 19, 20, 1) for i in range(14)]
    # first TR after the gap: max(2, |21-10|, |19-10|) = 11, the rest 2
    assert ix.atr_series(bars)[14] == pytest.approx((11 + 13 * 2) / 14)


def test_adx_strong_trend_high_flat_low():
    up = mk(ramp(80), spread=0.5)
    assert ix.adx_series(up)[-1] > 60
    import random

    rnd = random.Random(7)
    flat = mk([100 + rnd.uniform(-1, 1) for _ in range(120)], spread=0.5)
    assert ix.adx_series(flat)[-1] < 25


def test_trend_states_and_age():
    bars = mk(ramp(80))
    t = trend(bars)
    assert t.state == BULLISH and t.age == 80 - 49 and t.strength >= 60 and t.strength_label == "Very strong"
    down = mk(ramp(80, 200, -1))
    assert trend(down).state == BEARISH
    flat = mk([100 + (i % 2) for i in range(80)])
    assert trend(flat).state == CHOPPY
    assert trend(mk(ramp(30))) is None
    assert trend_states(bars)[48] is None


def test_stretch():
    assert stretch(110, 100, 5) == 2.0
    assert stretch(110, None, 5) is None and stretch(110, 100, 0) is None
    assert stretch_label(0.5) == "above (near)" and stretch_label(-0.5) == "below (near)"
    assert stretch_label(2.8) == "above (very stretched)"
    assert stretch_label(-1.5) == "below (extended)"
    assert stretch_label(5.7, 2.0) == "above (very stretched)"
    assert stretch_label(9, 2.0) == "above (extreme)"


def test_range_volume_dollar():
    bars = mk([100] * 25, spread=2.0)
    assert ix.avg_range_pct(bars) == pytest.approx(2 / 99.0)
    bars[-1] = MBar(bars[-1].d, 100, 104, 100, 102, 3000)
    assert ix.rel_volume(bars) == pytest.approx(3.0)
    today, avg = ix.dollar_volume(bars)
    assert today == 102 * 3000 and avg == pytest.approx(100 * 1000)
    assert ix.range_pct(bars[-1]) == pytest.approx(0.04)
    assert ix.rel_volume(bars[:10]) is None


def test_close_location():
    up = [MBar(D0 + timedelta(days=i), 10, 12, 10, 12, 100) for i in range(20)]
    assert ix.close_location(up) == 1.0
    flat = [MBar(D0 + timedelta(days=i), 10, 10, 10, 10, 100) for i in range(20)]
    assert ix.close_location(flat) == 0.5


def test_pct_from_high_and_period_return():
    bars = mk(ramp(100))
    pct, since = ix.pct_from_high(bars)
    assert pct == pytest.approx(bars[-1].c / max(b.h for b in bars) - 1)
    assert since == bars[0].d.isoformat()  # under a year of history
    assert ix.pct_from_high(bars[:30]) == (None, None)
    days = weekdays(300)
    assert ix.period_return(days, [100.0] * 299 + [121.0], 252) == pytest.approx(0.21)
    assert ix.period_return(days[-50:], [1.0] * 50, 252) is None


def test_labels():
    assert rel_volume_label(1.71) == "much heavier than normal"
    assert rel_volume_label(1.0) == "normal" and rel_volume_label(0.3) == "much lighter than normal"
    assert range_label(1.8) == "wide" and range_label(0.5) == "narrow" and range_label(1.0) == "normal"


def test_strat_types():
    p = MBar(D0, 10, 12, 8, 10, 1)
    assert strat_type(p, MBar(D0, 10, 11, 9, 10, 1)) == "1"
    assert strat_type(p, MBar(D0, 10, 13, 9, 10, 1)) == "2U"
    assert strat_type(p, MBar(D0, 10, 11, 7, 10, 1)) == "2D"
    assert strat_type(p, MBar(D0, 10, 13, 7, 10, 1)) == "3"
    assert strat_type(p, p) == "1"


def test_weekly_monthly_aggregate():
    bars = mk(ramp(20))
    w = weekly(bars)
    assert w[0].o == bars[0].o and w[0].c == bars[6].c  # Mon..Sun of week 1 (Jan 6 is a Monday; the test bars are calendar days)
    assert w[0].h == max(b.h for b in bars[:7]) and w[0].v == 7000
    m = monthly(bars)
    assert len(m) == 1 and m[0].c == bars[-1].c  # Jan 6..Jan 25


def test_ftfc():
    up = strat_tags(mk(ramp(120)))
    assert up["ftfc"] == "bullish"
    assert [t["tf"] for t in up["timeframes"]] == ["D", "W", "M"]
    down = strat_tags(mk(ramp(120, 300, -1)))
    assert down["ftfc"] == "bearish"
    # last day red inside a green week and month: no continuity
    bars = mk(ramp(120))
    last = bars[-1]
    bars[-1] = MBar(last.d, last.c + 2, last.c + 3, last.c - 1, last.c, 1000)
    assert strat_tags(bars)["ftfc"] is None


def test_three_line_strike():
    def b(o, c, i):
        return MBar(D0 + timedelta(days=i), o, max(o, c) + 0.1, min(o, c) - 0.1, c, 1)

    bull = [b(10, 11, 0), b(11, 12, 1), b(12, 13, 2), b(13.5, 9.5, 3)]
    assert three_line_strike_at(bull, 3) == "bullish"
    bear = [b(13, 12, 0), b(12, 11, 1), b(11, 10, 2), b(9.5, 13.5, 3)]
    assert three_line_strike_at(bear, 3) == "bearish"
    not_engulf = [b(10, 11, 0), b(11, 12, 1), b(12, 13, 2), b(13, 10.5, 3)]
    assert three_line_strike_at(not_engulf, 3) is None
    not_rising = [b(10, 12, 0), b(11, 11.5, 1), b(12, 13, 2), b(13.5, 9.5, 3)]
    assert three_line_strike_at(not_rising, 3) is None


def test_find_dots_grades_and_win():
    closes = ramp(70, 100, 1.0)
    bars = mk(closes, spread=0.5, vol=1000)
    i = 60
    s20 = sum(closes[i - 19 : i + 1]) / 20
    b = bars[i]
    # wick through SMA20, close above it, green candle, light volume -> grade A
    bars[i] = MBar(b.d, closes[i] - 3, closes[i], s20 - 0.5, closes[i], 500)
    dots = find_dots(bars)
    hit = [d for d in dots if d.i == i]
    assert hit and hit[0].level == 20 and hit[0].grade == "A" and hit[0].win is True
    st = dot_stats(bars)
    assert st.count >= 1 and st.win_rate is None and st.low_sample is True  # too few for a rate
    # heavy volume and red candle at the SMA20 touch -> C
    bars[i] = MBar(b.d, closes[i] + 0.2, closes[i] + 0.2, s20 - 0.5, closes[i], 5000)
    hit = [d for d in find_dots(bars) if d.i == i]
    assert hit and hit[0].grade == "C"


def test_pending_dot_excluded_from_rate():
    closes = ramp(70, 100, 1.0)
    bars = mk(closes, spread=0.5)
    i = 68
    s20 = sum(closes[i - 19 : i + 1]) / 20
    b = bars[i]
    bars[i] = MBar(b.d, closes[i] - 1, closes[i], s20 - 0.5, closes[i], 100)
    st = dot_stats(bars)
    assert st.pending >= 1


def test_no_dots_in_downtrend():
    assert find_dots(mk(ramp(120, 300, -1))) == []


def test_rs():
    days, closes = weekdays(300), ramp(300, 100, 1.0)
    sc = rs_score(days, closes)
    # weekdays only, ending Fri 2026-12-11: the closes nearest 91, 182, 274 and 365 days back
    at = dict(zip(days, closes, strict=True))
    anchors = (date(2026, 9, 11), date(2026, 6, 12), date(2026, 3, 12), date(2025, 12, 11))
    exp = sum(w * (399 / at[d] - 1) for w, d in zip((0.4, 0.2, 0.2, 0.2), anchors, strict=True))
    assert sc == pytest.approx(exp)
    assert rs_score(days[-200:], closes[-200:]) is None
    uni = [i / 100 for i in range(100)]
    assert rs_rating(5.0, uni) == 99
    assert rs_rating(-1.0, uni) == 1
    assert rs_rating(0.495, uni) == pytest.approx(50, abs=1)
    assert rs_rating(1.0, uni[:5]) is None
    assert rs_rating(None, uni) is None


def test_rs_exact_value():
    closes = [100.0] * 300
    closes[-1] = 110.0
    # every anchor close is 100 -> each return 10%
    assert rs_score(weekdays(300), closes) == pytest.approx(0.1)


def test_earnings_hook():
    today = date(2026, 12, 14)
    assert countdown(None, today) is None
    assert countdown(date(2026, 12, 20), today) == {"days": 6, "date": "2026-12-20"}
    assert countdown(date(2026, 12, 1), today) is None


def test_quad_fixture():
    # growth index accelerating, inflation index decelerating -> Goldilocks
    g = [100 * (1.01 ** i) for i in range(18)] + [100 * 1.01 ** 17 * (1.03 ** k) for k in range(1, 8)]
    infl = [100 * (1.006 ** i) for i in range(18)] + [100 * 1.006 ** 17 * (1.001 ** k) for k in range(1, 8)]
    r = classify_quad(g, infl)
    assert r == {"quad": "Goldilocks", "growthUp": True, "inflationUp": False}
    r = classify_quad(infl, g)  # growth decelerating, inflation accelerating
    assert r["quad"] == "Stagflation"
    both_up = classify_quad(g, g)
    assert both_up["quad"] == "Reflation"
    both_dn = classify_quad(infl, infl)
    assert both_dn["quad"] == "Deflation"
    flat = classify_quad([100.0] * 30, [100.0] * 30)
    assert flat["quad"] is None
    assert classify_quad([1.0] * 5, [1.0] * 5)["quad"] is None


def test_fred_parse():
    txt = "DATE,INDPRO\n2024-01-01,100.5\n2024-02-01,.\n2024-03-01,101.0\n"
    assert parse_fred_csv(txt) == [(date(2024, 1, 1), 100.5), (date(2024, 3, 1), 101.0)]


def test_compute_vitals_shape():
    bars = ramp_bars(300)
    spy = ramp_bars(300, 400, 0.5)
    v = compute_vitals(bars, spy, [i / 1000 for i in range(100)])
    assert v["enough"] and v["trend"]["state"] == "bullish"
    assert [s["n"] for s in v["sma"]] == [10, 20, 50, 200]
    assert v["sma"][0]["pctAbove"] > 0
    assert v["pastYear"]["vsMarket"] == pytest.approx(v["pastYear"]["ret"] - v["pastYear"]["spyRet"])
    assert v["rs"]["rating"] == 99 and v["earnings"] is None
    assert v["market"]["state"] == "bullish"
    assert v["pctFromHigh52w"] == pytest.approx(bars[-1].c / bars[-1].h - 1)
    few = compute_vitals(bars[:20])
    assert few["enough"] is False and few["status"] == "short" and "20 bars, need 60" in few["reason"]
    short = compute_vitals(ramp_bars(100))
    assert short["sma"][3]["value"] is None and short["pastYear"]["ret"] is None and short["rs"]["rating"] is None


# ---- loaders and route (fake DB) -------------------------------------------------------
from types import SimpleNamespace  # noqa: E402


def _row(**kw):
    return SimpleNamespace(_mapping=kw)


def test_load_bars_adjusts_split(monkeypatch):
    from src.market import data
    from src.yahoo_history import Split

    rows = [
        _row(date=date(2025, 1, 2), open=100.0, high=110.0, low=90.0, close=100.0, volume=1000),
        _row(date=date(2025, 1, 10), open=10.0, high=11.0, low=9.0, close=10.0, volume=10000),
    ]
    monkeypatch.setattr(data, "execute_sql", lambda *a, **k: rows)
    monkeypatch.setattr(data, "load_splits", lambda s: [Split(date(2025, 1, 5), 10.0)])
    bars = data.load_bars("ZZZ")
    assert bars[0].c == pytest.approx(10.0) and bars[0].v == pytest.approx(10000)  # pre-split: /10 price, x10 volume
    assert bars[1].c == 10.0 and bars[1].v == 10000
    assert data.load_bars("BTC") == []


def test_universe_scores_skips_stale_and_short():
    from src.market.data import universe_scores_from

    def series(last, n=300, end=date(2026, 12, 11)):
        return [(d, 100.0 + i * last) for i, d in enumerate(weekdays(n, end))]

    closes = {"A": series(1.0), "B": series(2.0), "SHORT": series(1.0, 100), "STALE": series(1.0, 300, date(2026, 6, 1))}
    scores = universe_scores_from(closes, {}, {})
    assert set(scores) == {"A", "B"} and scores["B"] > scores["A"]


def test_route_payload_is_public_and_validates(monkeypatch):
    from app.routes import vitals as route

    end = date.today()
    while end.weekday() > 4:
        end -= timedelta(days=1)
    bars = ramp_bars(300, end=end)
    monkeypatch.setattr(route, "splits_loaded", lambda: True)
    monkeypatch.setattr(route, "load_bars", lambda s: bars)
    monkeypatch.setattr(route, "load_split_check", lambda s: SplitCheck())
    monkeypatch.setattr(route, "load_universe_scores", lambda: {f"S{i}": i / 1000 for i in range(100)})
    route.clear_vitals_cache()
    v = route.cached_vitals("AAPL")
    assert v.enough and v.trend.state == "bullish" and v.rs.rating is not None
    assert route.cached_vitals("AAPL") is v  # cached
    assert [s.n for s in v.sma] == [10, 20, 50, 200]
    monkeypatch.setattr(route, "load_bars", lambda s: [])
    route.clear_vitals_cache()
    e = route.cached_vitals("NONE")
    assert e.enough is False and e.bars == 0
