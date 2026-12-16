#!/usr/bin/env python3
"""Clear stocks that were sold completely but still count as held, and their leftover snapshots.

Prints what it would do; writes only with --apply. Safe to run twice.

    python scripts/repair_sold_positions.py
    python scripts/repair_sold_positions.py --apply
    python scripts/repair_sold_positions.py --also XYZ --apply

1. positions: a row is set to 0 shares when its account has synced since without it and the
   account has a recorded sell (see src/sold_positions.py). Rows that are missing from the
   account but have no recorded sell are listed and kept, unless named with --also.
2. position_snapshots (the equity curve): rows of those stocks dated after the day they were last
   seen are deleted. They are copies of the old quantity, made every night since.
"""

import argparse
import sys
from collections import Counter

import _script_env
from sqlalchemy import text

from src.db import execute_sql, transaction
from src.sold_positions import SoldPosition, find_sold, zero_positions

# A sync takes minutes; half a day apart means a different night.
GAP_HOURS = 12

MISSING_SQL = """
SELECT p.account_id, p.symbol, p.sync_timestamp AS last_seen
FROM positions p
JOIN (SELECT account_id, MAX(sync_timestamp) AS at FROM positions GROUP BY account_id) newest
  ON newest.account_id = p.account_id
JOIN accounts a ON a.id = p.account_id
WHERE p.quantity > 0 AND COALESCE(a.connection_status, 'connected') = 'connected'
  AND p.sync_timestamp < newest.at - CAST(:gap_hours AS int) * INTERVAL '1 hour'
ORDER BY p.account_id, p.symbol
"""
# The 1 AM snapshot follows that night's sync, so the day a stock was last seen is still right.
LEFTOVER = (
    "position_snapshots WHERE account_id = :account_id AND symbol = :symbol "
    "AND snapshot_date > CAST(CAST(:last_seen AS timestamptz) AT TIME ZONE 'America/New_York' AS date)"
)


def zeroed_rows() -> list[SoldPosition]:
    """Rows an earlier run or the nightly sync already set to 0: their snapshots may remain."""
    rows = execute_sql(
        "SELECT account_id, symbol, sync_timestamp AS last_seen FROM positions WHERE quantity = 0", fetch_results=True
    )
    return [SoldPosition(m["account_id"], m["symbol"], m["last_seen"]) for m in (r._mapping for r in rows or [])]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write (default: preview)")
    parser.add_argument("--also", default="", help="comma-separated symbols you no longer hold, with no recorded sell")
    args = parser.parse_args(argv)
    also = {s.strip().upper() for s in args.also.split(",") if s.strip()}

    rows = execute_sql(MISSING_SQL, {"gap_hours": GAP_HOURS}, fetch_results=True)
    missing = [SoldPosition(m["account_id"], m["symbol"], m["last_seen"]) for m in (r._mapping for r in rows or [])]
    with_sell = {(p.account_id, p.symbol) for p in find_sold(gap_hours=GAP_HOURS)}
    sold = [p for p in missing if (p.account_id, p.symbol) in with_sell or p.symbol.upper() in also]
    kept = [p for p in missing if p not in sold]
    unknown = also - {p.symbol.upper() for p in missing}
    if unknown:
        print(f"--also names symbols that are not missing from any account: {', '.join(sorted(unknown))}. Nothing written.")
        return 1

    for account, n in sorted(Counter(p.account_id for p in sold).items()):
        names = ", ".join(p.symbol for p in sold if p.account_id == account)
        print(f"account {account[:6]}: {n} sold but still showing as held: {names}")
    if kept:
        print("missing from the account but no sell on record, kept: "
              + ", ".join(f"{p.symbol} (last seen {p.last_seen:%Y-%m-%d})" for p in kept))

    targets = sold + zeroed_rows()
    with transaction() as conn:
        if args.apply:
            changed = zero_positions(sold, conn)
            removed = sum(conn.execute(text(f"DELETE FROM {LEFTOVER}"), p._asdict()).rowcount for p in targets)
            print(f"SOLD POSITIONS: set to 0 {changed}, snapshot rows deleted {removed}, kept {len(kept)}")
        else:
            found = sum(conn.execute(text(f"SELECT COUNT(*) FROM {LEFTOVER}"), p._asdict()).scalar() for p in targets)
            print(f"SOLD POSITIONS (preview, nothing written): to set to 0 {len(sold)}, "
                  f"snapshot rows to delete {found}, kept {len(kept)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
