"""Analysis orchestrator — data assembly, caching, and agent dispatch.

Coordinates the multi-agent analysis pipeline:
1. Check cache -> return if fresh
2. Assemble AnalysisInput from multiple data sources
3. Run 5 agents in parallel via asyncio.gather
4. Run consensus aggregator
5. Cache and return result

Stale-while-revalidate: if cache exists but expired, return stale immediately
and trigger background refresh via asyncio.create_task().
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

from src.analysis import technical, fundamental, valuation, sentiment, risk
from src.analysis.consensus import run as consensus_run
from src.analysis.models import (
    AnalysisInput,
    AnalystSignal,
    IdeaData,
    NewsItem,
    OHLCVBar,
    PortfolioRiskReport,
    PositionData,
)
from src.analysis.risk import MIN_BARS as RISK_MIN_BARS
from src.analysis.risk import compute_portfolio_risk
from src.analysis.sentiment_score import parse_confidence
from src.sql_clauses import guest_human_message_clause, sentiment_source_clause
from src.db import execute_sql

logger = logging.getLogger(__name__)

# TTL configuration
EQUITY_TTL_HOURS = 4
CRYPTO_TTL_HOURS = 1
PORTFOLIO_RISK_TTL_HOURS = 2


def _assemble_ideas(idea_rows) -> list[IdeaData]:
    """Build IdeaData objects from idea query rows (carrying stable author_id)."""
    ideas: list[IdeaData] = []
    for row in idea_rows:
        m = row._mapping if hasattr(row, "_mapping") else row
        ideas.append(
            IdeaData(
                direction=m.get("direction", "neutral") or "neutral",
                confidence=parse_confidence(m.get("confidence")),
                labels=m.get("labels", []) or [],
                idea_text=m.get("idea_text", "") or "",
                created_at=str(m.get("created_at", "")),
                author=m.get("author", "") or "",
                author_id=str(m.get("author_id") or ""),
                message_id=str(m.get("message_id") or ""),
            )
        )
    return ideas


def _load_adjusted_ohlcv(symbol: str):
    """About 400 days of daily bars on today's share basis (`ohlcv_daily` is raw): prices are
    multiplied by the split factor and volume divided by it, so a 10-for-1 split is not a -90%
    day. Rows without a positive close are dropped. Returns an empty DataFrame for no data."""
    from datetime import date

    from src.price_service import get_ohlcv
    from src.trade_story.prices import adjust_factor, load_splits_by_symbol

    df = get_ohlcv(symbol, date.today() - timedelta(days=400), date.today())
    if df is None or df.empty:
        return df
    df = df[df["Close"] > 0]
    splits = load_splits_by_symbol([symbol.upper()]).get(symbol.upper(), [])
    if splits and not df.empty:
        factor = [adjust_factor(splits, d.date()) for d in df.index]
        df = df.copy()
        for col in ("Open", "High", "Low", "Close"):
            df[col] = df[col] * factor
        df["Volume"] = df["Volume"] / factor
    return df


def _is_crypto(ticker: str) -> bool:
    """Check if ticker is a cryptocurrency."""
    try:
        from src.market_data_service import _CRYPTO_SYMBOLS

        return ticker.upper() in _CRYPTO_SYMBOLS
    except ImportError:
        return False


def _check_cache(
    ticker: str,
    analysis_type: str = "full",
    bucket: str | None = None,
) -> dict | None:
    """Check stock_analysis_cache for fresh result.

    Returns dict with keys ``result`` (parsed) and ``is_fresh`` (bool),
    or *None* if no cache row exists for (ticker, analysis_type, bucket).
    Bucket defaults to 'all' to match the cache row that get_stock_analysis
    writes when no filter is active.
    """
    cache_bucket = bucket if bucket else "all"
    rows = execute_sql(
        """
        SELECT result, agent_signals, expires_at
        FROM stock_analysis_cache
        WHERE ticker = :ticker
          AND analysis_type = :analysis_type
          AND bucket = :bucket
        ORDER BY computed_at DESC
        LIMIT 1
        """,
        params={
            "ticker": ticker.upper(),
            "analysis_type": analysis_type,
            "bucket": cache_bucket,
        },
        fetch_results=True,
    )
    if not rows:
        return None

    row = rows[0]
    mapping = row._mapping if hasattr(row, "_mapping") else row
    result = mapping["result"]
    expires_at = mapping["expires_at"]

    # Ensure timezone-aware comparison
    now = datetime.now(tz=timezone.utc)
    if hasattr(expires_at, "tzinfo") and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    is_fresh = now < expires_at

    if isinstance(result, str):
        result = json.loads(result)

    return {"result": result, "is_fresh": is_fresh}


def _assemble_input(
    ticker: str,
    bucket: str | None = None,
) -> tuple[AnalysisInput, list[str]]:
    """Assemble AnalysisInput from multiple data sources.

    Stock-wide data (OHLCV, fundamentals, news, ideas) ignores bucket.
    Bucket-scoped data (current position, portfolio value) filters by the
    accounts.bucket column when a bucket is provided — so e.g. running
    analysis on AAPL under bucket=day sees only the position you hold in
    day-trading accounts, not your long-term holdings.

    Returns ``(AnalysisInput, data_sources_list)``.
    """
    data_sources: list[str] = []
    ohlcv_bars: list[OHLCVBar] = []
    fundamentals_data: dict | None = None
    position_data: PositionData | None = None
    ideas_list: list[IdeaData] = []
    news_list: list[NewsItem] = []
    portfolio_value = 0.0

    ticker_upper = ticker.upper()

    # 1. OHLCV data
    # get_ohlcv REQUIRES (ticker, start, end) and returns a DataFrame with
    # capitalized OHLCV columns and the trade date as a DatetimeIndex. The old
    # code called get_ohlcv(ticker) with no dates (-> TypeError, swallowed) and
    # read lowercase columns, so EVERY analysis got zero bars and technical /
    # risk always reported "insufficient OHLCV data". ~400 calendar days gives
    # enough trading bars for a 200-day SMA and the other indicators.
    if not _is_crypto(ticker_upper):
        try:
            df = _load_adjusted_ohlcv(ticker_upper)
            if df is not None and not df.empty:
                for idx, row in df.iterrows():
                    ohlcv_bars.append(
                        OHLCVBar(
                            date=idx.date().isoformat(),
                            open=float(row["Open"]),
                            high=float(row["High"]),
                            low=float(row["Low"]),
                            close=float(row["Close"]),
                            volume=float(row["Volume"]),
                        )
                    )
                data_sources.append(f"Databento OHLCV ({len(ohlcv_bars)} days)")
        except Exception:
            logger.warning("Failed to fetch OHLCV for %s", ticker_upper, exc_info=True)

    # 2. Fundamentals (a coin has none, and its ticker can be an unrelated company's)
    try:
        from src.openbb_service import get_fundamentals

        fundamentals_data = None if _is_crypto(ticker_upper) else get_fundamentals(ticker_upper)
        if fundamentals_data:
            data_sources.append("OpenBB/FMP fundamentals")
    except Exception:
        logger.warning("Failed to fetch fundamentals for %s", ticker_upper, exc_info=True)

    # 3. News
    try:
        from src.openbb_service import get_company_news

        raw_news = get_company_news(ticker_upper, limit=20)
        for item in raw_news:
            news_list.append(
                NewsItem(
                    title=item.get("title", ""),
                    date=item.get("date", ""),
                    text=item.get("text", ""),
                    source=item.get("source", ""),
                    sentiment_score=item.get("sentiment_score"),
                )
            )
        if news_list:
            data_sources.append(f"OpenBB/FMP news ({len(news_list)} articles)")
    except Exception:
        logger.warning("Failed to fetch news for %s", ticker_upper, exc_info=True)

    # 4. Discord parsed ideas (primary_symbol + join — discord_parsed_ideas has
    #    no ticker/created_at/author columns; author/created_at live on
    #    discord_messages, matching the working chat.py query).
    try:
        # Same filters as the gauge (/sentiment/summary): no bots, commands, noise or
        # market-sims. Bot posts are never trading ideas, for any role.
        idea_rows = execute_sql(
            f"""
            SELECT dpi.message_id AS message_id, dpi.direction, dpi.confidence, dpi.labels, dpi.idea_text,
                   dm."timestamp"::timestamptz AS created_at, dm.author, dm.author_id
            FROM discord_parsed_ideas dpi
            LEFT JOIN discord_messages dm ON dpi.message_id::text = dm.message_id
            WHERE UPPER(dpi.primary_symbol) = :ticker
              AND dm."timestamp"::timestamptz > NOW() - INTERVAL '30 days'
              AND {sentiment_source_clause("dm", "dpi")}
              AND {guest_human_message_clause("dm")}
            ORDER BY dm."timestamp"::timestamptz DESC
            LIMIT 50
            """,
            params={"ticker": ticker_upper},
            fetch_results=True,
        )
        ideas_list = _assemble_ideas(idea_rows)
        if ideas_list:
            data_sources.append(f"Discord NLP ({len(ideas_list)} ideas)")
    except Exception:
        logger.warning("Failed to fetch ideas for %s", ticker_upper, exc_info=True)

    # 5. Position data — aggregated across (bucket-scoped) accounts. The
    #    previous LIMIT 1 was picking an arbitrary single row when a stock
    #    was held in multiple accounts; the aggregation is correct.
    try:
        bucket_clause = ""
        pos_params: dict[str, str] = {"ticker": ticker_upper}
        if bucket:
            bucket_clause = " AND acc.bucket = :bucket"
            pos_params["bucket"] = bucket
        pos_rows = execute_sql(
            f"""
            SELECT
                SUM(p.quantity)                                            AS quantity,
                CASE WHEN SUM(p.quantity) > 0
                    THEN SUM(p.quantity * p.average_buy_price) / SUM(p.quantity)
                    ELSE 0
                END                                                         AS avg_cost,
                AVG(COALESCE(p.current_price, p.price))                     AS current_price,
                SUM(p.quantity * COALESCE(p.current_price, p.price))        AS market_value
            FROM positions p
            LEFT JOIN accounts acc ON acc.id = p.account_id
            WHERE UPPER(p.symbol) = :ticker
              AND p.quantity > 0
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {bucket_clause}
            """,
            params=pos_params,
            fetch_results=True,
        )
        if pos_rows:
            m = pos_rows[0]._mapping if hasattr(pos_rows[0], "_mapping") else pos_rows[0]
            qty = float(m.get("quantity") or 0)
            if qty > 0:
                avg_cost = float(m.get("avg_cost") or 0)
                current_price = float(m.get("current_price") or 0)
                market_value = float(m.get("market_value") or 0)
                cost_basis = qty * avg_cost
                unrealized_pnl = market_value - cost_basis
                unrealized_pnl_pct = (
                    (unrealized_pnl / cost_basis * 100) if cost_basis > 0 else 0.0
                )
                position_data = PositionData(
                    quantity=qty,
                    avg_cost=avg_cost,
                    current_price=current_price,
                    market_value=market_value,
                    unrealized_pnl=unrealized_pnl,
                    unrealized_pnl_pct=unrealized_pnl_pct,
                )
                data_sources.append("Portfolio positions")
    except Exception:
        logger.warning("Failed to fetch position for %s", ticker_upper, exc_info=True)

    # 6. Portfolio value — bucket-scoped when a filter is active so the
    #    risk agent's position-sizing math compares this ticker to the
    #    correct denominator (e.g., 50% concentration in day-bucket is
    #    very different from 50% of total net worth).
    try:
        # Portfolio value = positions equity (account_balances has no
        # total_value column — only cash/buying_power). Bucket-scoped via
        # the accounts join when a filter is active.
        bucket_clause = " AND acc.bucket = :bucket " if bucket else ""
        params = {"bucket": bucket} if bucket else None
        bal_rows = execute_sql(
            f"""
            SELECT COALESCE(SUM(p.quantity * COALESCE(p.current_price, p.price)), 0) AS total
            FROM positions p
            LEFT JOIN accounts acc ON acc.id = p.account_id
            WHERE p.quantity > 0
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {bucket_clause}
            """,
            params=params,
            fetch_results=True,
        )
        if bal_rows:
            m = bal_rows[0]._mapping if hasattr(bal_rows[0], "_mapping") else bal_rows[0]
            portfolio_value = float(m.get("total", 0) or 0)
    except Exception:
        logger.warning("Failed to fetch portfolio value", exc_info=True)

    analysis_input = AnalysisInput(
        ticker=ticker_upper,
        ohlcv=ohlcv_bars,
        fundamentals=fundamentals_data,
        position=position_data,
        ideas=ideas_list,
        news=news_list,
        portfolio_value=portfolio_value,
    )

    return analysis_input, data_sources


async def _run_agents(
    input_data: AnalysisInput,
    agents: list[str] | None = None,
) -> list[AnalystSignal]:
    """Run analysis agents in parallel.  Returns list of AnalystSignal.

    Each agent is wrapped in try/except -- if one fails, it returns a
    neutral signal with error info in reasoning.
    """
    agent_map = {
        "technical": technical.run,
        "fundamental": fundamental.run,
        "valuation": valuation.run,
        "sentiment": sentiment.run,
        "risk": risk.run,
    }

    if agents:
        agent_map = {k: v for k, v in agent_map.items() if k in agents}

    async def safe_run(name: str, fn):
        try:
            return await fn(input_data)
        except Exception:
            logger.warning("Agent %s failed for %s", name, input_data.ticker, exc_info=True)
            return AnalystSignal(
                agent_id=name,
                signal="neutral",
                confidence=0.0,
                reasoning=f"Agent {name} encountered an error",
                metrics={"error": True},
            )

    tasks = [safe_run(name, fn) for name, fn in agent_map.items()]
    results = await asyncio.gather(*tasks)
    return list(results)


async def _run_consensus(
    ticker: str,
    signals: list[AnalystSignal],
    data_sources: list[str],
) -> dict:
    """Run consensus aggregator and return serialized report."""
    report = await consensus_run(ticker, signals, data_sources)
    return report.model_dump(mode="json")


def _cache_result(
    ticker: str,
    analysis_type: str,
    result: dict,
    agent_signals: list[dict],
    model_used: str,
    data_sources: list[str],
    bucket: str | None = None,
) -> None:
    """Upsert result into stock_analysis_cache.

    Cache key is (ticker, analysis_type, bucket). Bucket defaults to 'all'
    for portfolio-wide analyses so toggling the bucket switcher doesn't
    blow away the unfiltered cache entry.
    """
    ttl_hours = CRYPTO_TTL_HOURS if _is_crypto(ticker) else EQUITY_TTL_HOURS
    expires_at = datetime.now(tz=timezone.utc) + timedelta(hours=ttl_hours)
    cache_bucket = bucket if bucket else "all"

    execute_sql(
        """
        INSERT INTO stock_analysis_cache
            (ticker, analysis_type, bucket, result, agent_signals,
             model_used, data_sources, computed_at, expires_at)
        VALUES
            (:ticker, :analysis_type, :bucket, :result, :agent_signals,
             :model_used, :data_sources, NOW(), :expires_at)
        ON CONFLICT (ticker, analysis_type, bucket) DO UPDATE SET
            result = EXCLUDED.result,
            agent_signals = EXCLUDED.agent_signals,
            model_used = EXCLUDED.model_used,
            data_sources = EXCLUDED.data_sources,
            computed_at = NOW(),
            expires_at = EXCLUDED.expires_at
        """,
        params={
            "ticker": ticker.upper(),
            "analysis_type": analysis_type,
            "bucket": cache_bucket,
            "result": json.dumps(result),
            "agent_signals": json.dumps(agent_signals),
            "model_used": model_used,
            "data_sources": data_sources,
            "expires_at": expires_at,
        },
    )


async def get_stock_analysis(
    ticker: str,
    refresh: bool = False,
    agents: list[str] | None = None,
    bucket: str | None = None,
    allow_compute: bool = True,
) -> dict | None:
    """Main entry point for stock analysis.

    1. Check cache (unless refresh=True)
    2. If fresh cache -> return cached result
    3. If stale cache -> return stale, trigger background refresh
    4. If no cache -> run full pipeline

    Args:
        ticker: Stock ticker symbol
        refresh: Force fresh analysis bypassing cache
        agents: Optional list of specific agents to run
        bucket: Strategy bucket filter (long_term/swing/day/retirement/other).
            Scopes the position context and portfolio value fed to the
            risk agent. None = portfolio-wide (cached under 'all').
        allow_compute: False for non-owners. Only the saved row for exactly
            this (ticker, agents, bucket) is read: a missing row returns None,
            a stale row is returned as is, and nothing is computed, scheduled
            or refreshed (``refresh`` is ignored).
    """
    analysis_type = "full" if not agents else ",".join(sorted(agents))

    # _check_cache is a blocking SQL read: keep it off the event loop.
    if not allow_compute:
        cached = await asyncio.to_thread(_check_cache, ticker, analysis_type, bucket=bucket)
        return cached["result"] if cached else None

    if not refresh:
        cached = await asyncio.to_thread(_check_cache, ticker, analysis_type, bucket=bucket)
        if cached:
            if cached["is_fresh"]:
                return cached["result"]
            # Stale-while-revalidate: return stale, trigger background refresh
            asyncio.create_task(
                _refresh_analysis(ticker, analysis_type, agents, bucket=bucket)
            )
            return cached["result"]

    return await _compute_analysis(ticker, analysis_type, agents, bucket=bucket)


async def _refresh_analysis(
    ticker: str,
    analysis_type: str,
    agents: list[str] | None,
    bucket: str | None = None,
) -> None:
    """Background refresh task for stale-while-revalidate."""
    try:
        await _compute_analysis(ticker, analysis_type, agents, bucket=bucket)
    except Exception:
        logger.warning("Background refresh failed for %s", ticker, exc_info=True)


async def _compute_analysis(
    ticker: str,
    analysis_type: str,
    agents: list[str] | None,
    bucket: str | None = None,
) -> dict:
    """Run the full analysis pipeline."""
    # Assemble input (position/portfolio_value scoped to bucket if provided)
    input_data, data_sources = await asyncio.to_thread(_assemble_input, ticker, bucket=bucket)

    # Run agents
    signals = await _run_agents(input_data, agents)

    # Run consensus
    result = await _run_consensus(ticker, signals, data_sources)

    # Cache (keyed by ticker + analysis_type + bucket)
    agent_signal_dicts = [s.model_dump(mode="json") for s in signals]
    await asyncio.to_thread(
        _cache_result,
        ticker=ticker,
        analysis_type=analysis_type,
        result=result,
        agent_signals=agent_signal_dicts,
        model_used=result.get("model_used", "unknown"),
        data_sources=data_sources,
        bucket=bucket,
    )

    return result


async def get_portfolio_risk(
    refresh: bool = False,
    bucket: str | None = None,
    allow_compute: bool = True,
) -> dict | None:
    """Async entry point: runs the blocking `_get_portfolio_risk_sync` off the event loop."""
    return await asyncio.to_thread(_get_portfolio_risk_sync, refresh, bucket, allow_compute)


def _get_portfolio_risk_sync(
    refresh: bool = False,
    bucket: str | None = None,
    allow_compute: bool = True,
) -> dict | None:
    """Compute portfolio-wide risk metrics.

    Fetches positions, gets OHLCV for top 15 holdings by market value,
    then runs portfolio risk analysis. When ``bucket`` is provided, the
    computation is scoped to accounts in that bucket (long_term, swing,
    day, retirement, other). Result is cached per bucket — passing None
    or 'all' caches under bucket='all' for the portfolio-wide view.

    With ``allow_compute=False`` (non-owners) only the saved row is read: fresh
    or stale it is returned as is, a missing row returns None, and nothing is
    computed (``refresh`` is ignored).
    """
    # Cache key uses 'all' to represent the unfiltered (portfolio-wide) entry.
    cache_bucket = bucket if bucket else "all"

    # Check cache
    if not refresh or not allow_compute:
        rows = execute_sql(
            """
            SELECT result, expires_at
            FROM portfolio_risk_cache
            WHERE portfolio_id = 'default' AND bucket = :bucket
            LIMIT 1
            """,
            params={"bucket": cache_bucket},
            fetch_results=True,
        )
        if rows:
            m = rows[0]._mapping if hasattr(rows[0], "_mapping") else rows[0]
            expires_at = m["expires_at"]
            now = datetime.now(tz=timezone.utc)
            if hasattr(expires_at, "tzinfo") and expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if now < expires_at or not allow_compute:
                result = m["result"]
                if isinstance(result, str):
                    result = json.loads(result)
                return result
        if not allow_compute:
            return None

    # Fetch the top 15 symbols by market value, one row per symbol: a stock held in two
    # accounts is one holding. `positions` has no market_value column. Filter to:
    # - non-zero quantity
    # - accounts not flagged as deleted (orphaned re-links)
    # - the requested bucket (if any)
    pos_sql = """
        SELECT p.symbol, SUM(p.quantity * COALESCE(p.current_price, p.price)) AS market_value
        FROM positions p
        WHERE p.quantity > 0
          AND NOT EXISTS (
              SELECT 1 FROM accounts a
              WHERE a.id = p.account_id
                AND a.connection_status = 'deleted'
          )
    """
    pos_params: dict[str, str] = {}
    if bucket:
        pos_sql += (
            " AND EXISTS ("
            "   SELECT 1 FROM accounts ab"
            "   WHERE ab.id = p.account_id AND ab.bucket = :bucket"
            " )"
        )
        pos_params["bucket"] = bucket
    pos_sql += " GROUP BY p.symbol ORDER BY market_value DESC NULLS LAST LIMIT 15"

    pos_rows = execute_sql(
        pos_sql,
        params=pos_params if pos_params else None,
        fetch_results=True,
    )

    if not pos_rows:
        empty_report = PortfolioRiskReport(
            var_95_1d=0.0,
            var_95_5d=0.0,
            concentration_hhi=0.0,
            diversification_ratio=0.0,
            correlation_matrix={},
            top_risk_contributors=[],
            sector_exposure={},
            computed_at=datetime.now(tz=timezone.utc),
            data_sources=[],
        )
        return empty_report.model_dump(mode="json")

    # Collect OHLCV returns and weights
    returns_data: dict = {}  # symbol -> daily returns, indexed by date
    weights: dict[str, float] = {}
    sector_map: dict[str, str] = {}
    total_market_value = 0.0

    for row in pos_rows:
        m = row._mapping if hasattr(row, "_mapping") else row
        mv = float(m.get("market_value", 0) or 0)
        total_market_value += mv

    for row in pos_rows:
        m = row._mapping if hasattr(row, "_mapping") else row
        symbol = m["symbol"]
        mv = float(m.get("market_value", 0) or 0)
        weights[symbol] = mv / total_market_value if total_market_value > 0 else 0.0

        # Get OHLCV returns (same get_ohlcv signature/column fix as above).
        try:
            df = _load_adjusted_ohlcv(symbol)
            # A holding with a few weeks of bars would cut everyone's history to its own length.
            if df is not None and len(df) > RISK_MIN_BARS:
                returns_data[symbol] = df["Close"].pct_change().dropna()
        except Exception:
            logger.warning("Failed to fetch OHLCV for portfolio risk: %s", symbol, exc_info=True)

        # Get sector
        try:
            from src.market_data_service import get_company_info

            info = get_company_info(symbol)
            if info and "sector" in info:
                sector_map[symbol] = info["sector"]
            else:
                sector_map[symbol] = "Unknown"
        except Exception:
            sector_map[symbol] = "Unknown"

    # Only include tickers that have returns data
    valid_weights = {t: w for t, w in weights.items() if t in returns_data}

    # Get total portfolio value — scoped to the requested bucket when set.
    try:
        # Positions equity (account_balances has no total_value column).
        bucket_clause = " AND acc.bucket = :bucket " if bucket else ""
        params = {"bucket": bucket} if bucket else None
        bal_rows = execute_sql(
            f"""
            SELECT COALESCE(SUM(p.quantity * COALESCE(p.current_price, p.price)), 0) AS total
            FROM positions p
            LEFT JOIN accounts acc ON acc.id = p.account_id
            WHERE p.quantity > 0
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {bucket_clause}
            """,
            params=params,
            fetch_results=True,
        )
        if bal_rows:
            bm = bal_rows[0]._mapping if hasattr(bal_rows[0], "_mapping") else bal_rows[0]
            total_value = float(bm.get("total", 0) or 0) or total_market_value
        else:
            total_value = total_market_value
    except Exception:
        total_value = total_market_value

    report = compute_portfolio_risk(
        returns_data=returns_data,
        weights=valid_weights,
        sector_map=sector_map,
        total_value=total_value,
    )

    result = report.model_dump(mode="json")

    # Cache result, keyed by (portfolio_id, bucket).
    expires_at = datetime.now(tz=timezone.utc) + timedelta(hours=PORTFOLIO_RISK_TTL_HOURS)
    execute_sql(
        """
        INSERT INTO portfolio_risk_cache (portfolio_id, bucket, result, computed_at, expires_at)
        VALUES ('default', :bucket, :result, NOW(), :expires_at)
        ON CONFLICT (portfolio_id, bucket) DO UPDATE SET
            result = EXCLUDED.result,
            computed_at = NOW(),
            expires_at = EXCLUDED.expires_at
        """,
        params={
            "bucket": cache_bucket,
            "result": json.dumps(result),
            "expires_at": expires_at,
        },
    )

    return result
