#!/usr/bin/env python3
"""Clear stocks that were sold completely but still count as held, and their leftover snapshots.

Prints what it would do; writes only with --apply. Safe to run twice. Not around 1 AM, when the
nightly job writes the same tables.

    python scripts/repair_sold_positions.py
    python scripts/repair_sold_positions.py --apply
    python scripts/repair_sold_positions.py --also XYZ --apply

1. positions: a row is set to 0 shares when its account has synced since without it and the
   account's recorded sells cover the whole quantity (src/sold_positions.py). Other missing rows
   are listed and kept, unless named with --also.
2. position_snapshots (the equity curve): rows of those stocks dated after the day they were sold
   are deleted. They are copies of the old quantity, made every night since. For --also stocks,
   with no sell on record, that is after the day they were last seen.

With --apply, everything it changes is first saved to a CSV in data/backups/.
"""

import argparse
import csv
import sys
from collections import Counter
from datetime import datetime, timedelta

import _script_env
from sqlalchemy import text

from src.db import execute_sql, transaction
from src.sold_positions import ET, Held, SoldPosition, find_sold, load_held, zero_positions

# A sync takes minutes; half a day apart means a different night.
GAP = timedelta(hours=12)
BACKUP_DIR = _script_env.project_root / "data" / "backups"

NEWEST_SQL = (
    "SELECT p.account_id, MAX(p.sync_timestamp) AS at FROM positions p JOIN accounts a ON a.id = p.account_id "
    "WHERE COALESCE(a.connection_status, 'connected') = 'connected' GROUP BY p.account_id"
)
# Only while the position is still the zeroed one: a stock bought back since keeps its rows.
LEFTOVER = (
    "position_snapshots ps WHERE ps.account_id = :account_id AND ps.symbol = :symbol "
    "AND ps.snapshot_date > :last_held AND EXISTS (SELECT 1 FROM positions p WHERE p.account_id = ps.account_id "
    "AND p.symbol = ps.symbol AND p.sync_timestamp = :last_seen)"
)
# Already at 0 (the nightly sync got there first): the last snapshot still knows the quantity.
CLEARED_SQL = (
    "SELECT p.account_id, p.symbol, p.sync_timestamp AS last_seen, (SELECT ps.quantity FROM position_snapshots ps "
    "WHERE ps.account_id = p.account_id AND ps.symbol = p.symbol ORDER BY ps.snapshot_date DESC LIMIT 1) AS quantity "
    "FROM positions p WHERE p.quantity = 0 AND p.sync_timestamp IS NOT NULL"
)


def cleared_positions() -> list[Held]:
    rows = [r._mapping for r in execute_sql(CLEARED_SQL, fetch_results=True) or []]
    return [Held(m["account_id"], m["symbol"], float(m["quantity"]), m["last_seen"]) for m in rows if m["quantity"]]


def missing_positions() -> list[Held]:
    """Held rows whose account has synced on a later night without them."""
    newest = {r._mapping["account_id"]: r._mapping["at"] for r in execute_sql(NEWEST_SQL, fetch_results=True) or []}
    return [p for p in load_held() if p.account_id in newest and p.last_seen < newest[p.account_id] - GAP]


def save_backup(conn, sold: list[SoldPosition]):
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    path = BACKUP_DIR / f"sold-positions-{datetime.now(ET):%Y%m%d-%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        out = csv.writer(f)
        for p in sold:
            for table, where in (
                ("positions", "positions p WHERE p.account_id = :account_id AND p.symbol = :symbol"),
                ("position_snapshots", LEFTOVER),
            ):
                for row in conn.execute(text(f"SELECT * FROM {where}"), p._asdict()).mappings():
                    out.writerow([table, *(f"{k}={v}" for k, v in row.items())])
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write (default: preview)")
    parser.add_argument("--also", default="", help="comma-separated symbols you no longer hold, with no recorded sell")
    args = parser.parse_args(argv)
    _script_env.bootstrap()
    also = {s.strip().upper() for s in args.also.split(",") if s.strip()}

    missing = missing_positions()
    unknown = also - {p.symbol.upper() for p in missing}
    if unknown:
        print(f"--also names stocks that are not missing from any account (or are cleared already): "
              f"{', '.join(sorted(unknown))}. Nothing written.")
        return 1
    sold = find_sold(missing)
    proven = {(p.account_id, p.symbol) for p in sold}
    rest = [p for p in missing if (p.account_id, p.symbol) not in proven]
    sold += [
        SoldPosition(p.account_id, p.symbol, p.last_seen, p.last_seen.astimezone(ET).date())
        for p in rest if p.symbol.upper() in also
    ]
    kept = [p for p in rest if p.symbol.upper() not in also]

    for account, n in sorted(Counter(p.account_id for p in sold).items()):
        names = ", ".join(sorted(p.symbol for p in sold if p.account_id == account))
        print(f"account {account[:6]}: {n} sold but still showing as held: {names}")
    if kept:
        print("missing from the account, but no sell on record covers them, kept: "
              + ", ".join(f"{p.symbol} (last seen {p.last_seen:%Y-%m-%d})" for p in kept))

    targets = sold + find_sold(cleared_positions())
    with transaction() as conn:
        if args.apply and targets:
            print(f"backup: {save_backup(conn, targets)}")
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
