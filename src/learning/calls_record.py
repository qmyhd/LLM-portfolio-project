"""Track record over scored calls: hit rate by kind, horizon and setup, with Wilson intervals.

Input rows are shaped like `call_scores` joined to `trade_calls` and `discord_messages`:

    {"call_id", "symbol", "kind", "dir", "verdict", "posted_at", "result", ...setup columns}

`result` is the scorer's jsonb (a dict, or its JSON text). Any other key on a row (trend
state at post, stated time horizon, channel, action, a review tag) can be a grouping key.

One row becomes zero or more *outcomes*, each a (horizon, hit) pair with the date it was
decided:

- direction: one outcome per checkpoint that has a return (1 day, 1 week, 1 month,
  3 months); a hit when the return's sign matches the call. Its "always long" counterpart
  (did the stock rise) is kept so a bullish-heavy record can be compared with the base rate.
- target / zone / support / resistance: one outcome from the verdict (right = hit,
  wrong = miss) at the rule's fixed window. neutral, pending and unscoreable give none;
  they are counted separately so nothing is hidden.
- stop: informational only, never an outcome.

No look-ahead: `as_of` keeps only outcomes decided on or before that date, so a track
record shown beside a note posted on day D can be built from calls that had played out
by D.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from src.learning.stats import Interval, wilson

KIND_HORIZON = {
    "target": "6 months",
    "zone": "1 month after touch",
    "support": "3 months",
    "resistance": "3 months",
}
CHECKPOINT_ORDER = ("1 day", "1 week", "1 month", "3 months")
MIN_N_DEFAULT = 20


@dataclass(frozen=True)
class Outcome:
    call_id: object
    kind: str
    horizon: str
    hit: bool
    rose: bool | None  # direction only: did the stock close higher at this checkpoint
    decided_on: date | None
    row: Mapping


def _as_dict(result) -> dict:
    if result is None:
        return {}
    if isinstance(result, Mapping):
        return dict(result)
    if isinstance(result, (str, bytes)):
        return json.loads(result) if result else {}
    raise TypeError(f"result must be a mapping or JSON text, got {type(result).__name__}")


def _to_date(v) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v)
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _add_days(d: date | None, n: int | None) -> date | None:
    if d is None or n is None:
        return None
    return d + timedelta(days=int(n))


def outcomes(row: Mapping) -> list[Outcome]:
    """The scored outcomes one call row contributes (see module docstring)."""
    kind = row.get("kind")
    verdict = row.get("verdict")
    result = _as_dict(row.get("result"))
    posted = _to_date(row.get("posted_at"))
    cid = row.get("call_id")
    if kind == "direction":
        d = row.get("dir")
        d = None if d in (None, "") else int(d)
        if d not in (-1, 1):
            return []
        out = []
        for cp in result.get("checkpoints") or []:
            ret = cp.get("ret")
            if ret is None:
                continue
            ret = float(ret)
            sign = 1 if ret > 0 else -1 if ret < 0 else 0
            out.append(Outcome(cid, kind, cp.get("label") or "?", sign == d, ret > 0, _to_date(cp.get("date")), row))
        return out
    if kind in KIND_HORIZON and verdict in ("right", "wrong"):
        decided = _decided_on(kind, result, posted)
        return [Outcome(cid, kind, KIND_HORIZON[kind], verdict == "right", None, decided, row)]
    return []


def _decided_on(kind: str, result: dict, posted: date | None) -> date | None:
    """Best available date the verdict became known (conservative when unknown)."""
    if kind == "target":
        return _to_date(result.get("hitDate"))  # a miss is only known at the window end: None
    if kind == "zone":
        m1 = result.get("m1") or {}
        touch = _to_date(result.get("touchDate"))
        # The 1-month return is known about 21 trading days (~31 calendar days) after the touch.
        return _add_days(touch, 31) if m1.get("ret") is not None else None
    if kind in ("support", "resistance"):
        return _to_date(result.get("breakDate"))
    return posted


def _decided_by(o: Outcome, as_of: date) -> bool:
    if o.decided_on is not None:
        return o.decided_on <= as_of
    # Unknown decision date: only count it when the longest window has surely passed.
    posted = _to_date(o.row.get("posted_at"))
    return posted is not None and _add_days(posted, 190) <= as_of


@dataclass(frozen=True)
class Group:
    key: tuple
    n: int
    hits: int
    rate: float | None
    interval: Interval
    always_long_rate: float | None  # direction outcomes only
    calls: int
    enough: bool  # n >= min_n: safe to show as a badge


def _keyfn(by: Sequence[str] | Callable[[Outcome], tuple]) -> Callable[[Outcome], tuple]:
    if callable(by):
        return by

    def f(o: Outcome) -> tuple:
        vals = []
        for k in by:
            if k == "kind":
                vals.append(o.kind)
            elif k == "horizon":
                vals.append(o.horizon)
            else:
                vals.append(o.row.get(k))
        return tuple(vals)

    return f


def aggregate(
    rows: Iterable[Mapping],
    by: Sequence[str] | Callable[[Outcome], tuple] = ("kind", "horizon"),
    *,
    as_of: date | None = None,
    min_n: int = MIN_N_DEFAULT,
) -> list[Group]:
    """Hit rate per group, sorted by key. `as_of` drops outcomes not yet decided by then."""
    key = _keyfn(by)
    hits: Counter = Counter()
    n: Counter = Counter()
    rose: Counter = Counter()
    n_dir: Counter = Counter()
    calls: dict[tuple, set] = defaultdict(set)
    for row in rows:
        for o in outcomes(row):
            if as_of is not None and not _decided_by(o, as_of):
                continue
            k = key(o)
            n[k] += 1
            hits[k] += o.hit
            calls[k].add(o.call_id)
            if o.rose is not None:
                n_dir[k] += 1
                rose[k] += o.rose
    groups = []
    for k in sorted(n, key=_sort_key):
        groups.append(
            Group(
                key=k,
                n=n[k],
                hits=hits[k],
                rate=hits[k] / n[k] if n[k] else None,
                interval=wilson(hits[k], n[k]),
                always_long_rate=(rose[k] / n_dir[k]) if n_dir[k] else None,
                calls=len(calls[k]),
                enough=n[k] >= min_n,
            )
        )
    return groups


def _sort_key(k: tuple) -> tuple:
    out = []
    for v in k:
        if v in CHECKPOINT_ORDER:
            out.append((0, CHECKPOINT_ORDER.index(v), ""))
        else:
            out.append((1, 0, "" if v is None else str(v)))
    return tuple(out)


def verdict_counts(rows: Iterable[Mapping]) -> dict[str, Counter]:
    """Verdicts per kind, so pending / neutral / unscoreable calls are never silently dropped."""
    out: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        out[r.get("kind") or "?"][r.get("verdict") or "?"] += 1
    return dict(out)


def badge(group: Group) -> str | None:
    """Plain-words badge text, or None when the sample is too small to show."""
    if not group.enough or group.rate is None:
        return None
    lo, hi = round(group.interval.low * 100), round(group.interval.high * 100)
    return f"{round(group.rate * 100)}% of {group.n} (likely {lo}–{hi}%)"


def time_split(rows: Sequence[Mapping], cutoff: date) -> tuple[list[Mapping], list[Mapping]]:
    """Rows posted before `cutoff` and rows posted on or after it. Never shuffles."""
    before, after = [], []
    for r in rows:
        d = _to_date(r.get("posted_at"))
        (before if d is not None and d < cutoff else after).append(r)
    return before, after
