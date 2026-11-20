# Note reads: parsing that understands Qais's notes (design)

Date: 11/20/2026. Repos: backend `C:\github\dev\LLM-portfolio-project`, frontend `C:\github\dev\LLM-portfolio-frontend`.
Builds on trade stories (`docs/superpowers/specs/2026-11-19-trade-stories-design.md`), which is being built now on
`feat/trade-stories`.

## Why

Qais (11/20): he wants "the site understanding my notes correctly and assigning them to the right stock with the right
read and interpretation and taking into account the context around the message when applicable". Eventually he also wants
"the site learning which of my calls actually work". That second goal comes **after** this project (11/20: "focus on getting
the reads right, with the track record coming after"), and it depends on this one, because a track record is only as good as
the reads under it.

Backlog items C3 and C4 (`docs/plans/2026-11-12-next-round-backlog.md`) asked for the same thing: "Test a few approaches side by
side on the same sample of messages and score them. Don't just tweak the prompt."

## What we found (live data, 11/20)

- Qais has **1,305 own messages**, excluding `market-sims` and bot rows. They are `author_id = '419660638881579028'`, plus 8
  rows with a null id and author `qmy.y`.
- His style changed:
  - 2025: short casual one-liners, 13F digests and quick takes.
  - Since Oct 2026: long structured markdown notes (average 744 characters), with headings, bull and bear cases, several
    stocks per note, price targets, and sections on what confirms or breaks the call.
- The current parser (`src/nlp/openai_parser.py`, nightly through `scripts/nlp/build_batch.py` → OpenAI Batch →
  `ingest_batch.py`) has these problems:
  - It reads every message **alone**. A context window exists only in `scripts/nlp/parse_messages.py` and is off by default.
  - It yields about 4 ideas per new long note against about 1.35 per old message.
  - The history was parsed by two different models (gpt-5-mini and gpt-5.1).
  - **405 messages** produced an idea with no stock. **132 ideas** name a stock that doesn't appear in the text; some are
    right, some wrong.
  - **300 link-only messages** are skipped (`url_only`). Link previews (`discord_messages.embeds`, captured since
    migration 077) hold useful titles and descriptions. Older link messages have none.
  - 94 messages are image-only (screenshots). They are out of scope here.
  - **No idea has ever been reviewed**: all 2,724 are `review_status = 'unreviewed'`.
  - `market-sims` (590 messages of paper-trade bot commands) is parsed as if it were opinion.
- Example of a message that needs context: Apr 14, 2025, "Thought I picked this up near highs @ $22 … got a share to ride
  forever". It names no stock. The message 4 minutes earlier has lost content, and his BULL buy at $23.28 on Apr 11 resolves it.

## Goals

1. **A correct read of every own message, per stock.** For each stock a message is about:
   - **role:** `call` (his view) · `comparison` (mentioned to compare, as ALAB in the ATEN/EXTR note) · `relayed`
     (someone else's call he passes on) · `mention` (interest without a view, for example a shared article);
   - **stance:** bullish · bearish · neutral · mixed;
   - **action:** buy · add · hold · trim · sell · watch · short · hedge · none;
   - **levels:** targets, buy zones, support, resistance, stops (same shape as today's `levels`);
   - **time frame**, if given (for example swing, 12-month, long term);
   - **thesis:** one or two lines;
   - **confirms / breaks:** what he said would confirm or break the call, where he wrote it;
   - **bet group:** stocks he treats as one bet (ATEN and EXTR) share a group id;
   - **the passage of the message the read is based on.**

   Messages about the market, macro or a sector with no single stock get one read with no symbol and role `market`.
2. **Context where it matters.** Before reading, gather:
   - the messages just before it in the same channel (any author);
   - the message it replies to;
   - the content of a Discord message it links to;
   - link-preview titles and descriptions;
   - Qais's own trades within a few days;
   - his latest earlier read on each candidate stock.

   Record which context items the read used.
3. **A best guess with a confidence, always** (Qais, 11/20). Thresholds are adjustable (Claude's call to start):

   | Confidence | Status | Effect |
   |---|---|---|
   | ≥ 0.80 | `auto` | used everywhere (scores, charts, stories, ideas, sentiment) |
   | 0.50–0.80 | `unconfirmed` | used everywhere, flagged, and queued for review |
   | < 0.50 | `held` | not used until confirmed; queued for review |

   After review a read is `confirmed`, `fixed` (edited by Qais) or `rejected` (never used).
4. **One owner-only review queue** on the site. Each item shows:
   - the message;
   - the context the read used;
   - the read per stock, with the confidence and the main reason for doubt.

   Actions are confirm, fix (inline editor), reject, and "not about stocks". The queue sorts by most uncertain, then newest.
   It is fast enough to clear about 150 items in 30–45 minutes, so it needs keyboard shortcuts. The trade-story claim editor
   and this queue are one source of truth: a fix in either place is recorded once and shows in both.
5. **Self-learning from corrections.**
   - Every confirm and fix is stored as a worked example (message, context, final read).
   - When reading a new message, the reader retrieves Qais's most similar past corrections (same stock, same channel,
     similar text) and includes them as examples.
   - Corrections also form the **answer key**: every change of prompt, model or approach is scored against it before it
     goes live, and a change that scores worse doesn't ship.
6. **Pick the approach by measurement (approach C, chosen by Qais 11/20).**
   - Build the shared pieces first: context, confidence, review queue, storage.
   - Draw a 150-message evaluation sample covering every style. Qais confirms or fixes its reads.
   - Run approaches A and B on it, score both against his answers, and keep the winner.
   - Re-read the full history (all 1,305 own messages) with the winner. The nightly job uses it for new messages.
7. **`market-sims` is never parsed** (Qais, 11/20). Exclude it at the parse step, and mark its existing ideas noise so nothing
   shows them.

## Non-goals

- The track-record report ("which calls work"). It comes next, built on these reads and the trade-story scoring.
- Reading screenshots (vision). It is a later add-on with its own cost estimate.
- Fine-tuning a model. Examples retrieved from corrections come first; fine-tuning is considered only if the answer key shows
  a plateau.
- Changing how other Discord members' messages are parsed. Only Qais's messages get the new reader; others' messages keep
  today's parser.
- New sources (iMessage, X, YouTube). Same reader later, not now.

## Anti-goals

- A confident wrong stock. A read assigning his view to the wrong stock is worse than no read, so confidence must drop when
  the stock isn't in the text and context doesn't settle it.
- Spending OpenAI money without an estimate and Qais's yes (standing rule).
- The queue becoming a chore: no item without a clear question, and no re-asking about something he already confirmed.
- Silently changing what guests see. Held and rejected reads never reach any viewer, and nothing else about guest privacy
  changes.

## Constraints

- **OpenAI.** Every paid run (draft reads for the sample, bake-off, full re-read) shows an estimate first and runs only on
  Qais's yes. Nightly reading of new messages continues within today's budget envelope.
- **Message time** is `discord_messages."timestamp"::timestamptz`, never `created_at`.
- **Privacy.** Reads of his own notes follow the guest-view rules already in place. Review state, confidence reasons, held
  reads and the queue are owner-only.
- **Compatibility.** The Ideas tab, sentiment, stock mention counts and trade-story `trade_calls` read
  `discord_parsed_ideas` today. They must keep working throughout.
- Local commits on feature branches only; Qais pushes and merges. No live-DB writes during the build; the Rollout steps
  are Qais's.

## Approaches (for how a message is read)

- **A. One pass, upgraded.** One call per message with the new output shape, the gathered context and the retrieved
  examples. Cheapest; the weak spot is long notes covering 4–6 stocks.
- **B. Two steps.** First find the stocks (rules plus a cheap pass) and split the message into one passage per stock. Then
  read each passage with context aimed at that stock. Likely more accurate on stock assignment and long notes; about 2–3× the
  calls.
- **C. Measure, then pick (chosen).** Build what A and B share, label a 150-message sample, run both, and keep the winner by
  score. A second model (for example Claude) can join the same test if Qais approves the cost.

## Decided design

### Storage

- **`note_reads`.** One row per (message, stock), or per message for a `market` read. Columns:
  - the goal-1 fields;
  - `confidence`, `doubt_reason`, `context_used` (jsonb list of `{kind, id}`);
  - `approach`, `model`, `prompt_version`;
  - `status` (auto · unconfirmed · held · confirmed · fixed · rejected), `reviewed_at`;
  - `is_current` (true for the live read of that message; older runs are kept for comparison).
- **`read_corrections`.** One row per review action: the read before, the read after, the action and the time. This is the
  example bank and the audit trail.
- **`eval_items`.** The 150 sampled message ids and their stratum. The answer key is their confirmed or fixed reads.
- **`eval_runs` and `eval_candidates`.** One row per (run, approach, model, message), holding the read it produced, its cost
  and its time, plus a scored summary per run. Bake-off output never touches `note_reads`.
- **Compatibility.** Whenever a message's current reads change, rewrite that message's `discord_parsed_ideas` rows from them:
  - one idea per stock read with role `call` or `relayed`, keeping the existing column meanings;
  - `model` and `prompt_version` set to the reader's;
  - `attribution_kind = 'external_person'` for relayed reads;
  - held and rejected reads write nothing.

  Existing consumers keep working unchanged.
- **Trade stories.** `trade_calls` gets `source = 'extractor_v2'` rows built from current reads (the name was reserved for
  this), replacing that message's `parser_v1` rows. Owner rows still win. A trade-story claim edit also writes a
  `read_corrections` row and marks the matching read `fixed`.

### Context gathering (shared by A and B)

For a message, in order, each limited and recorded:
1. the reply target;
2. up to 5 messages before it in the same channel within 6 hours;
3. the content of any linked Discord message stored in the database;
4. embed titles and descriptions. For links with no embed, fetch the page title (no OpenAI cost), cached in a table so each
   URL is fetched once;
5. Qais's own fills within ±3 trading days of the post, and within ±2 calendar days for any candidate stock;
6. his latest current read for each candidate stock in the prior 120 days.

Candidate stocks come from:
- cashtags;
- uppercase words that are known symbols (his traded symbols plus the stock profiles table);
- company names from the profiles table;
- the context above.

The existing `src/nlp/preclean.py` ticker helpers are reused where they fit.

### Confidence

The model gives a confidence per read, and rules then cap it:
- a stock not named in the message text (cashtag, symbol or company name) and settled only by context: at most 0.70;
- context sources that disagree: at most 0.50;
- a stock settled by nothing: the read is `held`.

The cap applied becomes `doubt_reason`, which the queue shows as the question.

### The evaluation sample (150)

The strata, drawn at random from Qais's own messages excluding `market-sims`:

| Stratum | Count |
|---|---|
| 2025 one-liners | 30 |
| New long notes (Oct 2026 and later) | 30 |
| Replies and short follow-ups with no stock named | 20 |
| Link-only | 20 |
| Medium-length notes | 20 |
| Relaying someone else's call | 15 |
| Stock named only by company name | 15 |

To avoid anchoring Qais to either approach, each item shows a draft from A or from B, chosen at random per item, with the
approach hidden. His final confirmed or fixed answer is the key.

### Scoring the bake-off

Per approach, against the key:
- **stock assignment:** precision and recall of (message, symbol) pairs with role `call`, `relayed` or `comparison`;
- **role accuracy;**
- **stance accuracy;**
- **action accuracy;**
- **levels:** each level counts as right when kind matches and value is within 1%;
- **time frame match;**
- **calibration:** of reads marked `auto`, the share that were right.

The headline score is a weighted sum: stock assignment 35, stance 20, role 15, levels 15, action 10, time frame 5. The winner
is the higher headline score. Within 2 points, the cheaper one wins. Per-stratum results are shown too, so a split decision
(for example A for short messages, B for long ones) is possible if the numbers clearly say so. The report goes in
`docs/plans/` and comes to Qais before the full re-read.

### Self-learning in practice

- **Example retrieval:** up to 6 corrections, ranked by same symbol, then same channel, then text similarity (Postgres
  `pg_trgm`, no embedding cost in v1).
- **Regression gate:** a script scores the current reader against the answer key. It runs before any prompt or model change
  ships, and monthly. A drop of more than 2 points fails the change.
- **Answer key growth:** every later review action adds to it automatically. The fixed 150 stay as the stable benchmark, and
  later corrections form a second, growing set.

### Where it runs

- **Nightly:** new own messages go through context gathering, then the chosen reader, then `note_reads`, then the
  compatibility writes and `trade_calls`. Other authors' messages keep the current batch parser.
- **Re-reading the history** is a one-off script with `--dry-run` (estimate only) by default, run in Rollout after the winner
  is chosen.

### Review queue (frontend)

- An owner-only page, linked from the sidebar for the owner with a count of waiting items.
- Each card shows the message (sans quote, as in trade stories), a collapsible context list, and one row per stock read.
- Each row has the role, stance, action, levels, time frame, thesis, confidence and doubt reason. It can be edited in place
  with the same field rules as the trade-story claim editor.
- Keys: `C` confirm all · `E` edit · `R` reject · `N` not about stocks · `J` / `K` next and previous.
- A separate tab holds the 150-item sample, showing progress ("62 of 150").

## Settled after the builder check

Every item below is **Claude's call**. Qais can overturn any of them.

1. **`note_reads` is the one source of truth for a note.**
   - Trade stories ships first with its claim editor writing `owner` rows to `trade_calls`.
   - This project then rewires that editor to edit the stock's read (claims map one-to-one: direction to stance, the rest to
     levels). It migrates any existing `owner` rows into `fixed` reads with matching `read_corrections`, and regenerates
     `trade_calls` from reads (`extractor_v2`).
   - After that, `owner` rows are no longer written. A fix in the queue or in a story is the same edit.
   - This project branches from `feat/trade-stories` once that plan's tasks are complete. Its rollout comes after trade
     stories' rollout.
2. **Compatibility keeps the old meanings.**
   - `call` writes a normal idea.
   - `relayed` writes an idea with `attribution_kind = 'external_person'`. 13F digests use `'institution'` plus the 13F
     columns, as today.
   - `comparison` and `mention` write an idea with direction `neutral` and action `none`, so mention counts still include
     them.
   - `market` writes an idea with no symbol, as today.
   - `held` and `rejected` write nothing. That is the intended effect of holding: a low-confidence read reaches no viewer
     until confirmed.
3. **The reader also fills what consumers use today.**
   - `labels`, from the existing label list. Reworking the taxonomy is backlog C3, separate.
   - `instrument` and the option fields when the read is about options, crypto or an ETF.
   - The 13F fields for digests.
   - `time_horizon` mapped from the free-text time frame: intraday or days → `scalp`; weeks to a few months → `swing`;
     6 months or more → `long_term`; otherwise `unknown`. The free text is kept in `note_reads`.

   Bake-off scoring is unchanged: these fields aren't scored.
4. **Cost and timing.**
   - Qais's own new messages are few per day, so nightly reading runs synchronously, not through Batch, at cents a day under
     either approach. Reads land the same night.
   - The one-off history re-read uses the Batch API at half price.
   - Neither approach is ruled out by cost.
5. **The existing per-idea curate endpoint.** It stays for other authors' messages. For Qais's own messages it returns 409,
   with a pointer to the review queue, so no third edit path can be overwritten silently.
6. **Re-reading never replaces a `confirmed` or `fixed` read.** Only `auto`, `unconfirmed` and `held` reads are re-read, which
   is what keeps the queue from asking twice.
7. **The answer key and example retrieval.** When scoring a message, its own correction is excluded from the retrieved
   examples (leave-one-out). In production, all corrections, the 150 included, are available as examples.

## Left to the builder

- The prompt wording and output schema for A and B, provided they produce the goal-1 fields.
- Table and index details, and the route and API shape for the queue.
- The page-title fetcher (timeouts, user agent, which domains to skip).
- How the sample draw and the bake-off are run: scripts or an admin route.
