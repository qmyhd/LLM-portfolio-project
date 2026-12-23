# Trade stories: design

Date: 11/19/2026. Repos: backend `C:\github\dev\LLM-portfolio-project`, frontend `C:\github\dev\LLM-portfolio-frontend`.
Approved mockup: `.superpowers/brainstorm/1855-1795124302/content/trade-story-v2.html` (backend repo, gitignored). It uses
real RKLB data and its scoring code is the reference behaviour for this design.

## Why

Qais wants every meaningful trade to tell its story on one chart: what he said about the stock, when he traded, and how
both played out. It serves two purposes.

1. **Review and learning (Qais and Claude).** Look back at decisions, see which calls were right at which horizon,
   tag what went well or badly, and build a dataset of decisions and outcomes. That dataset feeds the later
   self-learning work.
2. **Showing the trade (everyone else).** Friends, recruiters and clients with guest access see the same view: the trade,
   its return and how well-timed the note or callout was, in percentages and price levels only.

A separate showcase page was mocked and **dropped** (Qais, 11/19: "doesn't look as clean or as informative"). One view
serves everyone; non-owners get a reduced version.

## Goals

- For every stock trade of **$5 or more** (default, owner-adjustable setting), a trade-story view with:
  - the price on two time frames: **Around this trade** (about 50 trading days before to 75 after) and **Whole story**
    (all available history for the stock);
  - a dot for each of Qais's own messages mentioning the stock, placed at the **real post time**;
  - a hollow dot for someone else's call that his message mentions (e.g. "Matt Money very bullish"), not scored as his call;
  - the selected trade as a callout, with smaller markers for every other buy and sell of the stock;
  - the levels the selected note named (support bands, buy-zone bands, dashed targets), drawn from the post time for the
    3-month scoring window, plus a marker where a target was hit;
  - a side panel with the note's exact text (sans-serif quote), what it was read as, and a verdict per claim;
  - an outcome strip: return 1 week, 1 month and 3 months after the trade, and today (or, for a sell, what the stock did
    afterwards and the lot's buy-to-sell return), plus where the fill sat in the 3-month range around it;
  - "other notes within 30 days of this trade" chips to hop between notes;
  - arrows to step through that stock's trades.
- **Owner only:** dollar sizes ("$5.00 added"), the size in trade tooltips, and the review box (tags plus free text) whose
  saves become the training set.
- **Guests and family:** everything else, with third-person labels ("Qais's notes and mentions", "Someone's call mentioned
  in his notes", "a note on Aug 19"), no dollar sizes and no review box. Same server-side privacy rules as the guest view
  (Plan 2): dollars and quantities never leave the server for them.
- Works at phone width (375px): no sideways scroll; chart text stays at a readable size (the mockup draws the chart at its
  real pixel width).
- Accurate: every number comes from stored data, misses are shown as misses, and anything that can't be measured says so
  ("price gap", "not yet").

## Non-goals

- A separate public showcase or highlight reel (dropped).
- Plotting other Discord members' messages. Only Qais's messages appear, and a hollow dot only where his message relays
  someone else's call.
- Options. Option orders stay out, as everywhere else.
- The focused "prediction extractor" (approach B below). It comes later, after a cost estimate.
- Rethinking parsing and tagging as a whole. That is the next project (backlog section C3/C4), designed separately.

## Anti-goals (would make it a failure even if it works)

- A number that isn't real: a made-up price, a return across a split, a dot on the wrong day, a score computed across a
  price gap as if it were continuous.
- Dollars or share counts reaching a guest by any path (API field, tooltip, chart label, cached response).
- Hiding misses, or ranking only winners.
- Message dots placed by import time instead of post time.

## Constraints

- **Privacy:** reuse `app/privacy.py` (PRIVATE registry, `redact`, `viewer_of`); add the new response models to the
  registry; extend `tests/test_no_leak_sweep.py` to the new route(s).
- **Cost:** no OpenAI spend in this project. Scoring is pure computation.
- **Robinhood guards:** read-only; never loosen `.claude/hooks/robinhood_readonly_guard.py`.
- **Times:** `discord_messages.timestamp` is the real post time (matches the Discord message id for all 2,241 rows).
  `created_at` is the import time and must not be used for timing.
- **Trading calendar and time zone:** a note's reference price is the last close the market had printed when it was
  posted (US Eastern; at or after 4 PM ET the same day's close counts).
- Commit locally on a feature branch. Qais pushes and merges.

## Approaches considered (for where the scored "calls" come from)

- **A. Existing parser output** (`discord_parsed_ideas`: 2,945 ideas, 1,663 directional, 960 with levels). Free and fast;
  quality limited by the parser (claims sometimes mis-split, quotes are whole messages).
- **B. Dedicated prediction extractor:** one focused pass over Qais's ~1,500 messages emitting only scoreable claims with
  the exact sentence. Cleaner, costs OpenAI money once plus per new message.
- **C. Rule-based extraction.** Free and deterministic, but brittle against how Qais writes ("won't break below 40-42",
  "mid 60s", "if it holds $28 --> $35+").

**Picked: A now, B later** (Qais, 11/19). Build the scorer on its own **calls table** so the source can change without
touching scoring or the view: fill it from parsed ideas now, from the extractor later. The owner's corrections always
win over either source.

## Decided design

### Data fixes (part of this project, done first)

1. **Price dates.** `ohlcv_daily.date` is stored one day early (Monday's bar saved as Sunday's). Confirmed: shifting by
   +1 day puts every RKLB fill inside its day's high-low range. Fix where bars are written (likely a UTC vs exchange-date
   conversion in the Databento/collector path), then correct the stored rows in one migration. Every consumer of
   `ohlcv_daily` must be checked after the shift (charts, returns, sparklines, snapshots).
2. **Price history.** Backfill daily bars from Yahoo Finance (already used by the app, free) for every symbol Qais has
   traded, back to the first trade (December 2020), plus **SPY**.
3. **The gap.** No bars exist for any symbol from 3/27/2026 to 5/12/2026 (also 11/3 to 11/5/2026 for some). Fill from the
   same source. Find out why the nightly job missed them and add a check that reports missing trading days.
4. **Splits.** Keep a split table per symbol. All returns and scores are split-adjusted, so a reverse split never looks like
   a gain (naive returns showed GDXD +2,420% and SMST +2,179%). Fills are adjusted to the same basis before comparing with
   prices.
5. **Unpriced orders.** 266 orders have `execution_price = NaN`. Recover the price from the matching `activities` row
   where one exists; otherwise mark the order unpriced and leave it out of returns, without guessing. Note: in Postgres
   `NaN = NaN` is true, so filters must use `<> 'NaN'::float`.
6. **Message timing elsewhere.** The research feed and sentiment windows use `created_at`; switch them to `timestamp`.

### Calls table

One row per scoreable claim: message id, symbol, kind (direction, target, buy zone, support, stop), direction sign, low,
high, single value, horizon if stated, short label, the quote text, source (`parser_v1`, later `extractor_v2`, or
`owner`), and confidence. Filled from `discord_parsed_ideas` by mapping `direction`/`action`/`levels` (the mockup's NOTES
array shows the intended mapping). Messages relaying someone else's call are kept as hollow-dot notes with no scored claims
(use `attribution_kind` / `attributed_person_id` where present). The owner can edit, add or delete claims for a note; an
owner edit replaces the parser's claims for that note.

### Scoring rules (as in the mockup)

- **Direction:** return from the reference close at 1 trading day, 1 week (5), 1 month (21) and 3 months (63). Right when
  the sign matches. Overall right when right at most of the checkpoints that have data.
- **Target:** hit when a day's high reaches it within 6 months (126 trading days); report the date, days after the post
  (calendar days from the post's ET date) and the % from the reference close. "Already above when posted" is neither right
  nor wrong.
- **Buy zone:** touched when a day's low trades into it within 3 months; then report the return from the zone's top (or
  that day's high, if lower) at 1 month and 3 months after the touch. Right if the 1-month return is positive. Not touched
  is a miss, reported with the lowest low in the window.
- **Support:** holds if no close is below its low within 3 months; report an intraday breach if any. Breaks are reported
  with the date and close.
- **Gaps:** a checkpoint that crosses a price gap (more than about 1.6 × n + 6 calendar days for n trading days) shows
  "price gap", never a number. A checkpoint in the future shows "not yet".
- Scores are recomputed when prices change (backfill, split) and cached; they are derived data, never edited by hand.

### Trades in scope

Stock orders (no options), BUY and SELL, filled, priced, with filled quantity × price ≥ the threshold (default **$5**,
stored as an owner setting). DRIP and dividend reinvestments are excluded, as in the guest view. A sell shows "closing" the
lot it matches; FIFO lot matching is acceptable for v1 and must say which lot it used.

### Where it lives (Claude's call, open to Qais)

- The stock page chart gains the note dots and level overlays.
- Clicking any trade (stock page Recent Trades, Orders, Activity) opens the trade-story view for that trade; it has its
  own URL so it can be linked.
- The arrows step through that stock's trades in time order.

### Look

Follow mockup v2: dark palette as in the mockup (bg `#0E1421`, panels `#141B2B`, ivory price line `#ECE7DB`, amber notes
`#F4B740`, teal buys `#46C7AE`, coral sells `#EE7B63`, periwinkle levels `#A7B1FF`), Schibsted Grotesk for UI and **sans
quotes** (Qais, 11/19). Match it to the app's existing theme tokens where they differ, without losing the note/buy/sell/
level colour meanings. The gap is drawn as a dotted connector labelled "no price data".

### Review data (owner only)

Per trade: tags from a fixed list (Good entry, Chased it, Sold too early, Held too long, Thesis right, timing wrong, Lucky,
Followed my plan, Broke my plan), free text, and the time saved. Never returned to non-owners. This is the start of the
training set for the self-learning project.

## Settled after the builder check

Marked **(Claude's call)** where Qais hasn't ruled; he can overturn any of them.

1. **Note text for guests.** Shown verbatim, including any dollar or share figure Qais wrote himself. Plan 2 already accepted
   this ("raw Discord notes are shown unmasked; that acceptance covers his own notes only"), so no text scrubber. Bot
   messages stay hidden from non-owners as today. The "other notes within 30 days" chips show dates only; opening one
   shows its text, the same as any note.
2. **Price source (Claude's call).** Databento stays canonical for every date it has. Yahoo only fills dates with no bar
   and the history before Databento coverage. Both are stored **raw (unadjusted)**; split adjustment is applied when
   computing, from the split table only. Before the date-shift migration, verify the offset per source and per date
   range (compare stored bars with known fills and with Yahoo for overlapping dates). Migrate only the rows proven
   shifted. If the shift isn't uniform, migrate each range separately.
3. **Split table (Claude's call).** Filled from Yahoo's split events for every traded symbol and SPY, refreshed nightly.
   A nightly check flags any day-over-day move over 60% with no recorded split, for review. That catches a missed split.
4. **Trades without a note.** The story view still opens: chart, markers and outcome strip, with the side panel saying
   there's no note (as in the mockup). A trade's default note is the **most recent of Qais's own notes about the stock
   with at least one scored claim, posted within 120 days before the fill** (mockup behaviour). There's no stored
   trade-to-note link in v1; the chips let him open any other note.
5. **Reference close on non-trading days.** The rule already covers it: the last close printed before the post, so a
   weekend post uses Friday's close. A note posted before the stock's first bar, or whose reference close falls in an
   unfilled gap (more than 6 calendar days before the post), is unscoreable and says so.
6. **Editing claims in v1 (Claude's call).** A minimal owner-only editor in the side panel: change a claim's numbers or
   kind, delete it, or add one from a small form. Saving writes `owner` rows that replace the parser's claims for that
   note. No bulk tools in v1.
7. **Lot matching.** FIFO within the stock's stored orders. If the sell can't be fully matched (history before the first
   stored order, transfers in), show "lot unknown" and no buy-to-sell return. Partial matches name each lot used.
8. **Unpriced orders.** After recovery from `activities`, any order still unpriced is left out of the stepper and the
   markers (it can't be placed or sized). A line under the chart counts them ("2 orders for this stock have no price").
9. **Threshold unit.** Per order: filled quantity × execution price ≥ $5. The window sizes are in trading days per stock.

## Left to the builder

- Charting implementation: extend the existing `lightweight-charts` 4.2 chart (markers, price lines, custom primitives for
  bands) or draw custom SVG as the mockup does, provided the result matches the mockup, including legible text at 375px.
- API shape (one `/stocks/{ticker}/trades/{id}/story` endpoint, or reuse existing endpoints plus a calls/scores endpoint),
  caching, and table names.
- Where in the nightly pipeline the backfill, gap check and score refresh run.
- Exact window sizes for "Around this trade" if the data suggests better ones.
