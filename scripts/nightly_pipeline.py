#!/usr/bin/env python3
"""
Nightly Pipeline Orchestrator

Runs after market close (1 AM ET) to:
1. SnapTrade sync (accounts, positions, orders, balances)
2. Backfill OHLCV data from Databento
3. Discord incremental ingestion (catch up on missed messages)
4. Run NLP batch processing on pending Discord messages
5. Refresh stock profile data

Designed to be run by systemd timer (nightly-pipeline.timer).

Environment Variables:
    REQUIRE_SNAPTRADE: If "1", abort pipeline on SnapTrade failure. Default "0" (continue).
    REQUIRE_DATABENTO: If "1", abort pipeline on Databento OHLCV failure. Default "1" (critical).
    REQUIRE_DISCORD_INGEST: If "1", abort pipeline on Discord ingestion failure. Default "0".
    STOCK_REFRESH_TIMEOUT: Timeout in seconds for stock refresh. Default "600".

This is the CANONICAL pipeline.
Use: sudo systemctl start nightly-pipeline.service
"""

import json
import logging
import os
import re
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

# Project root
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Bootstrap AWS secrets FIRST, before any other src imports
from src.env_bootstrap import bootstrap_env

bootstrap_env()

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)

# Environment variables for optional/required steps
REQUIRE_SNAPTRADE = os.environ.get("REQUIRE_SNAPTRADE", "0") == "1"
REQUIRE_DATABENTO = (
    os.environ.get("REQUIRE_DATABENTO", "1") == "1"
)  # Critical by default
REQUIRE_DISCORD_INGEST = os.environ.get("REQUIRE_DISCORD_INGEST", "0") == "1"
STOCK_REFRESH_TIMEOUT = int(
    os.environ.get("STOCK_REFRESH_TIMEOUT", "600")
)  # 10 min default


def run_snaptrade_sync(timeout: int = 600) -> bool:
    """Run the SnapTrade sync, giving up after `timeout` seconds so a connection that hangs
    can't use up the night for every later step. True if the sync succeeded."""
    done: list[bool] = []
    worker = threading.Thread(target=lambda: done.append(_snaptrade_sync()), daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        logger.error("⏰ SnapTrade sync timed out after %ss", timeout)
        return False
    return bool(done and done[0])


def _snaptrade_sync() -> bool:
    """Fetch accounts, positions, orders, balances, after a user auth smoke test."""
    try:
        from src.snaptrade_collector import SnapTradeCollector

        logger.info("Initializing SnapTrade collector...")
        collector = SnapTradeCollector()

        # Run user auth smoke test first
        logger.info("Running SnapTrade user auth smoke test...")
        auth_ok, auth_msg = collector.verify_user_auth()

        if not auth_ok:
            logger.error(f"SnapTrade user auth failed: {auth_msg}")
            return False

        logger.info("Fetching SnapTrade data...")
        results = collector.collect_all_data(write_parquet=False)

        if results.get("success"):
            logger.info(f"✅ SnapTrade sync complete:")
            logger.info(f"   Accounts: {results.get('accounts', 0)}")
            logger.info(f"   Positions: {results.get('positions', 0)}")
            logger.info(f"   Orders: {results.get('orders', 0)}")
            logger.info(f"   Balances: {results.get('balances', 0)}")
            if results.get("errors"):
                logger.warning("⚠️ SnapTrade sync finished with problems: %s", "; ".join(results["errors"]))
            return True
        else:
            logger.error(
                f"SnapTrade sync returned failure: {results.get('errors', [])}"
            )
            return False

    except ImportError as e:
        logger.warning(f"SnapTrade SDK not available: {e}")
        return False
    except Exception as e:
        logger.error(f"SnapTrade sync failed: {e}")
        return False


def snapshot_positions(now: datetime | None = None) -> bool:
    """Snapshot current positions for historical P/L tracking.

    Writes one row per (account_id, symbol) into position_snapshots, dated with the trading
    session the values belong to: the 1 AM run on Tuesday describes Monday's close.
    A second run for the same session replaces it, including holdings sold in between. Nothing
    is written when no position was synced since that session opened (old values must not be
    filed as a new day), or on the second and later nights after a session already on record
    (by Sunday the coins have moved on from Friday).
    Only includes positions from non-deleted accounts.
    """
    try:
        from src.db import execute_sql
        from src.market_session import ET, session_date, session_open

        now = now or datetime.now(ET)
        session = session_date(now)
        row = execute_sql(
            "SELECT (SELECT MAX(sync_timestamp) FROM positions) AS synced, "
            "EXISTS (SELECT 1 FROM position_snapshots WHERE snapshot_date = :session) AS saved",
            {"session": session},
            fetch_results=True,
        )[0]._mapping
        if row["synced"] is None or row["synced"] < session_open(session):
            logger.error("Position snapshot skipped: no position synced since the %s session opened", session)
            return False
        if row["saved"] and (now.astimezone(ET).date() - session).days > 1:
            logger.info("Position snapshot for %s is already on record", session)
            return True

        logger.info("Snapshotting positions for historical P/L...")
        execute_sql(
            """
            WITH gone AS (
                DELETE FROM position_snapshots ps
                WHERE ps.snapshot_date = :session
                  AND NOT EXISTS (
                      SELECT 1 FROM positions p
                      WHERE p.account_id = ps.account_id AND p.symbol = ps.symbol AND p.quantity > 0
                  )
            )
            INSERT INTO position_snapshots
                (account_id, symbol, snapshot_date, quantity, average_buy_price,
                 current_price, equity, total_portfolio_value)
            SELECT
                p.account_id,
                p.symbol,
                :session,
                p.quantity,
                p.average_buy_price,
                COALESCE(p.current_price, p.price),
                p.equity,
                (SELECT COALESCE(SUM(equity), 0)
                 FROM positions
                 WHERE account_id IN (
                     SELECT id FROM accounts
                     WHERE COALESCE(connection_status, 'connected') != 'deleted'
                 ))
            FROM positions p
            JOIN accounts a ON a.id = p.account_id
                AND COALESCE(a.connection_status, 'connected') != 'deleted'
            WHERE p.quantity > 0
            ON CONFLICT (account_id, symbol, snapshot_date) DO UPDATE SET
                quantity = EXCLUDED.quantity,
                average_buy_price = EXCLUDED.average_buy_price,
                current_price = EXCLUDED.current_price,
                equity = EXCLUDED.equity,
                total_portfolio_value = EXCLUDED.total_portfolio_value,
                created_at = NOW()
            """,
            {"session": session},
            fetch_results=False,
        )
        logger.info("Position snapshot complete for the %s session", session)
        return True
    except Exception as e:
        logger.error(f"Position snapshot failed: {e}")
        return False


def run_script(
    script_path: str,
    args: list[str] = None,
    timeout: int = 600,
    output: list[str] | None = None,
) -> bool:
    """Run a Python script with optional arguments.

    Args:
        script_path: Relative path from project root
        args: Optional list of command-line arguments
        timeout: Maximum execution time in seconds
        output: Optional list; if given, the script's full stdout is appended to it

    Returns:
        True if script succeeded, False otherwise
    """
    full_path = PROJECT_ROOT / script_path
    if not full_path.exists():
        logger.warning(f"Script not found: {full_path}")
        return False

    cmd = [sys.executable, str(full_path)]
    if args:
        cmd.extend(args)

    logger.info(f"Running: {' '.join(cmd)}")
    try:
        result = subprocess.run(
            cmd,
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

        if output is not None:
            output.append(result.stdout or "")

        if result.returncode == 0:
            logger.info(f"✅ {script_path} completed successfully")
            if result.stdout:
                logger.debug(result.stdout[-1000:])  # Last 1000 chars
            return True
        else:
            logger.error(f"❌ {script_path} failed with code {result.returncode}")
            if result.stderr:
                logger.error(result.stderr[-1000:])
            return False

    except subprocess.TimeoutExpired:
        logger.error(f"⏰ {script_path} timed out after {timeout}s")
        return False
    except Exception as e:
        logger.error(f"💥 Error running {script_path}: {e}")
        return False


def _price_health_problems(raw: str) -> bool:
    """Log price_health's JSON; True (and a WARNING) if it reports any problem."""
    raw = raw.strip()
    if not raw:
        return False
    logger.info("Price health report: %s", raw)
    try:
        report = json.loads(raw)
    except ValueError:
        logger.warning("⚠️ Price health output was not valid JSON")
        return False
    problems = {k: v for k, v in report.items() if v} if isinstance(report, dict) else {}
    if problems:
        logger.warning("⚠️ Price health found problems: %s", json.dumps(problems))
    return bool(problems)


# (table, column holding its newest write, max age in days, label). 5 days for prices covers
# a long weekend: Wednesday's bar before Thanksgiving is the newest on Monday morning.
FRESHNESS_CHECKS = (
    ("stock_profile_current", "updated_at", 2, "stock profiles"),
    ("ohlcv_daily", "date", 5, "OHLCV prices"),
    ("positions", "sync_timestamp", 2, "positions"),
)


def check_freshness(today: date) -> list[str]:
    """One message per expected-populated table that is empty or not written lately.

    Checking for an empty table alone let stock_profile_current sit unchanged from 7/22
    to 11/13 with no alarm.
    """
    from src.db import execute_sql

    problems = []
    for table, column, max_age, label in FRESHNESS_CHECKS:
        try:
            rows = execute_sql(f"SELECT MAX({column}) FROM {table}", fetch_results=True)
        except Exception as e:
            problems.append(f"{table} ({label}) could not be checked: {e}")
            continue
        latest = rows[0][0] if rows else None
        if latest is None:
            problems.append(f"{table} ({label}) is EMPTY")
            continue
        if isinstance(latest, datetime):
            latest = latest.date()
        if not isinstance(latest, date):
            continue
        age = (today - latest).days
        if age > max_age:
            problems.append(f"{table} ({label}) last written {latest.isoformat()}, {age} days ago")
    return problems


def log_stale_held_symbols(today: date) -> int | None:
    """Log how many currently held symbols have no recent OHLCV bar. Log only, never raises.

    The table-wide check passes while one stale ticker sits in an otherwise fresh table.
    """
    try:
        from src.db import execute_sql

        cutoff = today - timedelta(days=5)  # same age limit as the ohlcv_daily check
        rows = execute_sql(
            """
            SELECT COUNT(*), ARRAY_AGG(h.symbol ORDER BY h.symbol)
            FROM (SELECT DISTINCT symbol FROM positions WHERE quantity > 0) h
            LEFT JOIN LATERAL (
                SELECT MAX(o.date) AS d FROM ohlcv_daily o WHERE o.symbol = h.symbol
            ) m ON TRUE
            WHERE m.d IS NULL OR m.d < :cutoff
            """,
            {"cutoff": cutoff},
            fetch_results=True,
        )
        count = int(rows[0][0]) if rows else 0
        if count:
            symbols = list(rows[0][1] or [])
            logger.warning(
                "DATA FRESHNESS: %d held symbol(s) have no OHLCV bar since %s: %s",
                count, cutoff.isoformat(), ", ".join(symbols[:30]),
            )
        return count
    except Exception as e:
        logger.warning("Stale held-symbol check failed: %s", e)
        return None


def _log_split_check(raw: str) -> bool:
    """Log the last "SPLIT CHECK:" line of backfill_yahoo_ohlcv.py; True (and a WARNING) if any
    symbol failed or had no data, or the line is missing."""
    line = next((s for s in reversed(raw.splitlines()) if s.startswith("SPLIT CHECK:")), None)
    if line is None:
        logger.warning("⚠️ Yahoo gap-fill ended without its SPLIT CHECK line")
        return True
    counts = [int(n) for n in re.findall(r"(?:no data|failed) (\d+)", line)]
    if sum(counts):
        logger.warning("⚠️ %s", line)
        return True
    logger.info(line)
    return False


def main():
    """Run the nightly pipeline."""
    start_time = datetime.now()
    logger.info("=" * 60)
    logger.info(f"🌙 Nightly Pipeline Started at {start_time.isoformat()}")
    logger.info("=" * 60)

    results = {}

    # Step 0: SnapTrade Sync (accounts, positions, orders, balances)
    logger.info("\n💼 Step 0: SnapTrade Sync")
    results["snaptrade"] = run_snaptrade_sync(timeout=600)  # 10 min

    # Step 0b: Snapshot positions for historical P/L
    logger.info("\n📸 Step 0b: Position Snapshots")
    results["position_snapshots"] = snapshot_positions()

    # Step 1: OHLCV Backfill (Databento → Supabase)
    logger.info("\n📊 Step 1: OHLCV Backfill")
    try:
        results["ohlcv"] = run_script(
            "scripts/backfill_ohlcv.py",
            args=["--daily"],
            timeout=900,  # 15 min
        )
    except Exception as e:
        logger.error(f"OHLCV backfill exception: {e}")
        results["ohlcv"] = False

    # Step 1b: Backfill new symbols (auto-detect symbols with no OHLCV data)
    logger.info("\n📊 Step 1b: New Symbol OHLCV Backfill")
    try:
        results["new_symbols"] = run_script(
            "scripts/backfill_ohlcv.py",
            args=["--new-symbols"],
            timeout=600,  # 10 min
        )
    except Exception as e:
        logger.warning(f"New symbol backfill exception (non-critical): {e}")
        results["new_symbols"] = False

    # Step 1b-2: Yahoo gap-fill (non-critical; Databento stays canonical)
    logger.info("\n📊 Step 1b-2: Yahoo Gap-Fill")
    try:
        yahoo_output: list[str] = []
        results["yahoo_gapfill"] = run_script(
            "scripts/backfill_yahoo_ohlcv.py",
            args=["--all-traded", "--recent-days", "10", "--apply"],
            timeout=600,  # one Yahoo split check per traded, held or sharply moved symbol
            output=yahoo_output,
        )
        _log_split_check("".join(yahoo_output))
    except Exception as e:
        logger.warning(f"Yahoo gap-fill exception (non-critical): {e}")
        results["yahoo_gapfill"] = False

    # Step 1b-3: Price health report (non-critical; logs findings)
    logger.info("\n🩺 Step 1b-3: Price Health")
    try:
        health_output: list[str] = []
        results["price_health"] = run_script(
            "scripts/check_price_health.py",
            args=["--days", "10"],
            timeout=120,
            output=health_output,
        )
        _price_health_problems("".join(health_output))
    except Exception as e:
        logger.warning(f"Price health exception (non-critical): {e}")
        results["price_health"] = False

    # Step 1b-4: Recover prices for NaN-priced orders (non-critical)
    logger.info("\n🧾 Step 1b-4: Order Price Recovery")
    try:
        results["recover_prices"] = run_script(
            "scripts/recover_order_prices.py",
            args=["--apply"],
            timeout=120,
        )
    except Exception as e:
        logger.warning(f"Order price recovery exception (non-critical): {e}")
        results["recover_prices"] = False

    # Step 1c: Discord Incremental Ingestion (catch up on missed messages)
    logger.info("\n💬 Step 1c: Discord Incremental Ingestion")
    try:
        results["discord_ingest"] = run_script(
            "scripts/ingest_discord.py",
            args=["--max-pages", "50"],
            timeout=600,  # 10 min
        )
    except Exception as e:
        logger.warning(f"Discord ingestion exception: {e}")
        results["discord_ingest"] = False

    # Step 2: NLP Batch Processing
    logger.info("\n🧠 Step 2: NLP Batch Processing")
    results["nlp"] = run_script(
        "scripts/nlp/batch_backfill.py",
        args=["--limit", "500"],
        timeout=1200,  # 20 min
    )

    # Step 2b: Trade stories (after NLP so new ideas are included; non-critical)
    logger.info("\n📖 Step 2b: Trade Story Refresh")
    try:
        results["trade_stories"] = run_script(
            "scripts/refresh_trade_stories.py",
            args=["--apply"],
            timeout=300,
        )
    except Exception as e:
        logger.warning(f"Trade story refresh exception (non-critical): {e}")
        results["trade_stories"] = False

    # Step 3: Stock Profile Refresh (if script exists)
    logger.info("\n📈 Step 3: Stock Profile Refresh")
    if (PROJECT_ROOT / "scripts/daily_stock_refresh.py").exists():
        try:
            results["stock_refresh"] = run_script(
                "scripts/daily_stock_refresh.py",
                timeout=STOCK_REFRESH_TIMEOUT,  # 10 min default (configurable)
            )
        except Exception as e:
            logger.warning(f"Stock refresh exception (non-critical): {e}")
            results["stock_refresh"] = False
    else:
        logger.info("Skipping stock refresh (script not found)")
        results["stock_refresh"] = None

    # Summary
    end_time = datetime.now()
    duration = (end_time - start_time).total_seconds()

    logger.info("\n" + "=" * 60)
    logger.info(f"🏁 Nightly Pipeline Completed in {duration:.1f}s")
    logger.info("=" * 60)

    for task, success in results.items():
        if success is None:
            status = "⏭️ Skipped"
        elif success:
            status = "✅ Success"
        else:
            status = "❌ Failed"
        logger.info(f"  {task}: {status}")

    # Exit with error if any critical task failed
    # NLP is always critical
    critical_failures = [
        results.get("nlp") is False,
    ]

    # Databento OHLCV is critical only if REQUIRE_DATABENTO=1 (default)
    if REQUIRE_DATABENTO and results.get("ohlcv") is False:
        logger.error("Databento OHLCV failed and REQUIRE_DATABENTO=1 - aborting")
        critical_failures.append(True)
    elif results.get("ohlcv") is False:
        logger.warning("⚠️ Databento OHLCV failed (REQUIRE_DATABENTO=0, continuing)")

    # SnapTrade is critical only if REQUIRE_SNAPTRADE=1
    if REQUIRE_SNAPTRADE and results.get("snaptrade") is False:
        logger.error("SnapTrade sync failed and REQUIRE_SNAPTRADE=1 - aborting")
        critical_failures.append(True)
    elif results.get("snaptrade") is False:
        logger.warning("⚠️ SnapTrade sync failed (REQUIRE_SNAPTRADE=0, continuing)")

    # Stock refresh failure is non-critical (logs warning only)
    if results.get("stock_refresh") is False:
        logger.warning("⚠️ Stock refresh failed (non-critical)")

    # Data-freshness guard: make silent decay LOUD. Several steps are "non-critical" and
    # only log a swallowed warning on failure.
    try:
        for problem in check_freshness(datetime.now().date()):
            logger.error("🚨 DATA FRESHNESS: %s; investigate that pipeline step.", problem)
        log_stale_held_symbols(datetime.now().date())
    except Exception as _e:  # never let the guard itself break the pipeline
        logger.warning("Freshness check failed: %s", _e)

    # Discord ingestion failure is non-critical by default
    if REQUIRE_DISCORD_INGEST and results.get("discord_ingest") is False:
        logger.error("Discord ingestion failed and REQUIRE_DISCORD_INGEST=1 - aborting")
        critical_failures.append(True)
    elif results.get("discord_ingest") is False:
        logger.warning("⚠️ Discord ingestion failed (REQUIRE_DISCORD_INGEST=0, continuing)")

    # New symbol backfill failure is non-critical
    if results.get("new_symbols") is False:
        logger.warning("⚠️ New symbol OHLCV backfill failed (non-critical)")

    # Price repair and trade-story steps are non-critical
    for _step in ("yahoo_gapfill", "price_health", "recover_prices", "trade_stories"):
        if results.get(_step) is False:
            logger.warning("⚠️ %s failed (non-critical)", _step)

    # Position snapshot failure is non-critical
    if results.get("position_snapshots") is False:
        logger.warning("⚠️ Position snapshots failed (non-critical)")

    if any(critical_failures):
        logger.error("Pipeline completed with critical failures")
        sys.exit(1)

    logger.info("Pipeline completed successfully")
    sys.exit(0)


if __name__ == "__main__":
    main()
