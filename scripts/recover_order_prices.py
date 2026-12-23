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


def assign(
    orders: list[Mapping], candidates: dict[str, list[Mapping]], used: set[str]
) -> list[tuple[str, str, float]]:
    """(order id, activity id, price) for each order whose unique match is its own.

    `match_activity` looks at one order at a time, so two unpriced orders of the same
    account, symbol, side, day and size both "uniquely" match the same activity. Such an
    activity prices neither (there is no telling which order it was). Nor does one already
    recorded in order_price_recovery (`used`).
    """
    picks: list[tuple[str, str, float]] = []
    for o in orders:
        cands = candidates.get(str(o["brokerage_order_id"]), [])
        aid = match_activity(o, cands)
        if aid is not None:
            price = next(float(c["price"]) for c in cands if str(c["id"]) == aid)
            picks.append((str(o["brokerage_order_id"]), aid, price))
    claims: dict[str, int] = {}
    for _, aid, _ in picks:
        claims[aid] = claims.get(aid, 0) + 1
    return [p for p in picks if claims[p[1]] == 1 and p[1] not in used]


def load_used_activities() -> set[str]:
    """Activity ids already recorded in order_price_recovery (empty before migration 082)."""
    ok = execute_sql(
        "SELECT to_regclass('public.order_price_recovery') IS NOT NULL AS ok", fetch_results=True
    )
    if not ok or not ok[0]._mapping["ok"]:
        return set()
    rows = execute_sql("SELECT activity_id FROM order_price_recovery", fetch_results=True)
    return {str(r._mapping["activity_id"]) for r in rows or []}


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
    candidates = {str(o["brokerage_order_id"]): load_candidates(o) for o in orders}
    picks = assign(orders, candidates, load_used_activities())
    matched = len(picks)
    if args.apply:
        for order_id, aid, price in picks:
            execute_sql(
                "INSERT INTO order_price_recovery (brokerage_order_id, price, activity_id) "
                "VALUES (:o, :p, :a) ON CONFLICT (brokerage_order_id) DO NOTHING",
                params={"o": order_id, "p": price, "a": aid},
                fetch_results=False,
            )
    print(f"{'APPLY' if args.apply else 'DRY RUN'}: {len(orders)} unpriced orders, {matched} recoverable")
    return 0


if __name__ == "__main__":
    sys.exit(main())
