"""Turn parsed Discord ideas into scoreable calls (source = parser_v1)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Mapping

from sqlalchemy import text

from src.config import OWNER_DISCORD_AUTHOR, OWNER_DISCORD_AUTHOR_ID
from src.db import execute_sql, transaction

RELAYED = ("external_person", "institution")
TRIGGER_MAX = 40


@dataclass(frozen=True)
class CallDraft:
    kind: str
    dir: int | None
    low: float | None
    high: float | None
    value: float | None
    horizon: str | None
    label: str
    confidence: float | None
    idea_id: str | None


def owner_message_sql(dm: str = "dm") -> str:
    """SQL condition for the owner's own human messages (bind :owner_author_id, :owner_author)."""
    return (
        f"(({dm}.author_id = :owner_author_id "
        f"OR ({dm}.author_id IS NULL AND {dm}.author = :owner_author)) "
        f"AND {dm}.is_bot = false AND coalesce({dm}.is_command, false) = false "
        f"AND ({dm}.channel IS NULL OR {dm}.channel NOT ILIKE '%market-sims%'))"
    )


def is_relayed(ideas_for_symbol: list[Mapping]) -> bool:
    return bool(ideas_for_symbol) and all(
        i.get("attribution_kind") in RELAYED for i in ideas_for_symbol
    )


def _num(v) -> float | None:
    return None if v is None else float(v)


def _fmt(v: float) -> str:
    return f"${v:g}"


def _sign(idea: Mapping) -> int | None:
    action = idea.get("action")
    if action in ("sell", "trim", "short"):
        return -1
    if action in ("buy", "add"):
        return 1
    return {"bullish": 1, "bearish": -1}.get(idea.get("direction"))


def calls_from_idea(idea: Mapping) -> list[CallDraft]:
    sign = _sign(idea)
    horizon = idea.get("time_horizon")
    conf = _num(idea.get("confidence"))
    idea_id = str(idea["id"]) if idea.get("id") is not None else None
    trig = (idea.get("trigger_condition") or "").strip()
    suffix = f" if {trig[:TRIGGER_MAX]}" if trig else ""

    def draft(kind, label, d=None, low=None, high=None, value=None):
        return CallDraft(kind, d, low, high, value, horizon, label + suffix, conf, idea_id)

    body: list[CallDraft] = []
    for lv in idea.get("levels") or []:
        kind = lv.get("kind")
        value, low, high = _num(lv.get("value")), _num(lv.get("low")), _num(lv.get("high"))
        if kind == "entry" and sign != -1:
            lo = low if low is not None else (value if value is not None else high)
            hi = high if high is not None else (value if value is not None else low)
            if lo is None:
                continue
            rng = f"{_fmt(lo)} to {_fmt(hi)}" if lo != hi else _fmt(lo)
            body.append(draft("zone", f"Buy zone {rng}", sign, lo, hi))
        elif kind == "target":
            v = value if value is not None else (low if low is not None else high)
            if v is not None:
                body.append(draft("target", f"{_fmt(v)} target", value=v))
        elif kind == "support":
            lo = low if low is not None else (value if value is not None else high)
            if lo is not None:
                body.append(draft("support", f"Support {_fmt(lo)}", low=lo))
        elif kind == "resistance":
            hi = high if high is not None else (value if value is not None else low)
            if hi is not None:
                body.append(draft("resistance", f"Resistance {_fmt(hi)}", high=hi))
        elif kind == "stop":
            v = value if value is not None else low
            if v is not None:
                body.append(draft("stop", f"Stop {_fmt(v)}", value=v))

    out: list[CallDraft] = []
    has_zone_or_target = any(c.kind in ("zone", "target") for c in body)
    if sign == -1 or (sign == 1 and not has_zone_or_target):
        if sign == -1:
            label = "Trim / take profits" if idea.get("action") in ("trim", "sell") else "Bearish"
        else:
            label = "Bullish"
        out.append(draft("direction", label, sign))
    out.extend(body)

    seen, unique = set(), []
    for c in out:
        key = (c.kind, c.dir, c.low, c.high, c.value)
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


_SELECT = f"""
SELECT i.id, i.message_id, i.primary_symbol, i.symbols, i.direction, i.action,
       i.time_horizon, i.trigger_condition, i.levels, i.confidence,
       i.attribution_kind, dm.content, s.sym
FROM discord_parsed_ideas i
JOIN discord_messages dm ON dm.message_id = i.message_id
CROSS JOIN LATERAL unnest(
    CASE WHEN coalesce(array_length(i.symbols, 1), 0) > 1 THEN i.symbols
         ELSE ARRAY[coalesce(i.primary_symbol, i.symbols[1])] END
) AS s(sym)
WHERE {owner_message_sql("dm")}
  AND s.sym IS NOT NULL
  AND (CAST(:symbol AS text) IS NULL OR s.sym = CAST(:symbol AS text))
  AND (CAST(:message_id AS text) IS NULL OR i.message_id = CAST(:message_id AS text))
  AND NOT EXISTS (
      SELECT 1 FROM trade_calls oc
      WHERE oc.source = 'owner' AND oc.message_id = i.message_id AND oc.symbol = s.sym)
  AND NOT EXISTS (
      SELECT 1 FROM trade_call_overrides ov
      WHERE ov.message_id = i.message_id AND ov.symbol = s.sym)
ORDER BY i.message_id, i.id
"""

_DELETE = f"""
DELETE FROM trade_calls tc USING discord_messages dm
WHERE tc.source = 'parser_v1' AND tc.message_id = dm.message_id
  AND {owner_message_sql("dm")}
  AND (CAST(:symbol AS text) IS NULL OR tc.symbol = CAST(:symbol AS text))
  AND (CAST(:message_id AS text) IS NULL OR tc.message_id = CAST(:message_id AS text))
  AND NOT EXISTS (
      SELECT 1 FROM trade_calls oc
      WHERE oc.source = 'owner' AND oc.message_id = tc.message_id AND oc.symbol = tc.symbol)
  AND NOT EXISTS (
      SELECT 1 FROM trade_call_overrides ov
      WHERE ov.message_id = tc.message_id AND ov.symbol = tc.symbol)
"""

_INSERT = """
INSERT INTO trade_calls
  (message_id, symbol, kind, dir, low, high, value, horizon, label, quote,
   source, confidence, idea_id)
VALUES
  (:message_id, :symbol, :kind, :dir, :low, :high, :value, :horizon, :label, :quote,
   'parser_v1', :confidence, :idea_id)
"""


def sync_parser_calls(
    symbol: str | None = None, *, apply: bool = False, message_id: str | None = None
) -> dict:
    """Rebuild parser_v1 calls for the owner's messages. Dry-run unless apply=True.

    A (message, symbol) pair with an owner row or an override marker is left alone;
    `message_id` narrows the rebuild to one note."""
    owner = {"owner_author_id": OWNER_DISCORD_AUTHOR_ID, "owner_author": OWNER_DISCORD_AUTHOR}
    rows = execute_sql(_SELECT, {**owner, "symbol": symbol, "message_id": message_id}, fetch_results=True)
    rows = [r if isinstance(r, Mapping) else r._mapping for r in rows]

    groups: dict[tuple[str, str], list[Mapping]] = defaultdict(list)
    for r in rows:
        groups[(r["message_id"], r["sym"])].append(r)

    records, relayed = [], 0
    for (group_message_id, sym), ideas in groups.items():
        if is_relayed(ideas):
            relayed += 1
            continue
        seen = set()
        for idea in ideas:
            for c in calls_from_idea(idea):
                key = (c.kind, c.dir, c.low, c.high, c.value)
                if key in seen:
                    continue
                seen.add(key)
                records.append(
                    {
                        "message_id": group_message_id,
                        "symbol": sym,
                        "kind": c.kind,
                        "dir": c.dir,
                        "low": c.low,
                        "high": c.high,
                        "value": c.value,
                        "horizon": c.horizon,
                        "label": c.label,
                        "quote": idea.get("content"),
                        "confidence": c.confidence,
                        "idea_id": c.idea_id,
                    }
                )

    if apply:
        with transaction() as conn:
            conn.execute(text(_DELETE), {**owner, "symbol": symbol, "message_id": message_id})
            if records:
                conn.execute(text(_INSERT), records)
    return {
        "messages": len(groups),
        "relayed": relayed,
        "inserted": len(records),
        "applied": apply,
    }
