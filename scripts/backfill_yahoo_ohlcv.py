#!/usr/bin/env python3
"""Backfill raw (un-split-adjusted) daily bars from Yahoo into ohlcv_daily.

Databento stays canonical: rows insert with ON CONFLICT (symbol, date) DO
NOTHING, so Yahoo only fills dates with no row. Splits are upserted into
stock_splits for every symbol touched.

Usage:
    python scripts/backfill_yahoo_ohlcv.py --symbols RKLB,SPY            # dry run
    python scripts/backfill_yahoo_ohlcv.py --all-traded --apply
"""

import argparse
import logging
import math
import sys
from datetime import date, datetime, timedelta

import pandas as pd

import _script_env

from sqlalchemy import text

from src.db import execute_sql, transaction
from src.yahoo_history import fetch_raw_daily_bars, fetch_splits, last_completed_session_date

log = logging.getLogger("backfill_yahoo_ohlcv")


def traded_symbols() -> list[str]:
    rows = execute_sql(
        "SELECT DISTINCT symbol FROM orders WHERE option_ticker IS NULL "
        "AND symbol IS NOT NULL",
        fetch_results=True,
    )
    syms = {r._mapping["symbol"] for r in rows or []}
    syms.add("SPY")
    return sorted(syms)


def existing_dates(symbol: str, start: date) -> set[date]:
    rows = execute_sql(
        "SELECT date FROM ohlcv_daily WHERE symbol = :s AND date >= :d",
        params={"s": symbol, "d": start},
        fetch_results=True,
    )
    return {r._mapping["date"] for r in rows or []}


def last_bar(symbol: str) -> date | None:
    rows = execute_sql(
        "SELECT max(date) AS d FROM ohlcv_daily WHERE symbol = :s",
        params={"s": symbol},
        fetch_results=True,
    )
    return rows[0]._mapping["d"] if rows else None


def stored_splits(symbol: str) -> set[date] | None:
    """None when stock_splits doesn't exist yet (migration 082 not applied)."""
    exists = execute_sql(
        "SELECT to_regclass('public.stock_splits') IS NOT NULL AS ok",
        fetch_results=True,
    )
    if not exists or not exists[0]._mapping["ok"]:
        log.info("stock_splits does not exist yet (migration 082); treating as empty")
        return None
    rows = execute_sql(
        "SELECT ex_date FROM stock_splits WHERE symbol = :s",
        params={"s": symbol},
        fetch_results=True,
    )
    return {r._mapping["ex_date"] for r in rows or []}


INSERT_BAR_SQL = (
    "INSERT INTO ohlcv_daily (symbol, date, open, high, low, close, volume, source) "
    "VALUES (:symbol, :date, :open, :high, :low, :close, :volume, 'yahoo') "
    "ON CONFLICT (symbol, date) DO NOTHING"
)
UPSERT_SPLIT_SQL = (
    "INSERT INTO stock_splits (symbol, ex_date, ratio, source) "
    "VALUES (:symbol, :ex, :ratio, 'yahoo') "
    "ON CONFLICT (symbol, ex_date) DO UPDATE SET ratio = EXCLUDED.ratio"
)


def _nan(v) -> bool:
    return v is None or (isinstance(v, float) and math.isnan(v))


def bar_rows(symbol: str, bars) -> list[dict]:
    """Parameter dicts for insert: bars with a NaN price are skipped, NaN
    volume becomes 0."""
    rows = []
    for _, r in bars.iterrows():
        prices = [float(r[c]) for c in ("open", "high", "low", "close")]
        if any(_nan(p) for p in prices):
            continue
        vol = r["volume"]
        rows.append(
            {
                "symbol": symbol,
                "date": r["date"],
                "open": prices[0],
                "high": prices[1],
                "low": prices[2],
                "close": prices[3],
                "volume": 0 if _nan(vol) or pd.isna(vol) else int(round(float(vol))),
            }
        )
    return rows


def process(symbol: str, start: date, end: date, apply: bool, only_missing_since: int | None) -> dict:
    if only_missing_since is not None:
        last = last_bar(symbol)
        if last and last >= date.today() - timedelta(days=only_missing_since):
            return {"symbol": symbol, "skipped": "recent", "to_insert": 0, "splits": []}
    bars = fetch_raw_daily_bars(symbol, start, end)
    have = existing_dates(symbol, start)
    new = bars[~bars["date"].isin(have)] if not bars.empty else bars
    splits = fetch_splits(symbol)
    known = stored_splits(symbol)
    new_splits = [s for s in splits if known is None or s.ex_date not in known]
    result = {
        "symbol": symbol,
        "yahoo_bars": len(bars),
        "to_insert": len(new),
        "first": str(new["date"].min()) if len(new) else None,
        "last": str(new["date"].max()) if len(new) else None,
        "splits": [(str(s.ex_date), s.ratio) for s in splits],
        "splits_to_write": len(new_splits),
    }
    if apply:
        rows = bar_rows(symbol, new)
        with transaction() as conn:
            if rows:
                conn.execute(text(INSERT_BAR_SQL), rows)
            if splits:
                conn.execute(
                    text(UPSERT_SPLIT_SQL),
                    [{"symbol": symbol, "ex": s.ex_date, "ratio": s.ratio} for s in splits],
                )
        result["inserted"] = len(rows)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--symbols", help="Comma-separated symbols")
    g.add_argument("--all-traded", action="store_true")
    ap.add_argument("--start", default="2020-12-01")
    ap.add_argument("--only-missing-since", type=int, metavar="DAYS",
                    help="Skip symbols whose last bar is within DAYS days")
    ap.add_argument("--apply", action="store_true", help="Write (default is dry run)")
    ap.add_argument("--dry-run", action="store_true", help="Default; accepted for clarity")
    args = ap.parse_args()
    _script_env.bootstrap()
    if args.apply and args.dry_run:
        ap.error("--apply and --dry-run are mutually exclusive")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    start = datetime.strptime(args.start, "%Y-%m-%d").date()
    end = last_completed_session_date()
    symbols = (
        [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
        if args.symbols
        else traded_symbols()
    )
    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"{mode}: {len(symbols)} symbols, {start}..{end}")
    failed = []
    for sym in symbols:
        try:
            r = process(sym, start, end, args.apply, args.only_missing_since)
        except Exception as e:  # noqa: BLE001 - keep going per symbol
            log.error("%s failed: %s", sym, e)
            failed.append(sym)
            continue
        print(r)
    if failed:
        print(f"FAILED symbols: {', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
