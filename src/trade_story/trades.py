"""Stock fills in scope for trade stories, FIFO buy lots per account, and each
trade's outcome strip.

Prices and quantities are stored raw. Everything compared across time is
split-adjusted here, from the fill's ET date.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from src.bucket import bucket_filter_sql
from src.db import execute_sql
from src.trade_story.prices import (
    Bar,
    adjust_price,
    adjust_quantity,
    et_parts,
    fill_index,
    forward,
)
from src.yahoo_history import Split

DEFAULT_MIN_USD = 5.0
CHECKPOINTS = (("1 week", 5), ("1 month", 21), ("3 months", 63))
RANGE_BARS = 31
NOTE_LOOKBACK = timedelta(days=120)
_EPS = 1e-9


@dataclass(frozen=True)
class StoryOrder:
    id: str
    account_id: str
    executed_at: datetime
    action: str  # BUY | SELL
    quantity: float
    price: float | None  # raw; None if unpriced


@dataclass(frozen=True)
class LotUse:
    buy_order_id: str
    buy_date: date
    buy_price: float  # split-adjusted
    quantity: float  # split-adjusted


@dataclass(frozen=True)
class LotMatch:
    lots: list[LotUse]
    unknown: bool


_ORDERS = """
SELECT o.brokerage_order_id AS id, o.account_id, o.time_executed AS executed_at,
       o.action, o.filled_quantity AS quantity,
       COALESCE(opr.price,
                CASE WHEN o.execution_price <> 'NaN'::float THEN o.execution_price END) AS price
FROM orders o
JOIN accounts acc ON acc.id = o.account_id
LEFT JOIN order_price_recovery opr ON opr.brokerage_order_id = o.brokerage_order_id
WHERE o.symbol = :symbol
  AND o.option_ticker IS NULL
  AND o.action IN ('BUY', 'SELL')
  AND UPPER(o.status) IN ('EXECUTED', 'FILLED', 'PARTIAL', 'PARTIALLY_FILLED')
  AND o.filled_quantity > 0
  AND o.time_executed IS NOT NULL
  {bucket}
ORDER BY o.time_executed, o.brokerage_order_id
"""


def _row(r) -> Mapping:
    return r if isinstance(r, Mapping) else r._mapping


def _price(v) -> float | None:
    """A usable fill price, or None: NaN and non-positive prices ($0 reward stock, a
    transfer booked as an order) are unpriced."""
    if v is None:
        return None
    f = float(v)
    return None if math.isnan(f) or f <= 0 else f


def load_orders(symbol: str, bucket: str | None) -> list[StoryOrder]:
    """All BUY/SELL stock fills for the symbol, recovered prices applied,
    NaN and non-positive prices as None. Unpriced buys are kept (they are still lots); callers
    drop unpriced orders from the story with `in_scope`."""
    clause, bp = bucket_filter_sql(bucket, alias="acc")
    rows = execute_sql(
        _ORDERS.format(bucket=clause), {"symbol": symbol, **bp}, fetch_results=True
    )
    out = []
    for r in rows:
        m = _row(r)
        out.append(
            StoryOrder(
                id=str(m["id"]),
                account_id=str(m["account_id"]),
                executed_at=m["executed_at"],
                action=m["action"],
                quantity=float(m["quantity"]),
                price=_price(m["price"]),
            )
        )
    return out


def match_lots_fifo(orders: list[StoryOrder], splits: list[Split]) -> dict[str, LotMatch]:
    """Match each SELL to earlier BUYs, first in first out, per account.

    Quantities and buy prices are split-adjusted to today's share basis. A sell
    bigger than the stored buys, or one that touches a buy with no price, is
    `unknown`. Every BUY is a lot, whatever its size.
    """
    result: dict[str, LotMatch] = {}
    by_account: dict[str, list[StoryOrder]] = {}
    for o in orders:
        by_account.setdefault(o.account_id, []).append(o)
    for acct_orders in by_account.values():
        queue: list[list] = []  # [order, buy_date, remaining adjusted qty]
        for o in sorted(acct_orders, key=lambda x: (x.executed_at, x.id)):
            day = et_parts(o.executed_at)[0]
            qty = adjust_quantity(o.quantity, day, splits)
            if o.action == "BUY":
                queue.append([o, day, qty])
                continue
            need, lots, unknown = qty, [], False
            while need > _EPS and queue:
                buy, buy_day, left = queue[0]
                take = min(need, left)
                if buy.price is None or buy.price <= 0:
                    unknown = True
                    price = float("nan")
                else:
                    price = adjust_price(buy.price, buy_day, splits)
                lots.append(LotUse(buy.id, buy_day, price, take))
                need -= take
                queue[0][2] -= take
                if queue[0][2] <= _EPS:
                    queue.pop(0)
            result[o.id] = LotMatch(lots, unknown or need > _EPS)
    return result


def min_usd() -> float:
    """owner_settings 'trade_story_min_usd', default 5.0."""
    rows = execute_sql(
        "SELECT value FROM owner_settings WHERE key = 'trade_story_min_usd'",
        {},
        fetch_results=True,
    )
    if not rows:
        return DEFAULT_MIN_USD
    v = _row(rows[0])["value"]
    try:
        return float(v)
    except (TypeError, ValueError):
        return DEFAULT_MIN_USD


def in_scope(o: StoryOrder, threshold: float) -> bool:
    """Priced, and quantity x raw price at or above the threshold."""
    if o.price is None:
        return False
    return round(o.quantity * o.price, 6) >= threshold


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def trade_outcome(
    o: StoryOrder,
    bars: list[Bar],
    splits: list[Split],
    lot: LotMatch | None,
) -> dict:
    """The outcome strip: 1 week / 1 month / 3 month checkpoints from the
    adjusted fill price, today's return (buys), the lot return (sells with a
    known lot) and the fill's position in its +-31 bar range."""
    day = et_parts(o.executed_at)[0]
    px = None if o.price is None else adjust_price(o.price, day, splits)
    fi = fill_index(bars, o.executed_at) if bars and px is not None else None

    cps = []
    for label, n in CHECKPOINTS:
        if fi is None:
            cps.append({"label": label, "ret": None, "why": "no price data", "close": None, "date": None})
            continue
        f = forward(bars, fi, n, px)
        cps.append(
            {
                "label": label,
                "ret": f.ret,
                "why": f.why,
                "close": bars[f.j].c if f.j is not None else None,
                "date": _iso(bars[f.j].d) if f.j is not None else None,
            }
        )
    out: dict = {"checkpoints": cps}

    if o.action == "BUY":
        if fi is None:
            out["today"] = {"ret": None, "close": None, "date": None}
        else:
            last = bars[-1]
            out["today"] = {"ret": last.c / px - 1, "close": last.c, "date": _iso(last.d)}

    if o.action == "SELL" and px is not None and lot is not None and not lot.unknown and lot.lots:
        total = sum(u.quantity for u in lot.lots)
        basis = sum(u.quantity * u.buy_price for u in lot.lots) / total
        out["lotReturn"] = px / basis - 1

    rp = None
    if fi is not None:
        window = bars[max(fi - RANGE_BARS, 0) : fi + RANGE_BARS + 1]
        lo, hi = min(b.l for b in window), max(b.h for b in window)
        if hi != lo:
            # clamped: an extended-hours or recovered fill can sit outside every daily range
            rp = min(max((px - lo) / (hi - lo), 0.0), 1.0)
    out["rangePosition"] = rp
    return out


def default_note_id(o: StoryOrder, notes: list[dict]) -> str | None:
    """The mockup's noteForTrade: the latest of the owner's own scored notes
    posted at or before the fill, no more than 120 days (exact, by timestamp)
    earlier.

    Note keys read: `id` (str), `postedAt` (timezone-aware datetime),
    `relayed` (bool, True for someone else's call quoted in the owner's note),
    `scored` (bool, the note has at least one claim with a verdict other than
    'unscoreable').
    """
    best = None
    for n in notes:
        if n["relayed"] or not n["scored"]:
            continue
        age = o.executed_at - n["postedAt"]
        if timedelta(0) <= age <= NOTE_LOOKBACK and (best is None or n["postedAt"] >= best["postedAt"]):
            best = n
    return None if best is None else best["id"]
