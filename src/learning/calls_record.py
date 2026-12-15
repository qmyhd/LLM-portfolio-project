"""Track record over scored calls: hit rate by kind, horizon and setup, with Wilson intervals.

Input rows are shaped like `call_scores` joined to `trade_calls` and `discord_messages`:

    {"call_id", "symbol", "kind", "dir", "verdict", "posted_at", "result", ...setup columns}

`result` is the scorer's jsonb (a dict, or its JSON text). Any other key on a row (trend
state at post, stated time horizon, channel, action, a review tag) can be a grouping key.

One row becomes zero or more *outcomes*, one per horizon, each with a status:

- scored: the result is in, and it is a hit or a miss.
- pending: its window has not fully passed yet.
- unscored: the window has passed but the scorer has no result (a price gap, for example).
- flat: the price ended exactly where it started, so neither direction was right.
- never touched: a buy zone the price never reached, so there is no "month after touch".

What each kind of call is judged on:

- direction: one outcome per checkpoint (1 day, 1 week, 1 month, 3 months); a hit when the
  return's sign matches the call.
- target / support / resistance: right or wrong over a fixed window from the post.
- zone: whether the price was higher a month after it first reached the zone.
- stop, and calls with nothing to judge (neutral, unscoreable), give no outcome;
  `verdict_counts` lists them so nothing is hidden.

A call counts only once its whole window has passed, whichever way it went. A target can be
hit on day 5 but can only be missed at the end of six months, so counting hits as they land
would show a near-perfect record that decays later (support and resistance are the mirror:
breaks land early). The day used to decide whether a window has passed is, per row, the
earlier of `as_of` and the row's `scored_through` (the last price date its score used).
With neither, it is the latest price date found anywhere in the rows. This also gives no
look-ahead: a record shown beside a note posted on day D can be built with `as_of=D`.

Several notes on one stock in one week share most of the same price move, so they are close
to one piece of evidence. Outcomes are clustered by (symbol, ISO week of the post); the
interval is a Wilson interval at Kish's effective number, and `min_n` counts clusters. This
does not remove what different stocks and neighbouring weeks have in common (the market), so
the true uncertainty is wider still.

The comparison rate (`chance_rate`) is what a group would score if its own number of bullish
and bearish calls were pinned at random on the stocks called: the rise rate for its bullish
calls, the fall rate for its bearish ones, both taken from all directional calls at the same
horizon in the rows given. A bullish call is right exactly when its stock rises, so a one-way
group measured against mostly its own calls would be compared with itself; then there is no
chance rate and `chance_note` says why. Comparing with simply holding the stock needs prices
for other dates, which these rows do not carry.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from src.learning.dates import to_date
from src.learning.stats import Interval, effective_n, wilson_rate

KIND_HORIZON = {
    "target": "6 months",
    "zone": "1 month after touch",
    "support": "3 months",
    "resistance": "3 months",
}
CHECKPOINT_ORDER = ("1 day", "1 week", "1 month", "3 months")
MIN_N_DEFAULT = 20

# Calendar days after which a window of trading bars has surely finished. For a single return
# the scorer itself refuses anything longer than bars * 1.6 + 6 days (prices.forward), so that
# is the limit. For the running windows: 63 bars take at most 96 days and 126 at most 187 on
# the 2000-2040 NYSE holiday calendar.
CHECKPOINT_DAYS = {"1 day": 7, "1 week": 14, "1 month": 39, "3 months": 106}
WINDOW_DAYS = {"target": 190, "support": 100, "resistance": 100, "zone": 100}

SCORED, PENDING, UNSCORED = "scored", "pending", "unscored"
FLAT, NEVER_TOUCHED = "flat", "never touched"

# Kinds whose one result can land early while the other has to wait for the window to end.
FIRST_PASSAGE = ("target", "support", "resistance")
MAX_UNSCORED_SHARE = 0.1

ONE_WAY_SHARE = 0.9  # at or above this share in one direction, a set of calls is "one-way"
MAX_SELF_SHARE = 0.5  # most of a one-way group's comparison set that may be the group itself


@dataclass(frozen=True)
class Outcome:
    call_id: object
    kind: str
    horizon: str
    status: str
    hit: bool | None  # scored only
    rose: bool | None  # scored direction calls only: did the stock close higher
    row: Mapping


def _as_dict(result) -> dict:
    if result is None:
        return {}
    if isinstance(result, Mapping):
        return dict(result)
    if isinstance(result, (str, bytes)):
        return json.loads(result) if result else {}
    raise TypeError(f"result must be a mapping or JSON text, got {type(result).__name__}")


def data_through(rows: Iterable[Mapping]) -> date | None:
    """The latest price date any result refers to: proof that prices ran at least this far."""
    seen = []
    for row in rows:
        result = _as_dict(row.get("result"))
        seen += [cp.get("date") for cp in result.get("checkpoints") or [] if cp.get("ret") is not None]
        seen += [result.get(k) for k in ("hitDate", "touchDate", "breakDate", "lowestDate")]
    return max((d for d in map(to_date, seen) if d), default=None)


def _status(known_on: date | None, through: date, ret: float | None) -> str:
    """Status of a single return that is known once `known_on` has passed."""
    if known_on is not None and known_on > through:
        return PENDING
    if ret is None:
        return UNSCORED
    return FLAT if ret == 0 else SCORED


def _after(d: date | None, days: int) -> date | None:
    return None if d is None else d + timedelta(days=days)


def outcomes(row: Mapping, through: date) -> list[Outcome]:
    """What one call row contributes, judged with prices up to `through` (see module docstring)."""
    kind, verdict = row.get("kind"), row.get("verdict")
    result = _as_dict(row.get("result"))
    posted = to_date(row.get("posted_at"))

    def make(horizon: str, status: str, hit: bool | None = None, rose: bool | None = None) -> Outcome:
        scored = status == SCORED
        return Outcome(
            row.get("call_id"), kind, horizon, status, hit if scored else None, rose if scored else None, row
        )

    if kind == "direction":
        d = row.get("dir")
        d = None if d in (None, "") else int(d)
        if d not in (-1, 1):
            return []
        out = []
        for cp in result.get("checkpoints") or []:
            label = cp.get("label") or "?"
            ret = None if cp.get("ret") is None else float(cp["ret"])
            known_on = (to_date(cp.get("date")) if ret is not None else None) or _after(
                posted, CHECKPOINT_DAYS.get(label, CHECKPOINT_DAYS["3 months"])
            )
            rose = ret is not None and ret > 0
            out.append(make(label, _status(known_on, through, ret), rose == (d == 1), rose))
        return out

    if kind not in KIND_HORIZON or verdict in ("unscoreable", None, ""):
        return []
    horizon = KIND_HORIZON[kind]
    window_end = _after(posted, WINDOW_DAYS[kind])
    if kind == "zone":
        touch = to_date(result.get("touchDate"))
        if touch is not None:
            ret = (result.get("m1") or {}).get("ret")
            ret = None if ret is None else float(ret)
            # A rise and a fall are both known on the same day, so waiting from the touch is fair.
            status = _status(_after(touch, CHECKPOINT_DAYS["1 month"]), through, ret)
            return [make(horizon, status, ret is not None and ret > 0)]
        if window_end is not None and window_end > through:
            return [make(horizon, PENDING)]
        return [make(horizon, NEVER_TOUCHED if verdict == "wrong" else UNSCORED)]
    if verdict == "neutral":  # already past the target when posted: nothing to judge
        return []
    if window_end is not None and window_end > through:
        return [make(horizon, PENDING)]
    if window_end is None or verdict not in ("right", "wrong"):
        return [make(horizon, UNSCORED)]
    return [make(horizon, SCORED, verdict == "right")]


@dataclass(frozen=True)
class Group:
    key: tuple
    n: int  # scored outcomes; every other status is counted beside it, never inside it
    hits: int
    rate: float | None
    clusters: int  # separate (symbol, ISO week) pairs behind n
    n_eff: float  # independent outcomes n is worth, at most `clusters`
    interval: Interval  # at n_eff, not n
    bullish: int  # scored direction outcomes each way
    bearish: int
    chance_rate: float | None  # see module docstring
    chance_note: str | None  # plain-words reason there is no chance rate
    calls: int
    pending: int
    unscored: int
    flat: int
    never_touched: int
    why_hidden: str | None  # plain-words reason this is not fit for a badge, or None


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


def _visible(rows: Iterable[Mapping], as_of: date | None) -> Iterable[Outcome]:
    """Every outcome of every call that existed on `as_of`, each judged as of its own cut date."""
    rows = list(rows)
    fallback = as_of or data_through(rows) or date.min
    for row in rows:
        posted = to_date(row.get("posted_at"))
        if as_of is not None and posted is not None and posted > as_of:
            continue
        own = to_date(row.get("scored_through"))
        through = fallback if own is None else own if as_of is None else min(own, as_of)
        yield from outcomes(row, through)


def aggregate(
    rows: Iterable[Mapping],
    by: Sequence[str] | Callable[[Outcome], tuple] = ("kind", "horizon"),
    *,
    as_of: date | None = None,
    min_n: int = MIN_N_DEFAULT,
) -> list[Group]:
    """Hit rate per group, sorted by key, with the calls that are not in the rate counted beside it."""
    key = _keyfn(by)
    grouped: dict[tuple, list[Outcome]] = defaultdict(list)
    pool: dict[str, list[Outcome]] = defaultdict(list)  # scored direction outcomes by horizon
    for o in _visible(rows, as_of):
        grouped[key(o)].append(o)
        if o.rose is not None:
            pool[o.horizon].append(o)
    return [_group(k, grouped[k], pool, min_n) for k in sorted(grouped, key=_sort_key)]


def _cluster(o: Outcome) -> tuple:
    posted = to_date(o.row.get("posted_at"))
    return o.row.get("symbol"), posted and tuple(posted.isocalendar())[:2]


def _group(key: tuple, members: list[Outcome], pool: Mapping[str, list[Outcome]], min_n: int) -> Group:
    scored = [o for o in members if o.status == SCORED]
    status = Counter(o.status for o in members)
    n, hits = len(scored), sum(o.hit for o in scored)
    sizes = Counter(map(_cluster, scored))
    n_eff = effective_n(sizes.values())
    bullish = sum(_is_bullish(o) for o in scored if o.rose is not None)
    chance_rate, chance_note = _chance(scored, pool)
    return Group(
        key=key,
        n=n,
        hits=hits,
        rate=hits / n if n else None,
        clusters=len(sizes),
        n_eff=n_eff,
        interval=wilson_rate(hits / n if n else 0.0, n_eff),
        bullish=bullish,
        bearish=sum(o.rose is not None for o in scored) - bullish,
        chance_rate=chance_rate,
        chance_note=chance_note,
        calls=len({o.call_id for o in scored}),
        pending=status[PENDING],
        unscored=status[UNSCORED],
        flat=status[FLAT],
        never_touched=status[NEVER_TOUCHED],
        why_hidden=_why_hidden(members, len(sizes), min_n),
    )


def _is_bullish(o: Outcome) -> bool:
    return o.hit == o.rose


def _one_way(os: Sequence[Outcome]) -> bool:
    up = sum(map(_is_bullish, os))
    return max(up, len(os) - up) >= ONE_WAY_SHARE * len(os)


def _chance(scored: list[Outcome], pool: Mapping[str, list[Outcome]]) -> tuple[float | None, str | None]:
    """(chance rate, None) or (None, why there is not one)."""
    if not scored:
        return None, None
    directional = [o for o in scored if o.rose is not None]
    if not directional:
        return None, "price levels have no comparison rate here: these rows do not say how easy each level was to reach"
    if len(directional) < len(scored):
        return None, "this group mixes directional calls with price levels; add kind to the grouping"
    per_horizon = Counter(o.horizon for o in directional)
    compared = [o for h in per_horizon for o in pool[h]]
    if _one_way(compared):
        return (
            None,
            "nearly every call points the same way, so the hit rate only says how often these stocks rose or fell",
        )
    self_share = sum(m * m / len(pool[h]) for h, m in per_horizon.items()) / len(directional)
    if _one_way(directional) and self_share > MAX_SELF_SHARE:
        return None, f"{self_share:.0%} of the calls it would be compared with are its own"
    rise = {h: sum(o.rose for o in pool[h]) / len(pool[h]) for h in per_horizon}
    expected = sum(rise[o.horizon] if _is_bullish(o) else 1 - rise[o.horizon] for o in directional)
    return expected / len(directional), None


def _why_hidden(members: list[Outcome], clusters: int, min_n: int) -> str | None:
    if not clusters:
        return "nothing has played out yet"
    if clusters < min_n:
        return f"too few to show: {clusters} separate stock-week{'s'[: clusters != 1]}, needs {min_n}"
    racing = Counter(o.status for o in members if o.kind in FIRST_PASSAGE)
    done = racing[SCORED] + racing[UNSCORED]
    if done and racing[UNSCORED] / done > MAX_UNSCORED_SHARE:
        return f"{racing[UNSCORED]} of {done} finished windows have no verdict, so the rate would be lopsided"
    return None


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
    if group.why_hidden or group.rate is None:
        return None
    lo, hi = round(group.interval.low * 100), round(group.interval.high * 100)
    chance = f"chance rate {group.chance_rate:.0%}" if group.chance_rate is not None else "no fair comparison"
    return (
        f"{round(group.rate * 100)}% of {group.n} (likely {lo}–{hi}%, {group.n_eff:.0f} independent at most), "
        f"{group.pending} pending; {chance}"
    )


def time_split(rows: Sequence[Mapping], cutoff: date) -> tuple[list[Mapping], list[Mapping]]:
    """Rows posted before `cutoff` and rows posted on or after it. Never shuffles."""
    before, after = [], []
    for r in rows:
        d = to_date(r.get("posted_at"))
        (before if d is not None and d < cutoff else after).append(r)
    return before, after
