#!/usr/bin/env python3
"""Report gaps and unexplained jumps in ohlcv_daily. Prints JSON, exits 0.

    missing_days:      per symbol, SPY trading days between that symbol's first
                       and last bar on which it has no bar.
    unexplained_moves: per symbol, close-to-close move over 60% with no
                       stock_splits row on that date.
"""

import argparse
import json
import sys
from collections import defaultdict
from datetime import date, timedelta

import _script_env

from src.db import execute_sql

MOVE_THRESHOLD = 0.60


def missing_days(spy_days: list[date], symbol_days: list[date]) -> list[date]:
    if not symbol_days:
        return []
    have = set(symbol_days)
    lo, hi = min(symbol_days), max(symbol_days)
    return [d for d in spy_days if lo <= d <= hi and d not in have]


def unexplained_moves(bars: list[tuple[date, float]], split_dates: set[date]) -> list[dict]:
    out = []
    bars = sorted(bars)
    for (_, prev), (d, cur) in zip(bars, bars[1:]):
        if not prev or prev <= 0 or cur is None:
            continue
        move = cur / prev - 1
        if abs(move) > MOVE_THRESHOLD and d not in split_dates:
            out.append({"date": d.isoformat(), "prev_close": prev, "close": cur, "move": round(move, 4)})
    return out


def _load(days: int | None):
    where, params = "", {}
    if days:
        where, params = "WHERE date >= :d", {"d": date.today() - timedelta(days=days)}
    rows = execute_sql(
        f"SELECT symbol, date, close FROM ohlcv_daily {where} ORDER BY symbol, date",
        params=params,
        fetch_results=True,
    )
    bars = defaultdict(list)
    for r in rows or []:
        m = r._mapping
        bars[m["symbol"]].append((m["date"], float(m["close"]) if m["close"] is not None else None))
    # A missing stock_splits table (pre-082) means no splits; any other failure is raised,
    # not read as "no splits" (that flagged every split as an unexplained move).
    from src.trade_story import prices

    splits = defaultdict(set)
    for symbol, rows in prices.load_splits_by_symbol(list(bars)).items():
        splits[symbol].update(s.ex_date for s in rows)
    return bars, splits


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, help="Only look at the last N days")
    args = ap.parse_args()
    _script_env.bootstrap()
    bars, splits = _load(args.days)
    spy_days = [d for d, _ in bars.get("SPY", [])]
    report = {"missing_days": {}, "unexplained_moves": {}}
    if not spy_days:
        report["warning"] = "no SPY bars: missing_days needs the SPY calendar (backfill SPY first)"
    for sym, b in sorted(bars.items()):
        if sym != "SPY":
            miss = missing_days(spy_days, [d for d, _ in b])
            if miss:
                report["missing_days"][sym] = [d.isoformat() for d in miss]
        mv = unexplained_moves([(d, c) for d, c in b if c is not None], splits.get(sym, set()))
        if mv:
            report["unexplained_moves"][sym] = mv
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
