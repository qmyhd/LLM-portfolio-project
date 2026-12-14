# LLM Portfolio Journal - Codebase Map

> **Last Updated:** December 14, 2026 (partial refresh: routes, tables, nightly steps, schema range)
> **Status:** Migrations 060-082 (082 = trade stories, not yet applied live), Supabase PostgreSQL.

## 1. Project Overview

The **LLM Portfolio Journal** is a data-driven application that integrates brokerage data (SnapTrade), market information (Databento OHLCV), fundamental data (OpenBB/FMP/SEC), and social sentiment (Discord, Twitter) for trading analytics. The NLP pipeline uses OpenAI structured outputs to parse Discord messages into structured trading ideas. A Next.js frontend connects through FastAPI REST endpoints.

## 2. Directory Structure & Purpose

### `src/` - Core Application Logic

| Module/Directory | Purpose | Key Files |
| :--- | :--- | :--- |
| **`src/` (Root)** | Core services and utilities | `db.py`, `config.py`, `price_service.py`, `databento_collector.py`, `market_data_service.py`, `openbb_service.py`, `discord_ingest.py`, `retry_utils.py` |
| **`src/bot/`** | Discord Bot infrastructure | `bot.py` (entry), `events.py` (handlers), `commands/` (modular commands) |
| **`src/bot/ui/`** | Bot UI design system | `embed_factory.py`, `pagination.py`, `portfolio_view.py`, `portfolio_chart.py`, `logo_helper.py`, `symbol_resolver.py` |
| **`src/bot/formatting/`** | Output formatting | `orders_view.py` (OCC option parsing, order display) |
| **`src/nlp/`** | NLP parsing pipeline | `openai_parser.py`, `schemas.py`, `preclean.py`, `soft_splitter.py` |
| **`src/etl/`** | ETL pipelines | `sec_13f_parser.py` (standalone 13F analysis) |

### `app/` - FastAPI REST API

| Module | Purpose | Prefix |
| :--- | :--- | :--- |
| **`app/main.py`** | App factory, lifespan, CORS, router mounting | `/` |
| **`app/auth.py`** | Bearer token auth (`API_SECRET_KEY`), `/auth/*` (Google + password sign-in, `/auth/me`) | `/auth` |
| **`app/access.py`** | Role policy per route (owner / guest / pending), attached to every router | — |
| **`app/privacy.py`** | What non-owners may not see; `redact` is the single removal point | — |
| **`app/routes/portfolio.py`** | Portfolio positions, sync, movers, sparklines | `/portfolio` |
| **`app/routes/orders.py`** | Order history with filters, notify | `/orders` |
| **`app/routes/stocks.py`** | Stock profile, ideas, OHLCV chart data | `/stocks` |
| **`app/routes/openbb.py`** | Transcripts, fundamentals, filings, news | `/stocks` |
| **`app/routes/chat.py`** | AI stock chat (OpenAI) | `/stocks` |
| **`app/routes/search.py`** | Symbol search (DB → yfinance → OpenBB SEC) | `/search` |
| **`app/routes/watchlist.py`** | Watchlist prices, ticker validation | `/watchlist` |
| **`app/routes/ideas.py`** | Ideas CRUD, AI refine, context | `/ideas` |
| **`app/routes/activities.py`** | SnapTrade activity history | `/activities` |
| **`app/routes/connections.py`** | SnapTrade connection status, portal URL | `/connections` |
| **`app/routes/sentiment.py`** | Sentiment summary, messages | `/sentiment` |
| **`app/routes/trades.py`** | Unified trade feed (activities + orders, enriched) | `/trades` |
| **`app/routes/analysis.py`** | Multi-agent stock analysis, portfolio risk | `/analysis` |
| **`app/routes/webhook.py`** | SnapTrade webhook (HMAC verified) | `/webhook` |
| **`app/routes/users.py`** | Owner-only user approval and password accounts | `/users` |
| **`app/routes/trade_story.py`** | Trade story chart payload | `/stocks/{t}/story` |
| **`app/routes/trade_review.py`** | Owner trade reviews, call edits, min-trade setting | `/trade-reviews`, `/trade-calls`, `/owner-settings` |
| **`app/routes/profiles.py`, `people.py`, `credibility.py`, `videos.py`** | Thesis profiles, source credibility, video quotes | root-mounted |
| **`app/routes/debug.py`** | Symbol trace (opt-in via `DEBUG_ENDPOINTS=1`) | `/debug` |

### `scripts/` - Operational Utilities

| Script | Purpose | Status |
| :--- | :--- | :--- |
| **`nightly_pipeline.py`** | Orchestrates: SnapTrade sync → snapshots → Databento OHLCV → Yahoo gap-fill → price health → order price recovery → Discord ingest → NLP batch → trade stories → stock profiles; then a freshness check | Active (systemd timer) |
| **`deploy_database.py`** | Deploy schema migrations to Supabase | Active |
| **`verify_database.py`** | Validates live DB schema against expected | Active |
| **`bootstrap.py`** | Automated local dev setup (deps, env, DB) | Active |
| **`backfill_ohlcv.py`** | Databento OHLCV backfill CLI | Active |
| **`backfill_activities.py`** | SnapTrade activity history backfill | Active |
| **`backfill_stock_profiles.py`** | Refresh stock_profile_current table | Active |
| **`validate_robinhood.py`** | Validate Robinhood CSV against DB | Active |
| **`ingest_discord.py`** | Incremental Discord message ingestion | Active |
| **`fetch_discord_history_improved.py`** | Historical Discord fetch with rate limiting | Active |
| **`snaptrade_notify.py`** | Discord webhook for new order notifications | Active |
| **`check_system_status.py`** | Quick health check for DB and APIs | Active |
| **`schema_parser.py`** | Generate `src/expected_schemas.py` from SQL | Active |
| **`env_doctor.py`** | Environment variable diagnostics | Active |
| **`fix_orphaned_accounts.py`** | Clean up orphaned account data | Active |
| **`investigate_symbol.py`** | Debug symbol data across all tables | Active |
| **`start_bot_with_secrets.py`** | AWS secrets → env → run Discord bot | Active (EC2) |

### `scripts/nlp/` - NLP Batch Pipeline

| Script | Purpose |
| :--- | :--- |
| **`parse_messages.py`** | Live message parsing with OpenAI structured outputs |
| **`build_batch.py`** | Build OpenAI Batch API request file |
| **`run_batch.py`** | Submit batch jobs to OpenAI |
| **`ingest_batch.py`** | Ingest batch results → `discord_parsed_ideas` |
| **`batch_backfill.py`** | Unified batch orchestrator (50% cost savings) |

### `schema/` - Database Migrations

SQL files defining the database structure. Applied via `deploy_database.py`.

- **Baseline**: `060_baseline_current.sql` — Complete schema for fresh installs
- **Migrations**: `061_cleanup` through `082_trade_stories`
- **Archive**: `schema/archive/` — Retired migrations (000-059), kept for reference

### `tests/` - Test Suite

About 1,600 test cases. CI runs on Python 3.11 and 3.12, skips `openai` and `integration` markers.

### `systemd/` - EC2 Services

| File | Type | Purpose |
| :--- | :--- | :--- |
| `api.service` | Long-running | FastAPI on 127.0.0.1:8000 (Nginx fronts) |
| `discord-bot.service` | Long-running | Discord bot via `start_bot_with_secrets.py` |
| `nightly-pipeline.service` | One-shot | Nightly data pipeline (30min timeout) |
| `nightly-pipeline.timer` | Timer | 1:00 AM daily ET |

## 3. Key Process Flows

### A. Data Ingestion Pipeline

1. **OHLCV Data**: `databento_collector.py` → Supabase `ohlcv_daily` table (equity-only; crypto excluded)
2. **Price Access**: `price_service.py` queries `ohlcv_daily` — sole source for OHLCV data
3. **Real-time Quotes**: `market_data_service.py` wraps yfinance with TTL caching
4. **Brokerage Data**: `snaptrade_collector.py` syncs positions, orders, accounts, balances
5. **Fundamentals**: `openbb_service.py` caches FMP/SEC data (transcripts, filings, news)
6. **Social Data**: Discord bot → `discord_messages` (tweet text arrives as Discord embeds; `twitter_data` was dropped in 078)
7. **Discord Ingest**: `discord_ingest.py` — cursor-based incremental ingestion with content hash dedup

### B. NLP Parsing Pipeline

1. **Trigger**: `scripts/nlp/parse_messages.py` (live) or batch pipeline
2. **Input**: Raw messages from `discord_messages`
3. **Processing**: OpenAI structured outputs (tiered: nano triage → mini parse → large escalation)
4. **Output**: Structured ideas in `discord_parsed_ideas`

### C. FastAPI → Next.js Frontend

1. **Backend**: FastAPI serves REST endpoints with Bearer token auth
2. **BFF Proxy**: Next.js API routes proxy to FastAPI, adding NextAuth session validation
3. **State**: SWR hooks for server state, Zustand for client state

## 4. Component Connections

```mermaid
graph TD
    subgraph Data Sources
        ST[SnapTrade API]
        DB_API[Databento API]
        DIS[Discord]
        TW[Twitter]
        OBB[OpenBB / FMP / SEC]
        YF[yfinance]
    end

    subgraph Ingestion Layer
        SC[snaptrade_collector.py]
        DBC[databento_collector.py]
        PS[price_service.py]
        MDS[market_data_service.py]
        BOT[Discord Bot]
        TA[twitter_analysis.py]
        OBS[openbb_service.py]
        DI[discord_ingest.py]
    end

    subgraph Storage
        DB[(Supabase PostgreSQL)]
    end

    subgraph Processing
        NLP[openai_parser.py]
        BATCH[Batch Pipeline]
        API[FastAPI REST API]
    end

    subgraph Frontend
        NEXT[Next.js App]
    end

    ST --> SC --> DB
    DB_API --> DBC --> DB
    DIS --> BOT --> DB
    DIS --> DI --> DB
    TW --> TA --> DB
    OBB --> OBS
    YF --> MDS

    DB --> NLP --> DB
    DB --> BATCH --> DB
    DB --> API
    OBS --> API
    MDS --> API
    PS --> API
    API --> NEXT
```

## 5. Database Tables (main ones; see `src/expected_schemas.py` for the full list)

| Category | Tables |
| :--- | :--- |
| **SnapTrade** | `accounts`, `account_balances`, `positions`, `orders`, `symbols`, `activities` |
| **Discord/NLP** | `discord_messages`, `discord_parsed_ideas`, `discord_ingest_cursors` |
| **Ideas** | `user_ideas` |
| **Market Data** | `ohlcv_daily` (Databento) |
| **Stock Analytics** | `stock_profile_current`, `stock_profile_history` (written nightly; no API route reads them), `stock_analysis_cache`, `portfolio_risk_cache`, `stock_thesis_profiles` |
| **Trade stories (082)** | `stock_splits`, `order_price_recovery`, `trade_calls`, `call_scores`, `trade_call_overrides`, `trade_reviews`, `owner_settings` |
| **Users and sources** | `app_users`, `people`, `source_identities`, `video_quotes` |
| **Snapshots** | `position_snapshots` |
| **System** | `processing_status`, `schema_migrations`, `symbol_aliases`, `institutional_holdings` |
