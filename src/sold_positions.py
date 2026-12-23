"""Positions that were sold completely but still look held.

SnapTrade leaves a fully sold stock out of its answer, so the sync never touches its row again
and `positions` keeps the last quantity. Missing alone proves nothing: one bad answer would wipe
real holdings. A row counts as sold only when the account's executed stock sells since it was
last seen, less what was bought back, cover its whole quantity.

`sync_timestamp` of a sold row is left as it was: it says when the stock was last really seen.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

from sqlalchemy import text

from src.db import execute_sql, transaction

ET = ZoneInfo("America/New_York")
# A sync can run between the fills of one sell, so sells may be up to a day older than it.
SELL_ALLOWANCE = timedelta(days=1)


class Held(NamedTuple):
    account_id: str
    symbol: str
    quantity: float
    last_seen: datetime


class Trade(NamedTuple):
    source: str  # "order" | "activity": the same trade is usually in both, so they are never added up
    account_id: str
    symbol: str
    side: str  # "BUY" | "SELL"
    units: float
    at: datetime


class SoldPosition(NamedTuple):
    account_id: str
    symbol: str
    last_seen: datetime
    last_held: date  # last day whose 1 AM snapshot may still show it


HELD_SQL = (
    "SELECT account_id, symbol, quantity, sync_timestamp AS last_seen FROM positions "
    "WHERE quantity > 0 AND sync_timestamp IS NOT NULL "
    "AND (CAST(:account_id AS text) IS NULL OR account_id = :account_id)"
)
# Stock trades only. An option sell carries SELL_CLOSE, an option ticker, an option_type, or just
# its description (the wording app/privacy.py excludes too). DRIP and REI also add shares.
TRADES_SQL = """
SELECT 'order' AS source, account_id, symbol,
       CASE WHEN UPPER(action) = 'SELL' THEN 'SELL' ELSE 'BUY' END AS side,
       ABS(filled_quantity) AS units, time_executed AS at
FROM orders
WHERE UPPER(action) IN ('BUY', 'SELL', 'DRIP') AND option_ticker IS NULL
  AND UPPER(status) IN ('EXECUTED', 'FILLED', 'PARTIAL')
  AND filled_quantity IS NOT NULL AND time_executed IS NOT NULL
  AND (CAST(:account_id AS text) IS NULL OR account_id = :account_id)
UNION ALL
SELECT 'activity', account_id, symbol,
       CASE WHEN UPPER(activity_type) = 'SELL' THEN 'SELL' ELSE 'BUY' END,
       ABS(units), trade_date
FROM activities
WHERE UPPER(activity_type) IN ('BUY', 'SELL', 'REI') AND COALESCE(option_type, '') = ''
  AND UPPER(COALESCE(description, '')) !~ '(LONG|SHORT) (CALL|PUT)|[(](OPEN|CLOSE)[)]'
  AND units IS NOT NULL AND trade_date IS NOT NULL
  AND (CAST(:account_id AS text) IS NULL OR account_id = :account_id)
"""
ZERO_SQL = (
    "UPDATE positions SET quantity = 0, equity = 0, open_pnl = 0 "
    "WHERE account_id = :account_id AND symbol = :symbol AND quantity > 0 AND sync_timestamp = :last_seen"
)


def _utc(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def sold_completely(p: Held, trades: Iterable[Trade]) -> SoldPosition | None:
    """`p` as sold when its own stock trades prove it, else None. Orders decide alone when they
    can; activities are the second witness."""
    seen = _utc(p.last_seen)
    need = p.quantity - max(p.quantity * 0.001, 0.0001)  # rounding in the feed
    mine = [
        t for t in trades
        if t.account_id == p.account_id and t.symbol.upper() == p.symbol.upper() and math.isfinite(t.units)
    ]
    for source in ("order", "activity"):
        sells = [t for t in mine if (t.source, t.side) == (source, "SELL") and _utc(t.at) >= seen - SELL_ALLOWANCE]
        bought = sum(t.units for t in mine if (t.source, t.side) == (source, "BUY") and _utc(t.at) > seen)
        sold = sum(t.units for t in sells)
        if sold > 0 and sold - bought >= need:
            last = max(_utc(t.at) for t in sells)
            # Activities carry the trade's day in UTC; orders an exact time.
            day = last.astimezone(ET).date() if source == "order" else last.astimezone(UTC).date()
            return SoldPosition(p.account_id, p.symbol, p.last_seen, max(day, seen.astimezone(ET).date()))
    return None


def load_held(account_id: str | None = None) -> list[Held]:
    rows = execute_sql(HELD_SQL, {"account_id": account_id}, fetch_results=True) or []
    return [Held(m["account_id"], m["symbol"], float(m["quantity"]), m["last_seen"]) for m in (r._mapping for r in rows)]


def find_sold(missing: Iterable[Held], account_id: str | None = None) -> list[SoldPosition]:
    """Those of `missing` (positions a later sync of their account no longer had) that were sold."""
    missing = list(missing)
    if not missing:
        return []
    rows = execute_sql(TRADES_SQL, {"account_id": account_id}, fetch_results=True) or []
    trades: dict[tuple[str, str], list[Trade]] = {}
    for m in (r._mapping for r in rows):
        t = Trade(m["source"], m["account_id"], m["symbol"] or "", m["side"], float(m["units"]), m["at"])
        trades.setdefault((t.account_id, t.symbol.upper()), []).append(t)
    found = (sold_completely(p, trades.get((p.account_id, p.symbol.upper()), [])) for p in missing)
    return [s for s in found if s]


def zero_positions(rows: Iterable[Held | SoldPosition], conn=None) -> int:
    """Set them to 0 shares, all or none. A row synced again in the meantime is left alone."""
    rows = list(rows)
    if not rows:
        return 0
    if conn is None:
        with transaction() as own:
            return zero_positions(rows, own)
    return sum(
        conn.execute(
            text(ZERO_SQL), {"account_id": p.account_id, "symbol": p.symbol, "last_seen": p.last_seen}
        ).rowcount
        for p in rows
    )
