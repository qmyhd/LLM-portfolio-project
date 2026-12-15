"""Recency-weighted Discord sentiment score. Deterministic: no LLM or network calls.

One number per scope (a ticker, or every idea) on a -100..+100 scale, built from
the parsed ideas already stored in ``discord_parsed_ideas``:

* polarity      bullish +1, bearish -1, neutral and mixed 0
* confidence    the parser's confidence, clamped to 0..1 (missing -> 0.5)
* message share a message that the parser split into k ideas for the scope counts
                once in total (each idea 1/k), so one long post cannot outvote a week
* recency       exponential decay with a 14-day half-life, measured from the time the
                message was POSTED (``discord_messages.timestamp``), never import time
* shrinkage     score = 100 * sum(w * p) / (sum(w) + 1). The +1 is one fresh,
                fully confident message of "no view": a lone message cannot pin the
                gauge, and a scope nobody has talked about lately drifts to 0.

``evidence`` (sum of weights) is the "how much is this based on" number: about the
count of fresh, confident messages. Below ``LOW_EVIDENCE`` the label says so.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

HALF_LIFE_DAYS = 14.0  # Qais, 12/15: two weeks
PRIOR_WEIGHT = 1.0
LOW_EVIDENCE = 0.5
LOOKBACK_DAYS = 210  # 180 days of decay (weight < 0.02%) behind the 30-day-ago trend point
MOVER_DAYS = 14
STALE_DAYS = 7
SNIPPET_CHARS = 90

POLARITY: dict[str, int] = {"bullish": 1, "bearish": -1, "neutral": 0, "mixed": 0}
DIRECTIONS = ("bullish", "neutral", "mixed", "bearish")
RELAYED = frozenset({"external_person", "institution"})


@dataclass(frozen=True)
class Idea:
    message_id: str
    symbol: str | None
    direction: str
    confidence: float
    posted_at: datetime
    mine: bool
    key: str = ""
    text: str = ""

    @property
    def polarity(self) -> int:
        return POLARITY.get(self.direction, 0)


def to_utc(value: Any) -> datetime | None:
    """A timestamp from the DB or a string (ISO, with ``T`` or a space, ``Z`` or offset)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    else:
        s = str(value).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def parse_confidence(value: Any) -> float:
    if value is None:
        return 0.5
    try:
        c = float(value)
    except (TypeError, ValueError):
        return 0.5
    return 0.0 if math.isnan(c) else max(0.0, min(c, 1.0))


def ideas_from_rows(
    rows: Iterable[Any], owner_author_id: str | None = None, owner_author: str | None = None
) -> list[Idea]:
    """DB rows -> Idea. A row is Qais's own view when its author is the owner and the
    parser did not mark it as relayed from someone else."""
    out: list[Idea] = []
    for row in rows:
        m: Mapping = row._mapping if hasattr(row, "_mapping") else row
        posted = to_utc(m.get("posted_at") or m.get("timestamp") or m.get("created_at"))
        if posted is None:
            continue
        author_id = m.get("author_id")
        by_owner = (
            owner_author_id is not None
            and author_id is not None
            and str(author_id) == str(owner_author_id)
        ) or (author_id is None and owner_author is not None and m.get("author") == owner_author)
        mine = bool(by_owner) and m.get("attribution_kind") not in RELAYED
        sym = m.get("symbol") or m.get("primary_symbol")
        out.append(
            Idea(
                message_id=str(m.get("message_id") or ""),
                symbol=str(sym).upper() if sym else None,
                direction=str(m.get("direction") or "neutral").lower(),
                confidence=parse_confidence(m.get("confidence")),
                posted_at=posted,
                mine=mine,
                key=str(m.get("id") or ""),
                text=str(m.get("idea_text") or "").strip(),
            )
        )
    return out


def weights(ideas: list[Idea], as_of: datetime, half_life: float = HALF_LIFE_DAYS) -> list[tuple[Idea, float]]:
    """One (idea, weight) per idea posted by ``as_of``: confidence x 0.5^(age/half-life),
    divided by the number of ideas its message contributed, so each message counts once."""
    live = [i for i in ideas if i.posted_at <= as_of]
    per_message = Counter(i.message_id for i in live)
    out = []
    for i in live:
        age_days = max(0.0, (as_of - i.posted_at).total_seconds() / 86400)
        decay = 0.5 ** (age_days / half_life)
        out.append((i, i.confidence * decay / per_message[i.message_id]))
    return out


@dataclass(frozen=True)
class Score:
    value: float | None  # -100..100; None when there is nothing at all to score
    evidence: float  # sum of weights


def score(ideas: list[Idea], as_of: datetime, half_life: float = HALF_LIFE_DAYS) -> Score:
    weighted = weights(ideas, as_of, half_life)
    if not weighted:
        return Score(None, 0.0)
    num = sum(w * i.polarity for i, w in weighted)
    den = sum(w for _, w in weighted)
    return Score(round(100 * num / (den + PRIOR_WEIGHT), 1), round(den, 2))


def label(value: float | None, evidence: float) -> str:
    if value is None:
        return "No data"
    if evidence < LOW_EVIDENCE:
        return "Too little recent data"
    # Label the number the card prints: the score rounded to a whole point the way
    # JavaScript's Math.round does (halves go up), so 49.6 reads "+50" and "Strongly bullish".
    v = math.floor(value + 0.5)
    if v >= 50:
        return "Strongly bullish"
    if v >= 15:
        return "Bullish"
    if v > -15:
        return "Neutral"
    if v > -50:
        return "Bearish"
    return "Strongly bearish"


def _change(now: Score, then: Score) -> float | None:
    if now.value is None or then.value is None:
        return None
    return round(now.value - then.value, 1)


def _snippet(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= SNIPPET_CHARS:
        return text
    return text[: SNIPPET_CHARS - 1].rsplit(" ", 1)[0] + "…"


def movers(
    ideas: list[Idea], as_of: datetime, by_symbol: bool, limit: int = 3, half_life: float = HALF_LIFE_DAYS
) -> list[dict]:
    """What moved the score: the largest contributions (in score points) from the last
    ``MOVER_DAYS``. Grouped by ticker for the all-ideas scope, one idea per row for a ticker."""
    weighted = weights(ideas, as_of, half_life)
    den = sum(w for _, w in weighted) + PRIOR_WEIGHT
    cutoff = as_of - timedelta(days=MOVER_DAYS)
    recent = [(i, w) for i, w in weighted if i.posted_at >= cutoff and i.polarity != 0]
    rows: list[dict] = []
    if by_symbol:
        groups: dict[str, list[tuple[Idea, float]]] = defaultdict(list)
        for i, w in recent:
            groups[i.symbol or "MARKET"].append((i, w))
        for sym, items in groups.items():
            pts = 100 * sum(w * i.polarity for i, w in items) / den
            rows.append({
                "key": sym,
                "label": sym,
                "direction": "bullish" if pts > 0 else "bearish",
                "points": round(pts, 1),
                "ideaCount": len(items),
                "lastAt": max(i.posted_at for i, _ in items).isoformat(),
                "mine": all(i.mine for i, _ in items),
            })
    else:
        # One row per message: its largest contribution (a message split into k ideas
        # would otherwise fill the list with k near-identical rows).
        best: dict[str, tuple[Idea, float]] = {}
        for i, w in recent:
            mid = i.message_id or f"idea-{i.key}"
            if mid not in best or w > best[mid][1]:
                best[mid] = (i, w)
        for i, w in best.values():
            rows.append({
                "key": i.key or i.message_id,
                "label": _snippet(i.text) or i.direction,
                "direction": i.direction,
                "points": round(100 * w * i.polarity / den, 1),
                "ideaCount": 1,
                "lastAt": i.posted_at.isoformat(),
                "mine": i.mine,
            })
    rows = [r for r in rows if abs(r["points"]) >= 0.1]
    rows.sort(key=lambda r: abs(r["points"]), reverse=True)
    return rows[:limit]


def _side(ideas: list[Idea], as_of: datetime, window_start: datetime) -> dict:
    s = score(ideas, as_of)
    return {
        "score": s.value,
        "label": label(s.value, s.evidence),
        "evidenceWeight": s.evidence,
        "ideaCount": sum(1 for i in ideas if window_start <= i.posted_at <= as_of),
    }


def summarize(ideas: list[Idea], as_of: datetime, window_days: int, by_symbol: bool) -> dict:
    """Everything the gauge needs, as plain values (the route wraps it in its models)."""
    window_start = as_of - timedelta(days=window_days)
    in_window = [i for i in ideas if window_start <= i.posted_at <= as_of]
    counts = Counter(i.direction if i.direction in POLARITY else "neutral" for i in in_window)
    total = len(in_window)

    def pct(n: int) -> float | None:
        return round(n / total * 100, 1) if total else None

    now = score(ideas, as_of)
    last = max((i.posted_at for i in ideas if i.posted_at <= as_of), default=None)
    return {
        "totalMentions": total,
        "messageCount": len({i.message_id for i in in_window}),
        "bullishCount": counts["bullish"],
        "bearishCount": counts["bearish"],
        "neutralCount": counts["neutral"],
        "mixedCount": counts["mixed"],
        "bullishPct": pct(counts["bullish"]),
        "bearishPct": pct(counts["bearish"]),
        "neutralPct": pct(counts["neutral"]),
        "mixedPct": pct(counts["mixed"]),
        "firstMentionedAt": min(i.posted_at for i in in_window).isoformat() if in_window else None,
        "lastMentionedAt": last.isoformat() if last else None,
        "score": now.value,
        "scoreLabel": label(now.value, now.evidence),
        "evidenceWeight": now.evidence,
        "halfLifeDays": HALF_LIFE_DAYS,
        "change7d": _change(now, score(ideas, as_of - timedelta(days=7))),
        "change30d": _change(now, score(ideas, as_of - timedelta(days=30))),
        "mine": _side([i for i in ideas if i.mine], as_of, window_start),
        "others": _side([i for i in ideas if not i.mine], as_of, window_start),
        "movers": movers(ideas, as_of, by_symbol=by_symbol),
        "asOf": as_of.isoformat(),
        "stale": last is None or (as_of - last) > timedelta(days=STALE_DAYS),
    }
