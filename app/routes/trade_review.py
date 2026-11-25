"""
Owner-only write routes for the trade story: trade reviews, the claim editor for a
note, and the story's dollar threshold.

Every prefix mounted here is in `app.access.OWNER_ONLY_PREFIXES`, so a guest, family
or pending viewer gets 403 on every route, GET included. Reviews and claim-editor
data never ride on `TradeStory`; the read route does not carry them.
"""

import json
import logging
from collections.abc import Mapping
from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import text

from app.routes.stocks import _validate_ticker
from app.routes.trade_story import clear_story_cache, drop_symbol_cache
from src.config import OWNER_DISCORD_AUTHOR, OWNER_DISCORD_AUTHOR_ID
from src.db import execute_sql, transaction
from src.trade_story.calls import CallDraft, owner_message_sql, sync_parser_calls
from src.trade_story.prices import load_bars, load_splits
from src.trade_story.scoring import (
    UPSERT_SQL,
    prices_version,
    refresh_scores,
    score_call,
    score_record,
)
from src.trade_story.trades import min_usd

logger = logging.getLogger(__name__)
router = APIRouter()

# Fixed review tags, in display order (spec: trade-stories design, per-trade review box).
REVIEW_TAGS: tuple[str, ...] = (
    "Good entry",
    "Chased it",
    "Sold too early",
    "Held too long",
    "Thesis right, timing wrong",
    "Lucky",
    "Followed my plan",
    "Broke my plan",
)
NOTES_MAX = 4000
MIN_USD_MAX = 1_000_000.0
MAX_CLAIMS = 20


def _row(r):
    return r if isinstance(r, Mapping) else r._mapping


# ---------------------------------------------------------------------------
# Trade reviews
# ---------------------------------------------------------------------------
class TradeReview(BaseModel):
    orderId: str
    tags: list[str]
    notes: str | None = None
    updatedAt: str


class TradeReviewIn(BaseModel):
    tags: list[str] = Field(default_factory=list)
    notes: str | None = Field(default=None, max_length=NOTES_MAX)

    @field_validator("tags")
    @classmethod
    def _known_tags(cls, tags: list[str]) -> list[str]:
        bad = [t for t in tags if t not in REVIEW_TAGS]
        if bad:
            raise ValueError(f"unknown tag(s): {bad}")
        return list(dict.fromkeys(tags))  # drop repeats, keep the order given


def _review(r) -> TradeReview:
    m = _row(r)
    return TradeReview(
        orderId=str(m["brokerage_order_id"]),
        tags=list(m["tags"] or []),
        notes=m["notes"],
        updatedAt=m["updated_at"].isoformat(),
    )


@router.get("/trade-reviews", response_model=list[TradeReview])
def list_trade_reviews(symbol: str = Query(..., description="Ticker symbol")) -> list[TradeReview]:
    sym = _validate_ticker(symbol.strip().lstrip("$"))
    rows = execute_sql(
        """
        SELECT r.brokerage_order_id, r.tags, r.notes, r.updated_at
        FROM trade_reviews r
        JOIN orders o ON o.brokerage_order_id = r.brokerage_order_id
        WHERE o.symbol = :symbol
        ORDER BY r.updated_at DESC, r.brokerage_order_id
        """,
        {"symbol": sym},
        fetch_results=True,
    )
    return [_review(r) for r in rows or []]


@router.put("/trade-reviews/{order_id}", response_model=TradeReview)
def put_trade_review(body: TradeReviewIn, order_id: str = Path(..., min_length=1, max_length=128)) -> TradeReview:
    exists = execute_sql(
        "SELECT 1 FROM orders WHERE brokerage_order_id = :id", {"id": order_id}, fetch_results=True
    )
    if not exists:
        raise HTTPException(status_code=404, detail="Unknown order")
    rows = execute_sql(
        """
        INSERT INTO trade_reviews (brokerage_order_id, tags, notes, updated_at)
        VALUES (:id, :tags, :notes, now())
        ON CONFLICT (brokerage_order_id) DO UPDATE
          SET tags = EXCLUDED.tags, notes = EXCLUDED.notes, updated_at = now()
        RETURNING brokerage_order_id, tags, notes, updated_at
        """,
        {"id": order_id, "tags": body.tags, "notes": body.notes},
        fetch_results=True,
    )
    return _review(rows[0])


# ---------------------------------------------------------------------------
# Claim editor
# ---------------------------------------------------------------------------
Kind = Literal["direction", "target", "zone", "support", "resistance", "stop"]
Level = Field(default=None, allow_inf_nan=False)


class ClaimIn(BaseModel):
    kind: Kind
    dir: Literal[-1, 1] | None = None
    low: float | None = Level
    high: float | None = Level
    value: float | None = Level
    label: str = Field(min_length=1, max_length=200)

    @field_validator("label")
    @classmethod
    def _strip_label(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("label must not be blank")
        return v

    @model_validator(mode="after")
    def _per_kind(self) -> "ClaimIn":
        k = self.kind
        if k == "zone":
            if self.low is None or self.high is None or self.low > self.high:
                raise ValueError("a zone needs low <= high")
        elif k in ("target", "stop"):
            if self.value is None:
                raise ValueError(f"a {k} needs a value")
        elif k == "support":
            if self.low is None:
                raise ValueError("support needs low")
        elif k == "resistance":
            if self.high is None:
                raise ValueError("resistance needs high")
        elif k == "direction":
            if self.dir is None:
                raise ValueError("a direction claim needs dir")
        return self


class ClaimsIn(BaseModel):
    claims: list[ClaimIn] = Field(default_factory=list, max_length=MAX_CLAIMS)


class ClaimsSaved(BaseModel):
    messageId: str
    symbol: str
    claims: int


_OWNER_MESSAGE = f"""
SELECT dm."timestamp"::timestamptz AS posted_at
FROM discord_messages dm
WHERE dm.message_id = :message_id AND {owner_message_sql("dm")}
"""

_INSERT_CLAIM = """
INSERT INTO trade_calls (message_id, symbol, kind, dir, low, high, value, label, quote, source)
VALUES (:message_id, :symbol, :kind, :dir, :low, :high, :value, :label, NULL, 'owner')
RETURNING id
"""


def _owner_posted_at(message_id: str):
    rows = execute_sql(
        _OWNER_MESSAGE,
        {"message_id": message_id, "owner_author_id": OWNER_DISCORD_AUTHOR_ID, "owner_author": OWNER_DISCORD_AUTHOR},
        fetch_results=True,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Not one of your notes")
    return _row(rows[0])["posted_at"]


@router.put("/trade-calls/{message_id}/{symbol}", response_model=ClaimsSaved)
def put_trade_claims(
    body: ClaimsIn,
    message_id: str = Path(..., min_length=1, max_length=64),
    symbol: str = Path(..., description="Ticker symbol"),
) -> ClaimsSaved:
    """Replace every claim on one note for one symbol with the owner's list.

    The rewrite, the override marker and the re-score of just these calls share one
    transaction. An empty list is valid: the marker keeps the parser from refilling it.
    Levels arrive as written in the note and are stored that way (like parser rows);
    scoring moves them to the bars' split-adjusted basis."""
    sym = _validate_ticker(symbol.strip().lstrip("$"))
    posted_at = _owner_posted_at(message_id)
    bars = load_bars(sym)
    splits = load_splits(sym)
    version = prices_version(sym)
    key = {"message_id": message_id, "symbol": sym}

    drafts = [
        CallDraft(c.kind, c.dir, c.low, c.high, c.value, None, c.label, None, None) for c in body.claims
    ]
    scores = [score_call(d, bars, posted_at, splits) for d in drafts]

    with transaction() as conn:
        conn.execute(text("DELETE FROM trade_calls WHERE message_id = :message_id AND symbol = :symbol"), key)
        conn.execute(
            text("INSERT INTO trade_call_overrides (message_id, symbol) VALUES (:message_id, :symbol) "
                 "ON CONFLICT (message_id, symbol) DO NOTHING"),
            key,
        )
        for c, score in zip(body.claims, scores, strict=True):
            call_id = conn.execute(
                text(_INSERT_CLAIM),
                {**key, "kind": c.kind, "dir": c.dir, "low": c.low, "high": c.high, "value": c.value, "label": c.label},
            ).scalar_one()
            conn.execute(text(UPSERT_SQL), score_record(call_id, score, version))
    drop_symbol_cache(sym)
    return ClaimsSaved(messageId=message_id, symbol=sym, claims=len(body.claims))


@router.delete("/trade-calls/{message_id}/{symbol}", response_model=ClaimsSaved)
def delete_trade_claims(
    message_id: str = Path(..., min_length=1, max_length=64),
    symbol: str = Path(..., description="Ticker symbol"),
) -> ClaimsSaved:
    """Drop the owner's edit for one note and symbol; the parser's claims come back."""
    sym = _validate_ticker(symbol.strip().lstrip("$"))
    key = {"message_id": message_id, "symbol": sym}
    with transaction() as conn:
        conn.execute(
            text("DELETE FROM trade_calls WHERE source = 'owner' AND message_id = :message_id AND symbol = :symbol"),
            key,
        )
        conn.execute(
            text("DELETE FROM trade_call_overrides WHERE message_id = :message_id AND symbol = :symbol"), key
        )
    sync_parser_calls(sym, apply=True, message_id=message_id)
    refresh_scores(sym, apply=True)  # scores the parser rows just inserted
    drop_symbol_cache(sym)
    return ClaimsSaved(messageId=message_id, symbol=sym, claims=0)


# ---------------------------------------------------------------------------
# Story threshold
# ---------------------------------------------------------------------------
class MinUsd(BaseModel):
    value: float


class MinUsdIn(BaseModel):
    value: float = Field(ge=0, le=MIN_USD_MAX, allow_inf_nan=False)


@router.get("/owner-settings/trade-story-min-usd", response_model=MinUsd)
def get_min_usd() -> MinUsd:
    return MinUsd(value=min_usd())


@router.put("/owner-settings/trade-story-min-usd", response_model=MinUsd)
def put_min_usd(body: MinUsdIn) -> MinUsd:
    execute_sql(
        """
        INSERT INTO owner_settings (key, value, updated_at)
        VALUES ('trade_story_min_usd', CAST(:v AS jsonb), now())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        """,
        {"v": json.dumps(body.value)},
    )
    clear_story_cache()  # the threshold decides which trades every cached story lists
    return MinUsd(value=body.value)
