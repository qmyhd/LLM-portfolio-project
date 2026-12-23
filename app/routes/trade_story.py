"""
Trade story: GET /stocks/{ticker}/story.

Everything the story chart needs for one symbol in one payload: split-adjusted
daily bars, the owner's trades with FIFO lots and outcome strips, and the
owner's own Discord notes with scored claims.

Privacy: dollar sizes and share counts are removed with `redact`, and broker order
ids are swapped for `opaque_id`, BEFORE the payload is cached. The cache is keyed (symbol, bucket, viewer.sees_money), so a
guest can never be served a payload built for the owner.
"""

import logging
import re
import threading
import time
from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Path, Request
from pydantic import BaseModel, Field

from app.identity import Viewer
from app.privacy import opaque_id, redact, viewer_of
from src.bucket import BucketQuery, validate_bucket
from src.config import OWNER_DISCORD_AUTHOR, OWNER_DISCORD_AUTHOR_ID
from src.db import execute_sql
from src.trade_story.calls import CallDraft, is_relayed, owner_message_sql
from src.trade_story.prices import (
    Bar,
    adjust_price,
    adjust_quantity,
    et_parts,
    gaps,
    load_bars,
    load_splits,
    ref_index,
)
from src.trade_story.scoring import adjust_levels, level_factor, score_call
from src.trade_story.trades import (
    default_note_id,
    in_scope,
    load_orders,
    match_lots_fifo,
    min_usd,
    trade_outcome,
)
from src.yahoo_history import Split

from app.routes.stocks import _validate_ticker

logger = logging.getLogger(__name__)
router = APIRouter()

STORY_TTL = 60.0  # seconds
_STORY_CACHE_MAX = 256
_PARSER_SOURCES_REPLACED_BY_OWNER = "owner"


# ---------------------------------------------------------------------------
# Response models (field names are camelCase, as elsewhere)
# ---------------------------------------------------------------------------
class StoryBar(BaseModel):
    d: str
    c: float
    h: float
    l: float


class StoryCheckpoint(BaseModel):
    label: str
    ret: float | None = None
    why: str | None = None
    close: float | None = None
    date: str | None = None


class StoryClaim(BaseModel):
    id: int
    kind: str
    dir: int | None = None
    low: float | None = None
    high: float | None = None
    value: float | None = None
    label: str
    source: str
    verdict: str
    line: str
    checkpoints: list[StoryCheckpoint] = Field(default_factory=list)
    hitDate: str | None = None
    touchDate: str | None = None
    breakDate: str | None = None


class StoryNote(BaseModel):
    id: str
    postedAt: str
    channel: str
    text: str
    self: bool
    refDate: str | None = None
    refClose: float | None = None
    # claim levels are sent on the bars' split-adjusted basis; level / splitFactor is
    # the price as written in the note (1.0 when no split came after it)
    splitFactor: float = 1.0
    claims: list[StoryClaim] = Field(default_factory=list)


class StoryLot(BaseModel):
    buyOrderId: str
    buyDate: str
    buyPrice: float
    quantity: float | None = None


class StoryTrade(BaseModel):
    id: str
    executedAt: str
    action: str
    price: float
    usd: float | None = None
    quantity: float | None = None
    lots: list[StoryLot] = Field(default_factory=list)
    lotUnknown: bool = False
    lotReturn: float | None = None
    checkpoints: list[StoryCheckpoint] = Field(default_factory=list)
    today: StoryCheckpoint | None = None
    rangePosition: float | None = None
    defaultNoteId: str | None = None


class TradeStory(BaseModel):
    symbol: str
    asOf: str | None = None
    bars: list[StoryBar] = Field(default_factory=list)
    gaps: list[list[str]] = Field(default_factory=list)
    trades: list[StoryTrade] = Field(default_factory=list)
    notes: list[StoryNote] = Field(default_factory=list)
    unpricedCount: int = 0
    minUsd: float | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _row(r) -> Mapping:
    return r if isinstance(r, Mapping) else r._mapping


def _iso(d: date | datetime | None) -> str | None:
    return d.isoformat() if d else None


def _num(v) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f  # NaN is not valid JSON


_CHANNEL_SEPARATOR = "・"


def channel_name(raw: str | None) -> str:
    """'🫰・trading-picks' -> '#trading-picks' (emoji and separator stripped)."""
    name = (raw or "").split(_CHANNEL_SEPARATOR)[-1]
    name = re.sub(r"^[^\w]+", "", name).strip()
    return f"#{name}" if name else "#unknown"


_NOTES_SQL = f"""
SELECT dm.message_id, dm.channel, dm.content,
       dm."timestamp"::timestamptz AS posted_at, i.attribution_kind
FROM discord_parsed_ideas i
JOIN discord_messages dm ON dm.message_id = i.message_id
WHERE {owner_message_sql("dm")}
  AND (i.primary_symbol = CAST(:symbol AS text) OR CAST(:symbol AS text) = ANY(i.symbols))
ORDER BY posted_at, dm.message_id
"""

_CLAIMS_SQL = f"""
SELECT tc.id, tc.message_id, tc.kind, tc.dir, tc.low, tc.high, tc.value, tc.horizon,
       tc.label, tc.source, tc.confidence, tc.idea_id,
       dm."timestamp"::timestamptz AS posted_at,
       EXISTS (SELECT 1 FROM trade_call_overrides ov
               WHERE ov.message_id = tc.message_id AND ov.symbol = tc.symbol) AS overridden
FROM trade_calls tc
JOIN discord_messages dm ON dm.message_id = tc.message_id
WHERE tc.symbol = :symbol
  AND {owner_message_sql("dm")}
ORDER BY tc.message_id, tc.id
"""


def _score_claim(row: Mapping, bars: list[Bar], splits: list[Split]) -> StoryClaim | None:
    """Score one stored call in-process (read only). The `line` text is not stored in
    `call_scores`, so scoring here is what supplies it; the maths is the stored one.
    Levels are stored as written and returned split-adjusted, like the bars."""
    call = CallDraft(
        row["kind"],
        None if row["dir"] is None else int(row["dir"]),
        _num(row["low"]),
        _num(row["high"]),
        _num(row["value"]),
        row["horizon"],
        row["label"],
        _num(row["confidence"]),
        None if row["idea_id"] is None else str(row["idea_id"]),
    )
    try:
        s = score_call(call, bars, row["posted_at"], splits)
    except ValueError:  # a kind the scorer does not know
        logger.warning("trade_calls %s has unknown kind %r", row["id"], row["kind"])
        return None
    res = s.result or {}
    adjusted = adjust_levels(call, level_factor(splits, row["posted_at"]))
    checkpoints = [
        StoryCheckpoint(
            label=c["label"],
            ret=_num(c.get("ret")),
            why=c.get("why"),
            close=_num(c.get("close")),
            date=c.get("date"),
        )
        for c in res.get("checkpoints") or []
    ]
    return StoryClaim(
        id=int(row["id"]),
        kind=call.kind,
        dir=call.dir,
        low=adjusted.low,
        high=adjusted.high,
        value=adjusted.value,
        label=call.label,
        source=row["source"],
        verdict=s.verdict,
        line=s.line,
        checkpoints=checkpoints,
        hitDate=res.get("hitDate"),
        touchDate=res.get("touchDate"),
        breakDate=res.get("breakDate"),
    )


def _claims_by_message(symbol: str, bars: list[Bar], splits: list[Split]) -> dict[str, list[StoryClaim]]:
    rows = [_row(r) for r in execute_sql(_CLAIMS_SQL, {"symbol": symbol, **_owner_params()}, fetch_results=True) or []]
    by_msg: dict[str, list[Mapping]] = defaultdict(list)
    for r in rows:
        by_msg[str(r["message_id"])].append(r)
    out: dict[str, list[StoryClaim]] = {}
    for mid, calls in by_msg.items():
        # an owner edit replaces the parser's claims for that note; an edit that left
        # no claims (a marker, no owner rows) means the note has none
        if any(c["source"] == _PARSER_SOURCES_REPLACED_BY_OWNER for c in calls):
            calls = [c for c in calls if c["source"] == _PARSER_SOURCES_REPLACED_BY_OWNER]
        elif any(c.get("overridden") for c in calls):
            calls = []
        claims = [c for c in (_score_claim(c, bars, splits) for c in calls) if c is not None]
        out[mid] = claims
    return out


def _owner_params() -> dict[str, str]:
    return {"owner_author_id": OWNER_DISCORD_AUTHOR_ID, "owner_author": OWNER_DISCORD_AUTHOR}


def _build_notes(symbol: str, bars: list[Bar], splits: list[Split]) -> tuple[list[StoryNote], list[dict]]:
    """The owner's notes for the symbol, and the dicts `default_note_id` reads."""
    rows = [_row(r) for r in execute_sql(_NOTES_SQL, {"symbol": symbol, **_owner_params()}, fetch_results=True) or []]
    ideas: dict[str, list[Mapping]] = defaultdict(list)
    first: dict[str, Mapping] = {}
    for r in rows:
        mid = str(r["message_id"])
        ideas[mid].append({"attribution_kind": r["attribution_kind"]})
        first.setdefault(mid, r)
    claims = _claims_by_message(symbol, bars, splits) if first else {}

    notes: list[StoryNote] = []
    keyed: list[dict] = []
    for mid, r in first.items():
        relayed = is_relayed(ideas[mid])
        posted_at = r["posted_at"]
        note_claims = [] if relayed else claims.get(mid, [])
        i = ref_index(bars, posted_at) if bars else None
        notes.append(
            StoryNote(
                id=mid,
                postedAt=posted_at.isoformat(),
                channel=channel_name(r["channel"]),
                text=r["content"] or "",
                self=not relayed,
                refDate=bars[i].d.isoformat() if i is not None else None,
                refClose=bars[i].c if i is not None else None,
                splitFactor=level_factor(splits, posted_at),
                claims=note_claims,
            )
        )
        keyed.append(
            {
                "id": mid,
                "postedAt": posted_at,
                "relayed": relayed,
                "scored": any(c.verdict != "unscoreable" for c in note_claims),
            }
        )
    return notes, keyed


def _checkpoint(c: Mapping, label: str | None = None) -> StoryCheckpoint:
    return StoryCheckpoint(
        label=label or c["label"],
        ret=_num(c.get("ret")),
        why=c.get("why"),
        close=_num(c.get("close")),
        date=c.get("date"),
    )


def _build_trades(
    symbol: str, bucket: str | None, bars: list[Bar], splits: list[Split], note_keys: list[dict]
):
    orders = load_orders(symbol, bucket)
    lots = match_lots_fifo(orders, splits)
    threshold = min_usd()
    unpriced = sum(1 for o in orders if o.price is None)

    trades: list[StoryTrade] = []
    for o in orders:
        if not in_scope(o, threshold):
            continue
        day = et_parts(o.executed_at)[0]
        match = lots.get(o.id)
        outcome = trade_outcome(o, bars, splits, match)
        lot_rows = []
        if match is not None:
            for u in match.lots:
                bp = _num(u.buy_price)
                if bp is None:  # an unpriced buy: the lot is flagged unknown instead
                    continue
                lot_rows.append(
                    StoryLot(
                        buyOrderId=u.buy_order_id,
                        buyDate=u.buy_date.isoformat(),
                        buyPrice=bp,
                        quantity=_num(u.quantity),
                    )
                )
        today = outcome.get("today")
        trades.append(
            StoryTrade(
                id=o.id,
                executedAt=o.executed_at.isoformat(),
                action=o.action,
                price=adjust_price(o.price, day, splits),
                usd=round(o.quantity * o.price, 2),
                quantity=adjust_quantity(o.quantity, day, splits),
                lots=lot_rows,
                lotUnknown=bool(match.unknown) if match is not None else False,
                lotReturn=_num(outcome.get("lotReturn")),
                checkpoints=[_checkpoint(c) for c in outcome["checkpoints"]],
                today=_checkpoint(today, "today") if today else None,
                rangePosition=_num(outcome.get("rangePosition")),
                defaultNoteId=default_note_id(o, note_keys),
            )
        )
    return trades, unpriced, threshold


def build_story(symbol: str, bucket: str | None, viewer: Viewer) -> TradeStory:
    """Assemble the whole payload, then remove what `viewer` may not see."""
    bars = load_bars(symbol)
    splits = load_splits(symbol)
    notes, note_keys = _build_notes(symbol, bars, splits)
    trades, unpriced, threshold = _build_trades(symbol, bucket, bars, splits, note_keys)
    story = TradeStory(
        symbol=symbol,
        asOf=bars[-1].d.isoformat() if bars else None,
        bars=[StoryBar(d=b.d.isoformat(), c=b.c, h=b.h, l=b.l) for b in bars],
        gaps=[[a.isoformat(), b.isoformat()] for a, b in gaps(bars)],
        trades=trades,
        notes=notes,
        unpricedCount=unpriced,
        minUsd=threshold,
    )
    story = redact(story, viewer)
    return story if viewer.sees_money else _opaque_order_ids(story)


def _opaque_order_ids(story: TradeStory) -> TradeStory:
    """Broker order ids -> the `opaque_id` every other guest route hands out (/trades,
    /orders), so a guest's links into the story resolve and no raw id leaves the API."""
    trades = [
        t.model_copy(
            update={
                "id": opaque_id(t.id),
                "lots": [u.model_copy(update={"buyOrderId": opaque_id(u.buyOrderId)}) for u in t.lots],
            }
        )
        for t in story.trades
    ]
    return story.model_copy(update={"trades": trades})


# ---------------------------------------------------------------------------
# Cache: redacted payloads only, single flight per key
# ---------------------------------------------------------------------------
_CacheKey = tuple[str, str | None, bool]
_cache: dict[_CacheKey, tuple[float, TradeStory]] = {}
_cache_lock = threading.Lock()
_flight_locks: dict[_CacheKey, threading.Lock] = {}
_FLIGHT_LOCKS_MAX = 256


def clear_story_cache() -> None:
    with _cache_lock:
        _cache.clear()


def drop_symbol_cache(symbol: str) -> None:
    """Forget every cached payload for one symbol (all buckets and viewer classes)."""
    with _cache_lock:
        for k in [k for k in _cache if k[0] == symbol]:
            del _cache[k]


def _fresh(key: _CacheKey) -> TradeStory | None:
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < STORY_TTL:
            return hit[1]
    return None


def _flight_lock(key: _CacheKey) -> threading.Lock:
    with _cache_lock:
        if len(_flight_locks) >= _FLIGHT_LOCKS_MAX:
            for k in [k for k, lk in _flight_locks.items() if not lk.locked()]:
                del _flight_locks[k]
        return _flight_locks.setdefault(key, threading.Lock())


def cached_story(symbol: str, bucket: str | None, viewer: Viewer) -> TradeStory:
    key: _CacheKey = (symbol, bucket, viewer.sees_money)
    hit = _fresh(key)
    if hit is not None:
        return hit
    with _flight_lock(key):
        hit = _fresh(key)  # another caller may have filled it while we waited
        if hit is not None:
            return hit
        story = build_story(symbol, bucket, viewer)  # already redacted for this key's class
        with _cache_lock:
            if len(_cache) >= _STORY_CACHE_MAX:
                _cache.pop(min(_cache, key=lambda k: _cache[k][0]), None)
            _cache[key] = (time.monotonic(), story)
    return story


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------
@router.get("/{ticker}/story", response_model=TradeStory)
def get_trade_story(
    request: Request,
    ticker: str = Path(..., description="Ticker symbol, with or without a leading $"),
    bucket: str | None = BucketQuery,
) -> TradeStory:
    """The trade-story payload. A plain `def`, so FastAPI runs the blocking SQL in its
    threadpool. An unknown symbol is a 200 with empty lists, never a 404."""
    symbol = _validate_ticker(ticker.strip().lstrip("$"))
    return cached_story(symbol, validate_bucket(bucket), viewer_of(request))
