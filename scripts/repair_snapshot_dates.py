#!/usr/bin/env python3
"""Re-date old position snapshots (the equity curve) to the trading session they describe.

Prints what it would do; writes only with --apply, in one transaction. Safe to run twice. Not
around 1 AM, when the nightly job writes the same table. Run it AFTER repair_sold_positions.py
(that script compares old-style dates) and BEFORE the first night of the new snapshot code, which
would otherwise write over the newest old day.

    python scripts/repair_snapshot_dates.py
    python scripts/repair_snapshot_dates.py --apply

How old and new rows are told apart: the old job dated a row with the calendar day it ran, the new
one with the session the run describes, and `created_at` says when the run was. So for each stored
date, with the time of its first row:
  - the date is the session of that time: right, left as it is (every row of the new job);
  - the date is the calendar day of that time (UTC or New York): old, moved to the session;
  - neither: not written by either job, left alone and listed.
A moved row has its session's date, so the next run finds it right. The new job renews
`created_at` when it writes over a row, so such a row reads as new.

Saturday, Sunday and Monday 1 AM all describe Friday: the first run after Friday's close is kept,
the others are deleted. With --apply everything moved or deleted is first saved to a CSV in
data/backups/.
"""

import argparse
import csv
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time

import _script_env
from sqlalchemy import Date, DateTime, text

from src.db import transaction
from src.market_session import ET, session_date

BACKUP_DIR = _script_env.project_root / "data" / "backups"
CLOSE = time(16, 0)

RUNS = text(
    "SELECT snapshot_date, MIN(created_at) AS ran_at, COUNT(*) AS n FROM position_snapshots "
    "GROUP BY snapshot_date ORDER BY snapshot_date"
).columns(snapshot_date=Date, ran_at=DateTime(timezone=True))


@dataclass
class Plan:
    move: list[tuple[date, date]] = field(default_factory=list)  # (stored date, session), oldest first
    delete: list[tuple[date, date]] = field(default_factory=list)  # (stored date, session already covered)
    right: list[date] = field(default_factory=list)
    unexplained: list[date] = field(default_factory=list)


def make_plan(runs: list[tuple[date, datetime | None]]) -> Plan:
    """`runs`: each stored date with the time its first row was written."""
    plan = Plan()
    by_session: dict[date, list[tuple[datetime, date]]] = defaultdict(list)
    for stored, ran_at in runs:
        if ran_at is not None and ran_at.tzinfo is None:
            ran_at = ran_at.replace(tzinfo=UTC)
        session = session_date(ran_at) if ran_at else None
        if session is None or stored not in (session, ran_at.astimezone(UTC).date(), ran_at.astimezone(ET).date()):
            plan.unexplained.append(stored)
        else:
            by_session[session].append((ran_at, stored))

    for session, found in sorted(by_session.items()):
        found.sort()
        close = datetime.combine(session, CLOSE, ET)
        _, keep = next((r for r in found if r[0] >= close), found[-1])
        plan.delete += [(stored, session) for _, stored in found if stored != keep]
        if keep == session:
            plan.right.append(keep)
        else:
            plan.move.append((keep, session))
    blocked = {session for _, session in plan.move} & set(plan.unexplained)
    if blocked:
        raise ValueError(f"rows of unknown origin already use {', '.join(map(str, sorted(blocked)))}")
    return plan


def save_backup(conn, dates: list[date]):
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    path = BACKUP_DIR / f"snapshot-dates-{datetime.now(ET):%Y%m%d-%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        out = None
        for d in dates:
            for row in conn.execute(text("SELECT * FROM position_snapshots WHERE snapshot_date = :d"), {"d": d}).mappings():
                if out is None:
                    out = csv.DictWriter(f, fieldnames=list(row))
                    out.writeheader()
                out.writerow(dict(row))
    return path


def apply(conn, plan: Plan) -> None:
    """Deletes first, then moves from the oldest: a row only ever moves to an earlier date, and
    whatever held that date has been moved or deleted by then, so the key never collides."""
    for stored, _ in plan.delete:
        conn.execute(text("DELETE FROM position_snapshots WHERE snapshot_date = :d"), {"d": stored})
    for stored, session in plan.move:
        conn.execute(
            text("UPDATE position_snapshots SET snapshot_date = :to WHERE snapshot_date = :d"),
            {"to": session, "d": stored},
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write (default: preview)")
    args = parser.parse_args(argv)
    _script_env.bootstrap()

    with transaction() as conn:
        runs = [(r.snapshot_date, r.ran_at, r.n) for r in conn.execute(RUNS)]
        counts = {d: n for d, _, n in runs}
        try:
            plan = make_plan([(d, at) for d, at, _ in runs])
        except ValueError as e:
            print(f"Nothing written: {e}")
            return 1
        steps = [(d, s, "move") for d, s in plan.move] + [(d, s, "delete, already covered") for d, s in plan.delete]
        for stored, session, what in sorted(steps):
            print(f"{stored:%a %Y-%m-%d} -> session {session:%a %Y-%m-%d}  {counts[stored]:>4} rows  {what}")
        if plan.unexplained:
            print("left alone, written by neither job: " + ", ".join(map(str, plan.unexplained)))
        if args.apply and steps:
            print(f"backup: {save_backup(conn, sorted(d for d, _, _ in steps))}")
            apply(conn, plan)
    print(
        f"SNAPSHOT DATES{'' if args.apply else ' (preview, nothing written)'}: "
        f"{len(plan.move)} days moved, {len(plan.delete)} deleted, {len(plan.right)} already right, "
        f"{len(plan.unexplained)} left alone"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
