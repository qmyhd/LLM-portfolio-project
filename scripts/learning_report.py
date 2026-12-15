#!/usr/bin/env python3
"""Offline learning report from local CSV exports. Reads files only: no database, no network.

Usage (from the backend repo root, PowerShell or bash):
    .venv/Scripts/python scripts/learning_report.py --print-export-sql
    .venv/Scripts/python scripts/learning_report.py --calls calls.csv [--by kind,horizon] [--min-n 20]
        [--as-of 2026-12-01] [--split 2026-06-01]
    .venv/Scripts/python scripts/learning_report.py --sequences seq.csv [--order 1] [--frac 0.7]

See src/learning/offline.py for the CSV columns.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.learning.offline import (  # noqa: E402
    CALLS_EXPORT_SQL,
    calls_report,
    load_sequences,
    load_steps,
    markov_report,
    read_csv,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--calls", help="CSV of scored calls")
    ap.add_argument("--by", default="kind,horizon", help="Comma-separated grouping keys")
    ap.add_argument("--min-n", type=int, default=20, help="Fewest separate stock-weeks that get a badge")
    ap.add_argument("--as-of", type=date.fromisoformat, help="Only calls whose whole window had passed by this date")
    ap.add_argument("--split", type=date.fromisoformat, help="Report before / from this post date")
    ap.add_argument("--sequences", help="CSV of key,step,state rows")
    ap.add_argument("--order", type=int, default=1, choices=(1, 2))
    ap.add_argument(
        "--frac", type=float, default=0.7, help="Share of steps that train (one cut-off day when steps are dates)"
    )
    ap.add_argument("--print-export-sql", action="store_true", help="Print the read-only export query")
    args = ap.parse_args(argv)

    if args.print_export_sql:
        print(CALLS_EXPORT_SQL)
        return 0
    if not args.calls and not args.sequences:
        ap.error("give --calls and/or --sequences (or --print-export-sql)")
    if args.calls:
        by = [b.strip() for b in args.by.split(",") if b.strip()]
        print(calls_report(read_csv(args.calls), by, min_n=args.min_n, as_of=args.as_of, split=args.split))
    if args.sequences:
        if args.calls:
            print()
        rows = read_csv(args.sequences)
        print(markov_report(load_sequences(rows), steps=load_steps(rows), order=args.order, frac=args.frac))
    return 0


if __name__ == "__main__":
    sys.exit(main())
