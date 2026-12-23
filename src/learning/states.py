"""Turn messages, notes and bars into Markov state sequences.

Three families (see the ml-learning report, section "Markov chains"):

- Sentiment regime per day (market-wide or per ticker): bearish / neutral / bullish from the
  mean score of that day's messages, and "quiet" for a trading day with none.
- Qais's own call states per ticker, one step per note: what the note says he is doing.
- Price regime per day from the vitals trend states (bullish / bearish / choppy).

Every state here is computed from data available at that step; nothing looks forward.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date

from src.learning.dates import to_instant

BEARISH, NEUTRAL, BULLISH, QUIET = "bearish", "neutral", "bullish", "quiet"
SENTIMENT_STATES = (BEARISH, NEUTRAL, BULLISH, QUIET)

# One step per note about a ticker.
WATCH, LONG, HOLD, REDUCE, BEAR = "watch", "long", "hold", "reduce", "bear"
CALL_STATES = (WATCH, LONG, HOLD, REDUCE, BEAR)

PRICE_STATES = ("bullish", "choppy", "bearish")


def sentiment_state(score: float, lo: float = -0.2, hi: float = 0.2) -> str:
    """Bucket a score in [-1, 1]: below lo bearish, above hi bullish, else neutral."""
    if lo >= hi:
        raise ValueError("lo must be below hi")
    if score < lo:
        return BEARISH
    if score > hi:
        return BULLISH
    return NEUTRAL


def daily_sentiment_states(
    events: Iterable[tuple[date, float]],
    days: Sequence[date],
    *,
    lo: float = -0.2,
    hi: float = 0.2,
) -> list[str]:
    """One state per day in `days` (the trading calendar, in order): the bucketed mean score
    of that day's events, or QUIET when there were none. Events off the calendar are ignored
    (a weekend message should be mapped to the next trading day by the caller)."""
    by_day: dict[date, list[float]] = defaultdict(list)
    for d, s in events:
        by_day[d].append(float(s))
    out = []
    for d in days:
        xs = by_day.get(d)
        out.append(QUIET if not xs else sentiment_state(sum(xs) / len(xs), lo, hi))
    return out


def call_state(action: str | None, stance: str | None) -> str | None:
    """Map one note's read (action, stance) to a call state; None when it says nothing usable."""
    a = (action or "").lower()
    s = (stance or "").lower()
    if a in ("buy", "add"):
        return LONG
    if a == "hold":
        return HOLD
    if a in ("trim", "sell"):
        return REDUCE
    if a in ("short",) or (a in ("", "none", "watch", "hedge") and s == "bearish"):
        return BEAR
    if a == "watch" or s in ("bullish", "neutral", "mixed"):
        return WATCH
    return None


def call_sequences(notes: Iterable[Mapping], *, min_len: int = 2) -> dict[str, list[str]]:
    """Per-ticker call-state sequences from note rows {symbol, posted_at, action, stance}.

    Notes are ordered by the instant they were posted, whatever time zone each is written in;
    a note with no readable post time has no place in the order and is dropped. Consecutive notes in the same state stay as repeats (that
    repetition is what the diagonal of the chain measures). Tickers with fewer than
    `min_len` states are dropped."""
    by_sym: dict[str, list[tuple]] = defaultdict(list)
    for n in notes:
        st = call_state(n.get("action"), n.get("stance") or n.get("direction"))
        sym = n.get("symbol")
        at = to_instant(n.get("posted_at"))
        if st is None or not sym or at is None:
            continue
        by_sym[sym].append((at, st))
    out = {}
    for sym, xs in by_sym.items():
        xs.sort(key=lambda t: t[0])
        if len(xs) >= min_len:
            out[sym] = [st for _, st in xs]
    return out


def price_sequences(states: Sequence[str | None]) -> list[list[str]]:
    """Split a per-bar trend-state list (None before SMA50 exists) into runs with no None."""
    runs: list[list[str]] = []
    cur: list[str] = []
    for s in states:
        if s is None:
            if cur:
                runs.append(cur)
            cur = []
        else:
            if s not in PRICE_STATES:
                raise ValueError(f"unknown price state: {s}")
            cur.append(s)
    if cur:
        runs.append(cur)
    return runs
