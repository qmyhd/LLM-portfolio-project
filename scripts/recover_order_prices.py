#!/usr/bin/env python3
"""Recover fill prices for orders with NaN execution_price from activities.

An order is priced only when exactly one activity matches on account, symbol,
type (== action), ET calendar date, quantity (within 0.5%) and price > 0.
Fills order_price_recovery. Dry run by default; --apply writes.
"""

import argparse
import sys
from datetime import datetime, timedelta
from typing import Mapping
from zoneinfo import ZoneInfo

import _script_env

from src.db import execute_sql

ET = ZoneInfo("America/New_York")
QTY_TOLERANCE = 0.005

_COLS = "brokerage_order_id, account_id, action, symbol, filled_quantity, time_executed"
_NAN_ORDERS = (
    f"SELECT {_COLS} FROM orders WHERE option_ticker IS NULL "
    "AND execution_price = 'NaN'::float AND filled_quantity > 0 "
    "AND time_executed IS NOT NULL"
)


def _et_date(ts: datetime):
    return ts.astimezone(ET).date()


def match_activity(order: Mapping, candidates: list[Mapping]) -> str | None:
    """Activity id if exactly one candidate matches, else None."""
    qty = float(order["filled_quantity"])
    when = _et_date(order["time_executed"])
    hits = []
    for c in candidates:
        if c["account_id"] != order["account_id"] or c["symbol"] != order["symbol"]:
            continue
        if str(c["activity_type"]).upper() != str(order["action"]).upper():
            continue
        if c["trade_date"] is None or _et_date(c["trade_date"]) != when:
            continue
        if c["units"] is None or abs(abs(float(c["units"])) - qty) > QTY_TOLERANCE * qty:
            continue
        if c["price"] is None or float(c["price"]) <= 0:
            continue
        hits.append(c)
    return str(hits[0]["id"]) if len(hits) == 1 else None


def load_unpriced() -> list[dict]:
    try:
        rows = execute_sql(
            _NAN_ORDERS
            + " AND brokerage_order_id NOT IN (SELECT brokerage_order_id FROM order_price_recovery)",
            fetch_results=True,
        )
    except Exception as e:  # noqa: BLE001 - table missing until migration 082
        print(f"order_price_recovery unavailable ({type(e).__name__}); counting all NaN orders")
        rows = execute_sql(_NAN_ORDERS, fetch_results=True)
    return [dict(r._mapping) for r in rows or []]


def load_candidates(order: Mapping) -> list[dict]:
    rows = execute_sql(
        "SELECT id, account_id, activity_type, trade_date, units, price, symbol "
        "FROM activities WHERE account_id = :a AND symbol = :s "
        "AND trade_date BETWEEN :lo AND :hi",
        params={
            "a": order["account_id"],
            "s": order["symbol"],
            "lo": order["time_executed"] - timedelta(days=2),
            "hi": order["time_executed"] + timedelta(days=2),
        },
        fetch_results=True,
    )
    return [dict(r._mapping) for r in rows or []]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="Write (default is dry run)")
    ap.add_argument("--dry-run", action="store_true", help="Default; accepted for clarity")
    args = ap.parse_args()
    _script_env.bootstrap()
    if args.apply and args.dry_run:
        ap.error("--apply and --dry-run are mutually exclusive")

    orders = load_unpriced()
    matched = 0
    for o in orders:
        cands = load_candidates(o)
        aid = match_activity(o, cands)
        if aid is None:
            continue
        price = next(float(c["price"]) for c in cands if str(c["id"]) == aid)
        matched += 1
        if args.apply:
            execute_sql(
                "INSERT INTO order_price_recovery (brokerage_order_id, price, activity_id) "
                "VALUES (:o, :p, :a) ON CONFLICT (brokerage_order_id) DO NOTHING",
                params={"o": o["brokerage_order_id"], "p": price, "a": aid},
                fetch_results=False,
            )
    print(f"{'APPLY' if args.apply else 'DRY RUN'}: {len(orders)} unpriced orders, {matched} recoverable")
    return 0


if __name__ == "__main__":
    sys.exit(main())
