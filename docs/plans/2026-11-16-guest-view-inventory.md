# Inventory for the %-only guest view (plan2)

Read-only research. Line numbers are from the working trees as read (backend on `chore/test-db-guard`, `app/` and `src/` same as main). "Private" = dollar sizes, share counts, balances, account identity, or anything that lets one be computed.

Plumbing facts the builder needs:
- `enforce_access` stores the viewer at `app/access.py:84` (`request.state.viewer`). It is a router dependency in `app/main.py:172-290`. `/auth/*` routers carry only `require_api_key` (`app/main.py:280-285`), so no viewer is set there.
- Almost no handler takes `Request` today (only `auth_me`, `app/auth.py:679`). `chat_about_stock` is a plain `def` (`app/routes/chat.py:45`). A handler must add `request: Request` to read `request.state.viewer`.
- Route modules do `from src.db import execute_sql`, so tests must patch `app.routes.<module>.execute_sql` (see section 6).
- `main.py` also has `GET /` (`app/main.py:299`) and `GET /health` (`app/main.py:308`). No private data. Not counted below.

## 1. Backend endpoints

46 endpoints a guest may call (45 GET + 1 POST chat). Owner-only prefixes excluded. `POST /auth/google` and `POST /auth/password` are not guest data routes and are excluded.

| # | Method path | Handler | Response model | Private fields (definition file:line) |
|---|---|---|---|---|
| 1 | GET /portfolio | portfolio.py:152 | PortfolioResponse (:143) | Position.accountId :80, quantity :81, equity :84, openPnl :85, dayChange :87. PortfolioSummary.totalValue :101, totalEquity :102, totalCost :103, unrealizedPL :104, dayChange :106, cashBalance :108, buyingPower :112, assetBreakdown :113 (dict of $), cryptoValue :114, cryptoPnl :115. `recon` :148 (ReconMeta cashRaw :136, cashForTotal :137, totalEquityComputed :138, totalCostComputed :139). |
| 2 | GET /portfolio/movers | portfolio.py:765 | MoversResponse (:752) | MoverItem.dayChange :745, quantity :748, equity :749 |
| 3 | GET /portfolio/sparklines | portfolio.py:965 | SparklineResponse (:957) | none (closes/dates are prices) |
| 4 | GET /portfolio/return-series | portfolio.py:1091 | ReturnSeriesResponse (:1081) | none (percent series; weights are qty x price internally, portfolio_returns.py:105-110, not returned) |
| 5 | GET /portfolio/risk | analysis.py:79 | none: raw dict from `portfolio_risk_cache` (shape PortfolioRiskReport, src/analysis/models.py:130) | var_95_1d models.py:133, var_95_5d :134 (risk.py:174,177,219,220). Dollars next to `_pct` (:135-136): dividing gives the portfolio value. |
| 6 | GET /stocks/{ticker}/analysis | analysis.py:25 | none: raw dict from `stock_analysis_cache` (shape ConsensusReport, models.py:101) | data_sources models.py:110, built at orchestrator.py:281 as "Portfolio positions (N shares, scope)" |
| 7 | GET /stocks/{ticker}/analysis/technical | analysis.py:46 | none: raw dict (same) | same as #6 (agents=["technical"] is a separate cache row, but the data_sources string is still in it) |
| 8 | GET /stocks/{ticker}/analysis/risk | analysis.py:63 | none: raw dict (same) | same as #6 |
| 9 | GET /activities | activities.py:75 | ActivitiesResponse (:65) | Activity.accountId :49, amount :53, units :55, description :57, fee :59 |
| 10 | GET /orders | orders.py:78 | OrdersResponse (:69) | Order.totalQuantity :60 |
| 11 | GET /stocks/{t}/transcript | openbb.py:122 | TranscriptResponse (:49) | none |
| 12 | GET /stocks/{t}/management | openbb.py:145 | ManagementResponse (:64) | none (executive pay is a public company figure) |
| 13 | GET /stocks/{t}/fundamentals | openbb.py:164 | FundamentalsResponse (:69) | none |
| 14 | GET /stocks/{t}/filings | openbb.py:181 | FilingsResponse (:95) | none |
| 15 | GET /stocks/{t}/news | openbb.py:208 | NewsResponse (:110) | none |
| 16 | GET /search | search.py:38 | SearchResponse (:29) | none |
| 17 | GET /stocks/{ticker} | stocks.py:249 | StockProfileCurrent (:71) | currentPositionQty :96, currentPositionValue :97, unrealizedPnl :99, avgOrderSize :104 (mean filled shares, stocks.py:360) |
| 18 | GET /stocks/{t}/ideas | stocks.py:523 | IdeasResponse (:166) | none numeric (free text, section 2) |
| 19 | GET /stocks/{t}/ideas/{message_id}/context | stocks.py:644 | StockIdeaContextResponse (:185) | none numeric (raw Discord text) |
| 20 | GET /stocks/{t}/ohlcv | stocks.py:734 | OHLCVSeries (:215), but returns `JSONResponse` (:852), bypassing response_model | ChartOrder.quantity :212 |
| 21 | GET /stocks/{t}/activities | stocks.py:867 | StockActivitiesResponse (:240) | StockActivity.units :234, amount :235, fee :236, description :237 |
| 22 | GET /stocks/{t}/trades | trades.py:452 | TradesResponse (:85) | EnrichedTrade.units :64, amount :65, fee :66, description :69, totalShares :74, marketValue :75, realizedPnl :79, unrealizedPnl :81 |
| 23 | GET /trades/recent | trades.py:606 | RecentTradesResponse (:93) | same as #22 |
| 24 | GET /watchlist | watchlist.py:61 | WatchlistResponse (:40) | none (market volume/prices) |
| 25 | POST /stocks/{t}/chat | chat.py:45 | ChatResponse (:37) | prompt context chat.py:152-154 ("You own {qty} shares ... avg cost"); response text is model output |
| 26 | GET /ideas | ideas.py:310 | IdeasListResponse (:68; IdeaOut :37) | none numeric; bare dict sourceMetadata :55 |
| 27 | GET /ideas/timeline | ideas.py:394 | TimelineResponse (:155) | same as #26 |
| 28 | GET /ideas/discord-parsed | ideas.py:500 | ParsedIdeasListResponse (:218; item :189) | none numeric (free text) |
| 29 | GET /ideas/{idea_id}/context | ideas.py:1091 | IdeaContextResponse (:244) | none numeric |
| 30 | GET /stocks/{t}/profile | profiles.py:121 | ThesisProfile (:70) | trackRecord: dict :86 -> currentQty (app/track_record.py:159). thesis/bullCase/bearCase/convictionRationale :73-77 may carry sizes (section 2). |
| 31 | GET /stocks/{t}/profile/revisions | profiles.py:215 | none: raw dict (snapshot :234) | whole snapshot_json = ProfileBody dump incl. aiAutofillJson (trackRecord.currentQty, consensus.data_sources) and interviewJson (profiles.py:64-65,194) |
| 32 | GET /profiles | profiles.py:245 | none: raw dict | none (queue shows which (symbol,bucket) pairs are held, no sizes) |
| 33 | GET /people | people.py:195 | none: raw dict | none |
| 34 | GET /people/{id} | people.py:248 | none | none |
| 35 | GET /people/{id}/revisions | people.py:293 | none | none |
| 36 | GET /identities/unmatched | people.py:409 | none | none (Discord ids/handles) |
| 37 | GET /credibility/categories | credibility.py:57 | none | none |
| 38 | GET /credibility/tier-multipliers | credibility.py:112 | none | none |
| 39 | GET /quotes | videos.py:179 | none | none (free text notes) |
| 40 | GET /quotes/{id} | videos.py:213 | none | none |
| 41 | GET /sentiment/summary | sentiment.py:109 | SentimentSummary (:24) | none |
| 42 | GET /sentiment/messages | sentiment.py:178 | MessagesResponse (:51) | none numeric |
| 43 | GET /sentiment/feed | sentiment.py:308 | FeedResponse (:98) | none numeric |
| 44 | GET /sentiment/status | sentiment.py:568 | PipelineStatus (:531) | none |
| 45 | GET /auth/me | auth.py:679 | MeOut (:223) | none (caller's own email) |
| 46 | GET /auth/config | auth.py:716 | AuthConfigStatus (:707) | none (user counts) |

Count of private fields found: 50 typed or blob fields (portfolio 22: Position 5, Summary 10, Recon 4, Mover 3; activities 5; orders 1; trades 8; stocks 9: profile 4, ChartOrder 1, StockActivity 4; analysis 3: var_95_1d, var_95_5d, data_sources; profiles 2: trackRecord.currentQty, revisions snapshot), plus the chat prompt sentence and AI-written profile text.

### Borderline (section 1)
- `Activity.institution` activities.py:61: brokerage name ("Robinhood"). Account identity, low. Recommend null for guests.
- `Activity.id` :48, `EnrichedTrade.id` trades.py:60, `Order.brokerageOrderId` orders.py:55: broker ids; unknown whether they embed account ids. Recommend opaque/hashed for guests.
- `PortfolioSummary.connectionStatus` :116 and `lastSync` :110: account health, not size. Keep.
- `EnrichedTrade.portfolioPct` trades.py:76: public by design, but with `marketValue` it yields the portfolio total. Fine once marketValue is null.
- `ReconPositionMeta` (portfolio.py:122-129): per-share prices only; whole `recon` should be owner-only by design.
- `ThesisProfile.levels` :80 (entry/target/stop): price levels, public.
- `PortfolioRiskReport.top_risk_contributors` models.py:140: weight_pct is a share of the top-15 sum, not of the portfolio (risk.py:196-203). Not private; correlation_matrix keys list the top-15 holdings by dollar rank (ranking only).
- `Position.rawSymbol`, `tvSymbol`, `companyName`, `StockProfileCurrent.marketCap` :132: public.
- `Order.notifiedAt` :66: Discord notification flag. Harmless.
- `Position.accountId` for merged rows is a comma-joined list (portfolio.py:481): leaks the number of accounts holding a ticker.
- Positions are already merged per (symbol, assetType) across accounts (portfolio.py:457-497). Confirm that is "no grouping".

## 2. Things a field-marking approach would miss

### 2a. No response model: hand-built or cached JSON
| Where | What leaks |
|---|---|
| analysis.py:24-88 (all four routes return the orchestrator's dict) | See rows below. |
| `stock_analysis_cache.result` (orchestrator.py:72-120 read, :374-420 write) | `data_sources` list holds "Portfolio positions (N shares, scope)" (orchestrator.py:281). Only leak found: agents never read `input.position` or `portfolio_value` (grep of src/analysis finds no use), so narrative and `agent_signals[].metrics` carry no sizes. Old rows already hold the string. Redact on read, by whitelist. |
| `portfolio_risk_cache.result` (orchestrator.py:516-545 read, :672-684 write) | `var_95_1d`, `var_95_5d` in dollars next to `var_95_1d_pct`, `var_95_5d_pct` (models.py:133-136). total = var / pct x 100. The empty-report path (orchestrator.py:575-576) carries them too. Other keys are weights/percents. |
| profiles.py:214-238 `/profile/revisions` | `snapshot` = raw `snapshot_json`: ProfileBody dump incl. `aiAutofillJson` (trackRecord.currentQty, consensus.data_sources) and `interviewJson` (profiles.py:64-65, 194). The UI reads only `conviction` and `createdAt` (ProfilePanel.tsx:71-74). |
| `/profiles`, people, credibility, videos | raw dicts, no sizes. |
| stocks.py:852-855 OHLCV | `JSONResponse(payload.model_dump())` bypasses response_model, so field removal must happen before it. It also sets `Cache-Control: public, max-age=300` on a body holding `orders[].quantity` (section 5). |

Guest GET on analysis can start a model run: `get_stock_analysis` runs `_compute_analysis` when no cache row exists (orchestrator.py:456) and spawns a background refresh on a stale row (orchestrator.py:451-453). Neither needs `refresh`. Any ticker (path not validated, analysis.py:25) and any `agents` subset (part of the cache key) can trigger it. Design decision 11 says guests never trigger a run.

### 2b. Free text and formatted strings that embed sizes
- Broker `description`: `EnrichedTrade.description` (trades.py:69, set :382; SQL :489, :684, :773), `StockActivity.description` (stocks.py:237, :923), `Activity.description` (activities.py:57, :197). trades.py:205-210 documents the format "LONG CALL 1.000 units of NVDA @ $123.00 (OPEN)". `_is_option_row` keys off this text (trades.py:224-232). Order-sourced trade rows have description NULL (:520).
- `ConsensusReport.data_sources` (above).
- `ThesisProfile` text (profiles.py:73-79): `synthesize` prompts with `json.dumps(body.autofill)[:3000]` (profiles.py:484), `interview` likewise (:445, :454). `autofill.trackRecord.currentQty` (track_record.py:159) is inside, so stored thesis/bull/bear text can state share counts. Stored text cannot be seen from code; needs a data audit of `stock_thesis_profiles` and revisions.
- Chat prompt (2g) and `ChatResponse.response`.
- NLP parser: `idea_text`/`idea_summary` come from the Discord message only (src/nlp has no portfolio lookups). That is the accepted known gap.
- Other bots' Discord posts: ingest skips only the app's own bot (discord_ingest.py:246-248) and stores others with `is_bot`. Only `/sentiment/feed` filters `is_bot` (sentiment.py:351). `/stocks/{t}/ideas/{id}/context` filters author `qbot` (stocks.py:674). `/ideas/discord-parsed`, `/sentiment/messages`, `/ideas/{id}/context` do not filter. If any bot posts fills, they are served raw.
- `src/journal_generator.py` writes files only (:478, :991); no route imports it. Not served.
- Bot order formatting (src/bot/formatting/orders_view.py) posts to Discord; not an API surface.

### 2c. Bare `dict` / `Any`
- `IdeaOut.sourceMetadata` ideas.py:55 (`dict[str, Any]`); contents of `user_ideas.source_metadata` unknown.
- `ThesisProfile.catalysts`, `risks` (:78-79), `levels` (:80), `trackRecord` (:86, contains currentQty).
- `AnalystSignal.metrics` models.py:88; `PortfolioRiskReport.top_risk_contributors` :140, `correlation_matrix`, `sector_exposure`.
- `PortfolioSummary.assetBreakdown: dict[str, float]` portfolio.py:113 (dollars by asset type). `ReconMeta.priceSourceBreakdown` :140 (counts).
- Raw-dict routes: `/profiles`, `/people*`, `/identities/unmatched`, `/credibility/*`, `/quotes*`, `/profile/revisions`.

### 2d. Query parameters
- `GET /portfolio`: `recon` (portfolio.py:153) adds ReconMeta (cash, total equity, total cost). `account_id` (:158) filters positions and balances to one account: per-account weights and cash. `asset_class` (:154) recomputes `portfolioDiversity` and summary percents over the filtered set (:500-531). `bucket` (:162) gives per-bucket views; percent-only, accepted by decision 13.
- `GET /activities`: activityType, symbol, startDate, endDate, limit up to 500, offset; `total` is a count (activities.py:76-94).
- `GET /trades/recent`: `types=all` includes DIVIDEND/FEE/SPLIT rows (trades.py:609-617, 640-645), `days` up to 365, `limit` up to 100.
- `GET /orders`: ticker, status, include_drip, limit up to 200.
- `GET /stocks/{t}/analysis`: `refresh` (owner via access.py:61), `agents`, `bucket`.
- `GET /profiles?queue=1`: lists held (symbol, bucket) pairs (profiles.py:272-299); no sizes.
- `GET /ideas?q=` ILIKE over content (ideas.py:352-354); `GET /quotes?q=`.
- Debug switches: env `DEBUG_ENDPOINTS` (main.py), frontend `NEXT_PUBLIC_DEBUG_UI` (DebugOverlay.tsx:11), `NEXT_PUBLIC_ENABLE_RECON` (ReconPanel.tsx:13-15; recon is on whenever NODE_ENV is not production).

### 2e. Pairs from which a private number can be computed
- Position: equity + portfolioDiversity (portfolio.py:531: total = equity / pct x 100); quantity x currentPrice = equity; openPnl + openPnlPercent -> cost basis; quantity x averageBuyPrice = cost; dayChange + dayChangePercent -> prior value.
- Summary: unrealizedPL + unrealizedPLPercent -> totalCost; dayChange + dayChangePercent -> totalValue (portfolio.py:567-571); assetBreakdown / cryptoValue vs totalEquity.
- Movers: equity, dayChange, quantity with price/pct (portfolio.py:854-886).
- Trades: units x price = amount; marketValue + portfolioPct -> portfolio total (trades.py:330); totalShares x currentPrice = marketValue; realizedPnl + realizedPnlPct + price -> units (trades.py:358-359); unrealizedPnl + unrealizedPnlPct -> lot cost = units x price (:369-370).
- Orders: totalQuantity x executionPrice. Chart markers: quantity x price. StockActivity: units x price ~ amount.
- Stock profile: currentPositionValue / latestClosePrice = qty; unrealizedPnl + unrealizedPnlPct -> cost; avgBuyPrice x qty.
- Risk: var_95_1d / var_95_1d_pct x 100 = total value.
- Rounding (2-4 dp) does not prevent any of these.

### 2f. Stored AI text and prompt context
- Analysis narrative: prompt (consensus.py, `_generate_narrative`) contains ticker, verdict and each agent's `reasoning` only. No sizes. Stored in `stock_analysis_cache` and served.
- Profiles: see 2b. Context included `trackRecord.currentQty` and `consensus` incl. `data_sources`.
- `ideaSummary` / `idea_text`: message-only context.

### 2g. Chat endpoint context (chat.py)
- Price: "Current price of {symbol}: $x" (:88).
- Ideas: last 5 parsed ideas with direction, labels, first 200 chars of idea_text, author (:92-122). Raw Discord text, accepted.
- Position (:125-155): `SUM(quantity)` and weighted avg cost, always appended even when not held (qty 0): "You own {qty} shares of {symbol} at avg cost ${avg_cost}". Private: share count. Bucket-scoped by the `bucket` query param.
- `request.context` from the client is appended verbatim (:173-174). The frontend does not send it (ChatWidget.tsx:67) but the BFF forwards the whole body (chat/route.ts:25, 33).
- `sources` contains "Portfolio positions" (held-or-not hint only).
- Model output can restate anything in the prompt.

## 3. Derived values the guest view needs

"Total there?" = a portfolio total is already computed at that spot.

| Needed % | Inputs in backend | Total there? |
|---|---|---|
| Trade size `tradePct` (EnrichedTrade: amount / portfolio) | amount trades.py:378 (activities are fee-inclusive net, orders gross price x filled, :517); units :64 | Yes. `_compute_total_portfolio_value` trades.py:195-197, called :590 (stock trades, bucket-scoped over all positions, :575-589) and :818 (recent). Positions-only (no cash), price = `COALESCE(current_price, price)`, which differs from portfolio.py's price cascade (:327-361), so small mismatches vs `portfolioDiversity`. |
| Dividend yield | DIVIDEND rows `amount` (trades.py:378) and position `market_value` (:326, map :189). What `price`/`units` hold on dividend rows is unknown (open question 2). | Position value only. |
| Order size % (orders page) | orders.py:140 total_quantity, :144 execution_price | No. Would need the trades.py:575-590 query. |
| Activity / StockActivity size % | activities.py:163-167; stocks.py:896 (amount, units, price) | No. |
| Chart marker size % (design keeps price/side/date only) | stocks.py:806-842 quantity, price | No. |
| assetBreakdown as shares of 100 | portfolio.py:518-526; total_equity :515 | Yes, positions-only. `totalValue` adds positive cash (:553). |
| Crypto weight and crypto P&L % (computed client-side today, CryptoSection.tsx:46-62) | portfolio.py:519-526 crypto_value, crypto_pnl; crypto cost = sum(quantity x averageBuyPrice) as :511 | Yes (:515). |
| Cash weight (optional) | portfolio.py:541 raw_cash, :553 total | Yes. |
| Per-position weight, P/L %, day % | already sent: portfolioDiversity :531, openPnlPercent :428, dayChangePercent :430 | Yes. The `asset_class` filter changes the denominator (:510-531). |
| Stock page position weight and "held" flag | stocks.py:343-351 (null qty currently means "not held", :351) | No total in stocks.py. A nulled guest view needs an explicit boolean. `currentWeightPct` exists in track_record.py:148, 160. |
| Movers weight (optional) | portfolio.py:854 equity per item | Can sum equity over `items` (:877-886). |
| Summary percents | unrealizedPLPercent :621, dayChangePercent :623 | Yes. |
| Risk percents | var_95_1d_pct risk.py:216-221 | Yes. |
| Stock position card (frontend recomputes P/L %, day %, avg cost, weight, RobinhoodPositionCard.tsx:28-55) | the merged position row already has averageBuyPrice, openPnlPercent, dayChangePercent, portfolioDiversity | Yes. |
| Positions page weight and sector breakdown (positions/page.tsx:148, 366, 415-421) | portfolioDiversity; sector is not sent (`sector: ''`, mappers.ts:142); risk blob has `sector_exposure` weights | Yes (risk blob, top 15 only). |

## 4. Frontend consumers

Frontend root `C:\github\dev\LLM-portfolio-frontend\frontend`; paths below are relative to `src/`.

### 4a. Types in `types/api.ts` carrying private fields
- PortfolioSummary :14-31: totalValue :15, totalEquity :16, totalCost :17, unrealizedPL :18, dayChange :20, cashBalance :22, buyingPower :26, assetBreakdown :27, cryptoValue :28, cryptoPnl :29.
- Position :33-51: accountId :35, quantity :36, equity :39, openPnl :40, dayChange :42.
- ReconMeta :65-72: cashRaw :67, cashForTotal :68, totalEquityComputed :69, totalCostComputed :70.
- Order.totalQuantity :90.
- StockProfileCurrent: currentPositionQty :128, currentPositionValue :129, unrealizedPnl :131, avgOrderSize :136.
- ChartOrder.quantity :191.
- Activity :405-421: accountId :407, amount :411, units :413, description :415, fee :417, institution :419.
- StockActivity :434-443: units :439, amount :440, fee :441, description :442.
- EnrichedTrade :455-476: units :462, amount :463, fee :464, description :465, totalShares :469, marketValue :470, unrealizedPnl :472, realizedPnl :474.
- ConnectionInfo :488-497 (owner only): accountId, name, institutionName.
- ConsensusReport.data_sources :529.
- PortfolioRiskReport var_95_1d :535, var_95_5d :536. Its `top_risk_contributors` :542 is typed `{symbol, weight, contribution}` but the backend sends `{ticker, weight_pct, annualized_vol, contribution_pct}`; unused by the UI.
- EquityPoint.equity :565 (owner only).
- TrackRecord.currentQty :585.
- `types/ideas.ts:165-169`: MoverItem dayChange, quantity, equity.

### 4b. Readers of private fields
`hooks/usePrivacy.ts`: `hideSizes` = `isGuestView` = role is not owner, and true while the session loads. The role comes from the session cookie, up to 24 h stale (auth.ts:269).

| File:line | Reads / renders | %-only branch? |
|---|---|---|
| components/dashboard/HoldingsTable.tsx:90, 92, 117 | sort values `equity`, `quantity`; default sort key `equity`, restored from localStorage (:125-128) | Partly. Column dropped (:114), shares gated (:344, :370). Weight uses portfolioDiversity (:342). Sort keys not gated. |
| components/dashboard/CryptoSection.tsx:46-62, 81-88 | sums `equity`, `openPnl`, `quantity x averageBuyPrice`, `summary.totalEquity`; header shows weight and P/L % | Qty column gated (:106, :136). Header math not gated. |
| components/stock/RobinhoodPositionCard.tsx:28-55, 123-124, 134, 145, 165-179 | quantity, equity, dayChange, accountId, aggregated to P/L %, avg cost, day %, weight | Shares and accounts gated (:132, :165). Hero %, avg cost, today, weight computed from private fields, not gated. |
| app/portfolio/positions/page.tsx:43, 136, 148, 356, 366, 370-372, 381, 415-421 | via `toUiPosition` (lib/mappers.ts:126-144): marketValue, unrealizedPL, dayChange, quantity; weight = marketValue / sum | Qty gated (:262, :354). Weight, P/L arrow, sort, sector bars not. |
| app/portfolio/orders/page.tsx:176-188 | quantity, filledQuantity, totalValue via `toUiOrder` (mappers.ts:181-182, 191) | Yes (:108, :110, :128, :176, :184). |
| components/trade/BlossomTradeCard.tsx:54, 63, 102, 108-111, 232-235 | realizedPnl colour, amount, units, fee, description | amount and units gated (:98-112). realizedPnl colour (:54, 63), fee (:232) and description (:233-235) not gated. Used by TradeRecap.tsx:81, TradesPanel.tsx:48, ActivityFeed.tsx:165. |
| components/activity/ActivityFeed.tsx:74-75 | client search over `description` | no |
| components/stock/StockChart.tsx:181, 379, 420 | order marker `quantity` ("BUY 50", "50 shares", "50 shares @ $x") | No usePrivacy at all; shown to guests today. |
| components/stock/StockMetrics.tsx:129, 140-141 | currentPositionQty gates the Trade Activity block; avgOrderSize | avgOrderSize gated (:140). |
| components/stock/AnalysisPanel.tsx:231 | `report.data_sources.join(', ')` (shows "Portfolio positions (N shares ...)") | no |
| components/stock/ProfilePanel.tsx:50-60, 74 | trackRecord weight (public); revisions fetch (reads only conviction, createdAt) | n/a |
| components/dashboard/DebugOverlay.tsx:29-49 | totalEquity, totalValue, cashBalance, dayChange, summary JSON dump | Gated (:13) plus env `NEXT_PUBLIC_DEBUG_UI` (:11). |
| components/dashboard/ReconPanel.tsx:95, 136-148 | cashRaw, cashForTotal, totalEquityComputed, totalCostComputed | Gated (:95). Enabled by env (:13-15). |
| components/portfolio/EquityCurveCard.tsx:82, 106-110, 174, 244 | equity-curve dollars ("Value $") | No usePrivacy; see 4d. |
| components/dashboard/PortfolioRiskCard.tsx:74, 82 | only `_pct` fields | already %-only |
| RobinhoodHeader.tsx:96-100, TopMovers.tsx, DailyMoversTable.tsx:35, 200, TickerBar.tsx:22-26, HomeSummary.tsx | percents, prices, counts only | already %-only |
| lib/mappers.ts:209-226 `toUiStockPosition` | currentPositionQty/Value/unrealizedPnl | dead code (no importer) |
| hooks/useActivities.ts, useStockActivities.ts | `Activity` / `StockActivity` | no component uses them, so `/api/activities` and `/api/stocks/{t}/activities` have no UI but remain live endpoints |

Files using `usePrivacy` for size gating: orders/page, positions/page, CryptoSection, DebugOverlay, HoldingsTable, HomeSummary, ReconPanel, RobinhoodPositionCard, StockMetrics, BlossomTradeCard. Using it only for `canWrite` / `canChat`: credibility/page, research/page, settings/page, timeline/page, IdeaDetailDrawer, IdeasPageContent, QuoteCard, ProfilePanel, TimelineFeed, ChatWidget.

### 4c. What breaks if a private field arrives as `null`
`formatMoney/Percent/Quantity/Number` are null-safe (lib/format.ts:19-62, 214). Breakage is arithmetic and coercion.
- positions/page.tsx via mappers.ts:128-140 (`?? 0`): marketValue 0, so every weight reads "0.0%" (:148, :366). `pos.unrealizedPL >= 0` (:370-372) is always true, so losers get a green up arrow. `pos.dayChange === 0 && pos.dayChangePercent === 0` (:381). Default sort `value` (:43, :136) is meaningless. Sector bars 0% (:415-421).
- RobinhoodPositionCard.tsx:29-35, 46: totalCost 0 gives "▲ +0.00% Total return" (:123-124) and "$0.00" Avg Cost (:32, :145); `totalEq` 0 gives day "—" (:41-43); diversity "—" (:46, :77). `acct.name.length` (:172) throws if accountId is null; reachable when a stale-cookie owner session (hideSizes false) meets server redaction.
- CryptoSection.tsx:47, 52, 57, 60-62: header shows "+0.00%" and drops the weight (`portfolioEquity` 0, :61-62, :81).
- BlossomTradeCard.tsx:54-62: SELL with null realizedPnl loses green/red. :102 `Math.abs(null)` is 0, so "$0.00 dividend received" if not hidden.
- StockChart.tsx:181 text "BUY null"; :379 "BUY null shares"; :420 renders " shares @ $x".
- StockMetrics.tsx:129: Trade Activity block disappears when qty is null.
- HoldingsTable.tsx:90-92, 174: `null - null` = 0, so order is unsorted.
- orders/page.tsx via mappers.ts:181-182: quantity 0, totalValue 0 (not null) if not hidden.
- AnalysisPanel.tsx:231: `.join` throws if `data_sources` is null or missing.
- EquityCurveCard.tsx:55-56, 244: `fmtUsd(n)` throws on null (guarded at :242, not in the chart formatter :174). The endpoint is owner-only, so guests get 403 and "Couldn't load the curve" (:327-330).
- `usePrivacy` (cookie role) can disagree with the server role for up to 24 h, so components should key on null values, not only on `hideSizes`.

### 4d. Owner-only UI and gating
| UI | File:line | Gated? |
|---|---|---|
| "Value $" toggle; `equity-curve-mode` restored from localStorage | EquityCurveCard.tsx:271-285, 30, 71-74 | No. A guest with stored `value` fetches the owner-only route and gets a 403. |
| Sync Brokerage button (POST /api/portfolio) | positions/page.tsx:177-184, 77 | No (BFF requires owner, portfolio/route.ts:56). |
| Analysis refresh button (`?refresh=true`) | AnalysisPanel.tsx:166-176, 93; text :138 | No (BFF and backend return 403). |
| Recon overlay (`?recon=1`) | ReconPanel.tsx:49-50, 95 | Yes (hideSizes). |
| Debug overlay | DebugOverlay.tsx:11-13 | Yes. |
| ConnectionBanner "Reconnect" link to /settings | ConnectionBanner.tsx:32-37 | No; banner shown to everyone. |
| Account picker | none in UI; `account_id` only forwarded by the BFF (portfolio/route.ts:18-19) | n/a |
| Settings connections / users | settings/page.tsx:54, 58, 132-138 | Yes (isOwner). |
| Idea capture/edit, profile build, quotes, people editor, review queues | IdeasPageContent.tsx:147, 173; ProfilePanel.tsx:175; QuoteCard.tsx:112; credibility/page.tsx:107, 116, 180; research/page.tsx:217; timeline/page.tsx:26, 53; TimelineFeed.tsx:130; HomeSummary.tsx:109 | Yes (canWrite / isGuestView). |
| Chat | ChatWidget.tsx:39 (canChat) | Yes; no "chats left" display yet. |

### 4e. Route handlers forwarding client query or account params (`app/api/**/route.ts`)
- `portfolio/route.ts:15-19`: `recon=1`, `asset_class`, `account_id` forwarded with only `requireRole('guest')`.
- Whole query string forwarded: `activities/route.ts:19-32`, `ideas/route.ts:15-19`, `ideas/timeline/route.ts:15-19`, `parsed-ideas/route.ts:15-19`, `quotes/route.ts:14-17` (only `refresh` is checked).
- Named params plus `bucket` (via `forwardBucket`, lib/bucket.ts): `trades/route.ts:17-23` (limit, days, types), `stocks/[ticker]/trades` (limit, offset), `orders/route.ts:14-24` (status, ticker, include_drip), analysis routes (`agents`, analysis/route.ts:28-29), `profiles/route.ts`, `people/route.ts`.
- `stocks/[ticker]/chat/route.ts:21-33`: forwards the whole JSON body, including any `context`.
- `lib/middleware-rules.ts:107-118`: guests pass every GET `/api/*` except `/api/connections` and `/api/users`; `/api/portfolio/equity-curve` is blocked only by its handler (owner) and the backend.
- `scripts/check-route-guards.mjs` exists and needs updating for any new route.

## 5. Caching

| Cache | Where | Keyed by role/viewer? | Leak? |
|---|---|---|---|
| `stock_analysis_cache` table | orchestrator.py:72-120, 374-420 | No: (ticker, analysis_type, bucket) | LEAK: payload `data_sources` holds a share count, served to all roles. Redact on read. |
| `portfolio_risk_cache` table | orchestrator.py:516-545, 663-684 | No: ('default', bucket) | LEAK: var_95_1d/5d dollars. |
| Viewer role cache | identity.py:49, 81 (30 s) | by user id; stores role only | No. |
| yfinance TTL caches | market_data_service.py:27-39 | by symbol | No (public data). |
| OpenBB TTL caches | openbb_service.py:30-42 | by symbol | No. |
| `lru_cache` | config.py:91, aws_secrets.py:189 | settings | No. |
| Webhook id cache | webhook.py:46-113 | n/a | No. |
| OHLCV `Cache-Control: public, max-age=300, stale-while-revalidate=60` | stocks.py:852-855 | header says shared-cacheable, no Vary | LEAK RISK: body includes `orders[].quantity`. The BFF re-serialises and uses `cache: 'no-store'` (ohlcv/route.ts:28), so not exploitable today, but any proxy cache in front of the API would share owner and guest bodies. |
| SWR in-memory map | SWRProvider.tsx:56 | one per page load; cleared when the user changes (:72-76) | Fine within one session. |
| SWR localStorage `app-swr-cache-v2:{userId}` | SWRProvider.tsx:79-99, swr-cache.ts:3-19 | by user id, not role. Excludes only `/api/users` and `/api/connections` (swr-cache.ts:14) | LEAK: (1) existing guest/family users' stored payloads hold the old dollar fields until the key is bumped (e.g. to v3) or cleared; (2) a user demoted from owner keeps owner payloads, including equity-curve, under the same id. Add equity-curve to the never-persist list. |
| SWR `keepPreviousData: true` | SWRProvider.tsx:111 | n/a | Same-user only. |
| Next fetch cache | every BFF GET handler uses `cache: 'no-store'` and `dynamic = 'force-dynamic'`. Only `search/route.ts:37` has `next: {revalidate: 60}` (public symbol data). Handlers without explicit `no-store` still set force-dynamic (e.g. sentiment/messages/route.ts:1). | n/a | No. The spec's "22 handlers cache 30-3600 s" is no longer true. |
| `vercel.json:6-10` | `Cache-Control: no-store, max-age=0` on `/api/(.*)` | n/a | Good. |
| Frontend role cache | session-role.ts:11-25 (30 s, by user id) | role only | No. |
| JWT cookie role | auth.ts:203-243, 269 | up to 24 h stale | Drives `usePrivacy`; can disagree with the server. |
| `useSWR` dedupe / poll intervals | hooks/* | key includes bucket only | Same-user only. |
| localStorage prefs | holdings-sort-*, equity-curve-mode, portfolio-watchlist, etc. | no | Harmless, except sort/mode keys that refer to hidden private columns. |

## 6. Tests that exist for these routes

`tests/conftest.py:57-142` blocks real DB access; a patch at `src.db.execute_sql` misses modules that imported the name (the guard message says to patch the importing module). `test_access_matrix.py` stubs handlers (no SQL) and overrides `resolve_viewer` via its `client_as` fixture (:35-56). `test_identity.py` patches `app.identity.execute_sql`.

| Route | Test file(s) | Mocks execute_sql? Patch target |
|---|---|---|
| GET /portfolio | test_portfolio_price_routing.py (8 calls); test_prod_hardening.py:94 (401 only) | Yes. `app.routes.portfolio.execute_sql` plus get_latest_closes_batch, get_previous_closes_batch, get_realtime_quotes_batch |
| GET /portfolio/movers | test_portfolio_price_routing.py; test_ideas_route.py | Yes. `app.routes.portfolio.execute_sql` |
| GET /portfolio/sparklines | none | none |
| GET /portfolio/return-series | test_return_series_route.py; test_portfolio_returns.py (pure) | Yes. `app.routes.portfolio.execute_sql`, `get_ohlcv`, `get_crypto_price_series` |
| GET /portfolio/risk; /stocks/{t}/analysis, /technical, /risk | test_analysis_routes.py | No SQL: patches `app.routes.analysis.get_stock_analysis` / `get_portfolio_risk` (AsyncMock) |
| orchestrator, cache, risk math | test_analysis_orchestrator.py; test_orchestrator_total_value.py; test_risk_var_pct.py; test_analysis_credibility_passthrough.py | Yes. `src.analysis.orchestrator.execute_sql` |
| GET /activities | none | none |
| GET /orders | test_orders_route.py (9 calls) | Yes. `app.routes.orders.execute_sql` |
| GET /stocks/{t}/transcript, management, fundamentals, filings, news | none (test_openbb_service.py tests the service only) | none |
| GET /search | none | none |
| GET /stocks/{t}, /ideas, /ideas/{id}/context, /ohlcv, /activities | none | none |
| GET /stocks/{t}/trades; GET /trades/recent | test_trades_route.py | Yes. `app.routes.trades.execute_sql` |
| app/track_record.py (profile trackRecord) | test_track_record.py | Yes. `app.track_record.execute_sql` |
| GET /watchlist | test_access_matrix.py only | No (stubbed handler) |
| POST /stocks/{t}/chat | test_prod_hardening.py:134-175; test_access_matrix.py:224 | `app.routes.chat.execute_sql`, `app.routes.chat.OpenAI`, `get_latest_close`; access matrix stubs the handler |
| GET /ideas; /ideas/{id}/context | test_ideas_route.py; test_auth_password.py (one /ideas call) | Yes. `app.routes.ideas.execute_sql` |
| GET /ideas/timeline | test_content_sources_auth.py:285 | Yes. `app.routes.ideas.execute_sql` |
| GET /ideas/discord-parsed | test_curation_preservation.py | Yes. `app.routes.ideas.execute_sql` |
| GET /stocks/{t}/profile | test_profiles_crud.py | Yes. `app.routes.profiles.execute_sql`, `compute_stock_track_record` |
| GET /profiles | test_profiles_queue.py | Yes. `app.routes.profiles.execute_sql` |
| GET /stocks/{t}/profile/revisions | none | none |
| GET /people, /people/{id}, /people/{id}/revisions, /identities/unmatched | test_people_api.py | Yes. `app.routes.people.execute_sql` |
| GET /credibility/categories, /tier-multipliers | test_credibility_api.py | Yes. `app.routes.credibility.execute_sql` |
| GET /quotes, /quotes/{id} | test_videos_api.py | Yes. `app.routes.videos.execute_sql` |
| GET /sentiment/summary | test_sentiment.py (calls the function directly) | Yes. `app.routes.sentiment.execute_sql` (side_effect) |
| GET /sentiment/messages, /feed, /status | none | none |
| GET /auth/me | test_auth_password.py (4 calls) | Yes. `app.auth.execute_sql` |
| GET /auth/config | test_content_sources_auth.py:218 | Yes. `src.db.execute_sql` (works because the function imports it locally) |
| Role matrix | test_access_matrix.py | none (handlers stubbed) |

No existing test seeds dollar values and asserts their absence, and none runs every GET as a guest.

## 7. Open questions
1. Do option contracts appear in `positions` (and so in `portfolioDiversity`, the trades.py:149-192 totals, risk top 15, movers)? No code filters them from positions; only trades filter, by description text (trades.py:214-232). `api.ts:48` mentions `'option'` as an assetType.
2. For DIVIDEND/FEE activity rows, what do `units` and `price` hold? Needed to decide whether `price` is safe and how to compute a dividend yield.
3. Do any bots other than the app's own post fills or amounts into `discord_messages` (is_bot true)? Several routes serve those rows unfiltered (2b).
4. What do existing `stock_thesis_profiles` rows, their revisions and `user_ideas.source_metadata` contain (share counts, dollar sizes)? Needs a data audit.
5. Is there an nginx or CDN cache in front of the API that honours the OHLCV `Cache-Control: public`? Not in either repo.
6. Which models get `tradePct`: EnrichedTrade only, or also Order, Activity, StockActivity and ChartOrder? Only trades.py has a total today.
7. Should the backend add a "held" boolean and position weight on `/stocks/{t}`, since `currentPositionQty == null` currently means "not held" (stocks.py:351)?
8. What should a guest get from `/stocks/{t}/analysis*` with no cache row: a "not analysed yet" body in a shape `AnalysisPanel` accepts, or 404? And for a stale row (background refresh at orchestrator.py:451-453)?
9. Does "every position shown, no grouping" keep the existing per-ticker merge across accounts (portfolio.py:457-497)? Merged `accountId` leaks account counts.
10. Should `account_id` and `recon` be ignored or rejected (403) for non-owners at the backend? The BFF forwards both (portfolio/route.ts:15-19).
11. Should `/auth/config` (user counts) stay open to guests?
12. `POST /watchlist/validate` is not in `GUEST_WRITES`; no frontend caller found. Confirm it can stay owner-only.
