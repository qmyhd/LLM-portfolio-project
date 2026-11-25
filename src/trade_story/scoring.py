"""Score a call against split-adjusted bars, from the last close before it was posted.

A call's levels are stored as written in the note (the share basis on the day it was
posted); they are moved to the bars' adjusted basis with `level_factor` before scoring.

Verdicts: right / wrong / neutral (nothing to judge, or informational) /
unscoreable (no reference bar) / pending (the window has not played out yet).
Window lengths are bars in the symbol's own bar list. A window stops at a price gap
(two bars more than MAX_REF_GAP_DAYS apart, the `gaps()` rule): an outcome found before
the gap stands; with none, the call is pending ("Price gap after ..."), never judged
across the hole.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime

from sqlalchemy import text

from src.db import execute_sql, transaction
from src.trade_story.calls import CallDraft
from src.trade_story.prices import (
    MAX_REF_GAP_DAYS,
    Bar,
    adjust_factor,
    et_parts,
    forward,
    load_bars,
    load_splits,
    ref_index,
)
from src.yahoo_history import Split

CHECKPOINTS = (("1 day", 1), ("1 week", 5), ("1 month", 21), ("3 months", 63))
TARGET_BARS = 126
ZONE_BARS = 63
LEVEL_BARS = 63
MINUS = "−"


@dataclass(frozen=True)
class CallScore:
    verdict: str
    line: str
    ref_date: date | None
    ref_close: float | None
    result: dict


def _money(v: float) -> str:
    return f"${v:.2f}"


def _pct(r: float, dp: int = 1) -> str:
    return ("+" if r >= 0 else MINUS) + f"{abs(r * 100):.{dp}f}%"


def _d(d: date) -> str:
    return f"{d:%b} {d.day}, {d.year}"


def _days(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _gap_at(bars: list[Bar], i: int, n: int) -> int | None:
    """First bar in the n-bar window after i that sits across a price gap from the one before."""
    for j in range(i + 1, min(i + n, len(bars) - 1) + 1):
        if (bars[j].d - bars[j - 1].d).days > MAX_REF_GAP_DAYS:
            return j
    return None


def _window(bars: list[Bar], i: int, n: int) -> range:
    """The n bars after i, cut short before a price gap."""
    g = _gap_at(bars, i, n)
    end = min(i + n, len(bars) - 1) if g is None else g - 1
    return range(i + 1, end + 1)


def _gap_pending(bars: list[Bar], i: int, n: int, result: dict | None = None):
    """('pending', line, result) when the window hits a price gap, else None."""
    g = _gap_at(bars, i, n)
    if g is None:
        return None
    return "pending", f"Price gap after {_d(bars[g - 1].d)} before this played out", result or {}


def _complete(bars: list[Bar], i: int, n: int) -> bool:
    return i + n <= len(bars) - 1


def _fwd(f) -> dict:
    return {"ret": f.ret, "why": f.why}


def _direction(call, bars, i, ref, post_day):
    cps, right, scored = [], 0, 0
    for label, n in CHECKPOINTS:
        f = forward(bars, i, n, ref)
        cps.append(
            {
                "label": label,
                "ret": f.ret,
                "why": f.why,
                "close": bars[f.j].c if f.j is not None else None,
                "date": _iso(bars[f.j].d) if f.j is not None else None,
            }
        )
        if f.ret is not None:
            scored += 1
            right += (1 if f.ret > 0 else -1 if f.ret < 0 else 0) == call.dir
    result = {"checkpoints": cps}
    if not scored:
        return "pending", "Not enough data yet", result
    verdict = "right" if right >= -(-scored // 2) else "wrong"
    return verdict, f"Right at {right} of {scored} checkpoints", result


def _target(call, bars, i, ref, post_day):
    v = call.value
    down = call.dir == -1
    if (down and ref <= v) or (not down and ref >= v):
        side = "below" if down else "above"
        return "neutral", f"Already {side} {_money(v)} when posted ({_money(ref)})", {}
    for j in _window(bars, i, TARGET_BARS):
        if (bars[j].l <= v) if down else (bars[j].h >= v):
            n = (bars[j].d - post_day).days
            verb = "Fell to" if down else "Reached"
            line = f"{verb} {_money(v)} on {_d(bars[j].d)}, {_days(n)} later ({_pct(v / ref - 1)})"
            return "right", line, {"hitDate": _iso(bars[j].d), "days": n}
    if gap := _gap_pending(bars, i, TARGET_BARS):
        return gap
    if not _complete(bars, i, TARGET_BARS):
        return "pending", f"Has not {'fallen to' if down else 'reached'} {_money(v)} yet", {}
    return "wrong", f"Did not {'fall to' if down else 'reach'} {_money(v)} within 6 months", {}


def _lowest(bars, i, n):
    lj = None
    for j in _window(bars, i, n):
        if lj is None or bars[j].l < bars[lj].l:
            lj = j
    return lj


def _zone(call, bars, i, ref, post_day):
    hi = call.high
    if bars[i].l <= hi and bars[i].c <= hi:
        touch = i
    else:
        touch = next((j for j in _window(bars, i, ZONE_BARS) if bars[j].l <= hi), None)
    if touch is None:
        lj = _lowest(bars, i, ZONE_BARS)
        low_info = {} if lj is None else {"lowest": bars[lj].l, "lowestDate": _iso(bars[lj].d)}
        if gap := _gap_pending(bars, i, ZONE_BARS, low_info):
            return gap
        if not _complete(bars, i, ZONE_BARS):
            return "pending", f"Has not traded down to {_money(hi)} yet", low_info
        return (
            "wrong",
            f"Never traded down to {_money(hi)} within 3 months "
            f"(low {_money(bars[lj].l)} on {_d(bars[lj].d)})",
            low_info,
        )
    entry = min(hi, bars[touch].h)
    m1, m3 = forward(bars, touch, 21, entry), forward(bars, touch, 63, entry)
    days = (bars[touch].d - post_day).days
    later = f", {_days(days)} later" if days > 0 else ""
    line = (
        f"Traded into the zone on {_d(bars[touch].d)}{later}. From {_money(entry)}: "
        + ("1 month n/a" if m1.ret is None else f"{_pct(m1.ret)} a month later")
        + ("" if m3.ret is None else f", {_pct(m3.ret)} after 3 months")
    )
    verdict = "neutral" if m1.ret is None else ("right" if m1.ret > 0 else "wrong")
    result = {
        "touchDate": _iso(bars[touch].d),
        "days": days,
        "entry": entry,
        "m1": _fwd(m1),
        "m3": _fwd(m3),
    }
    return verdict, line, result


def _support(call, bars, i, ref, post_day):
    lo = call.low
    for j in _window(bars, i, LEVEL_BARS):
        if bars[j].c < lo:
            return (
                "wrong",
                f"Closed below {_money(lo)} on {_d(bars[j].d)} ({_money(bars[j].c)})",
                {"breakDate": _iso(bars[j].d), "breakClose": bars[j].c},
            )
    lj = _lowest(bars, i, LEVEL_BARS)
    lowest = bars[lj].l if lj is not None else None
    result = {"lowest": lowest}
    if gap := _gap_pending(bars, i, LEVEL_BARS, result):
        return gap
    if not _complete(bars, i, LEVEL_BARS):
        return "pending", f"Holding {_money(lo)} so far", result
    dip = f" (dipped to {_money(lowest)} intraday)" if lowest is not None and lowest < lo else ""
    return "right", f"Held {_money(lo)} on every close for 3 months{dip}", result


def _resistance(call, bars, i, ref, post_day):
    hi = call.high
    for j in _window(bars, i, LEVEL_BARS):
        if bars[j].c > hi:
            return (
                "wrong",
                f"Closed above {_money(hi)} on {_d(bars[j].d)} ({_money(bars[j].c)})",
                {"breakDate": _iso(bars[j].d), "breakClose": bars[j].c},
            )
    if gap := _gap_pending(bars, i, LEVEL_BARS):
        return gap
    if not _complete(bars, i, LEVEL_BARS):
        return "pending", f"Staying below {_money(hi)} so far", {}
    return "right", f"Held below {_money(hi)} on every close for 3 months", {}


def _stop(call, bars, i, ref, post_day):
    v = call.value
    for j in _window(bars, i, LEVEL_BARS):
        if bars[j].l <= v:
            n = (bars[j].d - post_day).days
            return (
                "neutral",
                f"A day's low reached the {_money(v)} stop on {_d(bars[j].d)}, {_days(n)} later",
                {"touchDate": _iso(bars[j].d), "days": n},
            )
    if gap := _gap_pending(bars, i, LEVEL_BARS):
        return gap
    return "neutral", f"No day's low reached the {_money(v)} stop within 3 months", {}


_RULES = {
    "direction": _direction,
    "target": _target,
    "zone": _zone,
    "support": _support,
    "resistance": _resistance,
    "stop": _stop,
}


def level_factor(splits: list[Split], posted_at: datetime) -> float:
    """Multiplier from a note's prices as written to the bars' split-adjusted basis."""
    return adjust_factor(splits, et_parts(posted_at)[0])


def adjust_levels(call: CallDraft, factor: float) -> CallDraft:
    """The call with low/high/value moved to the adjusted basis."""
    if factor == 1.0:
        return call

    def scale(v: float | None) -> float | None:
        return None if v is None else v * factor

    return replace(call, low=scale(call.low), high=scale(call.high), value=scale(call.value))


def score_call(
    call: CallDraft, bars: list[Bar], posted_at: datetime, splits: list[Split] | tuple = ()
) -> CallScore:
    """`call` carries levels as written in the note; `splits` moves them onto `bars`' basis."""
    rule = _RULES.get(call.kind)
    if rule is None:
        raise ValueError(f"unknown call kind: {call.kind}")
    call = adjust_levels(call, level_factor(list(splits), posted_at))
    i = ref_index(bars, posted_at)
    if i is None:
        return CallScore("unscoreable", "No close before this was posted to score it from", None, None, {})
    ref = bars[i].c
    post_day = et_parts(posted_at)[0]
    verdict, line, result = rule(call, bars, i, ref, post_day)
    return CallScore(verdict, line, bars[i].d, ref, result)


def _row(r) -> Mapping:
    return r if isinstance(r, Mapping) else r._mapping


def prices_version(symbol: str) -> str:
    rows = execute_sql(
        "SELECT (SELECT max(updated_at) FROM ohlcv_daily WHERE symbol = :symbol) AS v, "
        "(SELECT count(*) FROM stock_splits WHERE symbol = :symbol) AS n",
        {"symbol": symbol},
        fetch_results=True,
    )
    r = _row(rows[0])
    return f"{r['v']}|{r['n']}"


_CALLS = """
SELECT tc.id, tc.symbol, tc.kind, tc.dir, tc.low, tc.high, tc.value, tc.horizon, tc.label,
       tc.confidence, tc.idea_id, dm."timestamp"::timestamptz AS posted_at,
       cs.prices_version AS scored_version
FROM trade_calls tc
JOIN discord_messages dm ON dm.message_id = tc.message_id
LEFT JOIN call_scores cs ON cs.call_id = tc.id
WHERE (CAST(:symbol AS text) IS NULL OR tc.symbol = CAST(:symbol AS text))
ORDER BY tc.symbol, tc.id
"""

UPSERT_SQL = """
INSERT INTO call_scores (call_id, ref_date, ref_close, verdict, result, prices_version, computed_at)
VALUES (:call_id, :ref_date, :ref_close, :verdict, CAST(:result AS jsonb), :prices_version, now())
ON CONFLICT (call_id) DO UPDATE SET
  ref_date = EXCLUDED.ref_date, ref_close = EXCLUDED.ref_close, verdict = EXCLUDED.verdict,
  result = EXCLUDED.result, prices_version = EXCLUDED.prices_version, computed_at = now()
"""


def score_record(call_id: int, score: CallScore, version: str) -> dict:
    """The bind parameters `UPSERT_SQL` takes for one scored call."""
    return {
        "call_id": call_id,
        "ref_date": score.ref_date,
        "ref_close": score.ref_close,
        "verdict": score.verdict,
        "result": json.dumps(score.result),
        "prices_version": version,
    }


def _num(v) -> float | None:
    return None if v is None else float(v)


def refresh_scores(symbol: str | None = None, *, apply: bool = False) -> dict:
    """Recompute scores whose prices_version changed. Dry-run unless apply=True."""
    rows = [_row(r) for r in execute_sql(_CALLS, {"symbol": symbol}, fetch_results=True)]
    versions: dict[str, str] = {}
    bars_by_symbol: dict[str, list[Bar]] = {}
    splits_by_symbol: dict[str, list[Split]] = {}
    records, verdicts = [], Counter()
    for r in rows:
        sym = r["symbol"]
        if sym not in versions:
            versions[sym] = prices_version(sym)
        if r["scored_version"] == versions[sym]:
            continue
        if sym not in bars_by_symbol:
            bars_by_symbol[sym] = load_bars(sym)
            splits_by_symbol[sym] = load_splits(sym)
        call = CallDraft(
            r["kind"],
            r["dir"],
            _num(r["low"]),
            _num(r["high"]),
            _num(r["value"]),
            r["horizon"],
            r["label"],
            _num(r["confidence"]),
            None if r["idea_id"] is None else str(r["idea_id"]),
        )
        s = score_call(call, bars_by_symbol[sym], r["posted_at"], splits_by_symbol[sym])
        verdicts[s.verdict] += 1
        records.append(score_record(r["id"], s, versions[sym]))
    if apply and records:
        with transaction() as conn:
            conn.execute(text(UPSERT_SQL), records)
    return {
        "calls": len(rows),
        "stale": len(records),
        "verdicts": dict(verdicts),
        "applied": apply,
    }
