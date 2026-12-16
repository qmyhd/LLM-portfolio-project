"""Positions that were sold completely but still look held.

SnapTrade leaves a fully sold stock out of its answer, so the sync never touches its row again
and `positions` keeps the last quantity. A row counts as sold when a later sync of the same
account no longer had it AND the account has an executed sell on or after the day it was last
seen. Missing alone is not enough: one bad answer would wipe real holdings.

`sync_timestamp` of a sold row is left as it was: it says when the stock was last really held.
"""

from __future__ import annotations

from typing import NamedTuple

from sqlalchemy import text

from src.db import execute_sql, transaction


class SoldPosition(NamedTuple):
    account_id: str
    symbol: str
    last_seen: object  # timestamptz of the last sync that had it


# The one-day allowance covers a sell whose sync ran between its fills.
SOLD_SQL = """
SELECT p.account_id, p.symbol, p.sync_timestamp AS last_seen
FROM positions p
JOIN (SELECT account_id, MAX(sync_timestamp) AS at FROM positions GROUP BY account_id) newest
  ON newest.account_id = p.account_id
WHERE p.quantity > 0
  AND (CAST(:account_id AS text) IS NULL OR p.account_id = :account_id)
  AND p.sync_timestamp < newest.at - CAST(:gap_hours AS int) * INTERVAL '1 hour'
  AND (
    EXISTS (
      SELECT 1 FROM orders o
      WHERE o.account_id = p.account_id AND UPPER(o.symbol) = UPPER(p.symbol)
        AND UPPER(o.action) LIKE 'SELL%' AND o.option_ticker IS NULL AND o.filled_quantity > 0
        AND o.time_executed >= p.sync_timestamp - INTERVAL '1 day'
    )
    OR EXISTS (
      SELECT 1 FROM activities a
      WHERE a.account_id = p.account_id AND UPPER(a.symbol) = UPPER(p.symbol)
        AND UPPER(a.activity_type) = 'SELL' AND a.option_type IS NULL
        AND a.trade_date >= p.sync_timestamp - INTERVAL '1 day'
    )
  )
ORDER BY p.account_id, p.symbol
"""

ZERO_SQL = (
    "UPDATE positions SET quantity = 0, equity = 0, open_pnl = 0 "
    "WHERE account_id = :account_id AND symbol = :symbol AND quantity > 0 AND sync_timestamp = :last_seen"
)


def find_sold(account_id: str | None = None, gap_hours: int = 0) -> list[SoldPosition]:
    """Sold rows still showing a quantity. `gap_hours`: how long before the account's newest
    sync a row must have been seen last."""
    rows = execute_sql(SOLD_SQL, {"account_id": account_id, "gap_hours": gap_hours}, fetch_results=True)
    return [SoldPosition(m["account_id"], m["symbol"], m["last_seen"]) for m in (r._mapping for r in rows or [])]


def zero_positions(sold: list[SoldPosition], conn=None) -> int:
    """Set them to 0 shares, all or none. A row synced again in the meantime is left alone."""
    if not sold:
        return 0
    if conn is None:
        with transaction() as own:
            return zero_positions(sold, own)
    return sum(conn.execute(text(ZERO_SQL), p._asdict()).rowcount for p in sold)
