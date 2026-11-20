# Note Reads Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:**
- Read each of Qais's own Discord messages correctly, per stock, using surrounding context.
- Give every read a confidence that decides whether it's used, flagged or held.
- Let Qais confirm or fix reads in one owner-only queue, with corrections that feed back in as examples and as an answer key.
- Pick between two reading approaches by measuring both against his answers.

**Architecture:**
- A new `src/reads/` package does the work in order: candidate stocks, context gathering, examples, reader A or B, confidence caps, storage.
- `note_reads` is the source of truth.
- Each message's `discord_parsed_ideas` rows and `trade_calls` (`extractor_v2`) are regenerated from its current reads, so existing consumers keep working.
- Owner-only `/reads` routes serve the review queue page.
- Evaluation scripts draw a 150-message sample, draft reads for Qais to label, run the bake-off and score it.
- A setting names the active approach. Until one is chosen, the old batch parser keeps handling everything.

**Tech Stack:**
- FastAPI and pydantic v2.
- OpenAI Python SDK. Realtime calls use `client.responses.parse(..., text_format=Model)`, as `src/nlp/openai_parser.py:1089` does. The Batch API is used only for the history re-read.
- Postgres through `src.db.execute_sql`, and pytest with the conftest DB guard.
- Frontend: Next 14.2, SWR, Tailwind, vitest (node, pure logic).

**Spec:** `docs/superpowers/specs/2026-11-20-note-reads-design.md`. The settled list in its last section is binding.

**Repos and branches:**
- Backend worktree `C:\github\dev\LLM-portfolio-note-reads`, branch `feat/note-reads`. Created from `feat/trade-stories` mid-build; rebased in Task 0.
- Frontend `C:\github\dev\LLM-portfolio-frontend\frontend`: create `feat/note-reads` from the finished `feat/trade-stories` in Task 13.

## Global Constraints

- Never read or print `.env`. Never loosen `.claude/hooks/robinhood_readonly_guard.py`. Never commit `data/security-review-2026-11-10.md`.
- **No live-DB writes and no OpenAI calls during implementation.**
  - Tests mock `execute_sql` and the OpenAI client.
  - Every script that writes or spends defaults to `--estimate` or `--dry-run`. Writing takes `--apply`; spending takes `--run`.
  - Paid steps happen only in Rollout, after Qais says yes to a printed dollar estimate.
- **Qais's own messages:** use `owner_message_sql()` from `src/trade_story/calls.py`. It is author id `419660638881579028` (or author `qmy.y` when the id is null), not a bot, not a command, and not `market-sims`.
- **Message time** is `dm."timestamp"::timestamptz`, never `created_at`.
- **Read fields and allowed values.**
  - role: `call`, `comparison`, `relayed`, `mention`, `market`.
  - stance: `bullish`, `bearish`, `neutral`, `mixed`.
  - action: `buy`, `add`, `hold`, `trim`, `sell`, `watch`, `short`, `hedge`, `none`.
  - status: `auto`, `unconfirmed`, `held`, `confirmed`, `fixed`, `rejected`.
  - levels use the existing shape `{kind: entry|target|support|resistance|stop, value, low, high, qualifier}`.
- **Confidence tiers.** `auto` at 0.80 or above, `unconfirmed` from 0.50 up to 0.80, `held` below 0.50. The thresholds come from `owner_settings` keys `read_auto_min` (default `0.8`) and `read_unconfirmed_min` (default `0.5`).
- **Caps on the model's confidence:**
  - a stock not named in the message text and settled only by context: at most 0.70, doubt `"stock not named in the message"`;
  - context sources that disagree: at most 0.50, doubt `"context points to different stocks"`;
  - no evidence at all: `held`, doubt `"no stock found"`.
- **Re-reading never replaces** a `confirmed` or `fixed` read (spec settled #6).
- **Mapping to `discord_parsed_ideas`** (spec settled #2):
  - `call` writes a normal idea;
  - `relayed` writes `attribution_kind='external_person'`, or `'institution'` plus the 13F fields for 13F digests;
  - `comparison` and `mention` write direction `neutral` and action `none`;
  - `market` writes `primary_symbol` null;
  - `held` and `rejected` write nothing.
- **Time-horizon buckets:** intraday or days → `scalp`; weeks up to 5 months → `swing`; 6 months or more, or "long term" → `long_term`; anything else → `unknown`.
- **Context limits** (spec), applied in this order:
  1. the reply target;
  2. up to 5 prior same-channel messages within 6 h;
  3. linked Discord messages;
  4. embed titles and descriptions, then fetched page titles for links with no embed;
  5. own fills within ±3 trading days of the post;
  6. own fills within ±2 calendar days for each candidate stock;
  7. the latest current read per candidate within 120 days.
- **Examples:** up to 6 corrections, ranked by same symbol, then same channel, then text similarity. Leave-one-out when scoring.
- **Evaluation sample strata** (sum 150), drawn at random and excluding `market-sims`:

  | Stratum key | Count |
  |---|---|
  | `old_short` (2025, ≤ 160 characters) | 30 |
  | `new_long` (Oct 2026 or later, ≥ 500 characters) | 30 |
  | `followup` (reply, or ≤ 160 characters with no cashtag or known symbol) | 20 |
  | `link_only` | 20 |
  | `medium` (161–499 characters) | 20 |
  | `relayed` (an existing idea has `attribution_kind` `external_person` or `institution`) | 15 |
  | `company_name` (names a company from `symbols.description` or the aliases, with no cashtag) | 15 |

  Draw strata in that order, without reuse.
- **Bake-off weights:** stock assignment 35, stance 20, role 15, levels 15, action 10, time frame 5. A level matches when its kind is equal and its value is within 1%. The cheaper approach wins when the headline scores are within 2 points. The regression gate fails a change that drops more than 2 points.
- **Models.** The reader is `gpt-5.1-2025-11-13`, the same as today's main. B's stock-finding pass uses `gpt-5-mini-2025-08-07`.
- **Prices** live in one table in `src/reads/llm.py`. Read them off OpenAI's pricing page at implementation time, with the date in a comment. Never guess them; if the page can't be reached, report NEEDS_CONTEXT.
- **Owner-only.** Every `/reads` route, held reads, `doubt_reason`, `context_used` and review state are owner-only. Add `"/reads"` to `OWNER_ONLY_PREFIXES`.
- Commit locally. Messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **A message about several stocks, re-read after Qais fixed one of them.** The fixed stock's read stays as it is, and only the others are replaced. Task 8 adds `test_reread_keeps_fixed_symbol_replaces_others`.
2. **A link-only or empty message** (no text, an embed only, or a dead link). It gets a `mention` or `market` read, or none, and never an exception. A page-title fetch that times out must not stall the nightly job. Task 4 adds `test_dead_link_times_out_and_is_cached`.
3. **A stock written as a company name or a common word** ("Apple", "AI", "ALL", "IT"). Candidates must not treat common words as tickers unless they're cashtags. Task 4 adds `test_common_words_not_candidates`.
4. **A relayed 13F digest naming 10 or more stocks.** One `relayed` read per stock with `institution` attribution, and none read as Qais's own call. Task 3 adds `test_13f_digest_maps_to_institution_relays`.
5. **A guest viewing a stock page during the re-read.** They never see held reads, never see a message with half its ideas written, and mention counts don't drop for comparisons. Task 8 adds `test_compat_write_is_atomic_and_skips_held`.

---

### Task 0: Rebase on finished trade stories

- [ ] **Step 1:** Wait until `feat/trade-stories` has finished all 16 tasks (its ledger is `C:\github\dev\LLM-portfolio-project\.superpowers\sdd\2026-11-20-trade-stories\progress.md`). Then, in the worktree, run `git rebase feat/trade-stories`. Expected: a clean rebase, since this branch only adds docs.
- [ ] **Step 2:** From the worktree folder, run `../LLM-portfolio-project/.venv/Scripts/python -m pytest tests -q -m "not openai and not integration"`. The worktree has no venv of its own. Expected: the same result as trade stories' final run.
- [ ] **Step 3:** Confirm that `src/trade_story/calls.py` exports `owner_message_sql` and `sync_parser_calls`, and that `app/routes/trade_review.py` has `PUT` and `DELETE /trade-calls/{message_id}/{symbol}`. Record the result in the ledger.

### Task 1: Tables, plus market-sims marked out

**Files:**
- Create: `schema/083_note_reads.sql`
- Modify: `src/expected_schemas.py`, `scripts/validate_pre_push.py`
- Test: `tests/test_note_reads_schema.py`

**Interfaces (produces):**

| Table | Columns |
|---|---|
| `note_reads` | `id bigserial PK`, `message_id text NOT NULL`, `symbol text` (null for `market`), `role`, `stance`, `action` (CHECKs from Global Constraints), `levels jsonb NOT NULL DEFAULT '[]'`, `horizon_text text`, `time_horizon text`, `thesis text`, `confirms text[] DEFAULT '{}'`, `breaks text[] DEFAULT '{}'`, `bet_group text`, `passage text`, `labels text[] DEFAULT '{}'`, `instrument text`, `option_type text`, `strike numeric`, `expiry date`, `premium numeric`, `attribution_kind text`, `thesis_bucket text`, `filing_type text`, `filing_period text`, `institution_name text`, `confidence numeric NOT NULL`, `doubt_reason text`, `context_used jsonb NOT NULL DEFAULT '[]'`, `approach text NOT NULL` (`A`, `B` or `owner`), `model text`, `prompt_version text`, `status text NOT NULL` (CHECK), `is_current boolean NOT NULL DEFAULT true`, `reviewed_at timestamptz`, `created_at timestamptz DEFAULT now()`. Partial unique index on `(message_id, coalesce(symbol,''))` WHERE `is_current`. Index on `(status)` WHERE `is_current`. |
| `read_corrections` | `id bigserial PK`, `message_id text NOT NULL`, `symbol text`, `action text NOT NULL CHECK (action IN ('confirm','fix','reject','not_about_stocks'))`, `before jsonb`, `after jsonb`, `source text NOT NULL CHECK (source IN ('queue','trade_story','migration'))`, `created_at timestamptz DEFAULT now()` |
| `eval_items` | `message_id text PK`, `stratum text NOT NULL`, `draft_approach text` (`A`, `B` or null), `drawn_at timestamptz DEFAULT now()` |
| `eval_runs` | `id bigserial PK`, `approach text NOT NULL`, `model text NOT NULL`, `prompt_version text NOT NULL`, `started_at`, `finished_at`, `cost_usd numeric`, `scores jsonb` |
| `eval_candidates` | `run_id bigint REFERENCES eval_runs ON DELETE CASCADE`, `message_id text`, `reads jsonb NOT NULL`, `cost_usd numeric`, `latency_ms int`; PK `(run_id, message_id)` |
| `link_titles` | `url text PK`, `title text`, `fetched_at timestamptz DEFAULT now()`, `ok boolean NOT NULL` |

- RLS is enabled on all six tables.
- Seed `owner_settings`: `('read_auto_min','0.8')`, `('read_unconfirmed_min','0.5')` and `('reads_active_approach','null')`, each with `ON CONFLICT DO NOTHING`.
- Data change for `market-sims` (spec goal 7):
  - `UPDATE discord_messages SET parse_status='skipped', error_reason='market_sims' WHERE channel ILIKE '%market-sims%'`;
  - `UPDATE discord_parsed_ideas SET is_noise = true WHERE message_id IN (SELECT message_id FROM discord_messages WHERE channel ILIKE '%market-sims%')`.

- [ ] **Step 1: Write the failing test** `test_note_reads_tables_parse`. Use `schema_columns()` from `tests/test_no_leak_sweep.py`; assert the column sets and that both market-sims statements are present.
- [ ] **Step 2: Run** it. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** it plus `tests/test_no_leak_sweep.py`. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(db): note reads, corrections, evaluation and link-title tables; market-sims marked skipped`.

### Task 2: Market-sims never parsed again

**Files:** Modify `scripts/nlp/build_batch.py:71` (`get_pending_messages`), `src/nlp/preclean.py:1079` (`should_skip_message`) · Test: `tests/test_market_sims_skip.py`

- [ ] **Step 1: Write the failing tests.**
  - `test_should_skip_market_sims`: `should_skip_message("!buy mrvl 3", {"channel": "market-sims"}) == (True, "market_sims")`.
  - `test_pending_query_excludes_market_sims`: the captured SQL contains `channel NOT ILIKE '%market-sims%'`.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** them plus `tests/test_nlp_batch.py`. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `fix(nlp): never parse the market-sims channel`.

### Task 3: Read model and compatibility mapping

**Files:** Create `src/reads/__init__.py`, `src/reads/schema.py`, `src/reads/compat.py` · Test: `tests/test_reads_schema.py`

**Interfaces (produces):**
```python
class StockRead(BaseModel):   # pydantic v2, strict enums from Global Constraints
    symbol: str | None; role: Role; stance: Stance; action: Action; levels: list[Level]
    horizon_text: str | None; thesis: str | None; confirms: list[str]; breaks: list[str]
    bet_group: str | None; passage: str; labels: list[TradingLabel]; instrument: str | None
    option_type: str | None; strike: float | None; expiry: date | None; premium: float | None
    attribution_kind: str | None; thesis_bucket: str | None; filing_type: str | None
    filing_period: str | None; institution_name: str | None; confidence: float
class MessageRead(BaseModel): reads: list[StockRead]; not_about_stocks: bool
def horizon_bucket(text: str | None) -> str                      # Global Constraints mapping
def to_compat_ideas(message: Mapping, reads: list[dict]) -> list[dict]  # rows for discord_parsed_ideas via parsed_idea_to_db_row
```
- `Level`, `Action` and `TradingLabel` are reused from `src/nlp/schemas.py`.
- `to_compat_ideas` takes stored read rows (dicts with `status`) and skips `held` and `rejected`.
- Compatibility rows use `prompt_version = READS_PROMPT_VERSION`, defined in `src/reads/prompts/__init__.py` as `"reads-v1"`.
- `idea_index` counts up in read order. `idea_text` is the `passage`. `idea_summary` is the thesis, or the first 160 characters of the passage. `direction` is the stance.

- [ ] **Step 1: Write the failing tests.**
  - `test_horizon_bucket`, parametrized: `"swing"` → `swing`; `"12-mo / long term"` → `long_term`; `"next few days"` → `scalp`; `"3 months"` → `swing`; `None` → `unknown`.
  - `test_compat_mapping_by_role`: one read per role, plus one `held` read. Check the rows:
    - `call` → direction from the stance;
    - `comparison` → `neutral`/`none`;
    - `relayed` → `external_person`;
    - `market` → `primary_symbol` None;
    - `held` → no row.
  - `test_13f_digest_maps_to_institution_relays`: 10 relayed reads with `attribution_kind='institution'` and `institution_name='Pershing Square'` give 10 rows, all `institution`, and none with `attribution_kind='self'`.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** them. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(reads): per-stock read model and mapping to parsed ideas`.

### Task 4: Candidate stocks, context gathering, link titles

**Files:** Create `src/reads/candidates.py`, `src/reads/context.py`, `src/reads/link_titles.py` · Test: `tests/test_reads_candidates.py`, `tests/test_reads_context.py`

**Interfaces (produces):**
```python
@dataclass(frozen=True)
class Candidate: symbol: str; how: str      # "cashtag" | "symbol" | "company_name" | "context"
def known_symbols() -> frozenset[str]        # own traded symbols ∪ symbols.ticker where is_supported; cached 1 h
def company_names() -> dict[str, str]        # lowercased name/alias -> ticker: symbols.description, symbol_aliases, preclean.ALIAS_MAP
def candidate_symbols(text: str) -> list[Candidate]
@dataclass(frozen=True)
class ContextItem: kind: str; id: str; text: str; at: datetime | None
    # kind ∈ reply, prior, linked_message, embed, link_title, fill, prior_read
@dataclass(frozen=True)
class Context: items: list[ContextItem]; candidates: list[Candidate]
def gather_context(message: Mapping) -> Context    # applies Global Constraints order and limits
def title_for(url: str, *, timeout_s: float = 4.0) -> str | None   # cached in link_titles (ok=false cached too)
```
- A bare uppercase word counts as a candidate only when it is in `known_symbols()` **and** is not in `src/nlp/preclean.py`'s reserved and stop-word lists (`is_reserved_signal_word`).
- Words of 1–2 letters count only as cashtags.
- Discord message links match `discord.com/channels/<g>/<c>/<message_id>`, and the content comes from `discord_messages`.
- `title_for` reads `<title>` or `og:title` from at most 200 KB, with a generic User-Agent `LLM-portfolio-link-preview/1.0`. It never sends cookies, follows at most 3 redirects, and skips hosts in `{"discord.com","cdn.discordapp.com"}`.

- [ ] **Step 1: Write the failing tests.**
  - `test_common_words_not_candidates`: `"AI is IT for ALL"` gives `[]`; `"$AI"` gives `[AI cashtag]`.
  - `test_company_name_candidate`: `"Nvidia looks strong"` gives `[NVDA company_name]`, with the symbols table mocked.
  - `test_context_order_and_limits`: a reply plus 7 prior messages gives the reply first and 5 prior messages, all within 6 h.
  - `test_fills_window_for_bull_example`: a post on 2025-04-14 and a BULL buy on 2025-04-11 put a `fill` item in context and a context candidate BULL.
  - `test_dead_link_times_out_and_is_cached`: a mocked timeout gives None, writes one `link_titles` row with `ok=false`, and makes no second fetch.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** them. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(reads): candidate stocks, message context and cached link titles`.

### Task 5: Confidence caps and status

**Files:** Create `src/reads/confidence.py` · Test: `tests/test_reads_confidence.py`

**Interfaces (produces):**
```python
def thresholds() -> tuple[float, float]           # (auto_min, unconfirmed_min) from owner_settings, defaults 0.8/0.5
def apply_caps(read: StockRead, message_text: str, ctx: Context) -> tuple[float, str | None]
def status_for(confidence: float, auto_min: float, unconfirmed_min: float) -> str
```
- [ ] **Step 1: Write the failing tests** `test_caps`, parametrized over:
  - named in text at 0.9 → (0.9, None);
  - context only at 0.9 → (0.7, "stock not named in the message");
  - two context candidates disagreeing at 0.9 → (0.5, "context points to different stocks");
  - no evidence → (0.0, "no stock found");
  - a `market` read is never capped.

  Also `test_status_for_boundaries`: 0.80 → auto; 0.7999 → unconfirmed; 0.50 → unconfirmed; 0.4999 → held.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** them. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(reads): confidence caps and status tiers`.

### Task 6: Example retrieval

**Files:** Create `src/reads/examples.py` · Test: `tests/test_reads_examples.py`

**Interfaces (produces):**
```python
@dataclass(frozen=True)
class Example: message_text: str; final_reads: list[dict]
def similar_corrections(text: str, symbols: list[str], channel: str | None, *, k: int = 6,
                        exclude_message_id: str | None = None) -> list[Example]
```
- Rank by: same symbol first, then same channel, then token-set Jaccard similarity of lowercased words. This is computed in Python over the latest correction per message, a few hundred rows.
- **Ruling:** Python similarity replaces `pg_trgm`. The extension isn't installed, and the set is small. If wrong, swapping in `pg_trgm` later is a one-file change.
- The final reads are the message's current `confirmed` or `fixed` reads.

- [ ] **Step 1: Write the failing tests.**
  - `test_rank_symbol_then_channel_then_text`.
  - `test_leave_one_out`: the excluded message never appears.
  - `test_k_cap`.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** them. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(reads): retrieve similar past corrections as examples`.

### Task 7: Readers A and B, and the OpenAI wrapper

**Files:**
- Create: `src/reads/llm.py`, `src/reads/prompts/__init__.py`, `src/reads/prompts/reader.md`, `src/reads/prompts/finder.md`, `src/reads/reader_a.py`, `src/reads/reader_b.py`, `src/reads/pipeline.py`
- Test: `tests/test_reads_readers.py`

**Interfaces:**
- Consumes Tasks 3–6.
- Produces:
```python
@dataclass(frozen=True)
class Usage: model: str; input_tokens: int; output_tokens: int; cost_usd: float
def call_structured(model: str, system: str, user: str, out: type[T], *, client=None) -> tuple[T, Usage]
def estimate_cost(model: str, input_chars: int, output_tokens: int) -> float     # 4 chars/token, PRICES table
@dataclass(frozen=True)
class ReadRun: reads: list[StockRead]; usage: list[Usage]; approach: str; model: str; prompt_version: str
               context_used: list[dict]   # [{"kind": ..., "id": ...}] for the items sent to the model; save_run stores it on every read
def read_a(message: Mapping, ctx: Context, examples: list[Example], *, client=None) -> ReadRun
def read_b(message: Mapping, ctx: Context, examples: list[Example], *, client=None) -> ReadRun
def read_message(message: Mapping, approach: str, *, client=None, exclude_examples_for: str | None = None) -> ReadRun
    # gather_context -> similar_corrections -> read_a|read_b -> apply_caps per read
```
- **Prompt content:**
  - `reader.md`: the goal-1 field definitions, role rules, the "confirms/breaks" extraction and the bet-group rule.
  - The user message lays out, in order: the message, its numbered context items with their kinds, the candidate list, then the examples.
  - `READS_PROMPT_VERSION` is bumped whenever a prompt file changes.
- **B's flow:**
  1. `finder.md` on `gpt-5-mini` returns `[{symbol, passage}]`. The message and candidates go in.
  2. Then one `reader.md` call per passage, using context filtered to that symbol plus shared items (reply, prior messages).
  3. All reads are returned together.

- [ ] **Step 1: Write the failing tests.** Use a fake client that records requests and returns canned parsed objects.
  - `test_read_a_sends_context_examples_and_schema`: the request has one user turn containing the context item text and the example text, and `text_format is MessageRead`.
  - `test_read_b_calls_finder_then_reader_per_passage`: 2 passages give 3 calls; the finder model is `gpt-5-mini-2025-08-07`.
  - `test_caps_applied_after_model`.
  - `test_usage_cost_sums`.
  - `test_pipeline_leave_one_out_passes_exclude`.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.** Fill `PRICES` from OpenAI's pricing page, with the date in a comment.
- [ ] **Step 4: Run** them. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(reads): approach A and B readers with usage and cost tracking`.

### Task 8: Storing reads, compatibility writes, trade-calls sync

**Files:** Create `src/reads/store.py` · Modify `src/trade_story/calls.py` (add `sync_read_calls`) · Test: `tests/test_reads_store.py`

**Interfaces:**
- Consumes `to_compat_ideas` (Task 3), `status_for` and `thresholds` (Task 5), and `ReadRun` (Task 7).
- Produces:
```python
def current_reads(message_id: str) -> list[dict]
def save_run(message: Mapping, run: ReadRun) -> dict   # {"kept": n, "replaced": n, "skipped_reviewed": [symbols]}
def rewrite_compat(message_id: str, conn) -> None      # delete + insert this message's discord_parsed_ideas from current reads
def sync_read_calls(message_id: str, conn) -> None     # trade_calls: delete this message's parser_v1/extractor_v2 rows, insert extractor_v2 from current non-held/non-rejected reads (reuse calls_from_idea on the compat rows)
```
- `save_run` works in **one transaction**, with `pg_advisory_xact_lock(hashtext(message_id))`:
  1. For each new read, if the current read for `(message_id, symbol)` is `confirmed` or `fixed`, keep it. Otherwise mark the old read `is_current=false` and insert the new one with a status from `status_for`.
  2. Mark current `auto`, `unconfirmed` and `held` reads for symbols absent from the run as `is_current=false`.
  3. Run `rewrite_compat` and `sync_read_calls`.
- `rewrite_compat` deletes that message's `discord_parsed_ideas` rows regardless of their `review_status`. The reads are now the truth: the curate endpoint is closed for own messages in Task 10, and every `review_status` is `'unreviewed'` today. Note this in a code comment.

- [ ] **Step 1: Write the failing tests.**
  - `test_reread_keeps_fixed_symbol_replaces_others`.
  - `test_absent_symbols_retired`.
  - `test_compat_write_is_atomic_and_skips_held`: if a raise is injected during the insert, nothing changes; held reads produce no idea.
  - `test_sync_read_calls_extractor_v2`.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** them plus `tests/test_trade_story_calls.py`. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(reads): store runs without touching reviewed reads; regenerate ideas and trade calls`.

### Task 9: Review actions and migrating claim edits

**Files:** Create `src/reads/review.py` · Test: `tests/test_reads_review.py`

**Interfaces (produces):**
```python
def confirm(message_id: str, symbols: list[str | None], source: str = "queue") -> None
def fix(message_id: str, symbol: str | None, new: StockRead, source: str = "queue") -> None  # status fixed, approach owner, confidence 1.0
def reject(message_id: str, symbols: list[str | None], source: str = "queue") -> None
def not_about_stocks(message_id: str, source: str = "queue") -> None   # rejects all current reads
def claims_to_read(current: dict | None, claims: list[dict]) -> StockRead  # trade-story claims -> read (direction->stance, others->levels)
def migrate_owner_calls(*, apply: bool = False) -> dict   # every trade_calls source='owner' group -> fix(..., source="migration"); then delete owner rows
```
- Each action writes one `read_corrections` row (`before` and `after` as JSON), sets `reviewed_at`, then calls `rewrite_compat` and `sync_read_calls`, all in one transaction.

- [ ] **Step 1: Write the failing tests.**
  - `test_confirm_writes_correction_and_keeps_fields`.
  - `test_fix_sets_owner_and_full_confidence`.
  - `test_reject_removes_compat_rows`.
  - `test_claims_to_read_mapping`: direction −1 gives bearish; zone 21–23 gives an entry level with low 21 and high 23; an empty claim list gives a read with no levels and stance neutral.
  - `test_migrate_owner_calls_dry_run_counts_only`.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** them. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(reads): review actions and claim-edit migration`.

### Task 10: Owner API, curate lock, trade-story editor rewire

**Files:**
- Create: `app/routes/reads.py`
- Modify: `app/main.py`, `app/access.py` (add `"/reads"`), `app/privacy.py` if any guest model changes (none expected), `app/routes/ideas.py:621-678`, `app/routes/trade_review.py` (`PUT`/`DELETE /trade-calls/...`)
- Test: `tests/test_reads_routes.py`, `tests/test_access_matrix.py`

**Interfaces (produces):**
- `GET /reads/queue?tab=queue|sample&limit=25&cursor=`. Returns items `{messageId, postedAt, channel, text, context: [ContextItem], reads: [read + status, confidence, doubtReason]}`.
  - The queue tab holds messages with any current `unconfirmed` or `held` read, sorted by the lowest confidence ascending, then `postedAt` descending.
  - The sample tab holds the `eval_items` without a reviewed read, in draw order.
- `GET /reads/count` → `{queue: int, sampleDone: int, sampleTotal: int}`.
- `POST /reads/{message_id}/confirm` with body `{symbols: list[str|null] | null}`. Null means all current reads.
- `PUT /reads/{message_id}/symbol/{symbol}` with body `StockRead`. Use `_` for a null symbol.
- `POST /reads/{message_id}/reject` with `{symbols}`, and `POST /reads/{message_id}/not-about-stocks`.
- The curate endpoint returns **409** `{"detail": "Your own notes are edited in the review queue."}` when the idea's message satisfies `owner_message_sql`.
- `PUT /trade-calls/{message_id}/{symbol}` now calls `fix(message_id, symbol, claims_to_read(current, claims), source="trade_story")`. `DELETE` restores the latest non-owner read for that symbol as current, keeping its original status, and writes a `read_corrections` row with action `fix`. If no non-owner read exists, it rejects the read instead.

- [ ] **Step 1: Write the failing tests.**
  - `test_guest_family_pending_403_on_reads`.
  - `test_queue_sorted_by_confidence`.
  - `test_sample_tab_progress`.
  - `test_curate_409_for_own_message_ok_for_others`.
  - `test_trade_call_put_writes_fixed_read`.
  - Add matrix rows for the new routes.
- [ ] **Step 2: Run** them plus `tests/test_no_leak_sweep.py` and `tests/test_access_matrix.py`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(api): owner review queue routes; own-note curation goes through reads; story editor writes reads`.

### Task 11: Sample, drafts, bake-off and scoring

**Files:**
- Create: `src/reads/scoring.py`, `scripts/reads/draw_sample.py`, `scripts/reads/draft_sample.py`, `scripts/reads/run_bakeoff.py`, `scripts/reads/score_bakeoff.py`
- Test: `tests/test_reads_scoring.py`, `tests/test_reads_scripts.py`

**Interfaces:**
- **`draw_sample.py [--apply] [--seed 20261120]`.** Fills `eval_items` with the strata from Global Constraints and sets `draft_approach` at random, `A` or `B`, per item. Dry run prints the counts per stratum.
- **`draft_sample.py [--estimate | --run]`.** Reads every undrafted item with its `draft_approach` through `read_message`, and saves through `save_run`, so the drafts appear in the sample tab. `--estimate` prints the total dollars and makes no calls.
- **`run_bakeoff.py --approach A|B [--model M] [--estimate | --run]`.** For every eval item that has a reviewed read, it calls `read_message(..., exclude_examples_for=message_id)` and writes `eval_runs` and `eval_candidates` only, never `note_reads`.
- **`score_bakeoff.py --runs R1,R2`** writes `docs/plans/2026-MM-DD-reads-bakeoff.md`. The report has a headline table and a per-stratum table, ending with the line "Winner: …" (the 2-point tie rule picks the cheaper approach).
- **`src/reads/scoring.py`** provides `score(candidates: dict[str, list[dict]], key: dict[str, list[dict]]) -> dict` with the keys:
  - `stock_precision`, `stock_recall`, `stock_f1`;
  - `role_acc`, `stance_acc`, `action_acc`, `levels_f1`, `horizon_acc`;
  - `auto_precision`;
  - `headline`, the weighted sum with stock assignment = `stock_f1`;
  - `by_stratum`.

  It also provides `winner(a: dict, b: dict, cost_a: float, cost_b: float) -> str`.
- The answer key is the current reads with status `confirmed` or `fixed`, plus messages marked not-about-stocks, counted as empty.

- [ ] **Step 1: Write the failing tests.**
  - `test_score_perfect_is_100`.
  - `test_level_within_1pct_matches`.
  - `test_wrong_symbol_hits_precision_and_recall`.
  - `test_winner_tie_prefers_cheaper`.
  - `test_draw_sample_strata_counts_and_no_reuse`, with `execute_sql` mocked.
  - `test_estimate_mode_makes_no_calls`: any client call raises.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** them. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `feat(reads): evaluation sample, drafts, bake-off runner and scoring report`.

### Task 12: Nightly reading, history re-read, regression gate

**Files:**
- Create: `scripts/reads/read_new_messages.py`, `scripts/reads/reread_history.py`, `scripts/reads/regression_gate.py`
- Modify: `scripts/nlp/build_batch.py:71`, `scripts/nightly_pipeline.py`
- Test: `tests/test_reads_pipeline.py`

**Interfaces:**
- **`reads_active_approach`** comes from `owner_settings`. While it is null, nothing changes: own messages keep going through the old batch, and `read_new_messages.py` exits 0 with "no approach chosen".
- **Once it is set:**
  - `get_pending_messages` excludes own messages, with `NOT (<owner_message_sql>)`.
  - `read_new_messages.py` reads own messages with `parse_status='pending'` synchronously, saves through `save_run`, and sets `parse_status='ok'`, or `'skipped'` with the reason from `should_skip_message` for bot commands and empty messages. Link-only messages are **not** skipped: they're read with their link context.
- **`reread_history.py --estimate | --submit | --ingest BATCH_ID`** uses the OpenAI Batch API for **approach A**, or for B's reader calls after a synchronous finder pass. It saves through `save_run`, which skips reviewed reads. Request ids are `read-{message_id}` (A) or `read-{message_id}-{symbol}` (B).
- **`regression_gate.py --approach X [--model M]`** scores the current reader against the answer key with leave-one-out. It exits 1 when the headline is more than 2 points below the last recorded `eval_runs` score for the active approach.
- **Nightly:** add `results["reads"] = run_script("scripts/reads/read_new_messages.py", [], 600)` right after Step 2 (NLP). It is non-critical.

- [ ] **Step 1: Write the failing tests.**
  - `test_noop_until_approach_chosen`.
  - `test_pending_excludes_own_when_active`.
  - `test_link_only_is_read_not_skipped`.
  - `test_reread_estimate_no_calls`.
  - `test_gate_fails_on_drop`.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full backend suite. Expected: no new failures.
- [ ] **Step 5: Commit.** Message: `feat(reads): nightly reading once an approach is chosen, batch re-read of history, regression gate`.

### Task 13: Frontend types, BFF routes, hooks

**Files:**
- Branch: `git switch -c feat/note-reads feat/trade-stories` in the frontend repo.
- Modify: `src/types/api.ts`, adding `StockReadView`, `ReadQueueItem`, `ReadCounts`.
- Create, all with `requireRole('owner')`:
  - `src/app/api/reads/queue/route.ts`
  - `src/app/api/reads/count/route.ts`
  - `src/app/api/reads/[messageId]/confirm/route.ts`
  - `src/app/api/reads/[messageId]/reject/route.ts`
  - `src/app/api/reads/[messageId]/not-about-stocks/route.ts`
  - `src/app/api/reads/[messageId]/symbol/[symbol]/route.ts`
- Create: `src/hooks/useReads.ts` with `useReadQueue(tab)` and `useReadCounts(enabled)`.

- [ ] **Step 1:** Implement.
- [ ] **Step 2:** Run `npm run build`. The route-guard check must pass. Expected: success.
- [ ] **Step 3: Commit.** Message: `feat(reads): review queue API types, BFF routes and hooks`.

### Task 14: Review queue page

**Files:**
- Create: `src/app/review/page.tsx`, `src/components/reads/ReadCard.tsx`, `src/components/reads/ReadEditor.tsx`, `src/lib/reads/keys.ts`
- Modify: `src/lib/middleware-rules.ts` (add `/review` owner-only, like `/credibility` at line 130); `src/components/layout/Sidebar.tsx` (item `{name: 'Review', href: '/review', ownerOnly: true}` with the count badge from `useReadCounts`)
- Test: `src/lib/reads/keys.test.ts`

**Interfaces:**
- `keys.ts` exports `reduceKey(state: QueueState, key: string): {state: QueueState; action: 'confirm'|'edit'|'reject'|'not_about_stocks'|null}`.
  - `c` confirm, `e` edit, `r` reject, `n` not about stocks, `j` next, `k` previous.
  - While the editor is open, every key except `Escape` is ignored.
  - Keys typed into an input are ignored.
- **Tabs:** "Queue (n)" and "Sample (done of 150)".
- **Hide the approach.** Neither tab ever shows which approach (`A` or `B`) or which model drafted a read. The API leaves out `approach` and `model` for sample items, so they can't anchor Qais. Add the backend test `test_sample_items_hide_approach` to Task 10.
- **Cards** show the quote in sans-serif with `pre-wrap`, the context list (collapsed by default, kind labels in plain words) and one row per read: role, stance, action, levels, time frame, thesis, confidence %, and the doubt reason in a muted line.
- **`ReadEditor` validates** the same field rules as the trade-story claim editor for levels, plus the allowed values for role, stance and action.
- **After any action,** call `mutate()` on the queue and the counts, then advance to the next card.
- **Empty queue:** "Nothing waiting. New notes that need a look will show up here."

- [ ] **Step 1: Write the failing tests** for `reduceKey`: each key gives its action; `j`/`k` move and clamp at the ends; keys are ignored while editing.
- [ ] **Step 2: Run** `npm test`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** Run `npm test` and `npm run build`. Then check the page in Chrome at 375 px and 1280 px as owner, against fixture data: a dev-only `fixture-reads.json` behind `process.env.NODE_ENV !== 'production'`, using the trade stories `fixtureFor` pattern, with a test that production ignores it. Also check that `/review` redirects a guest.
- [ ] **Step 5: Commit.** Message: `feat(reads): owner review queue with keyboard flow and sample progress`.

### Task 15: Whole-branch verification

- [ ] **Step 1:** Run the backend suite and the frontend `npm test` and `npm run build`. Expected: PASS.
- [ ] **Step 2:** Run a whole-branch review with superpowers:requesting-code-review. Fix the findings.
- [ ] **Step 3: Update the backlog.** In `docs/plans/2026-11-12-next-round-backlog.md`, C3 and C4 become "built, awaiting rollout". Then commit.

### Rollout (after trade stories' rollout; every paid or writing step is Qais's yes)

1. Apply migration 083. Check that `market-sims` messages show `parse_status='skipped'`.
2. Run `migrate_owner_calls` (dry run, then apply) for any trade-story claim edits.
3. Run `draw_sample.py`, then `--apply`.
4. Run `draft_sample.py --estimate`, **then the yes**, then `--run`.
5. Qais works the Sample tab (150 items).
6. Run `run_bakeoff.py --approach A --estimate` and `--approach B --estimate`, **then the yes**, then `--run` for both. Then run `score_bakeoff.py`, and the report goes to Qais.
7. Set `reads_active_approach` to the winner, or to a per-stratum split if Qais picks one; that would need a follow-up task.
8. Run `reread_history.py --estimate`, **then the yes**, then `--submit` and `--ingest`.
9. Watch the queue for a week, then run `regression_gate.py` monthly.
