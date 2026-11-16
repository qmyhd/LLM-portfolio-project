# %-Only Guest View Implementation Plan (Plan 2 of 4)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `guest` or `family` user sees the owner's real holdings as percentages and price levels only; dollar sizes, share counts, balances and account identities never leave the server for them.

**Architecture:** One backend module, `app/privacy.py`, decides what a non-owner may receive. Every response model field that is a number is registered as private or public, and a test fails when one is unregistered. Routes that return hand-built or cached JSON get explicit allowlists. The frontend renders from the percentage fields and treats a `null` money field as "not shown", so it stays correct even when the browser's idea of the role is stale.

**Tech Stack:** FastAPI, Pydantic v2, pytest (with the database guard in `tests/conftest.py`) · Next.js 14.2.35, SWR, vitest

**Spec:** `docs/superpowers/specs/2026-11-12-roles-privacy-options-cost-design.md`, Part 4 and "Claude's calls"
**Inventory (read before any task):** `docs/plans/2026-11-16-guest-view-inventory.md` — every guest-callable route, every private field with file:line, what breaks on `null`, caching, existing tests.

**Repos and branches:** backend `C:\github\dev\LLM-portfolio-project`, frontend `C:\github\dev\LLM-portfolio-frontend` (app in `frontend/`). Branch `feat/guest-view` in both.

## Decisions (Qais's, and rulings made from the live data on 11/16)

- Guests and family see **every position** (no grouping, no top-N). Positions stay merged per ticker across accounts, as today.
- Raw Discord notes are shown unmasked with exact percentages (accepted risk, spec "Known gap"). That acceptance covers his own notes only.
- **Messages written by bots are not shown to non-owners.** The live table has 374 `is_bot` rows from 7 bots, including QBOT's order notifications, which state fills.
- **Non-owners see only these activity types: BUY, SELL, DIVIDEND, REI.** Everything else is owner-only: CONTRIBUTION, WITHDRAWAL, INTEREST, FEE, POSDEBIT, POSCREDIT, PAYMENT, ADJUSTMENT, EXTERNAL_ASSET_TRANSFER_IN (deposits, withdrawals and card payments reveal money and private life), and OPTIONEXPIRATION plus any row with an `option_type` or option order fields (Plan 4 removes options from the main views for everyone; this plan removes them for non-owners now).
- Dividend rows carry only an amount (the live rows have no units or price), so non-owners see "Dividend received", the ticker and the date, with no number.
- `positions` holds no option rows today (checked), so positions need no option filter in this plan.
- There are no saved thesis profiles yet (0 rows), so no stored text needs cleaning. Profile prompts stop receiving share counts from now on.
- `tradePct` is added to trades, orders and activities. Chart markers get none (price, side and date only).
- `GET /stocks/{t}` gains `held` (bool) and `positionWeightPct` so the page doesn't infer "held" from a quantity.
- A non-owner asking for an analysis that isn't saved gets `{"available": false}` with 200; a stale saved one is served as is. A non-owner never starts a model run.
- `account_id` and `recon` are ignored for non-owners at the backend, and stripped by the frontend's route handler.
- Broker ids (`Activity.id`, `EnrichedTrade.id`, `Order.brokerageOrderId`) are replaced for non-owners by a stable opaque id.

## Global Constraints

- "Non-owner" means `viewer.sees_money` is False (`app/identity.py`). Owner responses must be **byte-for-byte unchanged** by this plan except for added fields.
- Private = dollar sizes, share counts, balances, account ids and names, broker description text, and anything from which one can be computed. Public = per-share price levels, percentages, counts of positions, dates, tickers, sides.
- Private fields are returned as `null` to non-owners (never `0`, never an empty string, never omitted), so the frontend can tell "hidden" from "zero".
- Redaction happens in the backend. The frontend must never be the thing that hides a number.
- Nothing is invented: every percentage a non-owner sees is computed from the real positions; percentages of the same whole add up to 100% within rounding.
- Every test that touches a route mocks the module's own `execute_sql` (for example `app.routes.portfolio.execute_sql`). The database guard fails any test that reaches a real database.
- Never read or print `.env`. Never call a real model, Discord or any external service in tests.
- Commit only on `feat/guest-view`. Don't push, merge or deploy.
- Every new or changed page must work at 375 px wide: no sideways scroll, tap targets at least 40 px.
- Commit messages end with `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`.

## Review Focus

1. **A field added later.** A new numeric field on any response model must fail the suite until it is registered private or public. Test in Task 1.
2. **Two public numbers that multiply into a private one.** No non-owner response may carry both a dollar value and its percentage, or a quantity and a price for the same row. The no-leak sweep in Task 8 checks pairs, not only single fields.
3. **A cached blob written before this plan.** Old rows in `stock_analysis_cache` and `portfolio_risk_cache` hold share counts and dollar VaR. Redaction is on read. Test in Task 5 with an old-shaped row.
4. **The browser's role is stale.** The cookie says owner, the server says guest: the page gets `null` money fields while `hideSizes` is false. Nothing may crash or print `$0.00`, `NaN`, `null shares` or a green arrow on a loss. Tests in Tasks 10 to 12.
5. **A non-owner with old data saved in the browser.** The persisted SWR cache holds pre-plan dollar payloads. Task 9 bumps the storage key and deletes the old one.

---

## File Structure

**Backend — create:** `app/privacy.py`, `app/portfolio_total.py`, `tests/test_privacy_registry.py`, `tests/test_guest_portfolio.py`, `tests/test_guest_trades.py`, `tests/test_guest_stock.py`, `tests/test_guest_analysis.py`, `tests/test_guest_profiles_chat.py`, `tests/test_guest_discord.py`, `tests/test_no_leak_sweep.py`

**Backend — modify:** `app/routes/portfolio.py`, `trades.py`, `activities.py`, `orders.py`, `stocks.py`, `analysis.py`, `profiles.py`, `chat.py`, `ideas.py`, `sentiment.py`; `src/analysis/orchestrator.py`; `app/track_record.py`

**Frontend — create (under `frontend/src`):** `lib/guest-view.ts` and test, `lib/trade-text.ts` and test

**Frontend — modify:** `types/api.ts`, `types/ideas.ts`, `lib/mappers.ts`, `lib/swr-cache.ts`, `components/providers/SWRProvider.tsx`, `app/api/portfolio/route.ts`, `app/api/stocks/[ticker]/chat/route.ts`, `components/dashboard/{HoldingsTable,CryptoSection}.tsx`, `app/portfolio/positions/page.tsx`, `app/portfolio/orders/page.tsx`, `components/stock/{RobinhoodPositionCard,StockChart,StockMetrics,AnalysisPanel}.tsx`, `components/trade/BlossomTradeCard.tsx`, `components/activity/ActivityFeed.tsx`, `components/portfolio/EquityCurveCard.tsx`, `components/layout/ConnectionBanner.tsx`, `lib/api-client.ts`, `app/pending/page.tsx`

---

### Task 1: The privacy module and the registry test

**Files:** Create `app/privacy.py`, `tests/test_privacy_registry.py`

**Interfaces — produces:**
- `def viewer_of(request: Request) -> Viewer` — returns `request.state.viewer`, or `PENDING_VIEWER` when absent.
- `PRIVATE: dict[str, frozenset[str]]` and `PUBLIC: dict[str, frozenset[str]]`, keyed by response-model class name, listing every `int`/`float`/`Decimal` field (and every `str` field that can carry a size or an account identity). Initial content comes from the inventory, section 1, including nested models.
- `def redact(obj, viewer: Viewer)` — for an owner returns `obj` untouched. Otherwise returns a copy of a `BaseModel` (or list / dict of them) with each `PRIVATE` field set to `None`, recursing into nested models and lists.
- `def opaque_id(value: str | None) -> str | None` — `"x" + sha256(API_SECRET_KEY + value)[:16]`; `None` stays `None`.
- `GUEST_ACTIVITY_TYPES = frozenset({"BUY", "SELL", "DIVIDEND", "REI"})`

- [ ] **Step 1: failing tests** in `tests/test_privacy_registry.py`:

```python
def test_owner_gets_the_same_object(): ...               # redact(obj, OWNER_VIEWER) is obj
def test_private_fields_become_none_for_guest(): ...     # a Position with quantity=7.7777 -> None; currentPrice kept
def test_redact_recurses_into_lists_and_nested_models(): ...
def test_redact_never_mutates_its_input(): ...
def test_family_is_treated_like_guest(): ...
def test_opaque_id_is_stable_and_not_reversible(): ...   # same in -> same out; input not a substring of output
def test_every_numeric_field_of_every_guest_route_is_registered():
    """Walk app.routes. For each route a guest may call (required_role == 'guest') that has a
    response_model, collect that model and every model nested in it. Each field whose annotation
    contains int, float or Decimal must be named in PRIVATE[model] or PUBLIC[model]. Report all
    missing ones in a single assertion message."""
def test_no_field_is_both_private_and_public(): ...
def test_private_fields_are_optional_in_their_models():
    """A PRIVATE field must accept None, otherwise redaction would fail validation."""
```

- [ ] **Step 2:** run, expect failure (module missing).
- [ ] **Step 3:** implement. Where a model declares a private field as non-optional (for example `Position.quantity: float`), change the annotation to `float | None` in that model and add nothing else to the route yet.
- [ ] **Step 4:** run this file, then the full suite (`-q -m "not openai and not integration"`).
- [ ] **Step 5:** commit `feat(privacy): registry of private and public response fields`.

---

### Task 2: Portfolio and movers

**Files:** Modify `app/routes/portfolio.py`; create `app/portfolio_total.py`, `tests/test_guest_portfolio.py`

**Interfaces — produces:**
- `app/portfolio_total.py`: `def positions_total_value(bucket: str | None) -> float` — sum of position market values using the same price cascade as `GET /portfolio` (move the shared logic here; `trades.py` uses it in Task 3).
- New public fields, sent to everyone: `PortfolioSummary.assetBreakdownPct: dict[str, float]` (shares of 100), `cryptoWeightPct: float | None`, `cryptoPnlPct: float | None`, `cashWeightPct: float | None`; `MoverItem.weightPct: float | None`.
- For non-owners: every `PRIVATE` field `null`; `Position.accountId` `null`; `recon` absent; the `account_id` and `recon` query parameters ignored.

- [ ] **Step 1: failing tests** (mock `app.routes.portfolio.execute_sql` and the price helpers as `tests/test_portfolio_price_routing.py` does; seed two accounts, three positions with known quantities and prices, and cash):
  - guest: `quantity`, `equity`, `openPnl`, `dayChange` are `None` on every position; `averageBuyPrice`, `currentPrice`, `openPnlPercent`, `dayChangePercent`, `portfolioDiversity` are present and equal the owner's values;
  - guest: every summary dollar field is `None`; `positionsCount` and all percents equal the owner's;
  - `sum(portfolioDiversity)` is 100 within 0.05; `sum(assetBreakdownPct.values())` is 100 within 0.05;
  - guest with `?account_id=<one account>` gets exactly the response without the parameter; guest with `?recon=1` gets no `recon` key;
  - owner response equals the pre-change response for every existing field (compare against a recorded dict), plus the new fields;
  - movers: guest gets `quantity`, `equity`, `dayChange` `None` and `weightPct` present;
  - the seeded sentinel numbers (`7.7777`, `12345.67`, account id `ACC-SECRET-1`) appear nowhere in `response.text` for a guest.
- [ ] **Step 2–4:** fail, implement (handlers take `request: Request`; call `redact` last), pass, full suite.
- [ ] **Step 5:** commit `feat(privacy): %-only portfolio and movers for non-owners`.

---

### Task 3: Trades, activities, orders

**Files:** Modify `app/routes/trades.py`, `activities.py`, `orders.py`, `stocks.py` (the `/stocks/{t}/activities` route only); create `tests/test_guest_trades.py`

**Interfaces — consumes:** `redact`, `opaque_id`, `GUEST_ACTIVITY_TYPES` (Task 1), `positions_total_value` (Task 2).
**Produces:** `tradePct: float | None` on `EnrichedTrade`, `Order`, `Activity`, `StockActivity` — the row's dollar amount (for orders: filled quantity × execution price) divided by `positions_total_value(bucket)`, as a percentage rounded to 2 places; `None` when the amount or the total is missing or zero. Sent to everyone.

**Rules for non-owners:**
- Rows are filtered in SQL to `GUEST_ACTIVITY_TYPES` and to rows that are not options (the shared option test already in `trades.py`, plus `option_type IS NULL` for activities and no option fields for orders). `total` counts the filtered rows. A `types=all` or `activityType=` request for a hidden type returns no such rows.
- `units`, `amount`, `fee`, `totalShares`, `marketValue`, `realizedPnl`, `unrealizedPnl`, `totalQuantity`, `description`, `accountId`, `institution` are `null`. `price`, `executionPrice`, `limitPrice`, `stopPrice`, `currentPrice`, `avgCost`, `portfolioPct`, the P&L percents and `tradePct` stay.
- `id` / `brokerageOrderId` are `opaque_id(...)`.
- DIVIDEND and REI rows: `tradePct` is `null` too (a dividend's size against the portfolio is a yield on the whole account).

- [ ] **Step 1: failing tests:** one per rule above for each of the four routes; a seeded CONTRIBUTION, WITHDRAWAL, POSDEBIT, FEE, INTEREST, OPTIONEXPIRATION and option BUY row never appears for a guest and all appear for the owner; `tradePct` for a seeded $50 trade against a $10,000 total is `0.50` for both roles; pagination `total` matches the filtered count; sentinel numbers and the sentinel description text appear nowhere in a guest's `response.text`; owner responses unchanged except `tradePct`.
- [ ] **Step 2–4:** fail, implement, pass, full suite (`tests/test_trades_route.py` and `tests/test_orders_route.py` must still pass).
- [ ] **Step 5:** commit `feat(privacy): %-only trades, activity and orders for non-owners`.

---

### Task 4: Stock page data and chart markers

**Files:** Modify `app/routes/stocks.py`; create `tests/test_guest_stock.py`

**Produces:** `StockProfileCurrent.held: bool`, `positionWeightPct: float | None` (position value / `positions_total_value(None)`), sent to everyone. For non-owners: `currentPositionQty`, `currentPositionValue`, `unrealizedPnl`, `avgOrderSize` `null`; `avgBuyPrice`, `unrealizedPnlPct`, order counts stay. OHLCV: each `orders[]` marker keeps `price`, `side`, `date` and has `quantity` `null`; option orders are left out for non-owners; the response header becomes `Cache-Control: private, no-store` for every role.

- [ ] **Step 1: failing tests:** the rules above; `held` is true with a seeded position and false without, for both roles; the OHLCV `JSONResponse` path is covered (assert on the parsed body and on the header); sentinels absent from a guest's `response.text`.
- [ ] **Step 2–4:** fail, implement, pass, full suite.
- [ ] **Step 5:** commit `feat(privacy): stock page and chart markers without sizes for non-owners`.

---

### Task 5: Analysis and risk (cached JSON), and no model runs for non-owners

**Files:** Modify `app/routes/analysis.py`, `src/analysis/orchestrator.py`; create `tests/test_guest_analysis.py`

**Rules:**
- `orchestrator` stops writing a share count into `data_sources`: the entry becomes `"Portfolio positions"` (for every role, from now on).
- On read, for non-owners, an explicit allowlist builds the response: the risk report drops `var_95_1d` and `var_95_5d`; any `data_sources` entry matching `Portfolio positions (…)` is replaced by `"Portfolio positions"`. Keys not on the allowlist are dropped, so a key added later is hidden until someone allows it.
- `get_stock_analysis(..., allow_compute: bool)` and `get_portfolio_risk(..., allow_compute: bool)`: with `False`, a missing row returns `None` and a stale row is returned without starting a refresh. Routes pass `viewer.is_owner`.
- A non-owner with no saved row gets 200 `{"available": false, "ticker": "<T>"}`; with a saved row, the redacted report plus `"available": true`. Owners get `"available": true` added and are otherwise unchanged.
- The ticker path parameter is validated with the same pattern the stock routes use; an invalid one is 400.

- [ ] **Step 1: failing tests** (patch `src.analysis.orchestrator.execute_sql`; assert the compute function and the model client are never called for a guest): no row → `available: false`, nothing computed; stale row → served, no background task; an **old-shaped** cached row containing `"Portfolio positions (7.7777 shares, all buckets)"` and `var_95_1d: 12345.67` → neither value in a guest's `response.text`; an unknown extra key in the cached blob is not returned to a guest; owner still gets a fresh compute on a missing row; newly written rows contain no share count.
- [ ] **Step 2–4:** fail, implement, pass, full suite (`tests/test_analysis_routes.py`, `test_analysis_orchestrator.py`).
- [ ] **Step 5:** commit `feat(privacy): redact cached analysis and risk on read; non-owners never trigger a run`.

---

### Task 6: Profiles and chat

**Files:** Modify `app/routes/profiles.py`, `app/routes/chat.py`, `app/track_record.py`; create `tests/test_guest_profiles_chat.py`

**Rules:**
- `trackRecord.currentQty` is removed for non-owners (the weight stays). `GET /stocks/{t}/profile/revisions` returns, for non-owners, only `[{"id", "createdAt", "conviction"}]`.
- The `synthesize`, `interview` and `autofill` prompts no longer receive `currentQty` or `data_sources` share counts: strip them from the JSON placed in the prompt (use the weight). This applies to every role.
- Chat, non-owner: the position sentence becomes `"The portfolio holds {symbol}: about {weight:.1f}% of the portfolio, average cost ${avg:.2f} per share."` when held, and is left out when not held. The client's `context` field is ignored. The system prompt gains: `"Never state or estimate share counts, dollar position sizes or the portfolio's total value."` Owner chat is unchanged.

- [ ] **Step 1: failing tests** (patch `app.routes.chat.OpenAI` and capture the prompt): a guest prompt contains the weight sentence and none of `7.7777`, `shares of`, the seeded dollar value, or the client-supplied context string; an owner prompt is unchanged; revisions for a guest have exactly the three keys; the profile prompts contain no `currentQty`.
- [ ] **Step 2–4:** fail, implement, pass, full suite.
- [ ] **Step 5:** commit `feat(privacy): profiles and chat without sizes for non-owners`.

---

### Task 7: Bot messages are owner-only

**Files:** Modify `app/routes/ideas.py`, `sentiment.py`, `stocks.py` (idea context); create `tests/test_guest_discord.py`

**Rule:** for non-owners, every route that returns Discord message text or ideas parsed from it excludes rows where `discord_messages.is_bot` is true, in SQL: `/ideas/discord-parsed`, `/ideas/{id}/context`, `/sentiment/messages`, `/sentiment/feed`, `/sentiment/summary` (counts), `/stocks/{t}/ideas`, `/stocks/{t}/ideas/{message_id}/context`. Owner queries are unchanged. A non-owner asking for the context of a bot message gets 404.

- [ ] **Step 1: failing tests:** assert on the SQL text or parameters sent for a guest (contains the `is_bot` exclusion) and for an owner (unchanged); 404 for a bot message's context.
- [ ] **Step 2–4:** fail, implement, pass, full suite.
- [ ] **Step 5:** commit `feat(privacy): bot-written messages hidden from non-owners`.

---

### Task 8: The no-leak sweep

**Files:** Create `tests/test_no_leak_sweep.py`

**What it proves:** for every route a guest may call (walk `app.routes` with `required_role`), a request as `guest` and as `family` against data seeded with sentinels returns no sentinel anywhere in the body.

- A fake `execute_sql` (one function, patched into every `app.routes.*` module, `app.track_record` and `src.analysis.orchestrator`) answers any query with rows whose columns are filled by column name: quantities `7.7777`, dollar values `12345.67`, totals `98765.43`, cash `4321.09`, account ids `ACC-SECRET-1`, account names `Secret Brokerage`, descriptions `"7.7777 units @ $12345.67"`, cached blobs holding the old leaky shapes.
- Routes that need path parameters get a valid sample (`NVDA`, a UUID, `1`).
- For each response: the text contains none of `7.7777`, `12345.67`, `98765.43`, `4321.09`, `ACC-SECRET`, `Secret Brokerage`; every `PRIVATE` field found anywhere in the parsed JSON is `null`; and no object carries both a non-null field from a "dollar" set and its percentage twin (the pairs in inventory section 2e).
- The same requests as `owner` DO contain the sentinels (proves the seed reaches the response, so the guest result isn't a false pass). A route where the owner response has no sentinel either is listed in a `NOT_EXERCISED` set that must be explained in a comment and may only hold routes with no private data.
- A route added later is picked up automatically; if it can't be called with the sample parameters the test fails and names it.

- [ ] **Step 1:** write the sweep. Run it. Every failure is either a leak (fix it in the route, with a focused test in that route's test file) or a harness gap (fix the fake).
- [ ] **Step 2:** full suite.
- [ ] **Step 3:** commit `test(privacy): no-leak sweep over every guest-callable route`.

---

### Task 9: Frontend foundations

**Files (under `frontend/src`):** Create `lib/guest-view.ts`, `lib/guest-view.test.ts`; modify `types/api.ts`, `types/ideas.ts`, `lib/mappers.ts`, `lib/swr-cache.ts`, `components/providers/SWRProvider.tsx`, `app/api/portfolio/route.ts`, `app/api/stocks/[ticker]/chat/route.ts`

**Produces:**
- Types: every private field in inventory section 4a becomes `T | null`; new fields from Tasks 2 to 5 added (`assetBreakdownPct`, `cryptoWeightPct`, `cryptoPnlPct`, `cashWeightPct`, `weightPct`, `tradePct`, `held`, `positionWeightPct`, `available`).
- `lib/guest-view.ts`: `isHidden(v: unknown): v is null | undefined`; `pctOr(v: number | null | undefined, fallback = "—"): string`; `signOf(pct: number | null | undefined): "up" | "down" | "flat"` (never from a dollar value).
- `lib/mappers.ts`: no `?? 0` on a private field; a hidden value stays `null` in the UI model. Delete the dead `toUiStockPosition`.
- `lib/swr-cache.ts`: storage key prefix becomes `app-swr-cache-v3:`; `/api/portfolio/equity-curve` joins the never-persist list; on load, every `app-swr-cache-v1*` and `-v2*` key is deleted.
- `app/api/portfolio/route.ts`: `account_id` and `recon` are forwarded only when the confirmed role is owner.
- `app/api/stocks/[ticker]/chat/route.ts`: forwards `{ message }` only, plus `context` when the confirmed role is owner.

- [ ] **Step 1: failing tests** for the helpers, the mappers (a position with `null` money fields maps to `null`, not `0`), the cache key and deletion of old keys, and the never-persist list.
- [ ] **Step 2–4:** fail, implement, `npm test`, `npx tsc --noEmit` (errors in components owned by Tasks 10 to 12 are expected; list them), `npm run check:routes`.
- [ ] **Step 5:** commit `feat(guest): nullable money types, guest-view helpers, cache key v3`.

---

### Task 10: Dashboard and positions

**Files:** `components/dashboard/HoldingsTable.tsx`, `components/dashboard/CryptoSection.tsx`, `app/portfolio/positions/page.tsx`

**Rules:** weight comes from `portfolioDiversity`; gain or loss colour and arrow from `openPnlPercent` via `signOf`; the crypto header from `cryptoWeightPct` and `cryptoPnlPct`; sector or type bars from `assetBreakdownPct`. Sorting by a hidden column is impossible: when the active sort key's value is hidden (including one restored from `localStorage`), fall back to weight, descending. Every decision keys on `isHidden(value)`, not only on `hideSizes`. A hidden value renders nothing or "—", never `$0.00`, `0`, `0.0%`, `NaN` or `null`.

- [ ] **Step 1:** extract the sort and row-model logic into pure functions and write failing vitest cases: all-null money fields with real percents → weights and arrows correct, a loser shows "down", sort falls back to weight.
- [ ] **Step 2–3:** implement; `npm test`, `npx tsc --noEmit`, `npm run lint`.
- [ ] **Step 4:** commit `feat(guest): dashboard and positions render from percentages`.

---

### Task 11: Stock page

**Files:** `components/stock/RobinhoodPositionCard.tsx`, `StockChart.tsx`, `StockMetrics.tsx`, `AnalysisPanel.tsx`

**Rules:** the position card uses `held`, `positionWeightPct`, `avgBuyPrice`, `unrealizedPnlPct` and the day percent from the server; with hidden money fields it shows total return %, average cost, today %, and "of portfolio" %, and no shares or account line. Chart markers read `BUY @ $165.36` (no quantity) when `quantity` is hidden. `StockMetrics` shows the Trade Activity block when `held` or when order counts are above zero. `AnalysisPanel`: `available === false` shows `Not analysed yet.` (with `The owner can run an analysis.` for non-owners); `data_sources` is read with a `?? []`; the refresh button renders only for the owner.

- [ ] **Step 1:** pure functions for the card's numbers and the marker label, with failing tests (hidden fields; not held; held).
- [ ] **Step 2–3:** implement; `npm test`, `npx tsc --noEmit`, `npm run lint`.
- [ ] **Step 4:** commit `feat(guest): stock page without sizes`.

---

### Task 12: Trades, activity, orders, and owner-only controls

**Files:** Create `lib/trade-text.ts` and test; modify `components/trade/BlossomTradeCard.tsx`, `components/activity/ActivityFeed.tsx`, `app/portfolio/orders/page.tsx`, `components/portfolio/EquityCurveCard.tsx`, `components/layout/ConnectionBanner.tsx`, `app/portfolio/positions/page.tsx` (Sync button), `lib/api-client.ts`, `app/pending/page.tsx`, `components/providers/SWRProvider.tsx`

**Produces:** `tradeLine(trade): string` — owner (units present): unchanged wording, with `1 share` singular and fractional shares shown to 4 significant decimals, never `0.0000`; hidden units: `Bought NVDA @ $165.36 · 0.04% of portfolio`, `Sold …`, or `Dividend received` / `Dividend reinvested` with no number. A `tradePct` under 0.01 reads `under 0.01% of portfolio`.

**Rules:** no fee, description or dollar amount when hidden; SELL colour from `realizedPnlPct`; the activity search matches ticker and type only when descriptions are hidden. The "Value $" toggle, the Sync button and the banner's Reconnect link render only for the owner; a stored `equity-curve-mode` of `value` is ignored for non-owners. Orders page: quantity and value columns absent when hidden; `tradePct` shown.
**Carried from Plan 1:** in `requireRole`, a confirmed `pending` role answers 403 with exactly `This account is waiting for approval` (the same text the middleware uses); the global SWR error handler, on that message, calls the session `update({})` first and then navigates to `/pending`, once. Middleware lets a session whose refreshed role is pending reach `/pending`.

- [ ] **Step 1:** failing tests for `tradeLine` (each case above) and the redirect decision.
- [ ] **Step 2–3:** implement; `npm test`, `npx tsc --noEmit` (clean), `npm run lint`, `npm run check:routes`, `npm run build`.
- [ ] **Step 4:** commit `feat(guest): trade wording, owner-only controls, revoked-session redirect`.

---

### Task 13: Rollout (orchestrator and Qais)

- [ ] Whole-branch review of both repos; backend suite and frontend `npm test && npm run build` green.
- [ ] Qais pushes both branches; backend PR merged first (new fields are additive; redaction applies at once, and the current frontend already hides sizes for non-owners in most places), then the frontend PR.
- [ ] Proof on the live site with Qais's second Google account approved as guest: every page (dashboard, positions, a stock page, orders, activity, ideas, an analysis) at desktop and 375 px; then the browser's Network tab on `/api/portfolio`, `/api/trades`, `/api/orders`, a stock route and an analysis route: no dollar size or share count in any response. The orchestrator gives the exact things to look for.
- [ ] Revoke the test account while it has a page open: it lands on the waiting page.
- [ ] Update the progress board. **Guest and family approvals still wait for Plan 3** (non-owners can't start a model run after this plan, but chat has no daily allowance yet).
