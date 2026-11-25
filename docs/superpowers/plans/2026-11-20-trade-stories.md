# Trade Stories Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** For every stock trade of $5 or more, a linkable trade-story view: price on two time frames, Qais's notes as dots at their real post time, the trade callout and other trades, the note's levels, per-claim verdicts, an outcome strip, and an owner-only review box. Before any of that, fix the price data underneath it.

**Architecture:**
- **Data fixes first** (backend). Correct the one-day shift in Databento dates. Backfill history and gaps from Yahoo, stored raw, with a split table. Recover unpriced orders into a side table.
- **Derived tables.** Parser ideas are mapped into `trade_calls` (owner edits win). Pure-Python scoring writes `call_scores`.
- **One read endpoint.** `GET /stocks/{ticker}/story` returns everything one stock's stories need, redacted per viewer. Owner-only write routes handle reviews, claim edits and the threshold.
- **Frontend.** A custom SVG chart, ported from the approved mockup, on its own page `/stock/[ticker]/story/[orderId]`, reached from every trade row and from the stock chart.

**Tech Stack:**
- Backend: FastAPI and pydantic; Postgres/Supabase through `src.db.execute_sql`; yfinance 1.8 for Yahoo bars and splits; pytest with the conftest DB guard.
- Frontend: Next 14.2 app router, React 18 and SWR. Tests are vitest in a node environment (pure-logic `src/**/*.test.ts` only). Tailwind 3. Schibsted Grotesk comes in through `next/font/google`.

**Spec:** `docs/superpowers/specs/2026-11-19-trade-stories-design.md`.

**Mockup (reference behaviour):** `.superpowers/brainstorm/1855-1795124302/content/trade-story-v2.html`. This file is gitignored and lives only on Qais's machine.
- Scoring is at lines 322–374.
- `noteForTrade` is at 466.
- `levelsFor` is at 471.
- `renderReview`, `renderSide` and `renderOutcome` are at 477–545.
- `drawChart` is at 381–456.

**Repos and branches:**
- Backend `C:\github\dev\LLM-portfolio-project`, branch `feat/trade-stories`. It already exists, cut from `feat/guest-view` at `2fd526e`, with the spec committed (`4e5af80`).
- Frontend `C:\github\dev\LLM-portfolio-frontend\frontend`. Create `feat/trade-stories` from `feat/guest-view` (`03c4ba9`) at the start of Task 13.

## Global Constraints

- Never read or print `.env`. Never commit `data/security-review-2026-11-10.md`. Never loosen `.claude/hooks/robinhood_readonly_guard.py`.
- **No writes to the live database during implementation.** Migrations, backfills and score refreshes run against prod only in the Rollout section, after Qais says yes. Every data script has `--dry-run`, and it is the default; `--apply` writes.
- No OpenAI calls anywhere in this project.
- Commit locally on `feat/trade-stories` in each repo. Qais pushes and merges. Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- **Message times.**
  - `discord_messages."timestamp"` is **text** holding the Discord ISO time. Always read it as `dm."timestamp"::timestamptz`.
  - Never time anything by `discord_messages.created_at`, which is the import time.
- **Qais's own messages:**
  - `author_id = '419660638881579028'`, or `author = 'qmy.y'` when `author_id` is null.
  - Exclude `is_bot` and `is_command` rows.
  - Exclude the `market-sims` channel: `channel NOT ILIKE '%market-sims%'`. It holds paper-trade bot commands, and Qais said 11/20 to ignore it.
  - Put both values in `src/config.py` as `OWNER_DISCORD_AUTHOR_ID` and `OWNER_DISCORD_AUTHOR`, overridable by env.
- **Prices.**
  - Databento is canonical for any date it has. Yahoo only inserts dates with no row (`ON CONFLICT DO NOTHING`).
  - Both sources are stored **raw**, meaning not split-adjusted. Yahoo's OHLC is always split-adjusted, even with `auto_adjust=False`, so un-adjust it before storing.
  - Split adjustment happens only at compute time, from `stock_splits`.
- **NaN prices.** Filter with `execution_price <> 'NaN'::float`, never with `execution_price = execution_price`.
- **Trading days.** Count "n trading days" as n bars forward in that symbol's own bar list.
- **Gap rule.** A forward step of n bars is a "price gap" when it spans more than `n * 1.6 + 6` calendar days.
- **Scoring constants.**
  - Direction checkpoints are 1, 5, 21 and 63 bars.
  - A target is hit within 126 bars.
  - A zone is touched and support is checked within 63 bars.
  - The default note looks back 120 calendar days.
  - The "other notes" chips cover ±30 calendar days.
  - The "Around this trade" window runs 50 bars before to 75 after.
  - The entry-range position uses ±31 bars.
- **Trades in scope:**
  - stock orders (`option_ticker IS NULL`) with action `BUY` or `SELL`;
  - status `EXECUTED`, `FILLED` or `PARTIAL`;
  - `filled_quantity > 0`;
  - priced, meaning a recovered price or a non-NaN `execution_price`;
  - `filled_quantity × price ≥ trade_story_min_usd` for that order (default `5`).
- **Review tags** (exact strings, in this order): `Good entry`, `Chased it`, `Sold too early`, `Held too long`, `Thesis right, timing wrong`, `Lucky`, `Followed my plan`, `Broke my plan`.
- **Palette** (exact hex):
  - background `#0E1421`, panel `#141B2B`;
  - price line `#ECE7DB`, notes `#F4B740`;
  - buys `#46C7AE`, sells `#EE7B63`, levels `#A7B1FF`;
  - muted gap connector `#5E6883`.
- **Type.** Schibsted Grotesk for the whole story view, quotes included, sans-serif. No monospace digits.
- **Copy for non-owners:**
  - "Qais's notes and mentions"
  - "Someone's call mentioned in his notes"
  - "a note on {Mon D}"
  - "the last close before it was posted"
- **Copy for the owner:** "Your notes and mentions", "your note on {Mon D}", "the last close before you posted".
- **Privacy.** `usd`, `quantity`, lot quantities, `minUsd`, reviews and claim-editor data never reach a non-owner. New models go in `app/privacy.py` `PRIVATE`/`PUBLIC`. The no-leak sweep must cover the new route.

## Review Focus

1. **A trade or note across a split.** GDXD and SMST had reverse splits. Every return, verdict and fill marker must be split-adjusted, so a 1-for-10 reverse split never reads as +900%. Task 4 adds `test_returns_across_reverse_split_are_flat`.
2. **A note posted on a weekend, a holiday, after 4 PM ET, or on a DST-change day.** It should score from the last close printed before it. Task 4 adds `test_ref_index_weekend_after_close_and_dst`.
3. **A symbol with trades but no bars** (crypto-like tickers, delisted names, Yahoo returning nothing). The story still opens, with the empty "no price data" state, not a 500. Task 9 adds `test_story_for_symbol_without_bars`.
4. **A sell larger than the stored buys** (shares transferred in, or history before the first stored order), split across several buy lots, or in another account. The result must be "lot unknown", or each lot named, matched FIFO **per account**. Task 8 adds `test_fifo_partial_and_unknown_lots`.
5. **A guest request after an owner request for the same stock.** The cached payload must not carry dollars. The cache key includes whether the viewer sees money. Task 9 adds `test_cache_does_not_cross_viewers`.

---

## Phase 1 — Price data fixes (backend)

### Task 1: Fix the Databento date and shift stored bars

The stored dates are uniformly one calendar day early. All 73,380 rows fall Sunday–Thursday and none on Friday or Saturday (checked 11/20). The cause is `src/databento_collector.py:366-367`: the timestamp of a daily bar is midnight UTC of the trading date, and converting it to New York time moves it to the previous evening.

**Files:**
- Modify: `src/databento_collector.py:363-367`
- Create: `schema/081_ohlcv_date_shift.sql`
- Test: `tests/test_databento_collector.py`

**Interfaces:** Produces correct `ohlcv_daily.date` values for every later task.

- [ ] **Step 1: Write the failing test** `test_process_ohlcv_df_uses_utc_trading_date`. Build a frame with `ts_event` = `2026-11-16T00:00:00Z` (a Monday), as nanoseconds. Assert `_process_ohlcv_df(df)["date"].iloc[0] == date(2026, 11, 16)`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_databento_collector.py -k utc_trading_date -v`. Expected: FAIL, with `date(2026, 11, 15)`.
- [ ] **Step 3: Implement.** Take the date in UTC: `pd.to_datetime(df["ts_event"], unit="ns", utc=True).dt.date`. Replace the comment with one line explaining that the ohlcv-1d `ts_event` is the session date at 00:00 UTC.
- [ ] **Step 4: Run** the test file. Expected: all PASS.
- [ ] **Step 5: Write `schema/081_ohlcv_date_shift.sql`.**
  - Do it in one transaction.
  - Guard: `DO $$ BEGIN IF EXISTS (SELECT 1 FROM ohlcv_daily WHERE source='databento' AND extract(isodow FROM date) IN (5,6)) THEN RAISE EXCEPTION 'ohlcv_daily already has Fri/Sat databento rows; shift looks applied or non-uniform'; END IF; END $$;`.
  - Then: `CREATE TEMP TABLE shifted AS SELECT symbol, date + 1 AS date, open, high, low, close, volume, created_at, now() AS updated_at, source FROM ohlcv_daily WHERE source='databento';`, `DELETE FROM ohlcv_daily WHERE source='databento';` and `INSERT INTO ohlcv_daily SELECT * FROM shifted;`. Use explicit column lists.
  - End with the `schema_migrations` insert, as in `schema/078_drop_twitter_data.sql`.
  - A plain `UPDATE ... SET date = date + 1` would collide on the `(symbol, date)` key mid-statement, which is why the migration copies, deletes and reinserts.
- [ ] **Step 6: Audit the readers.** Grep for any reader that compensates for the old offset: `rg -n "timedelta\(days=1\)|interval '1 day'" src app scripts`, and look at hits near `ohlcv_daily` and `price_service` calls. Remove any compensation you find, with a test, and list what you checked in the commit message. Expected: none. The 11/19 mockup only compensated client-side.
- [ ] **Step 7: Run** `.venv/Scripts/python -m pytest tests -q -m "not openai and not integration"`. Expected: the same pass count as before. The last run was 1,414 passed with 4–6 environmental failures.
- [ ] **Step 8: Commit.** Message: `fix(ohlcv): store Databento daily bars on their UTC session date; migration 081 shifts stored rows +1 day`.

### Task 2: Trade-story tables

**Files:**
- Create: `schema/082_trade_stories.sql`
- Modify: `src/expected_schemas.py` (add the six tables), `scripts/validate_pre_push.py:63` (table list)
- Test: `tests/test_trade_story_schema.py`

**Interfaces:** Produces these tables. Every table gets `ENABLE ROW LEVEL SECURITY`, like `075`.

| Table | Columns (PK first) |
|---|---|
| `stock_splits` | `symbol text, ex_date date` (PK both), `ratio numeric(18,8) NOT NULL CHECK (ratio > 0)`, meaning new shares per old share (`0.1` is a 1-for-10 reverse), `source text NOT NULL DEFAULT 'yahoo'`, `created_at timestamptz DEFAULT now()` |
| `order_price_recovery` | `brokerage_order_id text PK REFERENCES orders ON DELETE CASCADE`, `price numeric(18,6) NOT NULL`, `activity_id text NOT NULL`, `created_at timestamptz DEFAULT now()` |
| `trade_calls` | `id bigserial PK`, `message_id text NOT NULL`, `symbol text NOT NULL`, `kind text NOT NULL CHECK (kind IN ('direction','target','zone','support','resistance','stop'))`, `dir smallint CHECK (dir IN (-1,1))`, `low numeric`, `high numeric`, `value numeric`, `horizon text`, `label text NOT NULL`, `quote text`, `source text NOT NULL CHECK (source IN ('parser_v1','extractor_v2','owner'))`, `confidence numeric`, `idea_id uuid`, `created_at`, `updated_at`; index `(symbol)`, `(message_id, symbol)` |
| `call_scores` | `call_id bigint PK REFERENCES trade_calls ON DELETE CASCADE`, `ref_date date`, `ref_close numeric`, `verdict text NOT NULL CHECK (verdict IN ('right','wrong','neutral','unscoreable','pending'))`, `result jsonb NOT NULL`, `prices_version text NOT NULL`, `computed_at timestamptz DEFAULT now()` |
| `trade_reviews` | `brokerage_order_id text PK`, `tags text[] NOT NULL DEFAULT '{}'`, `notes text`, `updated_at timestamptz DEFAULT now()` |
| `owner_settings` | `key text PK`, `value jsonb NOT NULL`, `updated_at timestamptz DEFAULT now()`; seed `('trade_story_min_usd', '5')` with `ON CONFLICT DO NOTHING` |

- [ ] **Step 1: Write the failing test** `test_trade_story_tables_parse`. Use the sweep's `schema_columns()` from `tests/test_no_leak_sweep.py`, importing it or extracting a shared helper. Assert the six tables exist and that their column sets equal the table above.
- [ ] **Step 2: Run** it. Expected: FAIL.
- [ ] **Step 3: Write the migration** and update both lists.
- [ ] **Step 4: Run** `pytest tests/test_trade_story_schema.py tests/test_no_leak_sweep.py -q`. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(db): trade-story tables (splits, price recovery, calls, scores, reviews, owner settings)`.

### Task 3: Yahoo history, splits, gap and split checks, unpriced-order recovery

**Files:**
- Create: `src/yahoo_history.py`, `scripts/backfill_yahoo_ohlcv.py`, `scripts/check_price_health.py`, `scripts/recover_order_prices.py`
- Test: `tests/test_yahoo_history.py`, `tests/test_price_health.py`, `tests/test_recover_order_prices.py`

**Interfaces:**
- Produces in `src/yahoo_history.py`:
  - `Split = NamedTuple("Split", [("ex_date", date), ("ratio", float)])`
  - `fetch_splits(symbol: str) -> list[Split]`
  - `fetch_raw_daily_bars(symbol: str, start: date, end: date) -> pd.DataFrame`, with columns `symbol, date, open, high, low, close, volume`, un-adjusted.
  - `unadjust(df: pd.DataFrame, splits: list[Split]) -> pd.DataFrame`. Prices on date d are multiplied by the product of the ratios of splits with `ex_date > d`; volume is divided by that product.
- Produces scripts. Each is `--dry-run` by default and takes `--apply`.
  - `backfill_yahoo_ohlcv.py [--symbols A,B | --all-traded] [--start 2020-12-01] [--only-missing-since DAYS]`. `--all-traded` means the distinct symbols in stock `orders`, plus `SPY`. It inserts with `source='yahoo'` and `ON CONFLICT (symbol,date) DO NOTHING`, and upserts `stock_splits` for every symbol it touches.
  - `check_price_health.py [--days N]`. It prints JSON with two lists:
    - `missing_days`: per symbol, the SPY trading days between that symbol's first and last bar on which the symbol has no bar;
    - `unexplained_moves`: per symbol, a close-to-close move over 60% with no `stock_splits` row on that date.
    It exits 0 always (it reports, it doesn't block).
  - `recover_order_prices.py`. It fills `order_price_recovery` for orders with NaN `execution_price`.
- Produces `match_activity(order: Mapping, candidates: list[Mapping]) -> str | None` in `scripts/recover_order_prices.py`. It returns an activity id only when exactly one candidate matches all of:
  - the same `account_id` and `symbol`;
  - `activity_type` equal to `action`;
  - the same ET calendar date (`time_executed` against `trade_date`);
  - `abs(units) ≈ filled_quantity` within 0.5%;
  - `price > 0`.

- [ ] **Step 1: Write the failing tests.**
  - `test_unadjust_reverse_split`. Yahoo frame closes `[1.00, 1.10]` on 2026-01-05 and 2026-01-06, plus a split `(2026-01-06, 0.1)`. Expect raw closes `[0.10, 1.10]`. Volume on 01-05 is multiplied by 10.
  - `test_unadjust_no_splits_identity`.
  - `test_missing_days_uses_spy_calendar`. SPY has Mon–Fri. The symbol is missing Wednesday. Expect `["<wed>"]`, and expect no entries before the symbol's first bar.
  - `test_unexplained_move_flagged_unless_split`.
  - `test_match_activity_unique_only`. Cover: one match, then an id; two matches, then None; quantity off by 1%, then None; a different ET date (fill at 2026-03-02T01:30Z = 3/1 ET, against an activity dated 3/2), then None.
  - Mock yfinance and `execute_sql`. No network and no DB.
- [ ] **Step 2: Run** them. Expected: FAIL (the modules don't exist).
- [ ] **Step 3: Implement** the module and the three scripts.
  - Yahoo: `yf.Ticker(sym).history(start=..., end=..., interval="1d", auto_adjust=False, actions=True)`. Splits come from the `Stock Splits` column, or from `Ticker.splits`.
  - Normalise Yahoo index dates with `tz_convert("America/New_York").date`. The Yahoo index is exchange-local midnight, so this is correct there, unlike Databento.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Run a read-only dry run against the live DB.**
  - Command: `.venv/Scripts/python scripts/backfill_yahoo_ohlcv.py --symbols RKLB,SPY,GDXD,SMST --dry-run`. Load env through the app's own bootstrap; never print it.
  - Expected: row counts per symbol to insert. RKLB's inserts are only dates before 2025-02-03, plus the 3/27–5/12/2026 gap. GDXD and SMST each show at least one split.
  - Note: until 081 is applied, Yahoo's dates will sit one day after the stored Databento dates. That is expected, and is the reason Rollout runs 081 first.
- [ ] **Step 6: Investigate the 3/27–5/12/2026 gap.**
  - Run `scripts/check_ohlcv.py` and read the nightly logs available locally (`logs/`) and Databento's `_parse_available_end_from_error` path.
  - Write a one-paragraph cause, or "cause not recoverable from available logs", into `.superpowers/sdd/2026-11-20-trade-stories/progress.md`.
  - No code change unless the cause is in code. If it is, fix it with a test inside this task.
- [ ] **Step 7: Commit.** Message: `feat(prices): Yahoo raw backfill with split table, price-health check, unpriced-order recovery`.

## Phase 2 — Calls, scoring, trades (backend, pure Python)

### Task 4: Adjusted bars and trading-day helpers

**Files:**
- Create: `src/trade_story/__init__.py`, `src/trade_story/prices.py`
- Test: `tests/test_trade_story_prices.py`

**Interfaces (produces):**
```python
@dataclass(frozen=True)
class Bar: d: date; c: float; h: float; l: float     # split-adjusted to today's share basis
def load_bars(symbol: str) -> list[Bar]                # ohlcv_daily ascending, adjusted with stock_splits
def adjust_factor(splits: list[Split], on: date) -> float   # 1 / product(ratio for ex_date > on)
def adjust_price(price: float, on: date, splits: list[Split]) -> float  # price * adjust_factor
def adjust_quantity(qty: float, on: date, splits: list[Split]) -> float # qty / adjust_factor
def et_parts(ts: datetime) -> tuple[date, int]         # (ET calendar date, ET hour), zoneinfo America/New_York
def ref_index(bars: list[Bar], posted_at: datetime) -> int | None   # mockup refIdx; None if before first bar
def fill_index(bars: list[Bar], executed_at: datetime) -> int | None  # last bar on or before the fill's ET date
def forward(bars: list[Bar], i: int, n: int, base: float) -> Forward  # mockup fwd()
@dataclass(frozen=True)
class Forward: ret: float | None; why: str | None; j: int | None     # why in {"not yet","price gap"}
def gaps(bars: list[Bar]) -> list[tuple[date, date]]   # consecutive bars > 6 calendar days apart
```
- The ratio is new shares per old share. So a 1-for-10 reverse split (ratio 0.1) gives a factor of 10 to every date before it. A $1.00 close becomes $10.00, and 10 shares become 1.
- `ref_index` returns None when the reference bar is more than 6 calendar days before the post's ET date. That case is unscoreable: the price is in a gap.

- [ ] **Step 1: Write the failing tests.**
  - `test_ref_index_weekend_after_close_and_dst`. Bars Mon 3/2 to Fri 3/13/2026.
    - Saturday 3/7 posts → the Friday 3/6 index.
    - Wednesday 3/11 at 16:05 ET → the 3/11 index.
    - Wednesday 3/11 at 15:59 ET → the 3/10 index.
    - Sunday 3/8 at 03:30 ET, the DST change day (2026-03-08) → Friday 3/6.
    - A post before the first bar → None.
  - `test_returns_across_reverse_split_are_flat`. Raw closes are 1.00 before a `0.1` split and 10.00 after. Every adjusted close is 10.00, and `forward(...).ret == 0`.
  - `test_forward_gap_and_not_yet`. 21 bars spanning 60 calendar days give `why == "price gap"`, since 60 > 21×1.6+6 = 39.6. Asking past the end gives `"not yet"`.
  - `test_fill_index_after_hours_same_day`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(trade-story): split-adjusted bars and trading-day helpers`.

### Task 5: Calls from parsed ideas

**Files:**
- Create: `src/trade_story/calls.py`
- Modify: `src/config.py` (owner author constants)
- Test: `tests/test_trade_story_calls.py`

**Interfaces (produces):**
```python
@dataclass(frozen=True)
class CallDraft: kind: str; dir: int | None; low: float | None; high: float | None
                 value: float | None; horizon: str | None; label: str; confidence: float | None; idea_id: str | None
def calls_from_idea(idea: Mapping) -> list[CallDraft]          # pure mapping of one discord_parsed_ideas row
def is_relayed(ideas_for_symbol: list[Mapping]) -> bool        # every idea has attribution_kind in ('external_person','institution')
def owner_message_sql(dm: str = "dm") -> str                    # SQL condition for Qais's own human messages
def sync_parser_calls(symbol: str | None = None, *, apply: bool = False) -> dict  # rewrites parser_v1 rows
```

**Mapping rules.** These reproduce the mockup's NOTES.
- **Sign:**
  - `action` in {sell, trim, short} → −1;
  - `action` in {buy, add} → +1;
  - otherwise `direction` bullish → +1 and bearish → −1;
  - otherwise none.
- **Levels** (`levels` items `{kind, value, low, high, qualifier}`):
  - `entry` → `zone`, with low/high taken from low/high, or both set to value. Only when the sign is not −1.
  - `target` → `target`, with `value` = value, or low when only a range is given ("40–42" → 40).
  - `support` → `support`, with `low` = low or value.
  - `resistance` → `resistance`, with `high` = high or value.
  - `stop` → `stop`, with `value`.
- **Direction claim.** Emit one when the sign is −1, or when the sign is ±1 and no `zone` or `target` came from the same idea.
- **Labels:**
  - `"Buy zone $21 to $23"` for a range; `"Buy zone $21"` when low = high;
  - `"$35 target"`, `"Support $28"`, `"Resistance $42"`, `"Stop $19"`;
  - `"Bullish"` or `"Bearish"`; `"Trim / take profits"` for a −1 claim that came from trim or sell;
  - when `trigger_condition` is set, add `" if " + trigger_condition`, cut to 40 characters.
- **Clean-up.**
  - Drop exact duplicates (same kind, dir, low, high and value) within a message and symbol.
  - Relayed messages get no calls.
- **`sync_parser_calls`.**
  - It works only on messages where `owner_message_sql` holds and no `source='owner'` rows exist for that `(message_id, symbol)`.
  - It deletes and reinserts `parser_v1` rows in one transaction.
  - `quote` is the message content. `symbol` is `primary_symbol`, or each of `symbols` for an idea with several.

- [ ] **Step 1: Write the failing tests.**
  - `test_owner_message_sql_excludes_market_sims`. The SQL string contains the `market-sims` exclusion.
  - `test_mockup_notes_map_exactly`. Use idea rows shaped like RKLB n1, n2, n3 and n6 (direction, action and levels as in the mockup comments).
    - n1 (watch, bullish, no levels) → `[direction +1]`.
    - n2 (trim, target 35) → `[direction −1, target 35]`.
    - n3 (buy, entry 21–23, target 26) → `[zone 21–23, target 26]`.
    - n6 (bullish, target low 40 high 42) → `[target 40]`.
  - `test_relayed_message_has_no_calls`. All ideas are `external_person` → `is_relayed` is True.
  - `test_owner_message_sql_matches_id_or_name_fallback`. Assert the SQL string contains `author_id = :owner_author_id`, the null-id name fallback, `is_bot = false` and `coalesce(is_command, false) = false`.
  - `test_sync_skips_messages_with_owner_rows`. `execute_sql` is mocked.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(trade-story): map parsed ideas to scoreable calls (parser_v1)`.

### Task 6: Scoring

**Files:**
- Create: `src/trade_story/scoring.py`, `tests/fixtures/trade_story/rklb_bars.json`, `tests/fixtures/trade_story/rklb_expected.json`
- Test: `tests/test_trade_story_scoring.py`

**Interfaces:**
- Consumes `Bar`, `ref_index` and `forward` (Task 4), and `CallDraft` (Task 5).
- Produces:
```python
@dataclass(frozen=True)
class CallScore: verdict: str; line: str; ref_date: date | None; ref_close: float | None; result: dict
def score_call(call: CallDraft, bars: list[Bar], posted_at: datetime) -> CallScore
def prices_version(symbol: str) -> str        # f"{max(ohlcv updated_at)}|{count(stock_splits)}" for the symbol
def refresh_scores(symbol: str | None = None, *, apply: bool = False) -> dict   # recompute rows whose prices_version changed
```
- **The verdict maps from the mockup's `ok`:** true → `right`, false → `wrong`, null with data → `neutral`, no reference bar → `unscoreable`, no checkpoint yet → `pending`.
- **`result` carries** `checkpoints` (`[{label, ret, why, close, date}]` for direction), `hitDate`, `days`, `touchDate`, `entry`, `m1`, `m3`, `breakDate`, `breakClose` and `lowest`, as each rule produces them.
- **The `line` strings follow the mockup's copy exactly**, with money as `$X.XX`, dates as `Mon D, YYYY`, and "1 day" for a single day.
- **Extensions beyond the mockup:**
  - A `target` below the reference close is a downside target: hit when a day's low is at or below it. "Already below when posted" is neutral.
  - `resistance` holds when no close is above `high` within 63 bars.
  - `stop` is informational. The verdict is always `neutral`, and the line says whether and when a day's low reached it within 63 bars.

- [ ] **Step 1: Generate the fixtures.**
  - In a scratch Node script, outside the repo, load the mockup's `RK` array and NOTES and run its `scoreNote` for every note.
  - Write the bars to `rklb_bars.json` as `[{d, c, h, l}]`.
  - Write each idea's `{note_id, posted_at, idea, ok, line}` to `rklb_expected.json`.
  - These are reference outputs. The mockup's dates are already corrected (+1 day).
- [ ] **Step 2: Write the failing tests.**
  - `test_matches_mockup_reference`. Parametrize over `rklb_expected.json`: the verdict maps from `ok`, and `line` matches exactly.
  - `test_downside_target_hit_on_low`.
  - `test_zone_never_touched_reports_lowest_low`.
  - `test_support_break_reports_date_and_close`.
  - `test_unscoreable_when_reference_in_gap`.
  - `test_pending_when_no_checkpoint_yet`.
  - `test_stop_is_informational`.
- [ ] **Step 3: Run.** Expected: FAIL.
- [ ] **Step 4: Implement.**
- [ ] **Step 5: Run.** Expected: PASS.
- [ ] **Step 6: Commit.** Message: `feat(trade-story): score calls per the approved rules (direction, target, zone, support, resistance, stop)`.

### Task 7: Fix message timing in the feed, sentiment and analysis

**Files:**
- Modify the lines the backend map found:
  - `app/routes/sentiment.py` 144–151, 215, 219, 372, 409, 425 and 747 (leave 612–621, the pipeline status, which is about import time);
  - `app/routes/stocks.py` 455–464, 650, 655 and 701;
  - `src/analysis/orchestrator.py` 216–222 and 55;
  - `app/routes/people.py:439`, `app/routes/profiles.py:351,356`, `app/routes/chat.py:123,129`.
- Test: `tests/test_message_timing.py`

**Interfaces:** Every time-window filter and time ordering on Discord messages uses `dm."timestamp"::timestamptz`. Any response field that means "when it was said" carries that value. Keep each field's name; if one is literally called `createdAt`, keep the name and change its value.

- [ ] **Step 1: Write the failing test.** `test_no_window_uses_import_time` is parametrized over the listed modules.
  - Patch each module's `execute_sql`, call the endpoint with TestClient as owner, capture the SQL, and assert `"timestamp"::timestamptz` appears.
  - Assert `dm.created_at` and `m.created_at` appear in no `WHERE` or `ORDER BY` clause, using a regex on the captured SQL.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Change** the queries.
- [ ] **Step 4: Run** this test plus `tests/test_no_leak_sweep.py` and the sentiment and stock route tests. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `fix(timing): window and order Discord-derived data by post time, not import time`.

### Task 8: Story trades, FIFO lots and outcomes

**Files:**
- Create: `src/trade_story/trades.py`
- Test: `tests/test_trade_story_trades.py`

**Interfaces:**
- Consumes Task 4's helpers.
- Produces:
```python
@dataclass(frozen=True)
class StoryOrder: id: str; account_id: str; executed_at: datetime; action: str  # BUY|SELL
                  quantity: float; price: float | None   # raw; None if unpriced
@dataclass(frozen=True)
class LotUse: buy_order_id: str; buy_date: date; buy_price: float; quantity: float  # adjusted price
@dataclass(frozen=True)
class LotMatch: lots: list[LotUse]; unknown: bool
def load_orders(symbol: str, bucket: str | None) -> list[StoryOrder]   # all BUY/SELL stock fills, recovered prices applied, NaN -> None
def match_lots_fifo(orders: list[StoryOrder], splits: list[Split]) -> dict[str, LotMatch]  # per account, quantities split-adjusted
def min_usd() -> float                                                   # owner_settings 'trade_story_min_usd', default 5.0
def in_scope(o: StoryOrder, threshold: float) -> bool
def trade_outcome(o: StoryOrder, bars: list[Bar], splits: list[Split], lot: LotMatch | None) -> dict
def default_note_id(o: StoryOrder, notes: list[dict]) -> str | None     # mockup noteForTrade: latest own scored note within 120 days before
```
- **`trade_outcome` returns:**
  - `checkpoints` for 1 week, 1 month and 3 months later, from the adjusted fill price, as `{label, ret, why, close, date}`;
  - `today` as `{ret, close, date}`, for buys only;
  - `lotReturn`, for sells when the lot isn't unknown: the quantity-weighted adjusted buy-to-sell return;
  - `rangePosition`: `(px − L)/(H − L)` over ±31 bars, or None when H equals L or there are no bars.
- **Matching includes every BUY,** even those under the threshold, because they are still lots.

- [ ] **Step 1: Write the failing tests.**
  - `test_fifo_partial_and_unknown_lots`.
    - Account A buys 1 at $10 and then 1 at $12, then sells 1.5. The sell's lots are `[(buy1, 1.0), (buy2, 0.5)]` and `unknown` is False.
    - Account B sells 2 with no buys → `unknown` True.
    - Account A's buys never match account B's sells.
  - `test_fifo_quantities_split_adjusted`. Buy 10 shares before a 0.1 reverse split, sell 1 after → one full lot.
  - `test_threshold_per_order`. $4.99 is out and $5.00 is in.
  - `test_unpriced_orders_excluded_and_counted`. A recovered price is used; a still-NaN price is excluded.
  - `test_outcome_sell_lot_return_and_range_position`.
  - `test_default_note_latest_scored_within_120_days`. A relayed note or a note with no scored claim is skipped.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.** `load_orders` SQL:
  - joins `order_price_recovery`;
  - filters `o.option_ticker IS NULL`, `o.action IN ('BUY','SELL')`, `o.status IN ('EXECUTED','FILLED','PARTIAL')` and `o.filled_quantity > 0`;
  - applies the bucket filter through the existing `bucket_filter_sql`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(trade-story): in-scope trades, FIFO lots per account, outcome strip`.

## Phase 3 — API (backend)

### Task 9: `GET /stocks/{ticker}/story`

**Files:**
- Create: `app/routes/trade_story.py`
- Modify: `app/main.py` (mount with `prefix="/stocks"` and the same dependencies as `stocks.router`, **before** `stocks.router` so the specific path wins), `app/privacy.py`
- Test: `tests/test_trade_story_route.py`; extend `tests/test_no_leak_sweep.py` (variants and allowlists as needed)

**Interfaces:**
- Consumes Tasks 4–8.
- Produces these response models. Field names are camelCase, as elsewhere.
```python
class StoryBar(BaseModel): d: str; c: float; h: float; l: float
class StoryCheckpoint(BaseModel): label: str; ret: float | None; why: str | None; close: float | None; date: str | None
class StoryClaim(BaseModel): id: int; kind: str; dir: int | None; low: float | None; high: float | None; value: float | None
                             label: str; source: str; verdict: str; line: str; checkpoints: list[StoryCheckpoint]
                             hitDate: str | None; touchDate: str | None; breakDate: str | None
class StoryNote(BaseModel): id: str; postedAt: str; channel: str; text: str; self: bool
                            refDate: str | None; refClose: float | None; claims: list[StoryClaim]
class StoryLot(BaseModel): buyOrderId: str; buyDate: str; buyPrice: float; quantity: float | None
class StoryTrade(BaseModel): id: str; executedAt: str; action: str; price: float; usd: float | None; quantity: float | None
                             lots: list[StoryLot]; lotUnknown: bool; lotReturn: float | None
                             checkpoints: list[StoryCheckpoint]; today: StoryCheckpoint | None
                             rangePosition: float | None; defaultNoteId: str | None
class TradeStory(BaseModel): symbol: str; asOf: str | None; bars: list[StoryBar]; gaps: list[list[str]]
                             trades: list[StoryTrade]; notes: list[StoryNote]; unpricedCount: int; minUsd: float | None
```
- **Prices** (`price`, `buyPrice`, bars, `refClose`) are split-adjusted.
- **Registry:**
  - `PRIVATE`: `StoryTrade` → `usd`, `quantity`; `StoryLot` → `quantity`; `TradeStory` → `minUsd`.
  - `PUBLIC`: every other numeric field above.
- **Query params:** `bucket`, using the existing `BucketQuery` and validation.
- **Notes:** Qais's own human messages mentioning the symbol, meaning a `discord_parsed_ideas` row for the symbol with `owner_message_sql`. Owner and non-owner use the same rule. Bot messages are never included, which already satisfies `guest_human_message_clause`.
  - `channel` is the channel name with emoji and separator stripped (`"🫰・trading-picks"` → `"#trading-picks"`).
- **Cache:** an in-process TTL of 60 s, keyed `(symbol, bucket, viewer.sees_money)`. The key holds the redacted payload per class, never an unredacted one served to a guest. Reuse the single-flight pattern from `positions_total_value`.
- **Blocking work** runs in the threadpool, or the handler is a plain `def`, per `tests/test_event_loop_responsive.py`.
- **Empty states:** when there are no bars, `bars=[]` and `asOf=None`, with trades still listed. An unknown symbol returns 200 with empty lists, not 404, so a guest can't probe symbols by status code.

- [ ] **Step 1: Write the failing tests.** `execute_sql` is patched, with roles from the `client_as(role)` pattern in `tests/test_access_matrix.py`.
  - `test_owner_sees_usd_and_quantity`.
  - `test_guest_and_family_get_nulls_for_private_fields`.
  - `test_story_for_symbol_without_bars`. 200, `bars == []`, trades present.
  - `test_cache_does_not_cross_viewers`. Owner request, then guest request inside the TTL → the guest gets `usd is None`.
  - `test_relayed_note_has_self_false_and_no_claims`.
  - `test_ticker_normalised`. `%24rklb` → `RKLB`.
  - The no-leak sweep picks the route up automatically. Add sentinel seeds for the new tables if the sweep requires them, and run it.
- [ ] **Step 2: Run** `pytest tests/test_trade_story_route.py tests/test_no_leak_sweep.py tests/test_privacy_registry.py tests/test_event_loop_responsive.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(api): GET /stocks/{ticker}/story with per-viewer redaction and cache`.

### Task 10: Owner write routes (review, claims, threshold)

**Files:**
- Create: `app/routes/trade_review.py`
- Modify: `app/main.py`, `app/access.py` (`OWNER_ONLY_PREFIXES` gains `"/trade-reviews"`, `"/trade-calls"` and `"/owner-settings"`)
- Test: `tests/test_trade_review_routes.py`; `tests/test_access_matrix.py` (new rows)

**Interfaces (produces):**
- `GET /trade-reviews?symbol=RKLB` → `list[TradeReview]`. `TradeReview {orderId: str, tags: list[str], notes: str | None, updatedAt: str}`.
- `PUT /trade-reviews/{order_id}` with body `{tags: list[str], notes: str | None}`.
  - It returns 422 for a tag outside the fixed list, or notes over 4,000 characters.
  - It upserts and sets `updated_at = now()`.
- `PUT /trade-calls/{message_id}/{symbol}` with body `{claims: list[ClaimIn]}`. `ClaimIn {kind, dir, low, high, value, label}`, validated per kind:
  - `zone` needs low ≤ high;
  - `target` and `stop` need value;
  - `support` needs low;
  - `resistance` needs high;
  - `direction` needs dir.
  It deletes all rows for `(message_id, symbol)`, inserts `source='owner'` rows, re-scores that message's calls synchronously and drops the story cache for the symbol.
  - An empty list is valid. It means "no scoreable claims" and stays owner-authored.
- `DELETE /trade-calls/{message_id}/{symbol}` deletes the owner rows and re-runs `sync_parser_calls` for that message, which reverts to the parser.
- `GET /owner-settings/trade-story-min-usd` → `{value: float}`. `PUT` the same path with `{value: float}`, which must be 0 or more and at most 1,000,000.
- Story reviews stay out of `TradeStory` so the read route never carries them.

- [ ] **Step 1: Write the failing tests.**
  - `test_guest_family_pending_get_403_on_all_owner_routes`.
  - `test_review_rejects_unknown_tag`.
  - `test_put_claims_replaces_and_marks_owner`.
  - `test_delete_claims_reverts_to_parser`.
  - `test_threshold_bounds`.
  - The access matrix is updated.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** these tests plus `tests/test_access_matrix.py` and `tests/test_no_leak_sweep.py`. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(api): owner-only trade reviews, claim editor and story threshold`.

### Task 11: Nightly pipeline steps

**Files:**
- Modify: `scripts/nightly_pipeline.py` (after step 1b `backfill_ohlcv --new-symbols`, before 1c)
- Create: `scripts/refresh_trade_stories.py` (runs `sync_parser_calls(apply=True)` then `refresh_scores(apply=True)`)
- Test: `tests/test_nightly_pipeline_steps.py`

**Interfaces:** The new `results` keys, in order:
- `yahoo_gapfill`: `backfill_yahoo_ohlcv.py --all-traded --only-missing-since 10 --apply`, timeout 300;
- `price_health`: `check_price_health.py --days 10`, timeout 120. Its JSON is logged, and a non-empty list logs at WARNING;
- `recover_prices`: `recover_order_prices.py --apply`, timeout 120;
- `trade_stories`: `refresh_trade_stories.py`, timeout 300. It runs **after** step 2 (NLP), so new ideas are included.

None of them joins `critical_failures`.

- [ ] **Step 1: Write the failing test** `test_new_steps_run_in_order_and_are_non_critical`. Patch `run_script` to record calls and return False for `price_health`. Assert the order, and that the run's exit status is unaffected.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full backend suite. Expected: no new failures.
- [ ] **Step 5: Commit.** Message: `feat(pipeline): nightly Yahoo gap-fill, price health, price recovery and trade-story refresh`.

## Phase 4 — Frontend (`C:\github\dev\LLM-portfolio-frontend\frontend`)

### Task 12: Types, BFF routes, hooks

**Files:**
- Branch: `git switch -c feat/trade-stories feat/guest-view` in `C:\github\dev\LLM-portfolio-frontend`.
- Modify: `src/types/api.ts` (mirror Task 9's models and `TradeReview`)
- Create:
  - `src/app/api/stocks/[ticker]/story/route.ts`, using `requireRole('guest')`, `backendFetch` and `forwardBucket`, as `ohlcv/route.ts` does;
  - `src/app/api/trade-reviews/route.ts` and `src/app/api/trade-reviews/[orderId]/route.ts`;
  - `src/app/api/trade-calls/[messageId]/[symbol]/route.ts`;
  - `src/app/api/owner-settings/trade-story-min-usd/route.ts`. The last three use `requireRole('owner')`.
  - `src/hooks/useTradeStory.ts`: `useTradeStory(ticker: string)`, and `useTradeReviews(ticker: string, enabled: boolean)`, whose SWR key is null unless the viewer is owner.

- [ ] **Step 1:** Add the types and routes.
- [ ] **Step 2:** Run `npm run build`. Its `check:routes` step (`scripts/check-route-guards.mjs`) must pass for the new routes. Expected: build succeeds.
- [ ] **Step 3: Commit.** Message: `feat(trade-story): API types, BFF routes and hooks`.

### Task 13: Story geometry and copy (pure, tested)

**Files:**
- Create: `src/lib/trade-story/geometry.ts`, `src/lib/trade-story/copy.ts`
- Test: `src/lib/trade-story/geometry.test.ts`, `src/lib/trade-story/copy.test.ts`

**Interfaces (produces):**
```ts
export function niceTicks(lo: number, hi: number, n?: number): number[]           // mockup niceTicks
export function chartMargins(width: number, compact?: boolean): {l:number;r:number;t:number;b:number} // l44 t22 b28, r = compact?14 : width<600?74:104
export function chartHeight(width: number): number                                 // width<600 ? 320 : min(460, round(width*0.6))
export function windowFor(tf: 'near'|'all', bars: StoryBar[], fillIdx: number): {from: string; to: string} // 50 before / 75 after
export function segments(bars: StoryBar[], gaps: string[][]): StoryBar[][]         // split the line at gaps
export function calloutBox(x: number, labelLen: number, width: number, m: Margins): {x: number; w: number} // w = len*7+18, clamped
export function levelBands(note: StoryNote | null, bars: StoryBar[]): LevelBand[]  // mockup levelsFor: from post to ref+63 bars
export function nearbyNotes(notes: StoryNote[], tradeAt: string, exceptId?: string): StoryNote[] // ±30 days
```
```ts
export function pct(r: number, dp?: number): string        // "+12.3%" / "−4.0%" (U+2212)
export function money(v: number): string                   // "$23.13"
export function dayCount(n: number): string                // "1 day" / "50 days"
export function etLabel(iso: string): string               // "Aug 18, 2025, 3:23 AM ET" via Intl America/New_York
export function legend(isOwner: boolean): {self: string; relayed: string}
export function subline(t: StoryTrade, before: StoryNote | null, isOwner: boolean, symbol: string): string
export function refPhrase(isOwner: boolean): string        // "the last close before you posted" / "...it was posted"
```

- [ ] **Step 1: Write the failing tests.** Exact strings from the mockup:
  - `subline` for the owner on the RKLB 2025-08-20 buy → `"$5.00 added. 2 days after your note on Aug 18."`;
  - for a guest → `"2 days after a note on Aug 18."`;
  - a guest sell → `"Closing the May 8, 2025 buy."` (no price, no dollars);
  - no note → `"No note about RKLB in the 120 days before this trade."`;
  - `pct(-0.04)` → `"−4.0%"`;
  - `dayCount(1)` → `"1 day"`;
  - `chartMargins(375).r` → `74`;
  - `segments` splits at a gap;
  - `windowFor('near', ...)` clamps at both ends.
- [ ] **Step 2: Run** `npm test`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `npm test`. Expected: PASS. The last suite total was 349 tests.
- [ ] **Step 5: Commit.** Message: `feat(trade-story): chart geometry and copy helpers`.

### Task 14: Story view page

**Files:**
- Create:
  - `src/app/stock/[ticker]/story/[orderId]/page.tsx`, a server shell with the same normalise-and-redirect as `src/app/stock/[ticker]/page.tsx`, plus Sidebar and TopBar;
  - `src/app/stock/[ticker]/story/page.tsx`, which redirects to the latest in-scope trade, or renders the "no trades of $5 or more" empty state;
  - `src/components/trade-story/TradeStoryView.tsx`;
  - `StoryChart.tsx`: SVG drawn at the measured width with a `ResizeObserver`, porting mockup `drawChart` (gradient area, month ticks, bands, dashed targets, "target hit" markers, buy and sell triangles with the selected callout, note dots filled or hollow, the dotted gap connector labelled "no price data", keyboard-focusable markers, tooltips);
  - `NotePanel.tsx`;
  - `OutcomeStrip.tsx`;
  - `ReviewBox.tsx` (owner);
  - `ClaimEditor.tsx` (owner);
  - `story-theme.ts`, holding the palette constants from Global Constraints.
- Modify: `tailwind.config.ts`, adding a `story` colour group with the same hex values.
- Font: `Schibsted_Grotesk` from `next/font/google`, applied as a class on the story view root only.

**Interfaces:**
- **State:** URL-driven. `orderId` comes from the path; `?note=<messageId>` and `?tf=near|all` from the query. The Prev and Next arrows `router.replace` to the neighbouring trade by time.
- **Data:** `useTradeStory(ticker)`, plus `useTradeReviews(ticker, isOwner)` from `usePrivacy()`.
- **Owner-only UI** renders only when `isOwner`: the review box, claim editor, dollar text and size in tooltips. Never render a hidden element holding a dollar value for others; the server already sends null.
- **Side panel copy:**
  - the empty state is `"No note before this trade. Click any amber dot on the chart to read it and see how it played out."`;
  - a relayed note shows the chip `"Passing on someone else's view, not scored as your call"` for the owner, and `"Passing on someone else's view, not scored as his call"` for others;
  - quotes keep line breaks (`white-space: pre-wrap`).
- **The outcome title** is `"How this trade went"` for a buy and `"What happened after you sold"` for a sell. For non-owners the sell title is `"What happened after the sale"`.
- **The range line** is `"Bought {p}% of the way up the 3-month range around the trade"`, or "Sold …".
- **The unpriced line** goes under the chart when `unpricedCount > 0`: `"{n} order(s) for this stock have no price"`. Write "1 order … has no price" in the singular.
- **The claim editor** saves through `PUT /api/trade-calls/{messageId}/{symbol}`, then calls `mutate()` on the story. "Revert to parser" sends `DELETE`.

- [ ] **Step 1:** Build the page against fixture data. The live tables stay empty until Rollout.
  - Dump the owner payload of the Task 9 RKLB route test to `src/app/api/stocks/[ticker]/story/fixture-rklb.json`.
  - The story BFF route returns that fixture only when `process.env.NODE_ENV !== 'production'` and the URL has `?fixture=rklb`. For a guest role, it nulls `usd`, `quantity`, lot quantities and `minUsd` first.
  - Put the switch logic in `src/lib/trade-story/fixture.ts` as `fixtureFor(env: string, query: URLSearchParams, isOwner: boolean): TradeStory | null`. Add `fixture.test.ts` asserting that it returns null when `env === 'production'` and redacts for non-owners.
  - Run `npm run dev`.
- [ ] **Step 2: Visual check** in Chrome at 375 px, 768 px and 1280 px, as owner and as guest.
  - Check: no horizontal scroll; chart text at least 11 px; every marker focusable and with a tooltip; the gap connector labelled.
  - The guest view shows no "$… added", no review box and no editor.
  - Save screenshots to the scratchpad and compare them side by side with the mockup.
- [ ] **Step 3:** Run `npm test` and `npm run build`. Expected: PASS.
- [ ] **Step 4: Commit.** Message: `feat(trade-story): story view (chart, note panel, outcome strip, owner review and claim editor)`.

### Task 15: Entry points, stock-chart overlays, threshold setting

**Files:**
- Modify:
  - `src/components/trade/BlossomTradeCard.tsx`. Wrap the card in a `Link` to the story when `trade.source === 'order'`. For `source === 'activity'`, link to `/stock/{T}/story?at={tradeDate}&side={BUY|SELL}`. The story index route resolves `at` and `side` to the nearest in-scope trade of that side within 2 calendar days, or shows the empty state.
  - `src/app/portfolio/orders/page.tsx:118,218`. Each row links to `/stock/{T}/story/{brokerageOrderId}`; the symbol link stays.
  - `src/components/stock/StockChart.tsx`:
    - Add note markers (`shape: 'circle'`, `#F4B740` for own notes and `#8A93A8` for relayed ones, `position: 'aboveBar'`), merged with the order markers via `setMarkers` and sorted by time.
    - Clicking a note marker goes to `/stock/{T}/story?note={id}`, which opens the trade whose default note it is, or else the nearest trade.
    - Clicking an order marker goes to that order's story.
    - Add a "Show my levels" toggle. It draws the latest scored own note's levels as dashed `createPriceLine`s (`#A7B1FF`, with titles from the claim labels). It is off by default.
  - `src/app/settings/page.tsx`, inside the `isOwner` block. Add a "Trade stories" section with a dollar input for the threshold. Save with the same pending/error pattern as `handleBucketChange`.
- Test: `src/lib/trade-story/entry.test.ts`, for `resolveStoryTarget(trades, {at, side, note})` in a new `src/lib/trade-story/entry.ts`.

- [ ] **Step 1: Write the failing test** `resolveStoryTarget`. Cover: nearest same-side trade within 2 days; none → null; a note id → the trade with that `defaultNoteId`, else the nearest trade by time.
- [ ] **Step 2: Run** `npm test`. Expected: FAIL.
- [ ] **Step 3: Implement** the helper and the UI changes.
- [ ] **Step 4:** Run `npm test` and `npm run build`. Check at 375 px that the cards, rows and stock chart still lay out.
- [ ] **Step 5: Commit.** Message: `feat(trade-story): open stories from trade rows and chart; note markers and levels on the stock chart; owner threshold setting`.

## Phase 5 — Verification and rollout

### Task 16: Whole-branch verification

- [ ] **Step 1: Run** the backend suite: `.venv/Scripts/python -m pytest tests -q -m "not openai and not integration"`. Expected: no new failures beyond the known environmental ones.
- [ ] **Step 2: Run** the frontend: `npm test` and `npm run build`. Expected: PASS.
- [ ] **Step 3: Request a whole-branch code review.** Use superpowers:requesting-code-review, covering both repos' `feat/trade-stories`. Fix the findings.
- [ ] **Step 4: Update the docs.** In `docs/plans/2026-11-12-next-round-backlog.md`, the G row becomes "built, awaiting rollout". Add the data bugs fixed here. Write the ledger at `.superpowers/sdd/2026-11-20-trade-stories/progress.md`.
- [ ] **Step 5: Commit** in each repo.

### Rollout (Qais runs these, or says yes and Claude runs them)

The live-database steps are in order and each one writes. Every script runs `--dry-run` first, and the counts are shown before `--apply`.

**Before the deploy (read-only checks):**
- Every `discord_messages."timestamp"` must cast to `timestamptz`. Task 7 reads it with `::timestamptz` in the
  stock profile and ideas, sentiment, chat, people, profiles, the orchestrator, the orders view and the story, so one
  bad row turns those routes into 500s for everyone. Expected: `0`.
  ```sql
  SELECT count(*) FROM discord_messages
  WHERE "timestamp" IS NOT NULL AND "timestamp" !~ '^\d{4}-\d{2}-\d{2}T';
  ```
  If it is not 0, list the rows (`SELECT message_id, "timestamp" ... LIMIT 20`) and fix them before deploying.

0. **Deploy the backend code and apply 081 in the same window, before the next 01:00 nightly.**
   - Otherwise the old collector writes shifted rows on top of the corrected ones.
   - Order: disable `nightly-pipeline.timer`, deploy the backend, apply 081 and 082, run steps 2–5, then re-enable the timer.
   - The frontend can deploy any time after this.
1. Apply migrations 081 and 082 with `python scripts/deploy_database.py`. **Check afterwards:** `SELECT extract(isodow FROM date), count(*) FROM ohlcv_daily GROUP BY 1` shows only 1–5. A single RKLB fill check: `2025-08-20` close sits inside that day's high–low. 082 also created `trade_call_overrides`: `SELECT count(*) FROM trade_call_overrides` returns 0 (`validate_pre_push.py` lists it with the other key tables).
2. Run `backfill_yahoo_ohlcv.py --all-traded --start 2020-12-01`: dry run, then `--apply`. **Before `--apply`,** read the dry run's symbol list for crypto names (SOL, BTC, ETH, LINK, DOT, DOGE...). The script drops the shared `_CRYPTO_SYMBOLS` set, so none should appear; one that does is a symbol that set is missing, and must not be applied (Yahoo would store an unrelated equity's bars under it). This full-history run is manual; the nightly only runs `--recent-days 10`.
3. Run `check_price_health.py --days 2000`. Review the missing days and unexplained moves together before going on.
4. Run `recover_order_prices.py`: dry run, then `--apply`. Report how many of the 266 recovered.
5. Run `refresh_trade_stories.py` as a dry run first (the default: `sync_parser_calls(apply=False)` and `refresh_scores(apply=False)`), check the call and verdict counts, then `refresh_trade_stories.py --apply`. The nightly passes `--apply`.
   Then a real-database dry run of `refresh_scores` alone (nothing written), which should now find every call scored
   at the current prices version: `python -c "from src.trade_story.scoring import refresh_scores; print(refresh_scores())"`.
   Expected: `stale` is 0, `calls` matches the sync count. (Before the first `--apply` the call sync has inserted
   nothing, so the dry run in this step reports the parser rows to insert, not scores.)
6. Real-data check: open the RKLB story (the owner's trade 2 of 6) and compare it with the mockup verdicts; then open GDXD and SMST to confirm the split handling.
7. Deploy the backend and frontend through the usual push and merge, which Qais does.
8. **Real-page checks the tasks could not do** (tests and the fixture covered the logic, not a live browser):
   - The story page's TopBar and back link, and Schibsted Grotesk loading (no fallback font flash, no monospace digits).
   - Live saves as owner: a trade review, a claim edit and revert, and the threshold in Settings (Trade stories section).
   - The guest view, signed in as `guest`: no `$`, no share counts, no raw order ids in the URL; links from Recent Trades
     and the orders page open the right trade.
   - The orders page's story links, the note and trade marker clicks on the story chart, and the stock chart with
     "Show my levels" on (including the hint when the latest note is outside the chart period).
9. **Optional, if the timing routes are slow** after the `::timestamptz` switch (feed, sentiment):
   an expression index on `(("timestamp")::timestamptz)`. Postgres rejects a plain `text::timestamptz` in an index
   (the cast is not IMMUTABLE: it depends on the session's DateStyle and TimeZone), so wrap it in an IMMUTABLE SQL
   function for the ISO strings the column holds, and query through the same function:
   ```sql
   CREATE FUNCTION discord_ts(t text) RETURNS timestamptz LANGUAGE sql IMMUTABLE AS $$ SELECT t::timestamptz $$;
   CREATE INDEX CONCURRENTLY idx_discord_messages_ts ON discord_messages (discord_ts("timestamp"));
   ```
   Check `EXPLAIN ANALYZE` on the feed query before and after; skip it if the routes are fast enough.
