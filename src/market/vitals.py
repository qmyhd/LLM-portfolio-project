"""Assemble the vitals payload (plain dict of public numbers) from bars."""

from __future__ import annotations

from datetime import date

from . import indicators as ix
from .bars import MBar
from .earnings import countdown
from .patterns import strat_tags, three_line_strike
from .pullbacks import HORIZON, dot_stats
from .rs import rs_rating, rs_score
from .stretch import stretch, stretch_label
from .trend import trend

MIN_BARS = 60


def rel_volume_label(x: float | None) -> str | None:
    """<0.5 much lighter, <0.8 lighter, <=1.2 normal, <=1.5 heavier, <=3 much heavier, else extreme."""
    if x is None:
        return None
    if x < 0.5:
        return "much lighter than normal"
    if x < 0.8:
        return "lighter than normal"
    if x <= 1.2:
        return "normal"
    if x <= 1.5:
        return "heavier than normal"
    if x <= 3:
        return "much heavier than normal"
    return "extreme volume"


def range_label(ratio: float | None) -> str | None:
    """today's range / average range: >=1.5 wide, <0.6 narrow, else normal."""
    if ratio is None:
        return None
    return "wide" if ratio >= 1.5 else "narrow" if ratio < 0.6 else "normal"


def compute_vitals(
    bars: list[MBar],
    spy: list[MBar] | None = None,
    universe_scores: list[float] | None = None,
    next_earnings: date | None = None,
) -> dict:
    """All vitals for one symbol. Returns {"enough": False, ...} under MIN_BARS bars."""
    if len(bars) < MIN_BARS:
        return {"enough": False, "bars": len(bars)}
    last = bars[-1]
    closes = [b.c for b in bars]
    c = last.c
    smas = {n: ix.sma_at(closes, n, len(closes) - 1) for n in (10, 20, 50, 200)}
    atr = ix.atr_series(bars)[-1]
    t = trend(bars)
    rel = ix.rel_volume(bars)
    avg_rng = ix.avg_range_pct(bars)
    today_rng = ix.range_pct(last)
    rng_ratio = today_rng / avg_rng if today_rng is not None and avg_rng else None
    dv_today, dv_avg = ix.dollar_volume(bars)
    s20, s50 = stretch(c, smas[20], atr), stretch(c, smas[50], atr)
    ret1y = ix.period_return(closes, 252)
    spy_ret = ix.period_return([b.c for b in spy], 252) if spy else None
    score = rs_score(closes)
    st = dot_stats(bars)
    bp = ix.buy_pressure(bars)
    market = trend(spy) if spy and len(spy) >= MIN_BARS else None
    return {
        "enough": True,
        "asOf": last.d.isoformat(),
        "bars": len(bars),
        "close": c,
        "trend": None if t is None else {
            "state": t.state, "strength": t.strength, "strengthLabel": t.strength_label, "ageBars": t.age,
        },
        "market": None if market is None else {"state": market.state, "symbol": "SPY"},
        "sma": [{"n": n, "value": v, "pctAbove": ix.pct_above(c, v)} for n, v in smas.items()],
        "atr": {"value": atr, "pct": None if atr is None else atr / c},
        "stretch20": {"atrMultiple": s20, "label": stretch_label(s20)},
        "stretch50": {"atrMultiple": s50, "label": stretch_label(s50, 2.0)},
        "range": {
            "avgPct": avg_rng, "todayPct": today_rng, "ratio": rng_ratio, "label": range_label(rng_ratio),
        },
        "volume": {
            "relative": rel, "label": rel_volume_label(rel), "today": last.v, "avg": ix.avg_volume(bars),
            "dollarToday": dv_today, "dollarAvg": dv_avg, "buyPressure": bp,
        },
        "pctFromHigh52w": ix.pct_from_high(bars),
        "pastYear": {
            "ret": ret1y, "spyRet": spy_ret,
            "vsMarket": None if ret1y is None or spy_ret is None else ret1y - spy_ret,
        },
        "rs": {
            "rating": rs_rating(score, universe_scores or []), "score": score,
            "universe": len(universe_scores or []),
        },
        "pullbacks": {
            "horizonBars": HORIZON, "count": st.count, "pending": st.pending, "winRate": st.win_rate,
            "lowSample": st.low_sample,
            "byGrade": [{"grade": g, "count": st.by_grade_count[g], "winRate": st.by_grade[g]} for g in "ABC"],
            "today": None if st.today is None else {"grade": st.today.grade, "level": st.today.level},
        },
        "patterns": {**strat_tags(bars), "threeLineStrike": three_line_strike(bars)},
        "earnings": countdown(next_earnings, last.d),
    }
