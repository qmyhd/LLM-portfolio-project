#!/usr/bin/env python3
"""Backfill raw (un-split-adjusted) daily bars from Yahoo into ohlcv_daily.

Databento stays canonical: rows insert with ON CONFLICT (symbol, date) DO
NOTHING, so Yahoo only fills dates with no row. Splits are upserted into
stock_splits for every symbol touched.

Crypto symbols are never touched: Yahoo maps SOL, BTC, LINK... to unrelated equities.

Usage:
    python scripts/backfill_yahoo_ohlcv.py --symbols RKLB,SPY            # dry run
    python scripts/backfill_yahoo_ohlcv.py --all-traded --apply          # full history (manual)
    python scripts/backfill_yahoo_ohlcv.py --all-traded --recent-days 10 --apply   # nightly
    python scripts/backfill_yahoo_ohlcv.py --splits-only                 # splits of every stored symbol, dry run
    python scripts/backfill_yahoo_ohlcv.py --splits-only --apply

--recent-days N fills only the trading days (SPY's calendar) missing in the last N
days, per symbol, including holes before a recent last bar. It also refreshes the splits of
every one of those symbols, missing bars or not (Databento may have filled the split day),
and with --all-traded those of current positions and of any stored symbol whose close moved
more than 30% in a day inside the window.

--splits-only writes no bars. It covers every symbol in ohlcv_daily unless --symbols or
--all-traded narrows it.

In both of those modes a symbol that fails is logged and skipped; the run fails only when
every symbol does.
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
from src.market_data_service import _CRYPTO_SYMBOLS
from src.yahoo_history import fetch_raw_daily_bars, fetch_splits, last_completed_session_date

log = logging.getLogger("backfill_yahoo_ohlcv")

# Lower than the smallest common split (3-for-2 is -33%); a false alarm costs one Yahoo call.
SPLIT_CHECK_MOVE = 0.30


def traded_symbols() -> list[str]:
    rows = execute_sql(
        "SELECT DISTINCT symbol FROM orders WHERE option_ticker IS NULL "
        "AND symbol IS NOT NULL",
        fetch_results=True,
    )
    syms = {r._mapping["symbol"] for r in rows or []} - _CRYPTO_SYMBOLS
    syms.add("SPY")
    return sorted(syms)


def held_symbols() -> set[str]:
    """Symbols of open positions (one may have no `orders` row), minus crypto."""
    rows = execute_sql(
        "SELECT DISTINCT symbol FROM positions WHERE quantity <> 0 AND symbol IS NOT NULL",
        fetch_results=True,
    )
    return {r._mapping["symbol"] for r in rows or []} - _CRYPTO_SYMBOLS


def stored_symbols() -> list[str]:
    """Every symbol with a bar in ohlcv_daily, minus crypto."""
    rows = execute_sql("SELECT DISTINCT symbol FROM ohlcv_daily", fetch_results=True)
    return sorted({r._mapping["symbol"] for r in rows or []} - _CRYPTO_SYMBOLS)


def moved_symbols(start: date) -> set[str]:
    """Stored symbols whose close moved more than SPLIT_CHECK_MOVE between consecutive usable
    bars, the later one on or after `start`. Reads a week earlier for the close before it."""
    rows = execute_sql(
        "SELECT symbol, date, close FROM ohlcv_daily WHERE date >= :d AND close IS NOT NULL "
        "ORDER BY symbol, date",
        params={"d": start - timedelta(days=7)},
        fetch_results=True,
    )
    moved, prev_sym, prev = set(), None, 0.0
    for r in rows or []:
        m = r._mapping
        close = float(m["close"])
        if not math.isfinite(close) or close <= 0:
            continue
        if m["symbol"] == prev_sym and m["date"] >= start and abs(close / prev - 1) > SPLIT_CHECK_MOVE:
            moved.add(prev_sym)
        prev_sym, prev = m["symbol"], close
    return moved - _CRYPTO_SYMBOLS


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


def trading_calendar(start: date, end: date) -> list[date]:
    """SPY's sessions in [start, end]: what Yahoo returns now, plus what is stored."""
    yahoo = fetch_raw_daily_bars("SPY", start, end)
    days = set(yahoo["date"]) if not yahoo.empty else set()
    days |= {d for d in existing_dates("SPY", start) if d <= end}
    return sorted(days)


def recent_gaps(symbol: str, calendar: list[date], start: date) -> list[date]:
    """Calendar days on or after `start` with no stored bar for `symbol`."""
    have = existing_dates(symbol, start)
    return [d for d in calendar if d >= start and d not in have]


def _write_splits(conn, symbol: str, splits) -> None:
    conn.execute(
        text(UPSERT_SPLIT_SQL),
        [{"symbol": symbol, "ex": s.ex_date, "ratio": s.ratio} for s in splits],
    )


def refresh_splits(symbol: str, apply: bool) -> dict:
    """Record the splits Yahoo lists for `symbol`; no bars are read or written."""
    known = stored_splits(symbol)
    if known is None:
        return {"symbol": symbol, "splits_skipped": "no stock_splits table"}
    splits = fetch_splits(symbol)
    if apply and splits:
        with transaction() as conn:
            _write_splits(conn, symbol, splits)
    return {
        "symbol": symbol,
        "splits": [(str(s.ex_date), s.ratio) for s in splits],
        "splits_to_write": sum(s.ex_date not in known for s in splits),
    }


def process_recent(symbol: str, calendar: list[date], start: date, end: date, apply: bool) -> dict:
    """Nightly mode: fetch only from the first missing day in the window, never full history.
    Splits are refreshed even when there are no bars to fetch."""
    missing = recent_gaps(symbol, calendar, start)
    if not missing:
        return {"skipped": "complete", "to_insert": 0, **refresh_splits(symbol, apply)}
    r = process(symbol, missing[0], end, apply, None)
    if r.get("yahoo_bars") == 0:
        log.info("%s: Yahoo returned no bars for %s..%s; skipped", symbol, missing[0], end)
        r = {**r, **refresh_splits(symbol, apply), "skipped": "no yahoo data"}
    r["missing"] = len(missing)
    return r


def process(symbol: str, start: date, end: date, apply: bool, only_missing_since: int | None) -> dict:
    if only_missing_since is not None:
        last = last_bar(symbol)
        if last and last >= date.today() - timedelta(days=only_missing_since):
            return {"symbol": symbol, "skipped": "recent", "to_insert": 0, "splits": []}
    bars = fetch_raw_daily_bars(symbol, start, end)
    if bars.empty:
        return {"symbol": symbol, "yahoo_bars": 0, "to_insert": 0, "splits": [], "splits_to_write": 0}
    have = existing_dates(symbol, start)
    new = bars[~bars["date"].isin(have)]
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
                _write_splits(conn, symbol, splits)
        result["inserted"] = len(rows)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()  # required, except with --splits-only
    g.add_argument("--symbols", help="Comma-separated symbols")
    g.add_argument("--all-traded", action="store_true")
    ap.add_argument("--start", default="2020-12-01")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--only-missing-since", type=int, metavar="DAYS",
                      help="Skip symbols whose last bar is within DAYS days (full-history refetch)")
    mode.add_argument("--recent-days", type=int, metavar="DAYS",
                      help="Fill only trading days missing in the last DAYS days (nightly)")
    mode.add_argument("--splits-only", action="store_true",
                      help="Refresh splits only, for every symbol in ohlcv_daily by default")
    ap.add_argument("--apply", action="store_true", help="Write (default is dry run)")
    ap.add_argument("--dry-run", action="store_true", help="Default; accepted for clarity")
    args = ap.parse_args()
    if not (args.symbols or args.all_traded or args.splits_only):
        ap.error("one of the arguments --symbols --all-traded is required")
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
        if args.all_traded
        else stored_symbols()
    )
    crypto = [s for s in symbols if s in _CRYPTO_SYMBOLS]
    if crypto:
        log.warning("skipping crypto symbols (Yahoo maps them to other assets): %s", ", ".join(crypto))
        symbols = [s for s in symbols if s not in _CRYPTO_SYMBOLS]
    if args.splits_only and args.apply and stored_splits("SPY") is None:
        print("stock_splits does not exist: apply migration 082 first. Nothing written.")
        return 1
    calendar = None
    splits_for = set(symbols) if args.splits_only else set()  # splits, no bars
    if args.recent_days is not None:
        start = end - timedelta(days=args.recent_days)
        calendar = trading_calendar(start, end)
        if args.all_traded:
            moved = moved_symbols(start)
            splits_for = (held_symbols() | moved) - set(symbols)
            # movers first: they are the likely splits, should the nightly step run out of time
            symbols = sorted({*symbols, *splits_for}, key=lambda s: (s not in moved, s))
    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"{mode}: {len(symbols)} symbols, {start}..{end}")
    failed = []
    for sym in symbols:
        try:
            if sym in splits_for:
                r = refresh_splits(sym, args.apply)
            elif calendar is not None:
                r = process_recent(sym, calendar, start, end, args.apply)
            else:
                r = process(sym, start, end, args.apply, args.only_missing_since)
        except Exception as e:  # noqa: BLE001 - keep going per symbol
            log.error("%s failed: %s", sym, e)
            failed.append(sym)
            continue
        print(r)
    if failed:
        print(f"FAILED symbols: {', '.join(failed)}")
        tolerant = args.splits_only or calendar is not None
        return 0 if tolerant and len(failed) < len(symbols) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
