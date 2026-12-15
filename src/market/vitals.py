"""Assemble the vitals payload (plain dict of public numbers) from bars."""

from __future__ import annotations

from datetime import date, timedelta

from src.trade_story.prices import MAX_REF_GAP_DAYS

from . import indicators as ix
from .bars import MBar, clean_bars
from .earnings import countdown
from .patterns import strat_tags, three_line_strike
from .pullbacks import HORIZON, dot_stats
from .quality import (
    UNCHECKED,
    YEAR,
    Jump,
    SplitCheck,
    bad_prices,
    closes_of,
    comparable_from,
    find_jumps,
    is_stale,
    run_starts,
    usable_from,
)
from .rs import rs_rank, rs_rating, rs_score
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
    """last session's range / average range: >=1.5 wide, <0.6 narrow, else normal."""
    if ratio is None:
        return None
    return "wide" if ratio >= 1.5 else "narrow" if ratio < 0.6 else "normal"


def _change(j: Jump) -> str:
    """'fell 49%' / 'rose 177%'."""
    return f"{'fell' if j.factor < 1 else 'rose'} {abs(j.factor - 1) * 100:.0f}%"


def unavailable() -> dict:
    """The state before the split table is loaded: raw prices cannot be told from split ones."""
    return {"enough": False, "status": "unavailable", "bars": 0, "reason": "Vitals are unavailable until split data is loaded."}


def _short(n: int) -> dict:
    return {
        "enough": False, "status": "short", "bars": n,
        "reason": f"Not enough daily history for vitals ({n} bars, need {MIN_BARS}).",
    }


def _withheld(n: int, j: Jump, check: SplitCheck) -> dict:
    if check.looked_at(j.on):
        ending = ". The last split check could not tell which, so it needs a manual look."
    elif check.no_data:
        ending = ". Yahoo has no prices to check it against, so it needs a manual look."
    else:
        ending = ", and this clears after the next nightly split check."
    return {
        "enough": False, "status": "withheld", "bars": n,
        "reason": f"Vitals are held back: the price {_change(j)} on {j.on.isoformat()}, which looks like {j.split}. "
                  f"It is either a split we have not recorded or a real move{ending}",
    }


def _cautions(
    bars: list[MBar], recent: list[MBar], stale: bool, bad: list[Jump], check: SplitCheck, year_known: bool
) -> list[str]:
    """Plain sentences for: old prices, a hole in the past year, a bad price, a very large move.
    Usually none."""
    last, out = bars[-1].d, []
    jumps = [j for j in find_jumps(closes_of(bars), check) if j.on > last - YEAR - timedelta(days=MAX_REF_GAP_DAYS)]
    if stale:
        out.append(
            f"Prices stop at {last.isoformat()}, so these numbers describe that day. RS, the market "
            "comparison and new pullback dots are left out."
        )
    jumped = None if year_known else next((j for j in reversed(jumps) if j.hole), None)
    if jumped:
        out.append(
            f"No prices are stored between {jumped.before.isoformat()} and {jumped.on.isoformat()}, and the price "
            f"{_change(jumped)} across that gap, which could hide a split. RS, the past year and averages that "
            "reach across it are left out."
        )
    if len(recent) < len(bars) and recent[0].d > last - YEAR and not (jumped and jumped.on == recent[0].d):
        out.append(
            f"No prices are stored between {bars[-len(recent) - 1].d.isoformat()} and {recent[0].d.isoformat()}. "
            "Averages, RS and returns that need prices from that gap are left out."
        )
    bad = [j for j in bad if j.on > last - YEAR]
    if bad:
        out.append(
            f"The price {_change(bad[-1])} on {bad[-1].on.isoformat()} and was back the next session, so that day "
            "is left out as a bad price."
        )
    big = [j for j in jumps if not j.hole]
    if big:
        j = next((j for j in reversed(big) if not j.checked), big[-1])
        out.append(f"The price {_change(j)} on {j.on.isoformat()}. " + (
            "Yahoo shows the same move and lists no split, so it is treated as real." if j.checked
            else "If that was a split and not a real move, the numbers here are wrong."
        ))
    return out


def _spy_year(spy: list[MBar], bars: list[MBar]) -> float | None:
    """SPY's return between the same two dates as the symbol's past year."""
    a = ix.anchor_index([b.d for b in bars], 252)
    if a is None:
        return None
    dates = [b.d for b in spy]
    i, j = ix.nearest_index(dates, bars[a].d), ix.nearest_index(dates, bars[-1].d)
    return None if i is None or j is None else spy[j].c / spy[i].c - 1


def compute_vitals(
    bars: list[MBar],
    spy: list[MBar] | None = None,
    universe_scores: list[float] | None = None,
    next_earnings: date | None = None,
    today: date | None = None,
    check: SplitCheck = UNCHECKED,
) -> dict:
    """All vitals for one symbol, oldest bar first. `universe_scores` are the RS scores of the
    OTHER names; `spy` is None on SPY's own page. `enough` is False, with a `status` and a
    one-sentence `reason` and no numbers, under MIN_BARS bars or when the past year holds a jump
    that looks like an unrecorded split and `check` (the symbol's last Yahoo check) does not clear it.

    Moving numbers (averages, ATR, trend, volume, patterns, 52-week high) use only the bars
    since the last hole; year-long comparisons find their start by calendar date."""
    bars = clean_bars(bars)
    if len(bars) < MIN_BARS:
        return _short(len(bars))
    bad = bad_prices(closes_of(bars))
    dropped = {j.i for j in bad}
    bars = [b for i, b in enumerate(bars) if i not in dropped]
    start, blocked = usable_from(closes_of(bars), check)
    if blocked:
        return _withheld(len(bars), blocked, check)
    bars = bars[start:]
    if len(bars) < MIN_BARS:
        return _short(len(bars))

    last = bars[-1]
    c = last.c
    recent = bars[run_starts([b.d for b in bars])[-1]:]
    comparable = bars[comparable_from(closes_of(bars)):]
    dates, all_closes = [b.d for b in comparable], [b.c for b in comparable]
    closes = [b.c for b in recent]
    spy = clean_bars(spy or [])
    stale = is_stale(last.d, [b.d for b in spy], today)
    spy = [b for b in spy if b.d <= last.d]
    if stale or (spy and usable_from(closes_of(spy))[1]):
        spy = []
    spy = spy[comparable_from(closes_of(spy)):]
    smas = {n: ix.sma_at(closes, n, len(closes) - 1) for n in (10, 20, 50, 200)}
    atr = ix.atr_series(recent)[-1]
    t = trend(recent)
    rel = ix.rel_volume(recent)
    avg_rng = ix.avg_range_pct(recent)
    today_rng = ix.range_pct(last)
    rng_ratio = today_rng / avg_rng if today_rng is not None and avg_rng else None
    dv_today, dv_avg = ix.dollar_volume(recent)
    s20, s50 = stretch(c, smas[20], atr), stretch(c, smas[50], atr)
    from_high, high_since = ix.pct_from_high(recent)
    ret1y = ix.period_return(dates, all_closes, 252)
    spy_ret = _spy_year(spy, comparable) if spy else None
    others = universe_scores or []
    score = None if stale else rs_score(dates, all_closes)
    rank = rs_rank(score, others)
    st = dot_stats(bars)
    dot = None if stale else st.today
    market = trend(spy[run_starts([b.d for b in spy])[-1]:]) if spy else None
    return {
        "enough": True,
        "status": "ok",
        "reason": None,
        "stale": stale,
        "cautions": _cautions(bars, recent, stale, bad, check, ret1y is not None),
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
            "relative": rel, "label": rel_volume_label(rel), "today": last.v or None, "avg": ix.avg_volume(recent) or None,
            "dollarToday": dv_today, "dollarAvg": dv_avg or None, "closeLocation": ix.close_location(recent),
        },
        "pctFromHigh52w": from_high,
        "highSince": high_since,
        "pastYear": {
            "ret": ret1y, "spyRet": spy_ret,
            "vsMarket": None if ret1y is None or spy_ret is None else ret1y - spy_ret,
        },
        "rs": {
            "rating": rs_rating(score, others), "score": score,
            "rank": rank[0] if rank else None, "universe": rank[1] if rank else 0,
        },
        "pullbacks": {
            "horizonBars": HORIZON, "count": st.count, "pending": st.pending, "winRate": st.win_rate,
            "ciLow": st.ci[0] if st.ci else None, "ciHigh": st.ci[1] if st.ci else None,
            "baseRate": st.base_rate, "baseCount": st.base_count, "edge": st.edge, "lowSample": st.low_sample,
            "byGrade": [{"grade": g, "count": st.by_grade_count[g], "winRate": st.by_grade[g]} for g in "ABC"],
            "today": None if dot is None else {"grade": dot.grade, "level": dot.level},
        },
        "patterns": {**strat_tags(recent), "threeLineStrike": three_line_strike(recent)},
        "earnings": countdown(next_earnings, today or last.d),
    }
