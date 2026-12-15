#!/usr/bin/env python3
"""Backfill raw (un-split-adjusted) daily bars from Yahoo into ohlcv_daily.

Databento stays canonical: rows insert with ON CONFLICT (symbol, date) DO
NOTHING, so Yahoo only fills dates with no row. Splits are upserted into
stock_splits for every symbol touched.

Crypto is left out in every mode, by name and by the asset type of its position, and the run
prints which: Yahoo maps SOL, BTC, LTC... to unrelated equities. A coin that is on neither
list (sold, and not in _CRYPTO_SYMBOLS) is not recognised; add it there.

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

Full-history mode (neither of those) ends with a BACKFILL line that names the symbols Yahoo has
no data for. It exits 1 when they pass 10% of the symbols, or when any symbol failed.

In --recent-days and --splits-only:
  - a split is written only when the bars we store bear it out (see split_support); the others
    are printed as "unconfirmed";
  - each symbol Yahoo answered for gets a split_checks row, which is what unlocks vitals; one it
    has no data for is only marked as such;
  - a symbol that fails is skipped. The last line counts the outcomes, and the run exits 1 when
    failures plus symbols Yahoo has no data for pass 10%.
"""

import argparse
import logging
import math
import sys
from bisect import bisect_left
from collections.abc import Iterable
from datetime import date, datetime, timedelta

import pandas as pd

import _script_env

from sqlalchemy import text

from src.db import execute_sql, transaction
from src.market_data_service import _CRYPTO_SYMBOLS
from src.market.quality import BIG_JUMP, near_split, size_of
from src.trade_story.prices import ET, MAX_REF_GAP_DAYS, adjust_factor
from src.yahoo_history import (
    NoYahooData,
    Split,
    fetch_history,
    fetch_raw_daily_bars,
    fetch_splits,
    last_completed_session_date,
)

log = logging.getLogger("backfill_yahoo_ohlcv")

# Lower than the smallest common split (3-for-2 is -33%); a false alarm costs one Yahoo call.
SPLIT_CHECK_MOVE = 0.30
# A stored jump this many sessions from a listed split's date, and this close to its ratio (a
# leveraged fund can move 20% on its split day), confirms it.
SPLIT_SESSIONS = 2
SPLIT_MATCH = 1.20
# Two feeds' closes for the same session differ by a percent or so; 10% still tells moves apart.
REAL_MATCH = 1.10
MAX_BAD_SHARE = 0.10


def traded_symbols() -> list[str]:
    rows = execute_sql(
        "SELECT DISTINCT symbol FROM orders WHERE option_ticker IS NULL "
        "AND symbol IS NOT NULL",
        fetch_results=True,
    )
    syms = {r._mapping["symbol"] for r in rows or []}
    syms.add("SPY")
    return sorted(syms)


def position_symbols() -> tuple[set[str], set[str]]:
    """(symbols of open positions, symbols that are crypto). A position may have no `orders` row.
    Crypto goes by the position's asset type, open or closed, as well as by the name list: LTC
    the coin would otherwise be looked up as LTC Properties."""
    rows = execute_sql(
        "SELECT symbol, asset_type, quantity FROM positions WHERE symbol IS NOT NULL", fetch_results=True
    )
    held, crypto = set(), set()
    for r in rows or []:
        m = r._mapping
        if m["symbol"] in _CRYPTO_SYMBOLS or (m["asset_type"] or "").lower().startswith("crypto"):
            crypto.add(m["symbol"])
        elif m["quantity"]:
            held.add(m["symbol"])
    return held - crypto, crypto


def stored_symbols() -> list[str]:
    """Every symbol with a bar in ohlcv_daily."""
    rows = execute_sql("SELECT DISTINCT symbol FROM ohlcv_daily", fetch_results=True)
    return sorted({r._mapping["symbol"] for r in rows or []})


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


def usable_closes(rows: Iterable[tuple[date, float]]) -> list[tuple[date, float]]:
    return [(d, float(c)) for d, c in rows if math.isfinite(float(c)) and float(c) > 0]


def stored_closes(symbol: str) -> list[tuple[date, float]]:
    """Raw closes as stored, oldest first, without NaN or non-positive ones."""
    rows = execute_sql(
        "SELECT date, close FROM ohlcv_daily WHERE symbol = :s AND close IS NOT NULL ORDER BY date",
        params={"s": symbol},
        fetch_results=True,
    )
    return usable_closes((r._mapping["date"], r._mapping["close"]) for r in rows or [])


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


def checks_table_exists() -> bool:
    rows = execute_sql("SELECT to_regclass('public.split_checks') IS NOT NULL AS ok", fetch_results=True)
    return bool(rows and rows[0]._mapping["ok"])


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
UPSERT_CHECK_SQL = (
    "INSERT INTO split_checks (symbol, checked_at, bars_through, listed_splits, real_moves) "
    "VALUES (:symbol, :at, :through, :listed, CAST(:moves AS date[])) "
    "ON CONFLICT (symbol) DO UPDATE SET checked_at = EXCLUDED.checked_at, bars_through = EXCLUDED.bars_through, "
    "listed_splits = EXCLUDED.listed_splits, real_moves = EXCLUDED.real_moves, no_data_at = NULL"
)
MARK_NO_DATA_SQL = (
    "INSERT INTO split_checks (symbol, no_data_at) VALUES (:symbol, :at) "
    "ON CONFLICT (symbol) DO UPDATE SET no_data_at = EXCLUDED.no_data_at"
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
    try:
        yahoo = fetch_raw_daily_bars("SPY", start, end)
        days = set(yahoo["date"]) if not yahoo.empty else set()
    except Exception as e:  # noqa: BLE001 - carry on, so the last line reports how bad it is
        log.warning("no SPY calendar from Yahoo (%s); using stored SPY days", e)
        days = set()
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


def split_support(closes: list[tuple[date, float]], split: Split) -> str:
    """Do the raw closes we store (oldest first) bear out a split Yahoo lists? Yahoo may use our
    symbol for something else, so its word alone is not enough.

    'ignored'     it is not after the first stored bar, so it touches none of our prices
    'pending'     there is no bar on or after its date yet
    'confirmed'   a one-day jump within SPLIT_SESSIONS of its date is nearer to the ratio than to
                  no change and within SPLIT_MATCH of it, or days are missing there and the
                  change across them is nearer to the ratio than to no change
    'unconfirmed' none of these"""
    dates = [d for d, _ in closes]
    if not dates or split.ex_date <= dates[0]:
        return "ignored"
    k = bisect_left(dates, split.ex_date)
    if k == len(dates):
        return "pending"
    for i in range(max(1, k - SPLIT_SESSIONS), min(len(dates), k + SPLIT_SESSIONS + 1)):
        change = math.log(closes[i][1] / closes[i - 1][1])
        off = abs(change + math.log(split.ratio))  # a 2-for-1 split halves the price
        if off >= abs(change):
            continue
        hole = (dates[i] - dates[i - 1]).days > MAX_REF_GAP_DAYS
        near = abs((dates[i] - split.ex_date).days) <= MAX_REF_GAP_DAYS
        if hole or (near and off <= math.log(SPLIT_MATCH)):
            return "confirmed"
    return "unconfirmed"


def real_moves(
    closes: list[tuple[date, float]], yahoo: list[tuple[date, float]], recorded: list[Split], doubtful: list[Split]
) -> list[date]:
    """Dates of the one-day moves of BIG_JUMP or more in our closes, adjusted for `recorded`, that
    Yahoo's split-adjusted closes show too: the same way, within REAL_MATCH in size and
    SPLIT_SESSIONS in time. A move that resembles a `doubtful` split (listed by Yahoo, not borne
    out by our bars) is left out; the others are not affected by it."""
    ours = [(d, c * adjust_factor(recorded, d)) for d, c in closes]
    ydates = [d for d, _ in yahoo]
    out = []
    for (d0, c0), (d, c) in zip(ours, ours[1:], strict=False):
        move = c / c0
        if size_of(move) < BIG_JUMP or (d - d0).days > MAX_REF_GAP_DAYS:
            continue
        if any(near_split(s, d, move) for s in doubtful):
            continue
        k = bisect_left(ydates, d)
        for i in range(max(1, k - SPLIT_SESSIONS), min(len(yahoo), k + SPLIT_SESSIONS + 1)):
            (y0, p0), (y, p) = yahoo[i - 1], yahoo[i]
            if max((y - y0).days, abs((y - d).days)) > MAX_REF_GAP_DAYS:
                continue
            if size_of(move / (p / p0)) <= REAL_MATCH:
                out.append(d)
                break
    return out


def refresh_splits(symbol: str, apply: bool, new_closes: list[tuple[date, float]] = ()) -> dict:
    """Record the splits Yahoo lists for `symbol` that our stored bars bear out, and that it was
    checked. `new_closes` are bars this run adds (a dry run has not stored them). Raises
    NoYahooData, and writes nothing, when Yahoo returns no history."""
    known = stored_splits(symbol)
    if known is None:
        return {"symbol": symbol, "splits_skipped": "no stock_splits table"}
    listed, yahoo_closes = fetch_history(symbol)
    closes = sorted({**dict(new_closes), **dict(stored_closes(symbol))}.items())
    by: dict[str, list[Split]] = {"confirmed": [], "unconfirmed": [], "pending": [], "ignored": []}
    for s in listed:
        by[split_support(closes, s)].append(s)
    unconfirmed = by["unconfirmed"] + by["pending"]
    for s in unconfirmed:
        print(f"unconfirmed: {symbol} {s.ex_date} ratio {s.ratio}")
    if apply:
        with_checks = checks_table_exists()
        with transaction() as conn:
            if by["confirmed"]:
                _write_splits(conn, symbol, by["confirmed"])
            if with_checks:
                conn.execute(text(UPSERT_CHECK_SQL), {
                    "symbol": symbol, "at": datetime.now(ET), "listed": len(listed),
                    "through": closes[-1][0] if closes else None,
                    "moves": real_moves(closes, yahoo_closes, by["confirmed"], unconfirmed),
                })
    return {
        "symbol": symbol,
        "splits": [(str(s.ex_date), s.ratio) for s in listed],
        "unconfirmed": [(str(s.ex_date), s.ratio) for s in unconfirmed],
        "splits_to_write": sum(s.ex_date not in known for s in by["confirmed"]),
    }


def mark_no_data(symbol: str) -> None:
    """Tell the stock page that Yahoo had nothing for `symbol`. Not a check: any earlier one stands."""
    if checks_table_exists():
        with transaction() as conn:
            conn.execute(text(MARK_NO_DATA_SQL), {"symbol": symbol, "at": datetime.now(ET)})


def _fetch_new(symbol: str, start: date, end: date) -> tuple[dict, pd.DataFrame]:
    """(what Yahoo has that we do not, for printing; those bars)."""
    bars = fetch_raw_daily_bars(symbol, start, end)
    if bars.empty:
        return {"symbol": symbol, "yahoo_bars": 0, "to_insert": 0}, bars
    new = bars[~bars["date"].isin(existing_dates(symbol, start))]
    return {
        "symbol": symbol,
        "yahoo_bars": len(bars),
        "to_insert": len(new),
        "first": str(new["date"].min()) if len(new) else None,
        "last": str(new["date"].max()) if len(new) else None,
    }, new


def process_recent(symbol: str, calendar: list[date], start: date, end: date, apply: bool) -> dict:
    """Nightly mode: fetch only from the first missing day in the window, never full history.
    Splits are checked even when there are no bars to fetch."""
    missing = recent_gaps(symbol, calendar, start)
    if not missing:
        return {"skipped": "complete", "to_insert": 0, **refresh_splits(symbol, apply)}
    result, new = _fetch_new(symbol, missing[0], end)
    if result["yahoo_bars"] == 0:
        log.info("%s: Yahoo returned no bars for %s..%s; skipped", symbol, missing[0], end)
        result["skipped"] = "no yahoo data"
    rows = bar_rows(symbol, new)
    if apply and rows:
        with transaction() as conn:
            conn.execute(text(INSERT_BAR_SQL), rows)
        result["inserted"] = len(rows)
    result.update(refresh_splits(symbol, apply, usable_closes((r["date"], r["close"]) for r in rows)))
    result["missing"] = len(missing)
    return result


def process(symbol: str, start: date, end: date, apply: bool, only_missing_since: int | None) -> dict:
    """Full-history mode: every bar and every split Yahoo lists."""
    if only_missing_since is not None:
        last = last_bar(symbol)
        if last and last >= date.today() - timedelta(days=only_missing_since):
            return {"symbol": symbol, "skipped": "recent", "to_insert": 0, "splits": []}
    result, new = _fetch_new(symbol, start, end)
    if result["yahoo_bars"] == 0:
        return {**result, "splits": [], "splits_to_write": 0}
    splits = fetch_splits(symbol)
    known = stored_splits(symbol)
    result["splits"] = [(str(s.ex_date), s.ratio) for s in splits]
    result["splits_to_write"] = sum(known is None or s.ex_date not in known for s in splits)
    if apply:
        rows = bar_rows(symbol, new)
        with transaction() as conn:
            if rows:
                conn.execute(text(INSERT_BAR_SQL), rows)
            if splits:
                _write_splits(conn, symbol, splits)
        result["inserted"] = len(rows)
    return result


def _written(n: int, apply: bool) -> str:
    return str(n) if apply else f"0 (dry run, {n} to write)"


def backfill_line(results: list[dict], no_data: list[str], failed: list[str], apply: bool) -> str:
    """The last line of a full-history run."""
    skipped = sum("skipped" in r for r in results)
    names = f" ({', '.join(no_data)})" if no_data else ""
    bars = sum(r.get("inserted", r.get("to_insert", 0)) for r in results)
    splits = sum(r.get("splits_to_write", 0) for r in results)
    return (f"BACKFILL: fetched {len(results) - skipped}, skipped {skipped}, no data {len(no_data)}{names}, "
            f"failed {len(failed)}, bars written {_written(bars, apply)}, splits written {_written(splits, apply)}")


def summary_line(results: list[dict], no_data: list[str], failed: list[str], apply: bool) -> str:
    """The run's last line. scripts/nightly_pipeline.py reads it."""
    checked = [r for r in results if "splits" in r]
    unconfirmed = sum(len(r["unconfirmed"]) for r in checked)
    written = sum(r["splits_to_write"] for r in checked)
    return (f"SPLIT CHECK: checked {len(checked)}, no data {len(no_data)}, failed {len(failed)}, "
            f"unconfirmed {unconfirmed}, written {_written(written, apply)}")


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
    checks_splits = args.splits_only or args.recent_days is not None
    if args.splits_only:
        if stored_splits("SPY") is None:
            print("stock_splits does not exist: apply migration 082 first. Nothing written.")
            return 1
        if not checks_table_exists():
            print("split_checks does not exist: apply migration 083 first. Nothing written.")
            return 1
    held, coins = position_symbols()
    coins |= _CRYPTO_SYMBOLS
    left_out = sorted(coins.intersection(symbols))
    if left_out:
        print(f"left out as crypto: {', '.join(left_out)}")
    symbols = [s for s in symbols if s not in coins]
    calendar = None
    splits_for = set(symbols) if args.splits_only else set()  # splits, no bars
    if args.recent_days is not None:
        start = end - timedelta(days=args.recent_days)
        calendar = trading_calendar(start, end)
        if args.all_traded:
            moved = moved_symbols(start)
            splits_for = (held | moved) - coins - set(symbols)
            # movers first: they are the likely splits, should the nightly step run out of time
            symbols = sorted({*symbols, *splits_for}, key=lambda s: (s not in moved, s))
    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"{mode}: {len(symbols)} symbols, {start}..{end}")
    results, no_data, failed = [], [], []
    for sym in symbols:
        try:
            if sym in splits_for:
                r = refresh_splits(sym, args.apply)
            elif calendar is not None:
                r = process_recent(sym, calendar, start, end, args.apply)
            else:
                r = process(sym, start, end, args.apply, args.only_missing_since)
        except NoYahooData as e:
            log.error("%s: %s", sym, e)
            no_data.append(sym)
            if checks_splits and args.apply:
                try:
                    mark_no_data(sym)
                except Exception as err:  # noqa: BLE001 - the run goes on
                    log.error("%s: could not mark as no data: %s", sym, err)
            continue
        except Exception as e:  # noqa: BLE001 - keep going per symbol
            log.error("%s failed: %s", sym, e)
            failed.append(sym)
            continue
        print(r)
        if not checks_splits and r.get("yahoo_bars") == 0:
            no_data.append(sym)
        else:
            results.append(r)
    if no_data:
        print(f"NO DATA symbols: {', '.join(no_data)}")
    if failed:
        print(f"FAILED symbols: {', '.join(failed)}")
    line = summary_line if checks_splits else backfill_line
    print(line(results, no_data, failed, args.apply))
    if failed and not checks_splits:
        return 1
    return 1 if len(failed) + len(no_data) > MAX_BAD_SHARE * len(symbols) else 0


if __name__ == "__main__":
    sys.exit(main())
