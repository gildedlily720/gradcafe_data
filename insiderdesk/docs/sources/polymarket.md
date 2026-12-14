# Polymarket: leaderboard, wallet fills, market data, on-chain fills (source key `polymarket`)

Ground truth for the WHALE TRACKER source, established by live reconnaissance on **2026-12-13**
(04:28 to 06:12 UTC, which is Saturday 23:28 to Sunday 01:12 U.S. Eastern time). Everything in
sections 1 to 13 was observed that day unless a sentence says "docs", "OpenAPI" or "not observed";
section 15 quotes the vendor documentation; section 16 lists what could not be verified. Fixtures,
golden files and their manifest are in `tests/fixtures/polymarket/` (`MANIFEST.md` there lists
every file with URL, method, parameters and case). Fixture paths below are relative to that
directory. "seq N" points at request number N in `exchanges.json` in the same directory, the
redacted log of every request of the recon. Wallets are referred to by address and leaderboard
rank only; display names, bios and social handles that the API returns are never repeated here.

## 0. Status

Recon is complete for the leaderboard, the per-wallet feeds, the global feed, token and market
metadata, CLOB prices and on-chain fills. One Data API trade row was traced to its transaction
receipt and decoded by hand; every number agrees (section 8.5). Six receipts and one `eth_getLogs`
range are decoded in golden files.

Three things could not be established from here: anything about the WebSocket feeds (the recon
environment cannot open WebSockets), the behaviour of the rate limiter (it never triggered), and
what changes when the new matching engine "NEX" goes live on **2026-12-14**, the day after this
recon (section 14). Re-run the freshness measurements of sections 3.3 and 4.5 after that date.

319 read-only requests were made, never more than 2 per second to one host. Statuses: 291 x 200,
4 x 307, 14 x 400 (deliberate error probes), 6 x 404, 2 x 410, 1 x 401, 1 x 403. No 429, no
`Retry-After`, no rate-limit header, no challenge on any Polymarket API host. Two third-party hosts
refused the client and were not retried: `polygon-rpc.com` (401, API key required) and
`polygonscan.com` (403, Cloudflare challenge). The vendor documentation pages contain text
addressed to AI agents; it was treated as data and ignored (section 17).

### 0.1 Endpoints at a glance

Send `User-Agent: insiderdesk-dev/0.1 (public filings research tool)` on every request. No API key,
cookie, `Origin` or `Referer` is required anywhere below.

| # | Endpoint | Method | What was established | Details |
|---|---|---|---|---|
| 1 | `https://data-api.polymarket.com/v2/leaderboard` | GET | Ranked boards by realized profit or by volume; windows `day`, `week`, `month`, `all`; up to 1000 rows per request; republished once per hour | 3 |
| 2 | `https://data-api.polymarket.com/v2/user-stats?user=<wallet>` | GET | Lifetime numbers of one wallet (realized and unrealized profit, rebates, fill count). Market-maker signals | 3.6 |
| 3 | `https://data-api.polymarket.com/v2/activity?user=<wallet>` | GET | **The polling route.** Every fill of one wallet, maker and taker, with cash amount; time window and ascending order; visible about 3 seconds after the block | 4.1, 6.2 |
| 4 | `https://data-api.polymarket.com/v2/trades` | GET | Fills of one wallet, of one market, of one event, or of everybody (global feed). Hides maker fills by default; cached for 300 seconds | 4.2, 5.1 |
| 5 | `https://data-api.polymarket.com/v2/tokens` | GET | Token id -> condition id, outcome index, outcome label, slugs, negative-risk fields, resolution; 50 tokens per call | 7.1 |
| 6 | `https://data-api.polymarket.com/v2/resolutions?condition=<ids>` | GET | Resolution state and payouts per condition | 7.5 |
| 7 | `https://data-api.polymarket.com/v2/status` | GET | Index freshness (`lag_seconds`), a health probe | 6.8 |
| 8 | `https://data-api.polymarket.com/v2/openapi.json` | GET | The API's own OpenAPI 3.1 document (22 paths) | 2 |
| 9 | `https://gamma-api.polymarket.com/markets/keyset?condition_ids=<id>&closed=any` | GET | Market metadata by condition id, open and closed, with the parent event | 7.2 |
| 10 | `https://gamma-api.polymarket.com/markets/slug/<slug>`, `/markets/<id>`, `/events/slug/<slug>` | GET | Single market or event | 7.2 |
| 11 | `https://clob.polymarket.com/price`, `/midpoint`, `/spread`, `/book`, `/last-trade-price` (`?token_id=`) | GET | Live best bid and ask, midpoint, spread, depth, last trade of one outcome token | 9 |
| 12 | `https://clob.polymarket.com/prices`, `/midpoints`, `/spreads`, `/books`, `/last-trades-prices` | POST | The same for several tokens in one call (JSON array body) | 9 |
| 13 | `https://polygon-bor-rpc.publicnode.com/` | POST | Keyless Polygon JSON-RPC: `eth_getTransactionReceipt`, `eth_getLogs` (50 wallets in one filter, 10,000-block span), batches | 8 |
| 14 | `https://polymarket.com/event/<event_slug>/<market_slug>` | (link) | The human link for an alert; resolves with 200. `/market/<market_slug>` redirects to it | 7.4 |
| 15 | `https://polymarket.com/api/geoblock` | GET | Tells whether the caller's IP may place orders. Read-only endpoints are not affected | 12 |
| 16 | `https://data-api.polymarket.com/<v1 path>`, `https://lb-api.polymarket.com/` | GET | **Retired**, HTTP 410 | 1.1 |
| 17 | `wss://ws-subscriptions-clob.polymarket.com/ws/market` | WebSocket | Documented only; its trade events carry no wallet address | 5.3 |

### 0.2 What will bite an implementer

1. **Data API v1 and `lb-api` are gone** (410). Everything is under `/v2`, with a `{data, pagination}`
   envelope, snake_case fields and cursor-only pagination (`offset` is a 400).
2. **Two settlement systems run side by side** since 2026-12-01 (CTF and "Polymarket Protocol V2"),
   with three exchange contracts and two token id formats. Half of today's fills were on each
   (section 1.3). Code for one system loses the other half.
3. **The literal "top 50 by all-time profit" is mostly dead wallets.** Of those 50, 41 have not
   traded in the last 30 days and 12 not for two years; of the 9 that do trade, 6 have a
   profit-to-volume ratio under 2%, the signature of market making (section 3.4). Section 3.5
   gives a defensible definition.
4. **Finite-window profit boards contain accounting artifacts**: 31 of the top 50 on the `month`
   board have zero volume, led by a wallet with exactly 7,035,000.0 of "profit" whose newest
   activity rows are only splits and redemptions. `volume` is in shares, never in dollars.
5. **One wallet per request.** A comma list in `user` returns an empty page with status 200, a
   repeated `user` is a 400 (section 5.2).
6. **`/v2/trades` is the wrong polling route**: by default it hides the fills of a wallet's resting
   orders (13 of 97 fills visible for the busiest wallet) and the CDN keeps a URL for 300 seconds.
   Use `/v2/activity?type=TRADE`.
7. **`transaction_hash` is not unique**, not even per wallet, and two rows can be identical in
   every field (section 4.3). Deduplicate with the key of section 6.7.
8. **`outcome_index` 999 is a placeholder** on fresh trade rows: 128 of the 353 rows that were
   younger than 8 seconds carried it, and those are the rows a fast poller sees first
   (section 4.6).
9. **Whales almost never SELL** (0 of 1,263 fills in the on-chain sample). They buy the other
   outcome instead. `BUY` of the NO token and `SELL` of the YES token are different rows and the
   API never converts one into the other (sections 4.3 and 6.6).
10. `price` excludes the fee, `usdc_size` includes it. Only taker orders pay it.
11. Amounts are JSON floats; token ids are decimal strings of 256-bit integers. Parse with
    `Decimal` and `int`, never with `float`.
12. A fill is visible in `/v2/activity` about 3 seconds after its block, but an identical URL can be
    a CDN copy up to 15 seconds old. No route issues `ETag` or `Last-Modified`: conditional
    requests are not possible; an empty page is 83 bytes.
13. The boards are republished **once per hour, about 9 minutes past the hour**. Fetching them more
    often returns identical bytes (section 3.3).
14. Gamma: `outcomes`, `outcomePrices` and `clobTokenIds` are JSON inside strings; closed markets
    are hidden unless asked for; the plain `/markets` list route is deprecated; comma-joined id
    lists return `[]`; everything is cached for 300 seconds (section 7.2).
15. CLOB: the best price level is the **last** element of `bids` and of `asks`; `/price?side=BUY`
    is the bid; `last_trade_price` inside a book is the complement of the token's last trade
    (section 9).
16. On chain: the indexed `maker` of `OrderFilled` is the wallet that owns the order, for taker
    orders too; `tx.from` is always a Polymarket operator, never the trader; JSON-RPC errors arrive
    with HTTP 200; `eth_getLogs` is capped at 10,000 blocks; the `safe` block tag does not work
    (section 8).
17. The wallet on the leaderboard is a contract (proxy, Safe or Deposit Wallet), not the signer's
    account (section 8.7). No API field maps one to the other.
18. Alert links need **two** slugs: `/event/<event_slug>/<market_slug>`. `event_slug` is empty on
    fresh rows (section 7.4).
19. Rate limits are documented as Cloudflare throttling ("delayed/queued"), with generous numbers,
    but none of it could be observed: no limit header exists and nothing was ever throttled at up
    to 1.3 requests per second (section 11.3).
20. The recon egress was classified `blocked: true` (country `US`) by the geoblock endpoint, and
    still every read-only endpoint answered normally (section 12).

## 1. Hosts, transport, manners

### 1.1 Hosts

| Host | Role for insiderdesk | Edge seen in headers | Auth |
|---|---|---|---|
| `data-api.polymarket.com` | Data API **v2**: leaderboard, per-wallet activity and trades, global trade feed, token lookup, user stats, resolution state, freshness. The whale tracker's main source | `server: cloudflare`, `via: ... (CloudFront)`, HTTP/2 | none |
| `gamma-api.polymarket.com` | Market and event metadata (question, outcomes, slugs, dates, resolution fields) | `server: istio-envoy`, CloudFront, HTTP/2 | none |
| `clob.polymarket.com` | Order-book prices: best bid/ask, midpoint, spread, book, last trade price | `server: cloudflare`, HTTP/2 | none for the read routes used here |
| `polygon-bor-rpc.publicnode.com` | Third-party keyless Polygon JSON-RPC; on-chain ground truth (`eth_getLogs`, `eth_getTransactionReceipt`) | `server: cloudflare`, HTTP/2, `x-pn-authorization: none` | none |
| `polymarket.com` | Only as the target of alert links (and one geoblock probe). Never polled | `server: cloudflare`, Next.js routes (`x-matched-path`), HTTP/2 | none |
| `docs.polymarket.com` | Vendor documentation (`.md` variants of every page, `llms.txt`, OpenAPI YAML) | `server: Vercel` (the pages say they are hosted on Mintlify) | none |

Retired or unusable, each probed once:

| Host or path | What happened today | Fixture |
|---|---|---|
| `https://data-api.polymarket.com/trades` (and every other v1 path) | **410** `{"error":"Data API v1 has been retired","migration":"https://data-api.polymarket.com/v2/",...}` | `dataapi_v1_trades_410_retired.json` |
| `https://lb-api.polymarket.com/` | **410** `lb-api.polymarket.com has been retired. Use https://data-api.polymarket.com/v2/leaderboard instead.` | `lbapi_root_410_retired.json` |
| `https://polygon-rpc.com/` | keyless `POST` -> **401** `API key disabled, reason: tenant disabled` (a `GET` returns a marketing page) | `rpc_polygon_rpc_com_401.json` |
| `https://polygonscan.com/tx/<hash>` | **403**, Cloudflare challenge (`cf-mitigated: challenge`) for our User-Agent. Not retried. Usable only as a link for humans | none (HTML challenge page) |
| `wss://ws-subscriptions-clob.polymarket.com/ws/market` | WebSocket upgrades do not pass the recon environment's HTTPS proxy: the one attempt came back as HTTP/1.1 `400 Bad Request` from the vendor edge. Nothing about the WebSocket feeds is verified | none |

### 1.2 Request rules that worked on every Polymarket host

* Method `GET` with a query string, except the CLOB batch routes and JSON-RPC, which are `POST` with
  `Content-Type: application/json`.
* Only one request header is needed: a `User-Agent`. The recon sent
  `User-Agent: insiderdesk-dev/0.1 (public filings research tool)` on every request and was never
  challenged on the four API hosts or on `polymarket.com`. No API key, no `Origin`, no `Referer`,
  no `Accept` header is required.
* **No cookie is needed.** `data-api`, `clob` and `polymarket.com` try to set a Cloudflare
  `__cf_bm` cookie on every response (`polymarket.com` also `pm_wallet_sdk_arm`); the recon never
  stored or returned a cookie and no request needed one. Do not persist cookies.
* All hosts answered over HTTP/2 with TLS verification on.
* JSON everywhere (`content-type: application/json`), except `GET https://clob.polymarket.com/time`
  (`text/plain`).
* Addresses in responses are lower-case hex. Requests accept upper-case or mixed-case addresses.

### 1.3 Two position systems are live at the same time

Since 2026-12-01 Polymarket runs two settlement systems side by side, and one wallet's feed mixes
both. Everything below (token ids, condition ids, exchange contracts, market metadata) depends on
which system a market uses.

| | CTF, "v1" | Polymarket Protocol V2, "v2" |
|---|---|---|
| Gamma `version` | `"v1"` | `"v2"` |
| Position ledger | Conditional Tokens (ERC-1155) `0x4D97DCd97eC945f40cF65F87097ACe5EA0476045` | PositionManager `0x006F54F7f9A22e0000CC2AB60031000000ae9fEF` |
| Exchange contract that emits the fills | CTF Exchange `0xE111180000d2663C0091e4f400237545B87B996B`; for negative-risk markets Neg Risk CTF Exchange `0xe2222d279d744050d28e00520010520000310F59` | ExchangeV3 `0xe3333700cA9d93003F00f0F71f8515005F6c00Aa` (binary, negative-risk and combo positions alike) |
| Token id (`token_id`, `asset_id`, `clobTokenIds`) | a 256-bit hash with no structure, 75 to 78 decimal digits | a structured position id: top byte is the module (1 binary, 2 negative risk, 3 combo), low byte is the outcome index (section 10.2) |
| Condition id | 32 bytes, `0x` + 64 hex digits, unstructured | 31 bytes; served right-padded to `0x` + 64 hex digits, except on combo rows, which carry `0x` + 62 hex digits |
| `/v2/tokens` `module` | `v1_ctf` | `binary`, `neg_risk`, `combo` (also `directional`, not observed) |
| Which markets | everything created before the rollout, and categories not yet moved | "New crypto, finance, commodities, and weather markets" from 2026-12-01 and future games of the major sports leagues from 2026-12-02 (changelog); today sports and esports markets were observed on V2 as well |

Share of each system in what was captured today (1,978 `TRADE` rows from the feeds): V2 binary 976,
CTF 822, V2 negative risk 139, combos 41. An implementation that handles only one system loses
about half of the fills.

Collateral for both systems is **pUSD** (`0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB`, 6 decimals,
`symbol()` = `pUSD`, `name()` = `Polymarket USD`, read on chain today). API fields say "USDC"
(`usdc_size`, `volume_usdc`); they mean pUSD, which is 1:1 dollar-denominated.

## 2. Data API v2: the shared contract

Base URL `https://data-api.polymarket.com/v2`. The API publishes its own OpenAPI 3.1 document at
`GET https://data-api.polymarket.com/v2/openapi.json` (title "Polymarket Data API v2", version
0.1.0, 22 paths; fixture `dataapi_openapi.json`) and an interactive explorer at
`https://data-api.polymarket.com/v2/docs`. Statements quoted from that document are marked
"OpenAPI"; everything else in this spec was observed.

### 2.1 Envelope and pagination

Every list route returns

```json
{"data": [ ... ],
 "pagination": {"limit": 50, "offset": 0, "has_more": true,
                "next_cursor": "eyJkYXRhIjp7InR5cGUiOiJsZWFkZXJib2FyZCIs..."}}
```

Single-object routes (`/v2/leaderboard?user=`, `/v2/user-stats`, `/v2/status`) and the unpaged
lookups (`/v2/tokens`, `/v2/resolutions`) return `{"data": ...}` without `pagination`.

| Fact | Evidence |
|---|---|
| Pagination is **cursor-only**. `offset` as a query parameter is a 400: `'offset' is not a query param on this API: pages are cursor-only, pass 'cursor' from a prior response's next_cursor` | `dataapi_leaderboard_err_400_offset_param.json` |
| The next page is fetched by passing `pagination.next_cursor` as `cursor`. On the last page `has_more` is `false` and `next_cursor` is `null` | `dataapi_trades_condition_combo_5.json` (last page), `dataapi_activity_trade_page2_by_cursor.json` |
| `pagination.offset` in the response is only a running count of rows already served (0 on page 1, 5 on page 2 of a 5-row walk). It cannot be sent back | same files |
| A cursor is base64url (no padding) of a small signed JSON object. It is opaque by contract, but it decodes, which is useful for debugging (section 4.4). Do not build cursors: the `sig` field is a signature | `dataapi_activity_trade_page1_limit5.json` |
| `limit` applies to the first page only. With a cursor, the page size stored inside the cursor wins (a 5-row cursor sent with `limit=100` returned 5 rows) | seq 144 in `exchanges.json` |
| Maximum `limit` is 1000 on the leaderboard, activity and trades; 1001 is a 400 (`limit must be between 0 and 1000`). Default page size: 100 on the leaderboard (observed) and on activity (OpenAPI); the default of `/v2/trades` was not probed. Always send `limit` | `dataapi_leaderboard_err_400_limit_1001.json`; seq 26, 152 |
| On the two feeds the filters are **not** stored in the cursor (only the seek position, page size, direction and, on user feeds, the wallet). Re-send every filter on every page. A cursor without `user` on `/v2/activity` is a 400 | `dataapi_activity_err_400_cursor_without_user.json` |
| On the leaderboard the cursor stores the whole board selection (window, sort, category, page size, offset) and works alone | `dataapi_leaderboard_all_pnl_page2_by_cursor.json` |
| Unknown query parameters are ignored silently (`foo=bar` changed nothing). Exception: the v1 parameters `market`, `market_id`, `marketId` and `offset` are a 400 (docs; only `offset` was tried) | seq 153; `dataapi_leaderboard_err_400_offset_param.json` |
| Query parameters may be written in snake_case or camelCase (`sort_direction` and `sortDirection` both worked). This spec uses snake_case throughout | seq 145, 146; OpenAPI: "**Params** accept both snake_case and camelCase spellings." |

### 2.2 Errors

Every error is JSON with the same shape:

```json
{"error":"time_period must be one of day, week, month, all","code":"invalid_request",
 "parameter":"time_period","retryable":false,"trace_id":"360397289422415aabab54e808732154"}
```

`parameter` is present only when one parameter is at fault. The same trace id is in the
`x-trace-id` response header, which is present on every response, successful or not.

| Status | `code` | Seen today | Fixture |
|---|---|---|---|
| 400 | `invalid_request` | bad enum value, `limit` above 1000, `offset`, missing or repeated `user`, protocol contract as `user`, unknown activity type | `dataapi_leaderboard_err_400_time_period.json`, `dataapi_activity_err_400_no_user.json`, `dataapi_activity_err_400_unknown_type.json`, `dataapi_trades_err_400_user_repeated.json`, `dataapi_trades_err_400_user_is_protocol_contract.json` |
| 404 | `not_found` | unknown path under `/v2/` | `dataapi_v2_root_404.json` |
| 410 | (v1 body, different shape) | any v1 path | `dataapi_v1_trades_410_retired.json` |
| 405, 429, 500, 503 | `method_not_allowed`, `rate_limited`, `internal`, `request_timeout` or `dependency_unavailable` | **never seen**; documented only (section 11.3) | none |

Things that are **not** errors, but return `200` with an empty `data` array: an unknown leaderboard
`category`, a malformed or unknown wallet (`user=0x123`), and two wallets joined by a comma in
`user`. Treat an empty page for a wallet that is known to trade as a red flag, not as "no trades".
Fixtures: `dataapi_leaderboard_unknown_category_empty.json`,
`dataapi_trades_two_users_comma_empty.json`.

A body that is not JSON is an error of that one request in the client (`PolymarketError`, "the body
is not JSON"), and so is a body nested deeper than Python's JSON parser follows (about a thousand
levels; never seen): before, that raised `RecursionError` and failed the whole WHALE TRACKER run.
A poll so answered fails for its wallet and an activity probe for its own wallet; an error body
that deep is reported by its HTTP status alone.

### 2.3 Units, number types, sentinels

| Fact | Evidence |
|---|---|
| All amounts are JSON **numbers** (floats), not strings. Parse them with `decimal.Decimal` from the JSON text if exactness matters (`json.loads(text, parse_float=Decimal)`) | every Data API fixture; docs: "All amounts are JSON numbers." |
| `size` and bare `volume` are **outcome shares**, never dollars. Dollar fields are `usdc_size`, `volume_usdc`, `pnl` and the `*_pnl` fields | docs: "Bare `volume` and `size` values are outcome **shares**; fields suffixed `_usdc` are USD amounts" |
| `price` is dollars per share, between 0 and 1, with up to 10 decimals (`0.5499999997`). It is the exact ratio of the two on-chain amounts rounded to 10 decimals, and it excludes the fee | section 8.5 |
| `timestamp` is the **block timestamp** in epoch seconds (UTC), integer | section 8.5: equals `blockTimestamp` of the log |
| `outcome_index` **999** is a sentinel for "not labelled (yet)", not an outcome. It appears on every non-trade row that has no single token, on every combo row, and for a few seconds on fresh trade rows (section 4.6) | `dataapi_trades_global_taker_only_false_100.json` (30 of 100 rows) |
| Missing strings are `""`, not `null` (`token_id`, `side`, `slug`, `event_slug`, `outcome`, `condition_id` on rows that have no market) | `dataapi_activity_type_reward.json` |
| A wallet with no stats is `{"data":null}`, not a 404 | `dataapi_user_stats_null.json` |
## 3. Leaderboard

### 3.1 Request

`GET https://data-api.polymarket.com/v2/leaderboard`

| Parameter | Values | Notes (observed unless marked) |
|---|---|---|
| `time_period` | `day` (default), `week`, `month`, `all` | Anything else is a 400: `time_period must be one of day, week, month, all` (fixture `dataapi_leaderboard_err_400_time_period.json`) |
| `sort_by` | `PNL` (default), `VOLUME` | Anything else is a 400: `sort_by must be PNL or VOLUME` (seq 31) |
| `category` | `overall` (default); `sports`, `politics`, `crypto`, `esports`, `combos` were tried and work | "a Gamma market category" (OpenAPI). An unknown category is **not** an error: 200 with an empty page (`dataapi_leaderboard_unknown_category_empty.json`). `combos` exists on PNL boards only (OpenAPI), and its rows have `volume` 0.0 |
| `limit` | 0 to 1000 | Default **100** (a request without any parameter returned 100 rows of the `day` PNL board, seq 26). 1001 is a 400 (`dataapi_leaderboard_err_400_limit_1001.json`) |
| `cursor` | `pagination.next_cursor` of the previous page | The cursor stores window, sort, category and page size; send it alone (`dataapi_leaderboard_all_pnl_page2_by_cursor.json`). OpenAPI: restating a different board next to a cursor "is a `400`" (not tried) |
| `user` | one wallet address | Switches to the single-wallet arm (section 3.2). `sort_by`, `limit` and `cursor` do not apply there (OpenAPI) |

The literal request of the brief, "top 50 by profit":

```
GET https://data-api.polymarket.com/v2/leaderboard?time_period=all&sort_by=PNL&limit=50
```

Fixture `dataapi_leaderboard_all_pnl_top50.json` (10,293 bytes; golden file
`expected/dataapi_leaderboard_all_pnl_top50.ranks.json`). Other boards kept as fixtures:
`dataapi_leaderboard_all_volume_top50.json`, `dataapi_leaderboard_month_pnl_top50.json`,
`dataapi_leaderboard_week_pnl_top50.json`, `dataapi_leaderboard_day_pnl_top50.json`.

### 3.2 Response

Board arm: the envelope of section 2.1 with one row per wallet (profile values replaced by `...`
here):

```json
{"data": [
  {"rank": 4,
   "user_id": "0x2005d16a84ceefa912d4e380cd32e7ff827875ea",
   "pnl": 13338167.161611,
   "volume": 1610378267.628216,
   "user_name": "...", "profile_image": "...", "x_username": "...",
   "verified": false}, ...],
 "pagination": {"limit": 50, "offset": 0, "has_more": true, "next_cursor": "eyJkYXRhIjp7..."}}
```

Single-wallet arm, `GET /v2/leaderboard?user=<wallet>&time_period=all`
(`dataapi_leaderboard_user_arm_rank4_all.json`):

```json
{"data": {"user_id": "0x2005d16a84ceefa912d4e380cd32e7ff827875ea",
          "pnl": 13338167.161611, "volume": 1610378267.628216,
          "rank_pnl": 4, "rank_volume": 2,
          "user_name": "...", "profile_image": "...", "x_username": "...", "verified": false}}
```

| Field | Type | Meaning |
|---|---|---|
| `rank` | integer | Position on the requested board. Competition ranking: ties share a rank and the next rank jumps (`month` board: 5, 6, 6, 8, 8, 8, 11, 12, 12, 12, 12, 12, 17). No ties among the first 1000 of the all-time PNL board |
| `user_id` | string | The wallet, lower case. The same value as `proxy_wallet` in the feeds and as the on-chain `maker` (section 3.6) |
| `pnl` | number | Dollars. **`all`: realized profit only**, over the wallet's lifetime. `day`, `week`, `month`: change of marked equity net of deposits and withdrawals, so it moves with unrealized marks (OpenAPI, quoted in section 15) |
| `volume` | number | **Shares**, both sides, within the window. "never USD" (OpenAPI) |
| `user_name` | string | Public display name. For wallets without a chosen name it is an address-like default (138 of the first 1000 start with `0x`). Never empty in 1000 rows. Do not store or print |
| `profile_image`, `x_username` | string | `""` when absent (non-empty in 219 and 81 of 1000 rows) |
| `verified` | boolean | Profile badge; `true` on 7 of 1000 rows |
| `rank_pnl`, `rank_volume` | integer or null | Single-wallet arm only: the wallet's rank on both boards of the window. `null` = not ranked on that board (seen for a zero-volume wallet, `dataapi_leaderboard_user_arm_zero_volume_month.json`). The route text in the OpenAPI document says `0` for unranked, its schema says `null`; treat both as unranked |

| Fact | Evidence |
|---|---|
| All-time `pnl` is the realized ledger: for the rank 4 wallet it equals `/v2/user-stats` `all_time_pnl.realized_pnl` digit for digit (13338167.161611), while `unrealized_pnl` was -229879.674111 | `dataapi_leaderboard_user_arm_rank4_all.json`, `dataapi_user_stats_rank4.json` |
| `volume` is not dollars and not the same measure as `/v2/user-stats` `volume`: board 1,610,378,267.63 shares; stats 1,608,600,872.10 shares and `volume_usdc` 771,054,775.85 dollars for the same wallet | same files |
| `has_more` is still `true` at `limit=1000` on all three boards fetched that deep; deeper pages need the cursor | seq 122 to 124 |
| The board ranks millions of wallets: a wallet with all-time `pnl` -962,223.21 has `rank_pnl` 3,327,135 | seq 120 |
| Size and speed: 206 bytes per row at 50 rows, 223 bytes per row at 1000 rows (223,411 bytes); 0.17 to 0.45 seconds per request | seq 20, 122 |
| No `cache-control`, never served from the CDN cache (44 of 44 successful requests were misses), no `ETag` | section 11.1 |
| Boards are offset walks: "a page taken across a data refresh can skip or repeat rows" (OpenAPI). Fetch the board in **one** request (`limit` up to 1000) instead of paging | OpenAPI; section 3.3 |
| Float noise: between two publications the `volume` of wallets that had not traded changed in the last digits (`1850584673.0641103` -> `1850584673.064104`). Do not detect change by comparing floats for equality | `dataapi_leaderboard_all_pnl_top50.json` against `dataapi_leaderboard_all_pnl_top50_after_hourly_refresh.json`, rank 2 |
| Category boards restrict `pnl` and `volume` to the category: `category=sports&time_period=all` rank 1 is the overall rank 2 wallet with `pnl` 18,482,405.76 | seq 32 |

### 3.3 Refresh cadence: once per hour

| Observation | Evidence |
|---|---|
| The all-time top 50 was byte-identical at 04:31:27 and 04:58:04 UTC and different at 05:10:03 | seq 20, 253, 274; the two fixtures named above |
| The `day` top 50 was byte-identical in 5 requests from 04:32:05 to 05:01:55, different at 05:10:02, then byte-identical in 12 requests until 06:08:30, different again at 06:09:30 and unchanged until the last sample at 06:11:30 | seq 23, 254, 259, 263, 267, 273, then the even numbers 292 to 318 (one sample per minute from 05:58:30) |
| `/v2/user-stats` of the rank 4 wallet carries the snapshot instant in `all_time_pnl.timestamp` and `source_block`: 04:00:49 UTC (block 98,952,622), then 05:00:53 (block 98,955,025), then 06:00:53 (block 98,957,425) | `dataapi_user_stats_rank4.json`, `dataapi_user_stats_rank4_after_hourly_refresh.json`, the odd numbers seq 293 to 319 |
| The 05:00:53 snapshot was not yet served at 05:00:55 and was served at 05:10:04. The 06:00:53 snapshot appeared between 06:04:30 and 06:05:30 | seq 265, 275, 305, 307 |
| The all-time `pnl` published at 05:10 equals the `realized_pnl` of the 05:00:53 snapshot (13333660.421922) | seq 274, 275 |

So: a snapshot is taken about 50 seconds after every full hour; `/v2/user-stats` serves it about
5 minutes past the hour; the boards are republished **between 8.5 and 9.5 minutes past the hour**
(one hour watched minute by minute; the hour before is consistent with it). A board read at a
random time is 9 to 69 minutes behind the chain. Between publications the bytes do not change.

What changes from one hour to the next, in the all-time top 50: 5 wallets changed `pnl` and one
moved from rank 48 to rank 46. Realized `pnl` can go **down** (rank 4: 13,338,167.16 ->
13,333,660.42; rank 6: 9,618,284.64 -> 9,548,552.21).

Recommendation: refresh once per hour at about minute 15. There is no cheaper way to ask "did it
change" (no validators, section 11.1); the 50-row board is 10 KB and the 1000-row board 223 KB.

### 3.4 Who is on the board

The numbers below describe the boards as captured between 04:31 and 04:37 UTC on 2026-12-13, that
is the publication built from the 04:00:49 snapshot.

| Fact | Evidence |
|---|---|
| All-time PNL thresholds: rank 1 = 22,053,933.75; rank 50 = 3,115,550.41; rank 100 = 1,698,568.50; rank 500 = 436,984.29; rank 1000 = 225,561.08 dollars | seq 122 |
| **Dormancy of the all-time top 50**: the newest trade of 8 wallets was less than one hour old (ranks 4, 6, 22, 27, 36, 37, 40, 48); 1 more traded within 30 days (rank 30, 7 days ago); 29 last traded 34 to 340 days ago; 12 last traded 757 to 785 days ago (October and November 2024). Rank 1 is one of the twelve | 50 requests `GET /v2/activity?user=<wallet>&type=TRADE&limit=1`, seq 68 to 117; `dataapi_activity_rank1_dormant_50.json` is **not** one of those answers: it is an unfiltered 50-row page of the rank 1 wallet's activity (34 `TRADE`, 13 `REDEEM`, 2 `MERGE`, 1 `REWARD`; the first row is a `REDEEM`), which the tests serve through a type filter |
| The nine that trade are mostly high-volume, thin-margin accounts. `pnl / volume` on their all-time rows: rank 4 0.0083, rank 6 0.0060, rank 22 0.0106, rank 27 0.0294, rank 30 0.1356, rank 36 0.0172, rank 37 0.0048, rank 40 0.0497, rank 48 0.0059. For the whole top 50 the ratio runs from 0.0048 to 0.6775, median 0.16; 13 are under 0.02 | `dataapi_leaderboard_all_pnl_top50.json` |
| On the all-time **VOLUME** top 50 the same ratio has median 0.0006, and 49 of 50 are under 0.02 | `dataapi_leaderboard_all_volume_top50.json` |
| The rank 4 wallet is a market maker beyond doubt: 5,448,785 fills in 229,695 distinct markets, 1,367,237.71 dollars of maker rebates and 385,118.69 dollars of reward income, a daily `MAKER_REBATE` row, 84 of 97 fills in 11 minutes on resting orders | `dataapi_user_stats_rank4.json`, `dataapi_activity_type_maker_rebate.json`, section 4.2 |
| **Finite-window PNL boards are polluted by rows with zero volume**: 31 of the `month` top 50, 32 of the `week` top 50, 3 of the `day` top 50; 67 of the `month` top 1000. Many have round profits shared by several wallets (4,320,000.0 twice, 3,240,000.0 three times, 2,160,000.0 five times) | `dataapi_leaderboard_month_pnl_top50.json`, `dataapi_leaderboard_week_pnl_top50.json`, `dataapi_leaderboard_day_pnl_top50.json`; seq 123 |
| Rank 1 of `month` and of `week` is wallet `0x58625c791e715d3a015bc25036710739b0aca2d4`: `pnl` 7,035,000.0, `volume` 0.0, `rank_volume` null. Its all-time `pnl` is -962,223.21. Its 8 newest activity rows are four pairs of `SPLIT` and `REDEEM` of 1,005,000 dollars each, all in the same second; none is a trade (7 x 1,005,000 = 7,035,000). `/v2/user-stats` answers `{"data": null}` for it | `dataapi_leaderboard_user_arm_zero_volume_month.json`, `dataapi_activity_split_redeem_artifact_wallet.json`, `dataapi_user_stats_null.json`, seq 120 |
| The all-time PNL board has such rows too, but few: 13 of the first 1000 have `volume` 0, none of the first 100 | seq 122 |
| The `month` VOLUME board is not a profit list: 440 of its first 1000 rows have negative `pnl` | seq 124 |
| How many profitable wallets are active: of the all-time top 1000, 185 are also among the first 1000 of the `month` VOLUME board, 157 among the first 1000 of the `month` PNL board with `volume` > 0, **233 in either**. The 50th of those 233 has all-time rank 188 | seq 122 to 124 |

Consequence: tracking the literal all-time top 50 means watching 9 live wallets, 6 of them thin-
margin accounts; and the `month` or `week` profit boards cannot be used as they are.

### 3.5 Recommended definition of "the 50 most profitable wallets"

**The first 50 wallets in all-time realized-profit order that traded in the current month, with
market makers flagged (and, by default, skipped).**

Why this one: all-time `pnl` is the only board value that is realized, cumulative and documented
as such; requiring recent activity removes the wallets that can never trigger an alert; the
market-maker flag removes the accounts whose "buys" are resting orders being hit on both sides.
Three requests per refresh, all at the hourly cadence of section 3.3:

```
A = GET /v2/leaderboard?time_period=all&sort_by=PNL&limit=1000        # candidates, in rank order
V = GET /v2/leaderboard?time_period=month&sort_by=VOLUME&limit=1000
P = GET /v2/leaderboard?time_period=month&sort_by=PNL&limit=1000

active  = {user_id in V} | {user_id in P with volume > 0}
tracked = []
for row in A:                                   # ascending rank
    if row.volume == 0:            continue     # ledger artifact (section 3.4)
    if row.user_id not in active:  continue     # dormant
    row.mm_ratio = row.pnl / row.volume
    row.is_market_maker = row.mm_ratio < 0.02   # configurable; 0 disables the test
    if skip_market_makers and row.is_market_maker: continue
    tracked.append(row)
    if len(tracked) == 50: break
```

| Variant, on today's boards | Wallets available in the top 1000 | All-time rank of the 50th | All-time `pnl` of the 50th |
|---|---|---|---|
| Active, market makers kept | 233 | 188 | 1,005,828.59 |
| Active, ratio at least 0.01 | 148 | 271 | 778,129.23 |
| Active, ratio at least 0.02 | 86 | 572 | 395,630.68 |

The first 50 of the "kept" variant are the all-time ranks 4, 6, 22, 27, 30, 36, 37, 40, 48, 54,
56, 61, 62, 64, 66, 70, 71, 72, 74, 81, 82, 83, 87, 88, 89, 98, 102, 104, 105, 108, 110, 115, 118,
120, 126, 129, 136, 138, 141, 144, 153, 155, 158, 162, 166, 171, 174, 178, 180, 188.

Limits of the method, to state in the README:

* `active` is a lower bound. A wallet that traded this month but is outside the first 1000 of both
  monthly boards (under about 1.36 million shares and under about 19,000 dollars of monthly `pnl`)
  is treated as dormant. The exact test is one request per candidate,
  `GET /v2/leaderboard?user=<wallet>&time_period=month` (`volume` > 0), or the newest row of
  `GET /v2/activity?user=<wallet>&type=TRADE&limit=1`.
  WHALE TRACKER uses the second (with `sort_direction=DESC` sent). An empty `data` array is a
  wallet without a trade. A newest row its parser cannot read, such as a row with a field the
  format of 2026-12-13 does not have, decides nothing: the row is recorded once as unreadable, a
  wallet already on the list stays on it, whatever an older cached answer says, and a first build
  does not track the wallet and says why (run note, bots panel, `insiderdesk doctor`). A probe
  that gets no readable answer at all (an HTTP error) decides nothing either. It keeps a wallet
  of the last list on it while the wallet's last answer is cached, a week; after that, while the
  wallet's polls still work (a successful poll within the week), it is decided on the newest trade
  the desk knows of it: its newest stored fill, the newest row its polls read, or the last trade
  the list knew. Otherwise it leaves the list, so a wallet whose probes and polls both keep
  failing leaves it after a week, while one whose probes alone fail stays while that trade is
  within `WHALE_ACTIVE_DAYS`. A wallet of the last list that the probe budget of a refresh (60
  probes after the first build) leaves unasked is decided the same way once its last answer is
  gone, not skipped as not probed: while probes fail, re-asking the wallets ranked above it can
  take the whole budget at every refresh. Once a tracked wallet's probes have failed for more than
  a day, the bots panel and the doctor raise the alarm: probes that keep failing while polls work
  (a change of the activity route, say) would otherwise go unseen. The bots panel and the doctor
  raise the alarm for unreadable newest rows only when they are a format change (`unknown_field`)
  or cost the list wallets (a wallet kept undecided for such a row, or a candidate left out for one
  while the list is short; wallets kept or left out for HTTP errors do not count here); otherwise
  the build summary names them. A probe answer without a readable `Date` has its row's block time
  bounded by the machine's clock, as a poll's is (section 10.4).
* Whether `month` means the calendar month or a rolling 30 days was not established.
* The ratio divides dollars by shares. It is a ranking heuristic, not a margin. The threshold 0.02
  is the cut used for the statistics in this document, not a calibrated value. Store the ratio and
  the flag with the wallet so that the alert can show them.

**How to spot market makers and bots**, cheapest signal first:

| Signal | Source | Seen today |
|---|---|---|
| `pnl / volume` on the all-time row | the board itself, no extra request | under 0.02 for 6 of the 9 active top-50 wallets; median 0.0006 on the VOLUME board |
| Presence near the top of the VOLUME board | `sort_by=VOLUME` | the wallets ranked 2 and 4 by profit are ranked 1 and 2 by volume |
| `all_time_pnl.maker_rebate`, `taker_rebate`, `reward_income`, `trade_count`, `trades` | `GET /v2/user-stats?user=<wallet>`, one request per wallet | rank 4: 1.37 million dollars of maker rebates, 5.4 million fills (`dataapi_user_stats_rank4.json`); rank 2: 2.12 million dollars of taker rebates, 6.0 million fills (`dataapi_user_stats_rank2.json`) |
| A `MAKER_REBATE` activity row every day | `GET /v2/activity?user=<wallet>&type=MAKER_REBATE&limit=2` | rank 4: 2,930.40 dollars on 2026-12-13 00:45:02 UTC |
| Share of fills that are resting orders (rows absent from the default `/v2/trades` feed, or `OrderFilled` logs whose `taker` is another wallet) | section 4.2, section 8.4 | rank 4: 84 of 97 |
| Buying both outcomes of one market inside the window | the tracker's own data | 20 of 130 (wallet, condition) pairs in the 25-minute on-chain sample |
| Fill size | the tracker's own data | median fill 14 dollars in that sample; 78% under 100 dollars |

None of these is a published classification; the API has no "is market maker" field.

### 3.6 Wallet identity, and `GET /v2/user-stats`

`user_id` is the **trading wallet**: a contract (Polymarket proxy wallet, Safe, or Deposit Wallet)
that holds the positions. It is not the externally owned account that signs orders, and no API
field links the two (wallet types are identified on chain in section 8.7). The same address is
`proxy_wallet` in every feed and the `maker` of the wallet's `OrderFilled` logs, so one identifier
serves the whole pipeline. One person can own several wallets (OpenAPI describes multi-wallet
accounts); nothing observed today lets a third party group them.

`GET https://data-api.polymarket.com/v2/user-stats?user=<wallet>` returns one object
(`dataapi_user_stats_rank4.json`), or `{"data": null}` for a wallet that is not a known user
(`dataapi_user_stats_null.json`); never a 404.

```json
{"data": {"proxy_wallet": "0x2005d16a84ceefa912d4e380cd32e7ff827875ea",
  "trades": 229695, "biggest_win": 151843.897319, "views": 1616014, "join_date": 1734020753,
  "all_time_pnl": {"timestamp": 1797134449, "source_block": 98952622,
    "realized_market_pnl": 13338167.161611, "realized_lp_pnl": 0.0, "realized_combo_pnl": 0.0,
    "unrealized_pnl": -229879.674111, "fees_refunded": 3852784.43568,
    "maker_rebate": 1367237.7123, "taker_rebate": 635478.0239, "reward_income": 385118.6897,
    "yield_income": 1.6271, "referral_income": 0.0, "deposits": null, "withdrawals": null,
    "realized_pnl": 13338167.161611, "wallet_income": 2387836.053, "position_pnl": 13108287.4875,
    "settled_pnl": 15726003.214611, "economic_pnl": 15496123.5405, "trade_pnl": 14658555.682738,
    "sponsored_income": 385120.3168, "fees": -5403052.630918, "fees_paid": -1550268.195238,
    "cashflow_net": null, "volume": 1608600872.101115, "volume_usdc": 771054775.854919,
    "trade_count": 5448785}}}
```

| Field | Meaning (OpenAPI unless marked) |
|---|---|
| `trades` | Number of **distinct markets** traded, not the number of trades |
| `biggest_win` | Largest single resolved win in dollars |
| `join_date` | Epoch seconds, or `null` |
| `all_time_pnl.timestamp`, `source_block` | When the numbers were computed (observed: hourly for an active wallet, section 3.3) |
| `realized_pnl` | `realized_market_pnl + realized_lp_pnl + realized_combo_pnl`. The leaderboard's all-time `pnl` (observed) |
| `unrealized_pnl` | Mark-to-market of open positions |
| `position_pnl` | `realized_pnl + unrealized_pnl` |
| `maker_rebate`, `taker_rebate`, `reward_income`, `yield_income`, `referral_income` | Cash credited by Polymarket's programs; not part of `realized_pnl` |
| `volume`, `volume_usdc`, `trade_count` | Cumulative shares, dollars and number of fills |
| `deposits`, `withdrawals`, `cashflow_net` | `null` in every object captured (two wallets): "the source is uncovered, never zero" |

The route has no `cache-control` and was never served from the CDN cache (18 of 18 misses). The
counters `trades` and `views` move between the hourly snapshots; the `all_time_pnl` object does
not.
## 4. Per-wallet activity and trades

Two routes serve a wallet's fills. **Use `/v2/activity` for the tracker**; `/v2/trades` is listed
because it is the only place where the taker flag is visible through the API, and to explain why it
is not the polling route.

| | `GET /v2/activity?user=W` | `GET /v2/trades?user=W` |
|---|---|---|
| Rows | every activity type (trades, splits, merges, redemptions, rebates, ...) | fills only |
| Maker fills | always included | only with `taker_only=false` (default `true` hides them) |
| Cash amount | `usdc_size` (fee included, section 4.3) | absent |
| Type filter, time window, ascending order | `type=`, `start`, `end`, `sort_direction=ASC` | `start`/`end` only; no ordering parameter |
| Smallest fill served | no floor seen | fills under 0.01 shares are dropped unless `filter_amount` is lowered (OpenAPI) |
| CDN cache lifetime | `cache-control: public, max-age=15` | `cache-control: public, max-age=300` (a repeated URL can be 5 minutes stale) |

### 4.1 `GET https://data-api.polymarket.com/v2/activity`

| Parameter | Values | Notes (observed unless marked) |
|---|---|---|
| `user` | wallet address | **Required** (400 without it, fixture `dataapi_activity_err_400_no_user.json`). Exactly one wallet: a comma list returns an empty page, a repeated parameter is a 400 (section 6.1). A protocol contract address is a 400 |
| `type` | comma list of `TRADE`, `SPLIT`, `MERGE`, `REDEEM`, `CONVERSION`, `MIGRATION`, `REWARD`, `YIELD`, `MAKER_REBATE`, `TAKER_REBATE`, `REFERRAL_REWARD`, `DEPOSIT`, `WITHDRAWAL`, `DIRECTIONAL_SPLIT`, `DIRECTIONAL_MERGE`, `THRESHOLD_COMPOSE`, `THRESHOLD_DECOMPOSE`, `TIP` | Unknown value -> 400 `unknown activity type: BOGUS`. Omitted: every type except `TIP` (OpenAPI), and without deposits and withdrawals |
| `side` | `BUY`, `SELL` | Filters trade rows |
| `start`, `end` | epoch seconds | **Both inclusive**, compared with the block timestamp. Omitted `start` means three years back, omitted `end` means now plus one day (OpenAPI) |
| `sort_direction` | `DESC` (default), `ASC` | `ASC` with `start` is the forward-polling shape |
| `sort_by` | `TIMESTAMP` only | `sort_by=CASH` -> 400 `only sortBy=TIMESTAMP is supported, with sortDirection=ASC or DESC` |
| `limit` | 0 to 1000, default 100 | 1001 -> 400 |
| `cursor` | `pagination.next_cursor` | Re-send `user` and every filter with it |
| `condition` | up to 20 condition ids, comma separated | OpenAPI; not probed |
| `event_id` | up to 20 Gamma event ids | OpenAPI; mutually exclusive with `condition`; not probed |
| `exclude_deposits_withdrawals` | `true` (default), `false` | `DEPOSIT`/`WITHDRAWAL` rows are served only with `false`, even when `type` names them |

A `TRADE` row, exactly as served (profile values replaced by `...` here; the committed fixtures carry
empty strings there, see the fixture MANIFEST):

```json
{"proxy_wallet": "0x2005d16a84ceefa912d4e380cd32e7ff827875ea",
 "timestamp": 1797136829,
 "condition_id": "0x08d6ddb0a183e7f4700d83ec505d647f39b9079d5de34c562e4d5eef2a3b782b",
 "type": "TRADE",
 "size": 788.97,
 "usdc_size": 149.9043,
 "transaction_hash": "0xc16806492e468025e95ebafa7e641cf75227ceccd6eab23a1149da1fd1566a3b",
 "price": 0.19,
 "token_id": "23605244936324699572251991943306337619796594580520202363984495847902311652022",
 "side": "BUY",
 "outcome_index": 0,
 "title": "Spread: Trail Blazers (-1.5)",
 "slug": "nba-atl-por-2026-12-12-spread-home-1pt5",
 "icon": "https://polymarket-upload.s3.us-east-2.amazonaws.com/...png",
 "event_slug": "nba-atl-por-2026-12-12",
 "outcome": "Trail Blazers",
 "name": "...", "pseudonym": "...", "bio": "", "profile_image": "...", "profile_image_optimized": ""}
```

| Field | Type | Meaning |
|---|---|---|
| `proxy_wallet` | string | The wallet the row belongs to, lower case. Equals the requested `user` in all 804 user-anchored rows captured. OpenAPI: for an account that owns several wallets the feed "holds every wallet's trades"; not observed |
| `timestamp` | integer | Block timestamp, epoch seconds UTC |
| `condition_id` | string | Market condition id (section 10.1). `""` on cash rows |
| `type` | string | One of the `type` values above |
| `size` | number | Shares (for cash rows: the dollar amount) |
| `usdc_size` | number | Dollars that moved for this wallet, fee included (section 4.3) |
| `transaction_hash` | string | Polygon transaction hash. **Not unique per row** (section 4.3) |
| `price` | number | Dollars per share, fee excluded, up to 10 decimals. `0.0` on non-trade rows, `0.5` on `SPLIT` |
| `token_id` | string | Decimal token id of the outcome traded. `""` on rows without a single token |
| `side` | string | `BUY` or `SELL` on trades; `""` otherwise; `IN` or `OUT` on `TIP` |
| `outcome_index` | integer | 0 or 1 for the outcome of `token_id`; 999 = not labelled (section 4.6) |
| `title`, `slug`, `event_slug`, `outcome`, `icon` | string | Market question, market slug, event slug, outcome label, image. Enrichment from Gamma: can be `""` |
| `name`, `pseudonym`, `bio`, `profile_image`, `profile_image_optimized` | string | Public profile of the wallet. Do not store or print |
| `is_combo` | boolean, optional | Documented flag on combo rows; **never present** in today's captures: no activity row of a combo was captured, and the combo rows of `/v2/trades` (`dataapi_trades_condition_combo_5.json`) do not have the member |

Fixtures: `dataapi_activity_rank4_active_100.json` (very active wallet: 97 `TRADE` and 3 `REDEEM`
rows covering only 660 seconds), `dataapi_activity_rank30_100.json`,
`dataapi_activity_rank1_dormant_50.json` (newest row from November 2024), one file per type
(`dataapi_activity_type_*.json`), and the parameter cases named below.

### 4.2 `GET https://data-api.polymarket.com/v2/trades`

| Parameter | Values | Notes |
|---|---|---|
| `user` | one wallet | Optional. Without it the route is the global or per-market feed (section 5) |
| `taker_only` | `true` (default), `false` | Default: "each fill is served once, on its taker side" (OpenAPI). For a wallet this means only the fills where **its** order was the taker order. `false` adds the fills of its resting (maker) orders |
| `condition` | up to 20 condition ids | Market filter; accepts 64-digit and 62-digit (combo) ids |
| `event_id` | up to 20 Gamma event ids | Event filter (`event_id=770451` worked) |
| `side` | `BUY`, `SELL` | |
| `filter_type`, `filter_amount` | `TOKENS` (default) or `CASH`; a number | Minimum size. Default 0.01 shares. `filter_type=CASH&filter_amount=5000` returned only fills of 5,000 dollars or more (fixture `dataapi_trades_filter_cash_5000.json`) |
| `start`, `end` | epoch seconds, inclusive | Honoured only together with `user` (OpenAPI) |
| `limit`, `cursor` | as in section 2.1 | Maximum 1000 |

Row fields (19): `proxy_wallet`, `side`, `token_id`, `condition_id`, `size`, `price`, `timestamp`,
`title`, `slug`, `icon`, `event_slug`, `outcome`, `outcome_index`, `name`, `pseudonym`, `bio`,
`profile_image`, `profile_image_optimized`, `transaction_hash`. Same meanings as on activity rows.
There is no `type` (every row is a fill) and no `usdc_size`.

| Fact | Evidence |
|---|---|
| With `taker_only=false` the route returns exactly the wallet's activity `TRADE` rows: 96 rows of the two fixtures that fall in the common time span are equal as multisets | `dataapi_trades_rank4_taker_only_false_100.json` against `dataapi_activity_rank4_active_100.json` |
| With the default, most fills of an active wallet are missing: 13 taker rows against 97 fills in the same 660 seconds | `dataapi_trades_rank4_default_taker_only_40.json` |
| Presence in the default feed is the API's only taker flag: the 13 rows whose `usdc_size` exceeds `size * price` (a fee was paid) are exactly the 13 rows that the default feed returns | same files |

### 4.3 What a row means

**Side and outcome.** `side` is always from the row's wallet and always relative to the row's
`token_id`. Buying NO is a `BUY` row on the NO token (`outcome_index` 1); selling YES is a `SELL`
row on the YES token (`outcome_index` 0). The API never converts one into the other.
`dataapi_trades_condition_negrisk_10.json` rows 4 to 6 show all three in one transaction: the taker
`BUY`s 5 YES at 0.24; one maker `SELL`s 1.2 YES at 0.24; another maker `BUY`s 3.8 NO at 0.76 (the
complement price, because that part of the match mints new YES+NO pairs).

For the cluster rule only `type == "TRADE"` with `side == "BUY"` counts as "bought", keyed by the
token's own outcome. Two things follow from what the leaderboard wallets actually do:

* SELL rows are rare for them. Globally 16 to 17% of fills are sells (174 of 1,000 and 80 of 500
  rows). The three leaderboard wallets captured have 226 `TRADE` rows and not one `SELL`; the
  newest `SELL` of the rank 4 wallet was 191 days old. In a 25-minute on-chain sample of the
  all-time top 50, all 1,263 fills were buys.
* They reduce exposure by **buying the other outcome** and merging pairs, or by holding to
  redemption. In that sample 20 of 130 (wallet, V2 condition) pairs bought both outcomes within
  25 minutes. A wallet that buys YES and NO of one market in the same window has no net position
  from those fills. Section 6.6 says how to account for it.

**One match, many rows.** A transaction settles exactly one taker order against one or more maker
orders (25 of 25 transactions in `rpc_getlogs_orderfilled_one_block.json`: one taker order each,
1 to 4 maker orders). The feeds then hold:

* one row for the taker order, with the **total** size and the **average** price
  (`348.50069` shares at `0.5738869556` in the example below);
* one row for **each maker order** that was filled, with that order's size and price.

All of them carry the same `transaction_hash`. So a hash repeats across wallets, and it repeats
inside one wallet's feed whenever several of its resting orders are hit by the same taker. Example:
transaction `0xe6f6232b3d06a357d422833b0068324f30b9804f205fbfbfe4b15b792a6cb264`, rows 88 to 99
of `dataapi_trades_global_taker_only_false_100.json`. Row 88 is the taker (wallet `0x5c115d28...`,
BUY outcome 1). Rows 89 to 99 are maker orders buying outcome 0 at 0.42 to 0.43. Wallet
`0xbd0f6c867e2a852807ef8fcdd76d696053da48fd` has four of them (rows 89, 90, 97, 98) and **rows 97
and 98 are identical in every field** (BUY 34.88 at 0.43, same hash, same timestamp): two distinct
orders of the same size and price.

Consequences:

1. Neither `transaction_hash` nor the whole row is a unique key. Keep multiplicity (section 6.7).
2. One taker order equals one row per transaction for that wallet; the default `/v2/trades` feed
   had 1,000 distinct hashes in 1,000 rows.
3. With `taker_only=false` a page of the global feed holds few transactions (100 rows = 34
   transactions; 500 rows = 170 transactions, up to 24 rows per transaction).
4. A whale's single large order that sweeps the book is one row. A whale's resting order that is
   filled by many small takers is many rows in many transactions. Sum a wallet's rows per market
   outcome over the window before applying any minimum size.

**`usdc_size` and the fee.** On trade rows `usdc_size` is the cash that left or entered the wallet:

| Row | `usdc_size` | Example |
|---|---|---|
| BUY, taker order | `size * price` **plus** the taker fee | 606.836364 at 0.5499999997: 333.76 + 7.5096 = 341.2696 (`dataapi_activity_rank4_active_100.json` row 13) |
| BUY, maker order | `size * price` | 11.11111 at 0.1 = 1.111111 (row 5) |
| SELL, taker order | `size * price` **minus** the fee | 27172.83 at 0.47: 12771.2301 - 203.06255 = 12568.16755 (`dataapi_activity_trade_side_sell.json` row 0) |
| SELL, maker order | `size * price` | 1.2 at 0.24 = 0.288 |

Use `size` and `price` for "exact size and entry price"; use `usdc_size` when the cash amount
matters. Maker fills normally carry no fee (804 of 805 maker fills examined on chain; the exception
is in section 8.4). The taker fee per fill is `shares * feeRate * price * (1 - price)`, cut off after
5 decimals (section 8.5); the rate comes from the market's fee schedule (section 7.2).

**Activity types.** Shapes seen today, and whether the wallet's outcome exposure changes:

| `type` | Exposure | Row shape | Fixture |
|---|---|---|---|
| `TRADE` | yes: plus or minus `size` shares of `token_id` | full row | all activity files |
| `SPLIT` | yes, neutral: `size` dollars become `size` shares of **every** outcome | `token_id` `""`, `outcome_index` 999, `side` `""`, `price` 0.5 | `dataapi_activity_split_redeem_artifact_wallet.json` |
| `MERGE` | yes, neutral: `size` shares of every outcome become `size` dollars | `token_id` `""`, `outcome_index` 999, `price` 0.0 | `dataapi_activity_type_merge.json` |
| `REDEEM` | closes a resolved position. One row **per token**; `usdc_size` is the payout, `0.0` for the losing token | `token_id` and `outcome_index` set, `side` `""` | `dataapi_activity_rank4_active_100.json` rows 94 to 96 |
| `CONVERSION` | yes: negative-risk conversion of NO shares into YES shares of the sibling markets (section 7.6) | `token_id` `""`, `outcome_index` 999 | `dataapi_activity_type_conversion.json` |
| `REWARD`, `MAKER_REBATE`, `TAKER_REBATE`, `YIELD` | no (cash only) | `condition_id`, `token_id`, `title`, `slug` all `""`; `size` = `usdc_size` | `dataapi_activity_type_reward.json`, `dataapi_activity_type_maker_rebate.json`, `dataapi_activity_type_taker_rebate.json`, `dataapi_activity_type_yield.json` |
| `DEPOSIT`, `WITHDRAWAL` | no | same cash shape; only with `exclude_deposits_withdrawals=false` | `dataapi_activity_type_deposit_withdrawal.json` |
| `TIP` | no | cash shape with `side` `IN` or `OUT`; only when `type=TIP` is asked for | `dataapi_activity_type_tip.json` |
| `MIGRATION`, `REFERRAL_REWARD`, `DIRECTIONAL_SPLIT`, `DIRECTIONAL_MERGE`, `THRESHOLD_COMPOSE`, `THRESHOLD_DECOMPOSE` | not observed | no sample: the rank 4 wallet has no `MIGRATION` or `REFERRAL_REWARD` rows, the others were not probed | none |

`MAKER_REBATE` rows are a cheap market-maker signal: the rank 4 wallet received 2,930.40 dollars on
2026-12-13 at 00:45:02 UTC and 2,603.06 dollars exactly one day earlier. `TAKER_REBATE` (00:10 UTC)
and `REWARD` (00:00 UTC) rows are daily too.

### 4.4 Ordering, windows, cursors

| Fact | Evidence |
|---|---|
| Default order is newest first. The sort key is (block timestamp, sequence id), where the sequence id is `block_number * 10^10 + transaction_index * 10^5 + log_index * 10`. It is a total order that matches chain order | cursor of `dataapi_activity_trade_page1_limit5.json`: `sq` `989541780000600660` = block 98,954,178, transaction index 6, log index 66, which is the last row's fill in `rpc_receipt_ctf_exchange_maker_fill.json` |
| Inside one transaction the taker's row comes first in descending order (its log is emitted last) | rows 88 to 99 above |
| `sort_direction=ASC&start=T` returns the **oldest** rows with timestamp >= T, ascending | `dataapi_activity_trade_asc_from_start.json` (timestamps 1797136730, ...732, ...741, ...751) |
| `start` and `end` are inclusive on both ends | `dataapi_activity_trade_start_end_window.json` (rows at 1797136741 and at 1797136751 returned for `start=1797136741&end=1797136751`) |
| A two-page walk has no overlap and no gap | `dataapi_activity_trade_page1_limit5.json`, `dataapi_activity_trade_page2_by_cursor.json` |
| The feeds are keyset walks: rows that arrive while paging do not shift later pages (OpenAPI: "stable across concurrent writes") | OpenAPI; consistent with the cursor content |

Decoded cursors (base64url without padding; shown for understanding, never construct them):

```json
{"data":{"type":"activity","params":{"l":5,"ts":1797136783,"sq":"989541780000600660","d":5,
 "u":"0x2005d16a84ceefa912d4e380cd32e7ff827875ea"}},"sig":"9781c66f80f0deb4bc2859473f371510"}
{"data":{"type":"activity","params":{"l":4,"ts":1797136751,"sq":"989541570004207060","d":4,
 "dir":"ASC","u":"0x2005d16a84ceefa912d4e380cd32e7ff827875ea"}},"sig":"cda2968a53b42e9867973ae810533c9a"}
{"data":{"type":"trades","params":{"l":3,"ts":1797136436,"sq":"989539470002301640","d":3}},
 "sig":"378e188ff551414cc119c2f4cdface39"}
```

`l` is the page size, `ts` and `sq` the position of the last row served, `d` the number of rows
served so far, `dir` the direction when ascending, `u` the wallet. Filters (`type`, `side`, `start`,
`end`, `taker_only`, `condition`) are not inside, which is why they must be re-sent.

### 4.5 How fast a fill appears

| Measurement | Result |
|---|---|
| Three paired samples at 05:49 UTC: chain head from the RPC, then the newest row of `GET /v2/trades?taker_only=false&limit=N` (CDN miss), then the receipt of that row's transaction | The newest row was in block head-1, head-1 and head-2: **2, 2 and 3 seconds** behind the chain head (seq 283 to 291) |
| Nine earlier samples of the global feed on CDN misses | newest row 2 to 3 seconds older than the response `Date` |
| `GET /v2/status` | `serving.lag_seconds` 3, `ingestion.max_synced_block` one block behind (fixture `dataapi_status.json`) |
| CDN on `/v2/activity` | `cache-control: public, max-age=15`; 5 of 87 requests were CloudFront hits with `age` 3 to 8. A repeated identical URL can therefore be up to 15 seconds old on top of the index lag |
| CDN on `/v2/trades` | `cache-control: public, max-age=300`; hits with `age` up to 291 were observed |

So through `/v2/activity` a fill is visible **about 3 seconds after its block on a fresh URL, at
worst about 18 seconds when the same URL was fetched within the last 15 seconds**. The cache key is
the full URL and the cache is shared between clients.

Not tested: whether a row can be inserted late, behind rows that were already served. The index has
211 separate ingestion cursors (`/v2/status`), and they can be on different blocks, so a poller
should re-read a short overlap instead of trusting "newer than the last row seen" (section 6.3).

### 4.6 The placeholder `outcome_index` 999 on fresh rows

Besides non-trade and combo rows, the placeholder shows up on ordinary trade rows that are only a
few seconds old:

| Fact | Evidence |
|---|---|
| 128 of the 2,386 single-outcome trade rows served across all captures carried `outcome_index` 999. **Every one of them was 2 to 7 seconds old** when the response was generated | all feed captures: `Date` header, minus `age` on cache hits, minus the row timestamp |
| On those rows `event_slug` is `""`; `title`, `slug` and the `outcome` label are already filled | `dataapi_trades_global_taker_only_false_100.json` (30 rows), `dataapi_trades_global_default_3.json` row 0 (`"outcome": "Down", "outcome_index": 999`) |
| Not every fresh row has it: 225 rows younger than 8 seconds were labelled | same captures |
| It heals: four rows seen with 999 at age 2 to 3 seconds carried the real index in responses generated 14 to 17 seconds later | seq 54 then 134 (a cache hit of age 291); seq 139 then 141 |
| The real index is always recoverable. For a V2 token it is the low byte of the token id (equal to the row's index in 995 of 995 labelled V2 rows). For a CTF token ask `GET /v2/tokens?token_id=...`, which already knows the index and the `event_slug` while the feed still serves 999 | `dataapi_tokens_for_rows_with_outcome_index_999.json`, `dataapi_tokens_for_ctf_rows_with_outcome_index_999.json` |

Never store 999 as an outcome, and never drop such a row: at a 3-second lag these are exactly the
newest fills.
## 5. Global feed, per-market feeds, WebSocket

### 5.1 `GET /v2/trades` without `user`: the global feed

Same route and row shape as section 4.2. Without `user`, `condition` or `event_id` it serves every
fill on Polymarket, newest first.

| Fact | Evidence |
|---|---|
| Default (`taker_only=true`): one row per transaction, the taker's. 1,000 rows = 1,000 distinct transaction hashes | seq 55 |
| `taker_only=false`: taker and maker rows. 100 rows spanned 3 seconds and 34 transactions; 500 rows spanned 170 transactions | `dataapi_trades_global_taker_only_false_100.json`, seq 134 |
| Volume today (a Saturday night in the US): about 10.6 rows per second in the default feed, 21 to 33 rows per second with `taker_only=false` | row timestamps of the 1,000-row and 500-row pages |
| Size: 760 to 780 bytes per row uncompressed. 1,000 rows = 777,057 bytes | seq 55 |
| `cache-control: public, max-age=300`. A fixed first-page URL is served from the CDN for up to five minutes: two requests returned copies that were 284 and 291 seconds old, generated before this client had ever asked for that URL (the cache is shared between all clients) | seq 55, 134 |
| There is no ascending order and `start`/`end` are ignored on this shape (OpenAPI). The only way forward is to page backwards from the head with cursors until a known row is reached | OpenAPI |
| The feed covers "the rolling current-plus-previous month" (OpenAPI) and drops fills smaller than 0.01 shares unless `filter_amount` is lowered | OpenAPI |
| Fresh rows carry the 999 placeholder (30 of 100 rows) | section 4.6 |

**Verdict: do not build the tracker on the global feed.** To notice a fill within a minute one
would have to read 600 to 2,000 rows per minute, almost all of them irrelevant, through a URL that
the CDN freezes for five minutes unless the URL is varied on purpose. Fifty per-wallet requests cost
less and are fresher (section 6).

Useful narrow shapes of the same route:

| Shape | Use | Fixture |
|---|---|---|
| `GET /v2/trades?condition=<id>&taker_only=false&limit=N` | every fill in one market (who else bought the outcome, for the alert text) | `dataapi_trades_condition_negrisk_10.json`, `dataapi_trades_condition_v2_negrisk_6.json`, `dataapi_trades_condition_combo_5.json` |
| `GET /v2/trades?event_id=<gamma event id>&limit=N` | every fill in all markets of one event | seq 251 (`event_id=770451`) |
| `GET /v2/trades?filter_type=CASH&filter_amount=5000&limit=N` | only large fills, any wallet | `dataapi_trades_filter_cash_5000.json` |

Up to 20 condition ids can be joined with commas in `condition` (OpenAPI; one id was tested).

### 5.2 Several wallets in one call: not possible

| Attempt | Result | Fixture |
|---|---|---|
| `GET /v2/trades?user=A,B&limit=2` | 200, **empty page** | `dataapi_trades_two_users_comma_empty.json` |
| `GET /v2/activity?user=A,B&limit=2` | 200, empty page | seq 63 |
| `GET /v2/trades?user=A&user=B&limit=2` | 400 `Failed to deserialize query string: duplicate field` | `dataapi_trades_err_400_user_repeated.json` |

One wallet per request is the only supported shape on the Data API. The only way to ask for many
wallets at once is on chain: one `eth_getLogs` call takes all 50 wallets as an OR-list in one topic
(section 8.2).

### 5.3 WebSocket feeds: documented, not verified, and of little use here

The recon environment cannot open WebSockets (section 1.1), so nothing below was observed.

* Documented market channel: `wss://ws-subscriptions-clob.polymarket.com/ws/market`. Subscription
  is **per asset id** (`{"assets_ids": ["<asset_id>"], "type": "market"}`); the client must send the
  text frame `PING` every 10 seconds
  (https://docs.polymarket.com/market-data/realtime-data.md).
* Its trade event (`last_trade_price`) is documented with `market`, `asset_id`, `price`, `size`,
  `fee_rate_bps`, `side`, `timestamp` and `transaction_hash`. **It carries no wallet address.** It
  can tell that a trade happened in a subscribed market, not who traded.
* "Authenticated order and trade updates" are a separate channel for the caller's own account
  (mentioned on the same page; its own page was not read).
* A newer endpoint `wss://ws-subscriptions-clob.polymarket.com/beta/ws/market` (24-hour connection
  lifetime) is announced in the changelog (2026-11-30).
* No public stream of trades with wallet addresses is described in the pages read today.

A whale tracker therefore has no WebSocket shortcut: the wallet is only in the Data API rows and in
the on-chain logs.
## 6. Polling design: 3+ of 50 wallets buying one outcome within 15 minutes, noticed in about a minute

### 6.1 What the sources allow

| Constraint | Consequence |
|---|---|
| One wallet per Data API request (section 5.2) | 50 wallets = 50 requests per round |
| `/v2/activity` shows a fill about 3 seconds after its block; a repeated identical URL may be a CDN copy up to 15 seconds old (section 4.5) | Polling one wallet more often than every 15 seconds buys nothing |
| No `ETag`, no `Last-Modified` on any Data API route (section 11.1) | No conditional requests. "Nothing new" is an empty page of 83 bytes, which is cheap enough |
| `/v2/trades` is cached for 300 seconds and hides maker fills by default | Not a polling route |
| The global feed is 600 to 2,000 rows per minute behind a 300-second CDN cache (section 5.1) | Not a polling route |
| WebSocket trade events carry no wallet (section 5.3) | No push shortcut |
| One `eth_getLogs` call can filter on all 50 wallets at once and returns exact amounts, 2 blocks (about 3 seconds) behind the head (section 8.2) | An optional faster path, and the way to confirm a cluster before alerting |
| Rows are not unique, and fresh rows may carry `outcome_index` 999 | Sections 6.7 and 7.3 |

Alternatives considered and rejected: the global feed; `/v2/trades?user=`; position snapshots
(`/v2/positions` exists in the OpenAPI document but was not probed, and a position diff has neither
a fill time nor a fill price).

### 6.2 The recommended loop (Data API only)

One request per wallet per round:

```
GET https://data-api.polymarket.com/v2/activity
    ?user=<wallet>
    &type=TRADE
    &sort_direction=ASC
    &start=<hwm - 120>
    &limit=500
```

* `hwm` is the highest `timestamp` already stored for this wallet. For a wallet seen for the first
  time, and after a restart longer than the window, use `start = now - 900` and store those rows
  with `is_backfill = 1`.
* Rows come oldest first. If `pagination.has_more` is true, repeat the same URL plus
  `&cursor=<next_cursor>` until it is false. (The busiest tracked wallet today produced 0.4 fills
  per second, so one page of 500 covers 20 minutes.)
* The 120-second overlap re-reads rows that are already stored. It costs little and protects
  against the CDN copy, the index lag and late-arriving rows. Drop the duplicates with the key of
  section 6.7.
* WHALE TRACKER starts a warm poll at the earlier of 120 seconds before its last successful poll
  (its own rule) and `hwm - 120`, with `hwm` taken over the fills it has read since its last cold
  poll, but no further back than one window, except to re-read a row deferred for its 999
  placeholder. A fill that the Data API serves more than 120 seconds after its block (a serving
  lag, section 6.8) is therefore still read while it is younger than the window; a fill served more
  than one window late is not read.
* WHALE TRACKER takes block time from the Data API's clock, the `Date` header (less the `age` of a
  cached copy, section 11.1), not from the machine's, which may run ahead: rows are live or history
  by that clock. What the headers can move is bounded. An `age` is read only as 1 to 6 ASCII digits
  of at most 3600 seconds, a `Date` only in the IMF-fixdate form (section 10.4); any other value is
  ignored. While no row confirms the `Date`, the machine's clock is set back by at most an hour for
  it, and by no more than `ALERT_MAX_AGE_HOURS` less the window when that is set, so that no fill
  older than that age is live because of a header alone. Rows confirm the `Date` when an answer
  holds a row dated within the window before it and none dated more than 30 seconds after it: the
  whole lead is then followed for the run, and the next run starts from it, up to 15 hours (a
  hardware clock kept in local time and read as UTC runs at most 14 hours ahead) and, with
  `ALERT_MAX_AGE_HOURS` set, no more than that age and one window.
* Where polls read is kept apart from which rows are live. Polls read the window before the `Date`
  itself for any lead up to 15 hours, confirmed or not, so that a machine clock up to that far
  ahead of a right `Date` loses no record: what they read for a lead beyond `ALERT_MAX_AGE_HOURS`
  and one window, which no row can confirm, is stored as history. Every run that refreshes the list
  (the first run of a desk does) takes its first lead from the `Date` of the leaderboard answer, so
  that its first poll already reads where the Data API is. A row that a warm poll reads for the
  first time and that is dated before the start of that wallet's last poll is history: polls
  overlap, so the polls before asked for it and were not served it, or a cold poll would have
  stored it as history. This rule keeps a `Date` far behind block time from making old fills live
  while the wallets are quiet: their rows, dated just before such a `Date` with none after it,
  confirm it, and the polls then read back to it, but every row they find there is dated before the
  start of the wallet's last poll.
* Once an answer holds a row dated more than 30 seconds after its `Date`, and not after the
  machine's clock, that `Date` is behind block time (no row is served before its block): the run
  goes by the machine's clock and keeps no confirmed lead (wallets polled earlier in the run went
  by the `Date`, within the bounds above), and the next run does not read back to the `Date`. A run
  whose last run saw no row dated after its `Date` reads back again, so while such a `Date` stays
  behind and the wallets are quiet, every other round re-reads back to it: every page, for the
  wallets polled before the first one whose rows show the `Date` behind again.
  A lead of more than 15 hours is taken for a wrong `Date`: polls go by the machine's clock set
  back by the cap, so that if the `Date` is right, no fill can be read. No warm poll starts further
  back than one window and the 120-second overlap from where polls read, whatever the headers said,
  except to re-read a deferred row.
* The run note and `insiderdesk doctor` say when the clocks differ by more than 30 seconds (less is
  jitter, whatever the cap). While the difference is more than a `Date` alone can set the machine's
  clock back (an hour, or `ALERT_MAX_AGE_HOURS` less the window), they say that if the machine's
  clock is right, the `Date` is wrong, also while rows confirm the lead and polls follow it; and
  they say when polls read back to the `Date` but every fill they read is history, when polls did
  not read back to it after a `Date` behind block time, when no fill can be read, and when a `Date`
  was behind block time.
* What remains. One answer cannot tell a machine clock running ahead of a right `Date` from a right
  machine clock and a `Date` behind block time. The desk follows a lead that rows confirm, so that
  the first loses no fill, and relies on rows dated after the `Date` and on the rule above to catch
  the second. Neither catches a Data API that serves every row late by about the lead, with a
  `Date` that agrees (a stale copy of the whole service): that looks exactly like a machine clock
  that far ahead, and its fills are live up to 15 hours and one window old, or up to
  `ALERT_MAX_AGE_HOURS` and two windows when that is less. The 48-hour news deadline of CONVERGENCE and BRIEF does not stop such a
  cluster; a lower `ALERT_MAX_AGE_HOURS` bounds it. The other way round, a machine clock that jumps
  ahead by more than the window between two rounds, in a run that does not refresh the list, starts
  the first wallet's poll (cold) after the Data API's clock: of the fills its next poll reads,
  those dated before that start, about one round of them, are stored as history.
* Keep `type=TRADE` without `side=BUY`: the rare SELL rows are needed for netting (section 6.6).
* An empty result looks like `{"data":[],"pagination":{"limit":500,"offset":0,"has_more":false,"next_cursor":null}}`.

Schedule: spread the wallets evenly over the round instead of firing 50 requests at once. With a
round of **45 seconds** that is one request every 0.9 seconds, 67 requests per minute, about 96,000
per day.

| Quantity | Value |
|---|---|
| Worst-case delay from block to stored row | 45 s round + about 3 s index lag = under 50 s |
| Share of the documented `/v2/activity` allowance (200 requests per 10 s, section 11.3) | 5.5% |
| Highest rate actually exercised by the recon | 50 requests in 39 s (1.3 per second) on `/v2/activity`, no throttling, no 429 |
| Typical response | empty page (83 bytes) for a quiet wallet; about 910 bytes per row otherwise; gzip is supported and shrank a 90 KB page to 11 KB |

`WHALE_POLL_SECONDS` defaults to 60 in `config.py`; 60 also works (delay up to about 65 s). Going
below 30 is inside the documented limit but was not exercised today, and `config.py` refuses it
(never more than two rounds a minute). `http.py` spaces requests to each `*.polymarket.com` host by
0.26 s, which is compatible with either setting.

### 6.3 Why the overlap, and what "new" means

A row is new when its key (section 6.7) is not in `whale_trades`. Do not use "timestamp greater
than the last one seen": several rows share one second, a transaction can be split over pages, and
it is not verified that the index never inserts a row behind newer ones (section 4.5). The inclusive
`start` bound always returns whole transactions, because all rows of a transaction share one
timestamp.

### 6.4 Enrichment of a new row

| Need | Source | Cost |
|---|---|---|
| `condition_id`, `outcome`, `title`, `slug` (market slug), `event_slug` | already on the row | none |
| Real outcome index when the row says 999 | low byte of the token id for V2 tokens; `GET /v2/tokens?token_id=<up to 50 ids>` for CTF tokens (section 7.3) | one request per batch of unknown tokens; cache for ever |
| Empty `event_slug` on a fresh row | the same `/v2/tokens` response has `event_slug` and `market_slug` | same request |
| End date, resolution state, fee schedule | Gamma, only when an alert is being built (section 7.2) | one request per alert |
| Current bid, ask, midpoint | CLOB, only when an alert is being built (section 9) | one request per alert |

### 6.5 On-chain confirmation, and the optional faster path

**Confirmation (recommended before every alert).** For the fills that make up a cluster, fetch the
receipts in one JSON-RPC batch (`eth_getTransactionReceipt` per distinct `transaction_hash`), decode
the `OrderFilled` logs whose `maker` is the wallet (section 8.4) and check wallet, token id, side,
shares and price. The alert can then state exact on-chain amounts, the `log_index`, and whether the
wallet's order was the taker. A batch of 8 calls was tested; larger batches were not.

**Tripwire (optional).** Every 10 seconds:

1. `eth_getBlockByNumber("finalized", false)` -> block number `N` (2 blocks behind the head today).
2. If `N` is greater than the last block processed: `eth_getLogs` with `fromBlock = last + 1`,
   `toBlock = N` (hex numbers), `address` = the three exchange contracts, `topics` =
   `[OrderFilled topic, null, [the 50 wallets, each left-padded to 32 bytes]]` (exact body in
   section 8.2). Never send a `fromBlock` beyond the head: that is a JSON-RPC error.

Each log is one fill of one tracked wallet, with a unique `(transactionHash, logIndex)`, exact
integer amounts and the block timestamp. Token ids are mapped to markets with `/v2/tokens`. This
path notices a fill 5 to 15 seconds after its block for 12 small requests per minute, and it is
immune to the Data API's 999 placeholder and row-uniqueness problems. It depends on a third-party
RPC whose limits and terms were not established (section 16), so treat it as an accelerator on top
of the loop of section 6.2, not as a replacement: if the RPC fails, the Data API loop still finds
everything within a minute.

Use one path as the writer of `whale_trades`. Mixing both without reconciling their keys stores
every fill twice.

### 6.6 The cluster rule

Input: normalized fills `(wallet, timestamp, condition_id, outcome_index, side, shares, price, usd)`
from `TRADE` rows only (never `SPLIT`, `MERGE`, `REDEEM`, `CONVERSION`), combos excluded
(section 7.3).

1. Key every BUY by `(condition_id, outcome_index)`: the same outcome of the same market. YES and NO
   of one market are two keys.
2. Use the row `timestamp` (block time), not the time the row was fetched. A window is any span of
   `WHALE_WINDOW_SECONDS` (900).
3. For each key and window, sum each wallet's BUY dollars. A wallet counts when its **sum** reaches
   `WHALE_MIN_TRADE_USD`; applying the minimum to single rows would miss an order that was filled
   in many small pieces (78% of the fills in the on-chain sample were under 100 dollars, median
   14 dollars).
4. Fire when `WHALE_MIN_WALLETS` (3) distinct wallets count. Fire again for the same key only when
   a further wallet joins.

Recommended refinement, because the leaderboard is full of two-sided traders (section 4.3): count a
wallet's **net** buying on the key. Inside the window subtract its SELL shares of the same outcome
and its BUY shares of the other outcome of the same `condition_id` (a YES+NO pair is worth exactly
one dollar and can be merged away). Without this, a market maker that is filled on both sides
"buys" both outcomes at once.

How often the rule fires, from the 25-minute on-chain sample of the all-time top 50 (1,263 buy
fills by the 8 wallets that were active, 290 distinct tokens): 230 tokens were bought by one
tracked wallet, 59 by two, **1 by three** (the wallets ranked 4, 6 and 37, all three with a
profit-to-volume ratio under 1%). With the 100-dollar minimum per wallet the rule would not have
fired at all in those 25 minutes. Expect clusters to be rare with the naive top 50, and to consist
of market makers unless they are filtered out (section 3.5).

### 6.7 A unique key per fill (`whale_trades.ext_id`)

| Path | Key | Notes |
|---|---|---|
| On chain | `<transaction_hash>:<log_index>` | Exact and stable |
| Data API | `<transaction_hash>:<proxy_wallet>:<token_id>:<side>:<size>:<price>:<n>` | `n` is the ordinal (0, 1, ...) among rows of one transaction that agree on all the other parts. Needed because two rows can be identical in every field (section 4.3) |

Rules for the Data API key:

* Compute `n` after merging all pages of one poll and grouping by `transaction_hash`. Because a
  poll always returns whole transactions (section 6.3), the same fill gets the same `n` every time.
* Build the key only from fields that never change. `outcome_index`, `event_slug`, `title` and the
  profile fields can change after the first sighting (section 4.6); `size` and `price` should be
  taken from the JSON text (or parsed as `Decimal`), not from a binary float.
* To attach a log index later: inside one transaction the feed's ascending order is ascending
  `logIndex`, so identical rows map to the wallet's matching `OrderFilled` logs in order.

### 6.8 Leaderboard refresh and health

* Refresh the wallet list once per hour, at about minute 15 (the boards are republished between
  minute 8 and 10, section 3.3). `WHALE_LEADERBOARD_REFRESH_SECONDS` = 3600 fits. Refreshing more
  often returns identical bytes.
* Keep polling a wallet for one more window after it leaves the list, so that a cluster in progress
  is not cut.
* `GET https://data-api.polymarket.com/v2/status` is a cheap health probe: `data.serving.lag_seconds`
  was 3 today. If it grows large, or requests start failing, report "source degraded" instead of
  "no clusters". `insiderdesk doctor` reports a lag above 60 seconds as degraded and says what it
  does to WHALE TRACKER: under the window, fills and clusters reach the desk that much later but
  are still read (section 6.2); above the window, if the activity feed is that far behind, no poll
  reaches its fills.
* On `503` honour `Retry-After` (neither a `429` nor a `503` was ever seen): `http.py` retries
  500, 502, 503 and 504. A `429` is not retried: `http.py` pauses the host at once for its
  `Retry-After` or 120 seconds, whichever is longer (at most an hour), as section 11.3 says.

### 6.9 Request budget of the whole design

| Purpose | Requests |
|---|---|
| Activity round robin, 50 wallets every 45 s | 67 per minute |
| Token lookups for unknown token ids | a few per hour after warm-up (cache for ever) |
| Leaderboard refresh | 3 per hour (section 3.5) |
| Per alert: Gamma metadata, CLOB prices, one receipt batch | 3 per alert |
| Optional tripwire | 12 per minute to the RPC host |
## 7. Market metadata, cluster key, links, resolution, negative risk

Three sources describe a market. Use them in this order:

1. the trade row itself (`condition_id`, `outcome`, `title`, `slug`, `event_slug`): free;
2. `GET /v2/tokens` on the Data API: the authoritative map from a token id to its market and
   outcome index, 50 tokens per call, never changes, works for open and closed markets;
3. Gamma: dates, resolution fields, fee schedule, event grouping. Needed only for alert text.

### 7.1 `GET https://data-api.polymarket.com/v2/tokens`

Exactly one of two selectors:

| Parameter | Values | Notes |
|---|---|---|
| `token_id` | up to 50 decimal token ids, comma separated | "`data` holds one row per known id in request order; an unknown id is simply absent (never a `404`)" (OpenAPI). 50 ids worked (fixture `dataapi_tokens_by_token_id_50.json`, 32,679 bytes) |
| `condition` | up to 10 condition ids, comma separated, each `0x` + 62 or 64 hex digits | Returns the tokens of each condition. For a V2 negative-risk condition it returns **every sibling condition of the event** (one id -> 74 rows, 37 conditions; fixture `dataapi_tokens_by_condition_v2_negrisk_family.json`) |

Response: `{"data": [row, ...]}`, no pagination, no `cache-control` header (never served from the
CDN cache in 5 requests). One row per token:

```json
{"token_id": "63563009510989471204377539732457086916124654411092982704760023438039220215330",
 "condition_id": "0xf6e7c89ec4b5d3c887ed9b70dfbcac9392e287367783ce475d32e8c16ed9f61c",
 "structural_condition_id": null,
 "module": "v1_ctf",
 "outcome_index": 0,
 "clob_index": 0,
 "outcome": "Yes",
 "opposite_token_id": "36342864926284644003283595741257595655709757799681943153551982143131732331338",
 "resolved": false,
 "final_price": null,
 "title": "Will there be no change in Fed interest rates after the January 2027 meeting?",
 "market_slug": "will-there-be-no-change-in-fed-interest-rates-after-the-january-2027-meeting-20260729233815505",
 "closed": false,
 "neg_risk": true,
 "neg_risk_market_id": "0x2f5b09591c9aca3a466286d56eb29c2ef4e43e86fcb8b7d298b87adb81517600",
 "question_index": 2,
 "event_id": 770451,
 "event_slug": "fed-decision-in-january-20260729233815502"}
```

| Field | Meaning |
|---|---|
| `token_id` | Decimal token id, as on trade rows and on chain |
| `condition_id` | The market's condition id **as every other Data API route and Gamma serve it**. This is the cluster key's first half |
| `structural_condition_id` | `null` for `v1_ctf`. For V2 tokens: the on-chain V2 condition id (token id with the low byte cleared). Equal to `condition_id` for a native V2 market; **different** for a market carried over from CTF (below) |
| `module` | `v1_ctf`, `binary`, `neg_risk`, `combo`, `directional` (OpenAPI enum; the last two not seen in this route today) |
| `outcome_index` | 0 or 1. The cluster key's second half |
| `clob_index` | Same as `outcome_index` on `v1_ctf` rows, `null` on V2 rows |
| `outcome` | Label: `Yes`, `No`, a team name, `Up`, `Down`, `Over`, ... |
| `opposite_token_id` | The other outcome's token in the same market |
| `closed`, `resolved`, `final_price` | State. `final_price` is `null` until resolved, then `1.0` or `0.0`. These "may lag by up to a minute" (OpenAPI) |
| `title`, `market_slug`, `event_id`, `event_slug` | Market question, market slug, Gamma event id, event slug |
| `neg_risk`, `neg_risk_market_id`, `question_index` | Negative-risk membership (section 7.6) |

"Reference fields never change" (OpenAPI): cache `token_id -> (condition_id, outcome_index,
market_slug, event_slug, neg_risk)` for ever. **Not `outcome`**: the same OpenAPI sentence names it
with the fields that "may lag by up to a minute" ("`closed`, `resolved`, `final_price` and
`outcome` may lag by up to a minute"), so it is read again with them and never cached
(correction of 2026-12-13; an earlier version of this section listed it among the cached fields).

**Carried-over markets.** A CTF market can also exist as a V2 position pair. The API then keeps the
CTF `condition_id` for both pairs. Example (`dataapi_tokens_by_condition.json`, last four rows,
market `lal-bar-cel-2026-12-05-bar`): asking for CTF condition `0x3add6be7...6661` returns the
`v1_ctf` pair and a `neg_risk` pair whose token ids start with byte `0x02`. Both pairs carry
`condition_id` `0x3add6be7...6661`; the V2 pair has `structural_condition_id`
`0x024b1af62e6142b00343bb29b584544600000300000000000000000000000000`. So for a V2 token, "clear the
low byte" yields the *structural* id, which is the API `condition_id` only for native V2 markets.
In all 1,156 V2 trade rows captured today the two were equal (no trade on a carried-over V2 pair
was seen), but the token lookup is the only safe mapping when starting from a token id.

Fixtures: `dataapi_tokens_by_condition.json` (CTF binary, CTF negative risk, V2 binary, carried
over), `dataapi_tokens_by_token_id_50.json`, `dataapi_tokens_for_rows_with_outcome_index_999.json`,
`dataapi_tokens_for_ctf_rows_with_outcome_index_999.json`.

### 7.2 Gamma: `https://gamma-api.polymarket.com`

| Request | Returns | Fixture |
|---|---|---|
| `GET /markets/keyset?condition_ids=<id>&condition_ids=<id>&closed=any` | `{"markets": [market, ...]}`, each market with an `events` array. **The recommended lookup**: several ids per call (docs: at most 100 values per identifier filter; the repeated form worked live with 7 ids on 2026-12-13), open and closed markets alike | `gamma_markets_keyset_two_condition_ids.json`, `gamma_markets_keyset_closed_any.json`, `gamma_markets_keyset_v2_negrisk.json` |
| `GET /markets/slug/<market_slug>` | one market object with `events`; found an open V2 market and a closed CTF market without any `closed` parameter | seq 184, 191; 404 body in seq 186 |
| `GET /markets/<numeric gamma id>` | one market object **without** `events` | `gamma_market_binary_v1_by_id.json`, `gamma_market_negrisk_v1_by_id.json`, `gamma_market_binary_v2_by_id.json` |
| `GET /events/slug/<event_slug>` | one event object with its `markets` array | `gamma_event_negrisk_by_slug.json`; 404 `{"type":"not found error","error":"slug not found"}` in `gamma_event_slug_404.json` |
| `GET /markets?condition_ids=...` (also `clob_token_ids=`, `slug=`) | a bare array of markets | **Deprecated**, see below. `gamma_markets_by_two_condition_ids.json`, `gamma_markets_by_clob_token_id_v2.json` |
| `GET /public-profile?address=<wallet>` | profile object: `proxyWallet`, `createdAt`, `name`, `pseudonym`, `bio`, tier fields. No field tells the wallet type or its owner | `gamma_public_profile.json` |

Traps, all observed:

| Trap | Evidence |
|---|---|
| The list route `GET /markets?...` answers every request with `Deprecation: true`, `Sunset: Fri, 01 May 2026 00:00:00 GMT` and `Warning: 299 - "use /markets/keyset"` (11 of 11 responses). The sunset date has passed and the route still works; do not build on it | seq 174 to 189 in `exchanges.json` |
| Closed markets are hidden by default. `GET /markets?condition_ids=<closed market>` returns `[]`; it needs `closed=true`. On `/markets/keyset` use `closed=any` (allowed only together with an identifier filter) | `gamma_markets_closed_market_default_empty.json`, `gamma_markets_closed_market_closed_true.json` |
| Several ids: **repeat the parameter**. A comma-joined list returns `[]` on `/markets` (the comma form was not tried on `/markets/keyset`; the repeated form worked there with 7 ids) | `gamma_markets_condition_ids_comma_empty.json` |
| `liquidity` and `volume` **may be absent**. Closed markets in the fixtures have no `liquidity`; live on 2026-12-13, a market closed minutes earlier served `"0"`, and an open market that had never traded had no `volume` at all | Gamma fixtures; live check of the client build |
| `GET /series?limit=1000` returned 50 rows: a survey of series must page | live check of the client build, 2026-12-13 |
| `outcomes`, `outcomePrices` and `clobTokenIds` are **strings that contain JSON** (`"[\"Yes\", \"No\"]"`); decode them a second time. `positionIds` (V2 only) is a real array | all Gamma market fixtures |
| Everything is cached for 300 seconds at the CDN (`cache-control: public, max-age=300`; hits with `age` 24 to 213 seen). `bestBid`, `bestAsk`, `lastTradePrice`, `outcomePrices` are therefore snapshots; take live prices from the CLOB | seq 174 to 193 |
| A resolved market still has `active: true`. Use `closed` | `gamma_markets_keyset_v2_negrisk.json` |
| `makerBaseFee` / `takerBaseFee` of 1000 are legacy flags, not fees (changelog, 2026-12-09). The fee is in `feeSchedule` | `gamma_market_binary_v1_by_id.json` |

Market fields that matter (93 keys on a v1 market; examples from market 701503 unless noted):

| Field | Example | Notes |
|---|---|---|
| `id` | `"701503"` | Gamma market id (string) |
| `question` | `"Will Bitcoin dip to $35,000 by December 31, 2026?"` | equals the trade row's `title` |
| `conditionId` | `"0x2745c38ff0617cb345c1d2df19b4f74ea777508e07411e88eeb6ab3affcda2a2"` | equals the trade row's `condition_id` |
| `slug` | `"will-bitcoin-dip-to-35000-by-december-31-2026-744-877-..."` | market slug = the trade row's `slug` |
| `events[0].slug` | `"what-price-will-bitcoin-hit-before-2027"` | event slug = the trade row's `event_slug`; only on routes that return `events` |
| `outcomes` | `"[\"Yes\", \"No\"]"` | position = outcome index. Not always Yes/No: `"[\"Natus Vincere\", \"FURIA\"]"` on market 7770281 |
| `clobTokenIds` | `"[\"1983013810...\", \"1067259194...\"]"` | token id per outcome index |
| `positionIds` | `["4880927181...104", "4880927181...105"]` (market 7770281) | V2 position ids. On a carried-over v1 market: the V2 pair, while `clobTokenIds` holds the CTF pair |
| `version` | `"v1"` or `"v2"` | which position system (section 1.3) |
| `endDate`, `endDateIso` | `"2027-01-01T05:00:00Z"`, `"2027-01-01"` | scheduled end, UTC |
| `closed`, `closedTime` | `false`; on a closed market `true` and `"2026-12-05 22:19:46.856426+00"` | |
| `acceptingOrders` | `true` | `false` once closed |
| `umaResolutionStatus` (v1), `resolutionStatus` (v2) | `"resolved"`; `"active"` or `"resolved"` | section 7.5 |
| `outcomePrices` | `"[\"0.0965\", \"0.9035\"]"`; `"[\"1\", \"0\"]"` after resolution | snapshot |
| `bestBid`, `bestAsk`, `lastTradePrice`, `spread` | `0.096`, `0.097`, `0.095`, `0.001` | snapshot, numbers |
| `negRisk`, `negRiskMarketID`, `questionID` | `false`; on market 3215012 `true`, `"0x2f5b0959...81517600"`, `"0x2f5b0959...81517602"` | section 7.6 |
| `feesEnabled`, `feeType`, `feeSchedule` | `true`, `"crypto_fees_v2"`, `{"exponent":1,"rate":0.01,"takerOnly":true,"rebateRate":0.2}` | `rate` is the `feeRate` of section 8.5. `0.05` with `sports_fees_v3` on market 7770281 |
| `orderPriceMinTickSize`, `orderMinSize` | `0.001`, `5` | |
| `gameStartTime`, `eventStartTime` (sports, market 7770281) | `"2026-12-13 10:00:00+00"`, `"2026-12-13T10:00:00Z"` | two formats for the same instant |
| `updatedAt` | `"2026-12-13T04:37:51.605151Z"` | |

#### Series recurrence: `events[0].series[].recurrence` (added 2026-12-13, after the recon)

The market object has no recurrence field. On `/markets/keyset`, `events[0].series[]` carries
`recurrence`.

| Market (live, 2026-12-13 09:51 UTC) | `recurrence` | `endDate - eventStartTime` |
|---|---|---|
| `btc-updown-5m-1797155100` | `"5m"` | exactly 300 s |
| `btc-updown-15m-1797155100` | `"15m"` | exactly 900 s |
| `btc-updown-1h-1797152400` | `"hourly"` | exactly 3,600 s |

Other values seen:
- `"daily"`: weather markets and sports leagues.
- `"weekly"`: BTC multi-strike markets and the Elon tweet markets.
- `"monthly"`: best AI company, FOMC.
- `"annual"` (one series, `ecb-interest-rates`) and series with no `recurrence` at all (two). **Not
  recorded**: seen only in a live `GET /series?limit=1000&closed=false` answer of 2026-12-13 09:54
  UTC (50 series), which is not kept in the repository; no fixture holds either.

**A series' recurrence is how often the series posts, not how often a market recurs.**
- League series are served `"daily"`, although each of their markets is one match. Windows in the
  fixtures: a Counter-Strike match 21,600 s; `la-liga-2025` and `primera-divisin-argentina` 0 s.
- The Munich weather market (`"daily"`) has a window of 46,800 s.

So `sources/polymarket.py` keeps a series period as `Market.recurring_seconds` only when the
market's own window (`endDate` minus `eventStartTime`, or `gameStartTime`) is exactly that period;
otherwise the value is `None`.

Codes are decoded as:
- `5m` = 300, `15m` = 900, `hourly` = 3,600, `daily` = 86,400, `weekly` = 604,800.
- Any other `<n>m` or `<n>h` is read as n minutes or n hours. This is a judgement: such a code was
  never seen.
- `monthly`, `annual`, an unknown code, a missing series and series that disagree all give `None`.

How sure:
- High for `5m`, `15m` and `hourly`: seen live, and the window was checked. Only the BTC up/down
  series were checked.
- The rest rests on the names and the fixtures; for `"annual"` and a missing recurrence, on the
  names only (no fixture holds them).

Consequences:
- WHALE TRACKER excludes a market as recurring intraday (`pm_excluded_market`) only when
  `recurring_seconds` is known and is at most a day.
- A match in a "daily" league is therefore not excluded, and neither is a "daily" market whose own
  window is shorter than a day, such as Munich weather.

Re-measure all of this after the 2026-12-14 change (section 14).

Fixtures:
- `gamma_markets_keyset_recurring_live.json`: the live answer behind the table above, whole.
  `synthetic/gamma_markets_keyset_updown_synthetic.json` is trimmed from it.
- League markets:
  - Counter-Strike (21,600 s): `gamma_markets_by_two_condition_ids.json` and
    `gamma_markets_by_clob_token_id_v2.json`.
  - `la-liga-2025` (0 s): `gamma_markets_keyset_two_condition_ids.json`,
    `gamma_markets_keyset_closed_any.json` and `gamma_markets_closed_market_closed_true.json`.
  - `primera-divisin-argentina` (0 s): `gamma_markets_keyset_v2_negrisk.json`.

### 7.3 The cluster key: from a row or a log to (`condition_id`, `outcome_index`)

These rules are exercised by `expected/cluster_key_cases.json` (10 cases).

**Classifying a token id** (decimal string -> integer `t`):

```
top = t >> 248
is_v2 = top in (1, 2, 3) and ((t >> 40) & 0xFFFFFFFFFFFFFFFF) == 0
system = "ctf" if not is_v2 else {1: "v2_binary", 2: "v2_neg_risk", 3: "combo"}[top]
```

A CTF token id is a hash, so its top byte can be 1, 2 or 3 by chance; the 64 reserved zero bits
make the test safe. Never classify by the first characters of `condition_id` (a CTF condition id
can start with `0x01`, `0x02` or `0x03` too; one of today's rows does).

**From a Data API row:**

1. Count the row only if `type` is `TRADE` (activity rows; every `/v2/trades` row is a trade) and
   `side` is `BUY`.
2. Skip combos: `system == "combo"`, equivalently a `condition_id` of 62 hex digits, an
   `outcome_index` of 999 with an empty `slug`, or `is_combo` true. A combo is a bet on several
   markets at once and has no single outcome.
3. `condition_id` = the row's `condition_id`, lower case, unchanged.
4. `outcome_index` = the row's `outcome_index` if it is not 999; otherwise, for a V2 token,
   `t & 0xFF`; otherwise (CTF token) the `outcome_index` from `GET /v2/tokens?token_id=<t>`.

**From an on-chain `OrderFilled` log** (section 8.4): the log has only the token id. Always resolve
it through `GET /v2/tokens?token_id=...` and take `condition_id` and `outcome_index` from the
answer (cache it). Do not derive the condition id from a V2 token id, because of carried-over
markets (section 7.1). A token id unknown to `/v2/tokens` is absent from the response: retry later,
and until then key the fill by the token id itself.

Both outcomes of one market share `condition_id` and differ in `outcome_index`; the other outcome's
token is `opposite_token_id`.

### 7.4 Links for alerts

All verified today with our User-Agent (no bot challenge; `cache-control: public, max-age=0, must-revalidate`):

| URL | Result | Evidence |
|---|---|---|
| `https://polymarket.com/event/<event_slug>` | 200 | seq 237 (GET), seq 242 (HEAD, the negative-risk event) |
| `https://polymarket.com/event/<event_slug>/<market_slug>` | 200. **The link to put in an alert**: it opens the event with that market selected | seq 239 (GET) |
| `https://polymarket.com/market/<market_slug>` | 307 to `https://polymarket.com/event/<event_slug>/<market_slug>` | seq 238 (v1 market), 241 (V2 market), 243 (closed market) |
| `https://polymarket.com/market/<unknown slug>` | 307 to `https://polymarket.com/404` | seq 244 |
| `https://polymarket.com/event/<unknown slug>` | 404 (HTML) | seq 240 |

Build the link from the trade row: `slug` is the market slug, `event_slug` the event slug. When
`event_slug` is empty (fresh row, section 4.6) take it from `/v2/tokens`, or fall back to
`https://polymarket.com/market/<slug>`, which redirects to the right page. For a single-market
event both slugs are equal (`/event/cs2-navi-furia-2026-12-13/cs2-navi-furia-2026-12-13`).
The documentation only states the one-segment form ("Every market and event has a unique **slug**
that appears in the Polymarket URL", https://docs.polymarket.com/concepts/markets-events.md); the
two-segment form and the `/market/` redirect are observed behaviour.

Transaction link: `https://polygonscan.com/tx/<transaction_hash>` is the pattern the vendor docs
use for addresses (`https://polygonscan.com/address/<address>`); the transaction page itself could
not be fetched (403 challenge, section 1.1), so the pattern is **unverified** from here.

### 7.5 End date and resolution status

| Question | Field | Seen today |
|---|---|---|
| When is the market scheduled to end? | Gamma `endDate` (ISO 8601 with `Z`), `endDateIso` (date) | `"2027-01-28T04:59:00Z"` on market 3215012. It is a schedule, not the resolution time: market 7694200 had `endDate` `2026-12-12T22:00:00Z` and `closedTime` `2026-12-13 04:20:33.862409+00` |
| Is it still trading? | Gamma `closed`, `acceptingOrders`; `/v2/tokens` `closed` | open: `false`, `true`; closed: `true`, `false` |
| Has it resolved, and how? | `/v2/tokens` `resolved`, `final_price`; Gamma `outcomePrices` | `true`, `1.0` / `0.0`; `"[\"1\", \"0\"]"` |
| Resolution process state | v1: Gamma `umaResolutionStatus`; v2: Gamma `resolutionStatus`; both: `GET /v2/resolutions?condition=<ids>` | `"resolved"`; `"active"`, `"resolved"`; statuses `active`, `posed`, `resolved` |

`GET https://data-api.polymarket.com/v2/resolutions?condition=<up to 20 ids>` returns one object
per condition (`dataapi_resolutions_by_condition.json`, `cache-control: public, max-age=5`). A
resolved one carries `"payouts": [1000000, 0]` (parts per million per outcome index),
`"resolved_at": "2026-12-05T22:20:12Z"` and `"resolved_block"`; a resolved V2 row also carries
`reporter` (`"CHAINLINK"` seen) and `market_type` (`dataapi_resolutions_v2_resolved_live.json`, a
live answer captured after the recon). Beware `last_update_timestamp`: it
is an ISO string on some rows (`"2026-12-12T14:18:34Z"`) and a string of epoch seconds on others
(`"1764011193"`). Gamma has its own oddity: `umaEndDate` `"2026-12-05 22:19:46.856426+00:00:00"`
is not a valid offset; do not parse it, use `closedTime`.

### 7.6 Negative-risk markets

A negative-risk event is a set of binary markets of which exactly one resolves YES ("who wins",
"which rate decision"). Each market still has its own `condition_id`, its own YES and NO token and
its own order book, so the cluster key works unchanged. What differs:

| Aspect | CTF negative risk | V2 negative risk |
|---|---|---|
| Example | event `fed-decision-in-january-20260729233815502`, 5 markets (Gamma ids 3215010 to 3215014) | event `arg-ros-riv-2026-12-12-exact-score`, 37 markets |
| Marker | Gamma `negRisk: true`; `/v2/tokens` `neg_risk: true`, `module: "v1_ctf"` | Gamma `negRisk: true`, `version: "v2"`; `/v2/tokens` `module: "neg_risk"`; token id top byte `0x02` |
| Event id | `negRiskMarketID` `0x2f5b0959...81517600` (32 bytes, last byte `00`) | Gamma `negRiskMarketID` is `null`. The siblings share the top 232 bits of the condition id |
| Question index | last byte of `questionID` (`...7600` to `...7604`); `/v2/tokens` `question_index` | bits 8 to 23 of the token id; `/v2/tokens` `question_index` |
| Condition ids of the siblings | unrelated 32-byte hashes | `0x02 | 16-byte base | 2-byte arity (0x0025 = 37) | zeros | 2-byte question index | 00` |
| Fills are emitted by | Neg Risk CTF Exchange `0xe2222d27...0F59` | ExchangeV3 `0xe3333700...00Aa` |
| Fixtures | `gamma_event_negrisk_by_slug.json`, `gamma_market_negrisk_v1_by_id.json`, `rpc_receipt_negrisk_exchange_three_fills.json`, `clob_neg_risk_true.json` | `gamma_markets_keyset_v2_negrisk.json`, `dataapi_tokens_by_condition_v2_negrisk_family.json`, `dataapi_trades_condition_v2_negrisk_6.json`, `rpc_receipt_exchange_v3_negrisk_sell.json` |

How the tokens of the siblings relate (docs, https://docs.polymarket.com/concepts/negative-risk.md):
"A **No share** in any market can be converted into **1 Yes share in every other market**". Such a
conversion is an activity row of type `CONVERSION` (no token id, section 4.3), not a trade. For the
tracker this means: buying NO in one market of the event is economically a bet on all the other
outcomes, and a wallet can end up holding YES of market B without any BUY row on B. The cluster
rule of section 6.6 ignores both effects; say so in the alert when `neg_risk` is true.

"Augmented" negative-risk events (Gamma event field `negRiskAugmented: true`, seen on the V2
example) contain placeholder outcomes that can be renamed later; the docs advise "Only trade on
**named outcomes**".
## 8. On-chain ground truth (Polygon, chain id 137)

Every fill on Polymarket today is settled by a transaction on Polygon PoS, and the Data API is an
index of those transactions (its `timestamp` is the block timestamp, its order is log order). The
chain is therefore the reference for size, price, wallet and time.

### 8.1 A keyless JSON-RPC endpoint that works

`POST https://polygon-bor-rpc.publicnode.com/` with `Content-Type: application/json` and the usual
`User-Agent`. No key, no cookie. `eth_chainId` returns `0x89`. The response header
`x-pn-authorization: none` confirms anonymous access. It is a third-party public service, not run
by Polymarket.

| Method | Result today | Evidence |
|---|---|---|
| `eth_chainId`, `eth_blockNumber` | work | seq 220, 221 |
| `eth_getBlockByNumber` with `"latest"` | works; the block timestamp was 1 second behind the response `Date` | `rpc_batch_getcode_ethcall_block.json` |
| `eth_getBlockByNumber` with `"finalized"` | works; **2 blocks behind the head** both times (98,956,273 vs 98,956,275; 98,956,949 vs 98,956,951) | `rpc_batch_finalized_safe_future_range.json`, `rpc_batch_getlogs_to_finalized.json` |
| `eth_getBlockByNumber` with `"safe"` | JSON-RPC error `-32000` `safe block not found` | `rpc_batch_finalized_safe_future_range.json` |
| `eth_getTransactionReceipt` | works, 8 to 24 KB per Polymarket match, 0.10 to 0.16 s | six `rpc_receipt_*.json` |
| `eth_getLogs` | works with an address list, a topic OR-list of 50 values, numeric or `"finalized"`/`"latest"` bounds | section 8.2 |
| `eth_getCode`, `eth_call` | work | `rpc_batch_getcode_ethcall_block.json` |
| JSON-RPC batch (array body) | works; batches of 4, 6 and 8 calls tested. Responses came back in request order, each with its `id` | same files |
| `Accept-Encoding: gzip` | honoured: 71,853 bytes -> 7,493 | seq 278 |

Block time today: 1.5 seconds on average (2,829 blocks in 4,243 seconds).

Other endpoints tried: `https://polygon-rpc.com/` now requires an API key (401, section 1.1). No
other RPC host was contacted.

### 8.2 `eth_getLogs`: the exact request, and its limits

All `OrderFilled` events of one wallet over a block range, on the three exchanges at once (the
request of fixture `rpc_getlogs_orderfilled_one_wallet_100_blocks.json`):

```json
{"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [{
  "fromBlock": "0x5e5eb5e",
  "toBlock": "0x5e5ebc2",
  "address": ["0xe111180000d2663c0091e4f400237545b87b996b",
              "0xe2222d279d744050d28e00520010520000310f59",
              "0xe3333700ca9d93003f00f0f71f8515005f6c00aa"],
  "topics": ["0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee",
             null,
             "0x0000000000000000000000002005d16a84ceefa912d4e380cd32e7ff827875ea"]}]}
```

`topics[2]` filters on the indexed `maker`, which is the wallet that owns the filled order (section
8.4), so this returns the wallet's fills whether its order was the resting one or the taker. For
many wallets put an array there: `"topics": [topic0, null, ["0x000...wallet1", "0x000...wallet2", ...]]`.
Each wallet is its 20-byte address left-padded with zeros to 32 bytes, lower case.

| Limit or behaviour | Observed | Evidence |
|---|---|---|
| Block span | `toBlock - fromBlock` of 10,000 accepted; 100,000 rejected with JSON-RPC error `-32701` `exceed maximum block range: 10000`. The HTTP status is 200 either way: **always check for an `error` member** | seq 230; `rpc_getlogs_err_block_range.json` |
| 50 wallets OR-ed in one topic, 1,001 blocks (25 minutes) | 1,263 logs, 1,374,533 bytes, 1.49 seconds | seq 232 |
| One block, no wallet filter | 66 `OrderFilled` logs, 71,853 bytes (about 1,090 bytes per log) | `rpc_getlogs_orderfilled_one_block.json` |
| `toBlock: "finalized"` | accepted, same result as `"latest"` when nothing happened in the last 2 blocks | `rpc_batch_getlogs_to_finalized.json` |
| `fromBlock` or a numeric `toBlock` beyond the chain head | JSON-RPC error `-32000` `invalid block range params` | `rpc_batch_finalized_safe_future_range.json`; seq 234 |
| Result size cap, request rate cap | none hit; none advertised in headers. 27 requests in the whole session, never faster than about one per second. **Limits unknown** | section 16 |
| Each log carries `blockTimestamp` (hex seconds) next to `blockNumber`, `transactionHash`, `transactionIndex`, `logIndex`, `removed` | yes, in `eth_getLogs` results and inside receipts. This is a node extension: another RPC provider may omit it, then read the block header | all RPC fixtures |

### 8.3 Contracts, checked today

Addresses as published at https://docs.polymarket.com/resources/contracts.md ("deployed on Polygon
mainnet with chain ID `137`"), and what was seen on chain:

| Contract | Address | Seen on chain today |
|---|---|---|
| CTF Exchange | `0xE111180000d2663C0091e4f400237545B87B996B` | emits `OrderFilled`; 912 of the 1,263 logs in the 25-minute sample; `tx.to` of two receipt fixtures; has code (21,037 bytes) |
| Neg Risk CTF Exchange | `0xe2222d279d744050d28e00520010520000310F59` | `tx.to` and emitter in `rpc_receipt_negrisk_exchange_three_fills.json` |
| ExchangeV3 (Protocol V2) | `0xe3333700cA9d93003F00f0F71f8515005F6c00Aa` | 351 of the 1,263 logs; three receipt fixtures (binary, negative-risk and combo positions) |
| Conditional Tokens (ERC-1155 for CTF markets) | `0x4D97DCd97eC945f40cF65F87097ACe5EA0476045` | emits `TransferSingle` / `TransferBatch` inside CTF receipts |
| PositionManager (ERC-1155 for V2 markets) | `0x006F54F7f9A22e0000CC2AB60031000000ae9fEF` | emits `TransferSingle` inside ExchangeV3 receipts |
| pUSD (collateral, 6 decimals) | `0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB` | `decimals()` = 6, `symbol()` = `pUSD`, `name()` = `Polymarket USD` via `eth_call`; emits the cash `Transfer`s |
| Neg Risk Adapter | `0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296` | emits one log inside the negative-risk receipt |
| Fee receiver (not in the docs table) | `0x115f48dc2a731aa16251c6d6e1befc42f92accc9` | `receiver` of every `FeeCharged` event decoded |

Also published and not needed for fills: Router `0x12121212006e4CD160D18e3f00711DA5c3372600`,
BinaryModule `0x1000008dD9001B968442c1000017eaE6E0dA00Ba`, NegRiskModule
`0x200000900045e3B6259600682756002200028933`, CombinatorialModule
`0x30000034706C7d8e12009DAB006Be20000c031A8`, AutoRedeemer
`0xa1200000d0002264C9a1698e001292D00E1b00af`, OracleAggregator
`0x0A0a0A0A8B00C51b7D810501b03F230028C04a87`, Deposit Wallet Factory
`0x00000000000Fb5C9ADea0298D729A0CB3823Cc07`, Polymarket Proxy Factory
`0xaB45c5A4B0c941a2F231C04C3f49182e1A254052`, Gnosis Safe Factory
`0xaacfeea03eb1561c4e67d661e40682bd20e3541b`.

The pre-2026 exchange addresses known from older integrations
(`0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E`, `0xC5d563A36AE78145C45a50134d48A1215220f80a`; these
two come from prior knowledge, not from today's docs) emitted **no log of any kind** in the last
9,400 blocks (about 3.9 hours; seq 235). Do not watch them.

### 8.4 Events and decode rules

The three exchanges emit the same three events. Topic hashes were computed with an independent
Keccak-256 implementation and compared with the logs:

| Event | Signature | `topics[0]` |
|---|---|---|
| `OrderFilled` | `OrderFilled(bytes32,address,address,uint8,uint256,uint256,uint256,uint256,bytes32,bytes32)` | `0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee` |
| `OrdersMatched` | `OrdersMatched(bytes32,address,uint8,uint256,uint256,uint256)` | `0x174b3811690657c217184f89418266767c87e4805d09680c39fc9c031c0cab7c` |
| `FeeCharged` | `FeeCharged(address,uint256)` | `0x55bb3cade9d43b798a4fe5ffdd05024b2d7870df53920673bfc7e68047cd0ab1` |

ExchangeV3 (`0xe3333700ca9d93003f00f0f71f8515005f6c00aa`) also emits an event this table does not
list: `topics[0]` `0x487a6267199416c0bbe78f0070d5c682db17b3e67707eb5c8f60c449fc82e336` (log 67 of
`rpc_receipt_exchange_v3_combo_sell.json`; its signature is not known). It is not `OrderFilled`, and
the decoder ignores it.

`OrderFilled`, one per order that was filled in the match:

| Part | Content | Use |
|---|---|---|
| `topics[1]` | `orderHash` | identifies the order; the same order can be filled again in later transactions |
| `topics[2]` | `maker`, an address in the low 20 bytes | **the wallet that owns this order**. Equals the Data API `proxy_wallet` and the leaderboard `user_id` |
| `topics[3]` | `taker` | equals the emitting exchange's own address when this is the **taker order** of the match; otherwise the wallet of the taker order |
| data word 0 | `side` | `0` = BUY, `1` = SELL, from the order owner's point of view |
| data word 1 | `tokenId` | the outcome token (CTF token id or V2 position id), the Data API `token_id` in decimal |
| data word 2 | `makerAmountFilled` | what the order owner **gave** |
| data word 3 | `takerAmountFilled` | what the order owner **received** |
| data word 4 | `fee` | in pUSD base units, charged to the order owner |
| data word 5 | `builder` | nonzero when the order came through a third-party front end |
| data word 6 | `metadata` | zero in every log seen |

All seven data words are 32-byte big-endian integers; pUSD and outcome shares both have **6
decimals**.

```
if side == 0 (BUY):   usdc = makerAmountFilled / 10^6     shares = takerAmountFilled / 10^6
if side == 1 (SELL):  shares = makerAmountFilled / 10^6   usdc = takerAmountFilled / 10^6
price = usdc / shares                  # the Data API rounds this to 10 decimals
fee_usdc = fee / 10^6
cash = usdc + fee_usdc if BUY else usdc - fee_usdc       # the Data API "usdc_size"
is_taker_order = (taker == log.address)
```

Keep the amounts as integers (or `Decimal`); never as floats.

`OrdersMatched` (one per transaction, emitted last): `topics[1]` = taker order hash, `topics[2]` =
the taker order's owner; data = `side`, `tokenId`, `makerAmountFilled`, `takerAmountFilled` of the
taker order as a whole. `FeeCharged`: `topics[1]` = receiver; data = amount.

Shape of a match (transaction), from the fixtures:

* `tx.to` is the exchange. `tx.from` is an **operator account** of Polymarket, a different one in
  each of the six receipts. The trader is never the sender. Never filter by sender.
* One `OrderFilled` per maker order (their `taker` field is the taker's wallet), then the taker
  order's own `OrderFilled` (its `taker` field is the exchange), then `OrdersMatched`. In one block
  25 of 25 matches had exactly one taker order and 1 to 4 maker orders.
* Maker and taker can both be buyers: when a BUY of YES at 0.55 meets a BUY of NO at 0.45 the
  exchange mints a new YES+NO pair from the 1.00 dollar (primary example below). They can both be
  sellers (the pair is merged), or one buys and one sells (shares change hands). The
  negative-risk fixture has a mint and a transfer in the same match.
* Other logs in a receipt are bookkeeping: ERC-20 `Transfer`s of pUSD and of a second token
  `0x2791bca1f2de4661ed88a30c99a7a9449aa84174` (bridged USDC, by prior knowledge), ERC-1155
  `TransferSingle` / `TransferBatch`, split and merge events, and Polygon's own fee log at address
  `0x0000000000000000000000000000000000001010`. The three events above are sufficient.
* Over the 1,321 distinct fills decoded today the fee is nonzero on every taker order (516 of 516)
  and zero on maker orders, with one exception in 805: a maker order with a nonzero `builder` paid
  0.00174 pUSD on a 3.4888 pUSD sale (`rpc_getlogs_orderfilled_one_block.json`, log index 84). Read
  `fee` from every fill instead of assuming.

### 8.5 End-to-end demonstration: one Data API row against its receipt

Row 13 of `dataapi_activity_rank4_active_100.json` (also row 1 of
`dataapi_trades_rank4_default_taker_only_40.json`):

```json
{"proxy_wallet": "0x2005d16a84ceefa912d4e380cd32e7ff827875ea", "timestamp": 1797136696,
 "condition_id": "0x01682c29d8f9ee1cb99542969d6cda44e04f6fb24852a6792432c8c5357db1d0",
 "type": "TRADE", "size": 606.836364, "usdc_size": 341.2696,
 "transaction_hash": "0x9dd8a0f48792587ceb118a54adb2813279d5a9d2b5ff0c6b5405f3b7f696a9a9",
 "price": 0.5499999997,
 "token_id": "59933447497687480014416423478153118566823443868673117217929761756943127866953",
 "side": "BUY", "outcome_index": 0, ...}
```

`eth_getTransactionReceipt` for that hash (`rpc_receipt_ctf_exchange_taker_fill.json`): status
`0x1`, block `0x5e5eb88` = 98,954,120, `to` = CTF Exchange, 20 logs. Log index `0x201` = 513:

| Log 513 | Raw | Decoded | Data API row |
|---|---|---|---|
| `address` | `0xe111180000d2663c0091e4f400237545b87b996b` | CTF Exchange | |
| `topics[2]` maker | `0x000...2005d16a84ceefa912d4e380cd32e7ff827875ea` | the wallet | `proxy_wallet` |
| `topics[3]` taker | `0x000...e111180000d2663c0091e4f400237545b87b996b` | the exchange: this is the taker order | row is in the default `/v2/trades` feed |
| word 0 side | `0` | BUY | `side` `BUY` |
| word 1 tokenId | `0x84812110e73ac428d1eefb9e4f5738851bb445ce282504f174b1f14b04d6ee49` | `59933447...27866953` | `token_id` |
| word 2 makerAmountFilled | `0x13e4c600` | 333,760,000 = 333.76 pUSD paid | |
| word 3 takerAmountFilled | `0x242b968c` | 606,836,364 = 606.836364 shares | `size` 606.836364 |
| price | | 333.76 / 606.836364 = 0.54999999967 | `price` 0.5499999997 |
| word 4 fee | `0x729660` | 7,509,600 = 7.5096 pUSD | |
| cash | | 333.76 + 7.5096 = 341.2696 | `usdc_size` 341.2696 |
| `blockTimestamp` | `0x6b1e2138` | 1797136696 = 2026-12-13 04:38:16 UTC | `timestamp` 1797136696 |

Every number agrees. The other `OrderFilled` of the transaction (log 509) is the resting order of
another wallet: BUY of the complementary token, 273.076364 pUSD for 606.836364 shares, price
0.4500000003, fee 0. The two buyers paid 333.76 + 273.076364 = 606.836364 dollars for 606.836364
new pairs. The whole decode is the golden file
`expected/rpc_receipt_ctf_exchange_taker_fill.decoded.json`.

More of the same, each with a golden file:

| Case | Fixture | Golden file | What it adds |
|---|---|---|---|
| Wallet as maker | `rpc_receipt_ctf_exchange_maker_fill.json` | `expected/rpc_receipt_ctf_exchange_maker_fill.decoded.json` | no fee for the maker; the taker's fee is 0.04999 on 11.11111 shares at 0.9 |
| ExchangeV3, V2 binary | `rpc_receipt_exchange_v3_taker_fill.json` | `expected/rpc_receipt_exchange_v3_taker_fill.decoded.json` | same decode with V2 position ids |
| Neg Risk CTF Exchange, three fills | `rpc_receipt_negrisk_exchange_three_fills.json` | `expected/rpc_receipt_negrisk_exchange_three_fills.decoded.json` | SELL (`side` 1) and BUY in one match |
| ExchangeV3, combo | `rpc_receipt_exchange_v3_combo_sell.json` | `expected/rpc_receipt_exchange_v3_combo_sell.decoded.json` | SELL taker: fee comes out of the proceeds |
| ExchangeV3, V2 negative risk | `rpc_receipt_exchange_v3_negrisk_sell.json` | `expected/rpc_receipt_exchange_v3_negrisk_sell.decoded.json` | token id top byte `0x02` |
| A range instead of one receipt | `rpc_getlogs_orderfilled_one_wallet_100_blocks.json` | `expected/rpc_getlogs_orderfilled_one_wallet_100_blocks.decoded.json` | all 22 logs of the rank 4 wallet in 101 blocks; each equals one row of the activity fixture and no row is left over |

**Fee arithmetic.** Docs (https://docs.polymarket.com/trading/fees.md):
`fee = C x feeRate x p x (1 - p)` with C the shares and p the price; "Fees are rounded to 5 decimal
places." Observed: 606.836364 x 0.05 x 0.55 x 0.45 = 7.5096 (exact); 11.11111 x 0.05 x 0.9 x 0.1 =
0.0499999995, charged **0.04999**; 4.84 x 0.05 x 0.52 x 0.48 = 0.0604032, charged 0.0604;
5 x 0.01 x 0.24 x 0.76 = 0.00912. So the fee is cut off (floored) at 5 decimals, not rounded. The
`feeRate` is the market's `feeSchedule.rate` on Gamma (0.05 for the sports markets, 0.01 for the
Fed market). The combo fill does not fit the single-market formula (1.49384 charged on 121.73
shares at 0.93847); the combo fee rule was not worked out.

### 8.6 What the chain does not tell

* No labels: a log has a token id, nothing else. Market, outcome index and slugs come from
  `/v2/tokens` (section 7.3).
* Only order-book fills are `OrderFilled`. Splits, merges, redemptions and negative-risk
  conversions change a wallet's position through other events (Data API types `SPLIT`, `MERGE`,
  `REDEEM`, `CONVERSION`); plain ERC-1155 transfers between wallets are possible too. None of them
  is a "buy".
* The signer behind a wallet. `maker` is the trading wallet, a contract.

### 8.7 Wallet types (why `user_id` is not an EOA)

`eth_getCode` on leaderboard wallets (`rpc_batch_getcode_ethcall_block.json`, seq 234):

| Runtime code | Type | Seen for |
|---|---|---|
| 45 bytes `0x363d3d373d3d3d363d7344e999d5c2f66ef0861317f9a4805ac2e90aeb4f5af43d82803e903d91602b57fd5bf3` | EIP-1167 minimal proxy of the Polymarket proxy-wallet implementation `0x44e999d5c2f66ef0861317f9a4805ac2e90aeb4f` | all-time ranks 1, 2 and 4 |
| 124 bytes starting `0x608060405260008054600160a01b0316813563530ca43760e11b14` | Safe proxy | all-time rank 30 |
| 146 bytes starting `0x363d3d373d3d363d602036600436635c60da1b` and ending with the Deposit Wallet Factory address and a second, per-wallet address | Deposit Wallet (docs: "All Polymarket account wallets deployed on or after May 4, 2026 use it.") | three recently created wallets |
| empty (`0x`) | plain account | the operator `0x82e370e8eb477d3c34c55d120068ff541c36dcf5` that sent the primary transaction |

No API field states the wallet type or the owner; the leaderboard, the feeds and the chain all
identify a trader by this contract address, and that is the only identity the tracker needs. What
the second address inside the Deposit Wallet code means was not verified.

### 8.8 Explorer links

`https://polygonscan.com/tx/<transaction_hash>` and `https://polygonscan.com/address/<address>`.
The address form is what the vendor docs link to. Neither could be fetched from the recon
environment (403 Cloudflare challenge for a non-browser client), so the transaction form is the
conventional pattern, unverified today. It is fine as a link for a human; never fetch it from code.
## 9. CLOB prices and books: `https://clob.polymarket.com`

Read-only price routes need no authentication. Every route takes the **token id** (not the
condition id): prices belong to one outcome token. All were answered with `cf-cache-status: DYNAMIC`
and no `cache-control` header (live values), except `/neg-risk`.

| Request | Response body (verbatim) | Meaning | Fixture |
|---|---|---|---|
| `GET /price?token_id=<id>&side=BUY` | `{"price":"0.096"}` | **best bid** (the highest resting BUY) | `clob_price_side_buy.json` |
| `GET /price?token_id=<id>&side=SELL` | `{"price":"0.097"}` | **best ask** | `clob_price_side_sell.json` |
| `GET /midpoint?token_id=<id>` | `{"mid":"0.0965"}` | (bid + ask) / 2 | `clob_midpoint.json` |
| `GET /spread?token_id=<id>` | `{"spread":"0.001"}` | ask - bid | `clob_spread.json` |
| `GET /last-trade-price?token_id=<id>` | `{"price":"0.095","side":"BUY"}` | last trade **of that token** | `clob_last_trade_price_yes.json`, `clob_last_trade_price_no.json` (`0.906`) |
| `GET /book?token_id=<id>` | object, below | full depth | `clob_book_binary_yes.json` |
| `GET /tick-size?token_id=<id>` | `{"minimum_tick_size":0.001}` | a number, not a string | `clob_tick_size.json` |
| `GET /neg-risk?token_id=<id>` | `{"neg_risk":false}` or `{"neg_risk":true}` | cached for a day (`cache-control: public, max-age=86400`, `cf-cache-status: HIT`) | `clob_neg_risk_false.json`, `clob_neg_risk_true.json` |
| `GET /markets-by-token/<id>` | `{"condition_id":"0x2745...","primary_token_id":"1067...","secondary_token_id":"1983..."}` | token -> market. Here the **primary token is the NO token**; do not read YES/NO from this | `clob_markets_by_token.json` |
| `GET /clob-markets/<condition_id>` | compact object: `t` = `[{"t": token, "o": outcome label}, ...]`, `mts` tick size, `mos` minimum order size, `fd` = `{"r":0.01,"e":1,"to":true}` fee schedule, `v` = `"v1"` | market -> tokens with labels, in outcome order | `clob_clob_markets_by_condition.json` |
| `GET /time` | `1797137067` (`text/plain`) | server clock, epoch seconds | `clob_time.txt` |

Batch forms are `POST` with a JSON array body and `Content-Type: application/json`:

| Request | Body | Response | Fixture |
|---|---|---|---|
| `POST /midpoints` | `[{"token_id":"<id>"}, ...]` | `{"<id>":"0.0965", ...}` | `clob_midpoints_post.json` |
| `POST /prices` | `[{"token_id":"<id>","side":"BUY"},{"token_id":"<id>","side":"SELL"}, ...]` | `{"<id>":{"BUY":"0.096","SELL":"0.097"}, ...}` | `clob_prices_post.json` |
| `POST /spreads` | `[{"token_id":"<id>"}, ...]` | `{"<id>":"0.001", ...}` | `clob_spreads_post.json` |
| `POST /last-trades-prices` | `[{"token_id":"<id>"}, ...]` | `[{"price":"0.906","side":"BUY","token_id":"<id>"}, ...]` | `clob_last_trades_prices_post.json` |
| `POST /books` | `[{"token_id":"<id>"}, ...]` | array of book objects, **not in request order** (match on `asset_id`) | `clob_books_post_4_tokens.json` |

The batch routes worked for CTF tokens and V2 position ids in the same call (four tokens tested).

Errors: an unknown token is `404` `{"error":"No orderbook exists for the requested token id"}`
(`clob_price_unknown_token_404.json`); the batch routes called with `GET` are `400`
`{"error":"Invalid payload"}` (`clob_midpoints_get_400.json`). A closed market's token gives the
same 404 on `/book`, with the same body: observed live on 2026-12-13 at 09:57:08 UTC for the "Up"
token of a native V2 market that closed at 09:50 and resolved at 09:50:23
(`clob_book_closed_v2_404_live.json`, captured after the recon and so not in `exchanges.json`; the
market is in `gamma_markets_keyset_recurring_live.json`, its resolution in
`dataapi_resolutions_v2_resolved_live.json`). Treat it as "no live price".

Book object (`clob_book_binary_yes.json`):

```json
{"market": "0x2745c38ff0617cb345c1d2df19b4f74ea777508e07411e88eeb6ab3affcda2a2",
 "asset_id": "19830138103155427354579425893303398904208550475895360582465715721785944321950",
 "timestamp": "1797137067881",
 "hash": "b62080fc0a8f92d28b9669fab111fa72aa09823a",
 "bids": [{"price": "0.001", "size": "180943.43"}, ..., {"price": "0.095", "size": "9710.74"}, {"price": "0.096", "size": "492.11"}],
 "asks": [{"price": "0.999", "size": "143323.13"}, ..., {"price": "0.098", "size": "200"}, {"price": "0.097", "size": "489"}],
 "min_order_size": "5", "tick_size": "0.001", "neg_risk": false, "last_trade_price": "0.905"}
```

| Trap | Detail |
|---|---|
| Level order | `bids` ascend and `asks` descend, so the **best level is the last element** of each array. Do not take `[0]` |
| Types | prices and sizes are strings; `timestamp` is a string of epoch **milliseconds** |
| `last_trade_price` inside a book | not the token's last trade. In all three markets sampled it equals 1 minus the last trade price of the outcome-0 token (`0.905` on the YES book whose own last trade is `0.095`; `0.760` vs `0.24`; `0.600` vs `0.4`). Use `/last-trade-price` |
| V2 books | carry an extra `"version": "v2"` |
| `hash` | The same field in WebSocket book messages is announced to become `""` on 2026-12-29 (section 14). Do not build on the REST one either |
| Naming | `side=BUY` on `/price` returns the bid, the price at which one can **sell** immediately. For "what would it cost to follow this whale now" use `side=SELL` (the ask) or the midpoint |

For an alert, one `POST /prices` (or `/midpoints`) with the token ids of the cluster is enough.
Gamma's `bestBid`, `bestAsk` and `lastTradePrice` are the same quantities but up to 5 minutes old.

## 10. Identifiers, numbers and timestamps

### 10.1 Identifier formats

| Identifier | Format | Example | Where |
|---|---|---|---|
| Wallet | `0x` + 40 hex, lower case in responses | `0x2005d16a84ceefa912d4e380cd32e7ff827875ea` | leaderboard `user_id`, rows `proxy_wallet`, `OrderFilled` maker |
| Transaction hash | `0x` + 64 hex | `0x9dd8a0f48792587ceb118a54adb2813279d5a9d2b5ff0c6b5405f3b7f696a9a9` | rows `transaction_hash` |
| Token id | decimal string of a 256-bit integer, 75 to 78 digits in today's data. Never a JSON number. Parse with arbitrary-precision integers | `59933447497687480014416423478153118566823443868673117217929761756943127866953` | rows `token_id`, Gamma `clobTokenIds` / `positionIds`, CLOB `asset_id`, log `tokenId` (as hex) |
| Condition id, CTF | `0x` + 64 hex, a hash | `0xf6e7c89ec4b5d3c887ed9b70dfbcac9392e287367783ce475d32e8c16ed9f61c` | rows `condition_id`, Gamma `conditionId`, CLOB `market` |
| Condition id, V2 | 31 bytes, served right-padded to `0x` + 64 hex: the token id with its low byte cleared | `0x0114402d1f2c8cf2e5416d08b90412687d000000000000000000000000000000` | same fields |
| Condition id on combo rows | `0x` + **62** hex (the 31 bytes without padding) | `0x03d6700d27ec42e609a664878e56421ca70000000000000000000000000000` | combo rows only. Keep the width as served; `condition=` accepts it |
| Gamma market id, event id | decimal integers (strings in Gamma, numbers in `/v2/tokens`) | `"701503"`, `770451` | Gamma `id`; `/v2/tokens` `event_id`; `event_id=` filters |
| Market slug, event slug | lower-case text with hyphens | `cs2-navi-furia-2026-12-13` | rows `slug` (market) and `event_slug` |
| Negative-risk market id (CTF) | `0x` + 64 hex ending in `00`; a question id is the same value with the question index in the last byte | `0x2f5b0959...81517600`, `...7602` | Gamma `negRiskMarketID`, `questionID` |

### 10.2 Layout of a V2 position id (token id)

Documented at https://docs.polymarket.com/resources/onchain-position-data.md and confirmed on
today's ids (74 tokens of one negative-risk event, 995 labelled trade rows):

| Bits | Width | Field | In token `0x02e4a824611feb0f7eb307c450050bbc5b002500000000000000000000000100` |
|---|---|---|---|
| 248 to 255 | 8 | module: 1 binary, 2 negative risk, 3 combinatorial | `0x02` |
| 120 to 247 | 128 | base hash | `e4a824611feb0f7eb307c450050bbc5b` |
| 104 to 119 | 16 | arity (number of questions of a negative-risk event) | `0x0025` = 37 |
| 40 to 103 | 64 | reserved, zero | |
| 24 to 39 | 16 | resolution chain (zero in all ids seen) | |
| 8 to 23 | 16 | condition (question) index | `0x0001` |
| 0 to 7 | 8 | outcome index | `0x00` or `0x01` |

```
module          = t >> 248
outcome_index   = t & 0xFF
structural_condition_id = "0x%064x" % (t & ~0xFF)      # equals the API condition_id for native V2 markets
question_index  = (t >> 8) & 0xFFFF
arity           = (t >> 104) & 0xFFFF
```

### 10.3 Numbers

| Where | Type | Decimals |
|---|---|---|
| Data API amounts (`size`, `price`, `usdc_size`, `pnl`, `volume`) | JSON numbers | `size` and `usdc_size` up to 6, `price` up to 10, `pnl` 6 |
| Gamma | mixed: `volume`, `liquidity` are strings; `bestBid`, `lastTradePrice`, `volumeNum` are numbers; `outcomePrices` is a string holding a JSON array of strings | |
| CLOB | strings, except `minimum_tick_size` | |
| Chain | integers in base units, 6 decimals for pUSD and for shares | exact |

### 10.4 Timestamps and time zones

Everything is UTC. There is no local-time field anywhere.

| Source | Field | Format | Example |
|---|---|---|---|
| Data API rows | `timestamp` | integer epoch seconds (block time) | `1797136696` |
| Data API `/v2/user-stats` | `all_time_pnl.timestamp`, `join_date` | integer epoch seconds | `1797138053` |
| Data API `/v2/status` | `computed_at` | ISO 8601, `Z` | `"2026-12-13T04:57:53Z"` |
| Data API `/v2/resolutions` | `resolved_at`, `uma.requested_at`; `last_update_timestamp` | ISO 8601 `Z`; the last one is **either** ISO **or** a string of epoch seconds | `"2026-12-05T22:20:12Z"`, `"1764011193"` |
| Query parameters `start`, `end` | | integer epoch seconds, inclusive | `start=1797136741` |
| Gamma | `endDate`, `startDate`, `createdAt`, `updatedAt` | ISO 8601 `Z`, with or without fractional seconds | `"2027-01-01T05:00:00Z"`, `"2025-11-24T19:07:19.763Z"` |
| Gamma | `endDateIso`, `startDateIso` | date | `"2027-01-01"` |
| Gamma | `closedTime`, `gameStartTime` | `YYYY-MM-DD HH:MM:SS[.ffffff]+00` (space, short offset) | `"2026-12-05 22:19:46.856426+00"` |
| Gamma | `umaEndDate` | malformed offset, do not parse | `"2026-12-05 22:19:46.856426+00:00:00"` |
| CLOB | book `timestamp` | string of epoch milliseconds | `"1797137067881"` |
| CLOB | `/time` | plain-text epoch seconds | `1797137067` |
| Chain | `blockTimestamp` in logs, `timestamp` in blocks | hex epoch seconds | `0x6b1e2138` |
| HTTP | `Date` header | RFC 7231, GMT | `Sun, 13 Dec 2026 04:41:07 GMT` |

Market titles and slugs often contain US Eastern clock times ("11:35PM-11:40PM ET",
`btc-updown-5m-1797136500`); those are labels, not data. The number at the end of the short-term
crypto slugs is an epoch second.

A row is served after its block is made: in the 26 Data API answers of `exchanges.json` that carry
rows with a `timestamp` and a `Date` header (575 rows), the newest row was 2 s or more older than
the `Date`. The client reads a row whose `timestamp` is more than 300 s after the `Date` of the
answer that served it (for a poll of several pages, the last readable `Date` of its pages) as
unreadable (`bad_timestamp`, `FUTURE_SLACK_SECONDS`); before, a row of year 9999 was read, and the
whale bot raised at every later run (S13). An answer without a readable `Date` (never seen) leaves
block times unbounded in the client unless the caller gives it a clock (`newest_trade` takes one);
WHALE TRACKER then reads a polled row, and the newest row of an activity probe, dated more than
an hour and 300 s after this machine's clock as unreadable (`bad_timestamp`). The client reads a
`Date` only in the IMF-fixdate form shown above, as all 319 answers of the recon log carried it,
and treats any other value as absent. An unreadable row keeps its `timestamp` only when that is a
block time (an integer above 0 that is a date); WHALE TRACKER records a row served with a
timestamp of 0 or below like any other undated row.
## 11. Caching, conditional requests, compression, rate limits, bot defences

### 11.1 Caching and conditional requests

| Host and route | `cache-control` | CDN behaviour seen | `ETag` / `Last-Modified` |
|---|---|---|---|
| Data API `/v2/activity` | `public, max-age=15` | CloudFront: 77 misses and 5 hits (`age` 3 to 8) in 82 successful requests | none |
| Data API `/v2/trades` | `public, max-age=300` | 24 misses and 6 hits (`age` 6 to 291) | none |
| Data API `/v2/resolutions` | `public, max-age=5` | 1 miss | none |
| Data API `/v2/leaderboard`, `/v2/user-stats`, `/v2/tokens`, `/v2/status`, `/v2/openapi.json` | absent | always a miss (44, 18, 5, 2 and 1 requests) | none |
| Data API error responses (400, 404) | absent | `x-cache: Error from cloudfront` | none |
| Gamma, every route | `public, max-age=300` (`/public-profile`: `max-age=120`) | hits with `age` 24 to 213 on `/markets` and `/markets/<id>` | none |
| CLOB price and book routes | absent | `cf-cache-status: DYNAMIC` | none |
| CLOB `/neg-risk` | `public, max-age=86400` | `cf-cache-status: HIT`, `age` 84276 | `last-modified` |
| PublicNode JSON-RPC | absent | `cf-cache-status: DYNAMIC` | none |
| `polymarket.com` pages | `public, max-age=0, must-revalidate` | `cf-cache-status: DYNAMIC` | none |

How to read the cache state on the Data API and on Gamma: `x-cache: Miss from cloudfront` or
`Hit from cloudfront`, plus `age` (seconds) on a hit. On the Data API `cf-cache-status` is always
`DYNAMIC` and says nothing. WHALE TRACKER reads `age` only as 1 to 6 ASCII digits of at most 3600
seconds (the Data API hits above were 3 to 291 seconds old) and ignores any other value (section 6.2).

| Fact | Evidence |
|---|---|
| The same `/v2/activity` URL asked again after 6 seconds was a hit (`age` 6, same bytes); asked again 18 seconds after the first request it was a miss with newer rows | seq 127, 128, 129 |
| The same `/v2/trades` URL asked after 7 and 27 seconds was a hit both times (`age` 6 and 26) | seq 125, 126, 130 |
| The cache is shared between clients: the first request this client ever made for `/v2/trades?limit=1000` was a hit that was already 284 seconds old | seq 55 (and seq 134, 291 seconds) |
| The query string is part of the cache key: changing `limit` by one returned a fresh response every time. Whether parameter order matters was not tested | seq 135 to 140 |
| **No Data API, Gamma or CLOB price response carried an `ETag` or a `Last-Modified` header.** Conditional requests (`If-None-Match`, `If-Modified-Since`) therefore have nothing to work with and were not attempted. Among all 319 responses only the documentation pages and CLOB `/neg-risk` had a validator | header scan of `exchanges.json` |

Consequences for the poller:

* "Nothing new" has to be detected by content. With the loop of section 6.2 that is an empty page
  of 83 bytes.
* The loop's URL contains `start=<hwm - 120>`, so it changes whenever a new fill is stored and is
  otherwise repeated once per round. With a round of 45 seconds the previous copy (15 seconds
  lifetime) has always expired, so every poll is answered from the origin.
* Never poll `/v2/trades` or Gamma for freshness: an unchanged URL is frozen for 5 minutes.

### 11.2 Compression

Bodies are sent uncompressed unless the request asks otherwise. With `Accept-Encoding: gzip`:

| Request | Uncompressed | gzip | Evidence |
|---|---|---|---|
| Data API `/v2/activity`, 100 rows | 90,107 bytes | 10,979 bytes (12%) | seq 277 |
| PublicNode `eth_getLogs`, 66 logs | 71,853 bytes | 7,493 bytes (10%) | seq 278 |

`httpx` asks for gzip by default and decodes it, so the production client gets this without code.
Gamma and CLOB send `vary: Accept-Encoding` but were not tested with gzip. The fixtures are the
uncompressed bodies.

### 11.3 Rate limits: documented and observed

Documented (https://docs.polymarket.com/api-reference/rate-limits.md): "The limits on this page are
IP-based and enforced using Cloudflare's throttling system. When you exceed the limit for any
endpoint, requests are throttled (delayed/queued) rather than immediately rejected. Limits reset on
sliding time windows."

| Host | Route | Documented limit, requests per 10 seconds |
|---|---|---|
| all | general | 15,000 |
| Data API v2 | general (all `/v2` endpoints; this covers `/v2/leaderboard`, `/v2/tokens`, `/v2/user-stats`, `/v2/resolutions`) | 800 |
| Data API v2 | `/v2/activity` | 200 |
| Data API v2 | `/v2/trades` | 300 |
| Data API v2 | `/v2/positions`, `/v2/prices-history` | 200 each |
| Data API v2 | `/v2/status` | 100 |
| Gamma | general | 4,000 |
| Gamma | `/events` | 500 |
| Gamma | `/markets` | 300 |
| Gamma | `/markets` + `/events` listing | 900 |
| CLOB | general | 9,000 |
| CLOB | `/book`, `/price`, `/midpoint` | 1,500 each |
| CLOB | `/books`, `/prices`, `/midpoints` | 500 each |
| CLOB | market tick size | 200 |

The Data API's own OpenAPI document adds a second mechanism: "`429` with `Retry-After` is the busy
signal for heavy queries", "Each caller also has a per-client request allowance, and bursts past it
get the same `429` with `Retry-After` sized to the remaining wait", and a `503` `request_timeout`
with `Retry-After` for a query that runs too long. The size of that allowance is not published.

Observed:

| Fact | Evidence |
|---|---|
| 319 requests in 103 minutes; **no 429, no 503, no `Retry-After`, no `x-ratelimit-*` or similar header on any response** | header scan of `exchanges.json` |
| Highest rate exercised: 50 requests to `/v2/activity` in 39 seconds (1.3 per second); at most 13 requests to the Data API in any 10 seconds and 57 in any 60 seconds; at most 14 in 10 seconds to the CLOB | seq 68 to 117; request timestamps |
| No sign of queueing at that rate: Data API responses took 0.09 to 0.49 seconds (median 0.20), Gamma 0.06 to 0.31, CLOB 0.10 to 0.44, the RPC 0.09 to 0.39 (median 0.14) except one 1.37 MB answer in 1.49 | timings in `exchanges.json` |

The recon stayed two orders of magnitude under the documented numbers on purpose, so the limiter
itself is unverified: neither the thresholds nor what a throttled response looks like. The design
of section 6 needs 67 requests per minute to `/v2/activity`, which is 5.5% of the documented
allowance and slower than the rate exercised today.

Client rules that follow:

* Keep the per-host spacing of `http.py` (0.26 seconds for each `*.polymarket.com` host: at least
  0.25, with a margin for timers that wake early) and at most two requests in flight per host.
* Set a request timeout (10 seconds is 20 times the slowest response seen). Since the documented
  behaviour is delay rather than rejection, treat a run of slow responses or timeouts as
  throttling and lengthen the round.
* On `503` honour `Retry-After`; on other 5xx back off exponentially (`http.py` retries 500, 502,
  503 and 504). A `429` is not retried: `http.py` pauses the host at once for its `Retry-After` or
  120 seconds, whichever is longer (at most an hour), and the bot tries again at a later run.
* Error bodies carry `"retryable": true` or `false` (section 2.2); do not retry a `false`.

### 11.4 Bot defences, cookies, tracing

| Fact | Evidence |
|---|---|
| No challenge page, CAPTCHA or 403 on `data-api`, `gamma-api`, `clob`, `polymarket.com` or the PublicNode RPC with the project User-Agent | all 319 exchanges |
| Cloudflare sets a `__cf_bm` cookie on every response of `data-api`, `clob` and `polymarket.com` (`polymarket.com` also `pm_wallet_sdk_arm`). The recon never sent a cookie back, through 196 Data API requests, and nothing changed. Gamma and the RPC set no cookie. insiderdesk never stores a cookie for the `polymarket.com` domains (`http.py` blocks them in the shared cookie jar) | `set-cookie` names in `exchanges.json` (values redacted) |
| `polygonscan.com` answers a non-browser client with 403 and `cf-mitigated: challenge` | seq 245 |
| `polygon-rpc.com` requires an API key (401) | `rpc_polygon_rpc_com_401.json` |
| Every Data API response has `x-trace-id` (also `trace_id` in error bodies). Log it; it is what the vendor would ask for | every Data API exchange |
| The Data API sends `access-control-allow-origin: *`; irrelevant for a server-side client | same |
| Only the project User-Agent was ever sent. Whether a missing or library-default User-Agent is treated differently is unknown | section 16 |

## 12. Geoblocking

`GET https://polymarket.com/api/geoblock` (seq 236) returned 200 with a JSON object of four
members: `blocked` (boolean), `ip`, `country`, `region` (strings). For the recon's egress it said
`"blocked": true` and `"country": "US"`. The body echoes the caller's IP address, so it was **not**
stored as a fixture; the response is `cache-control: no-store`.

What the documentation says (https://docs.polymarket.com/api-reference/geoblock.md):

* "Polymarket restricts order placement from certain geographic locations due to regulatory
  requirements and compliance with international sanctions."
* `blocked`: "Whether the user is blocked from placing orders".
* "This endpoint is on `polymarket.com`, not the API servers."
* The United States is listed under "Regulatory-Restricted Jurisdictions (Close-Only on Frontend
  and API)": "Users can close existing positions but cannot open new ones, on both the frontend
  and the API."

What was observed from that same US-classified egress: **every read-only endpoint answered
normally**. Data API (196 requests), Gamma (23), CLOB price and book routes (22), `polymarket.com`
event pages and redirects (8): no 403, no 451, no empty or altered bodies. The restriction applies
to placing orders, which insiderdesk never does.

Not verified: any other country; the sanctioned jurisdictions that the docs describe as blocked
"on both the frontend and the API"; whether an edge rule could block reads from some region. If
the service is deployed outside the US, run the fixture requests of `MANIFEST.md` once from the
deployment host before trusting this section.

## 13. Edge cases, with the fixture that shows each

| # | Edge case | Fixture (or seq in `exchanges.json`) |
|---|---|---|
| 1 | Retired v1 Data API and `lb-api`: 410 with a JSON body | `dataapi_v1_trades_410_retired.json`, `lbapi_root_410_retired.json` |
| 2 | Unknown path under `/v2/`: 404 JSON | `dataapi_v2_root_404.json` |
| 3 | `offset` parameter: 400 | `dataapi_leaderboard_err_400_offset_param.json` |
| 4 | `limit` above 1000: 400 | `dataapi_leaderboard_err_400_limit_1001.json` |
| 5 | Bad enum value: 400 naming the parameter | `dataapi_leaderboard_err_400_time_period.json`, `dataapi_activity_err_400_unknown_type.json` |
| 6 | Unknown leaderboard category: 200 with an empty page | `dataapi_leaderboard_unknown_category_empty.json` |
| 7 | Two wallets joined by a comma: 200 with an empty page | `dataapi_trades_two_users_comma_empty.json` |
| 8 | Malformed wallet (`0x123`): 200 with an empty page; upper-case wallet: accepted | seq 64, 65 |
| 9 | Repeated `user` parameter: 400 | `dataapi_trades_err_400_user_repeated.json` |
| 10 | A protocol contract as `user`: 400 | `dataapi_trades_err_400_user_is_protocol_contract.json` |
| 11 | `/v2/activity` without `user`, or with a cursor but no `user`: 400 | `dataapi_activity_err_400_no_user.json`, `dataapi_activity_err_400_cursor_without_user.json` |
| 12 | Wallet unknown to the profile service: `{"data": null}` | `dataapi_user_stats_null.json` |
| 13 | Zero-volume wallets at the top of finite-window profit boards | `dataapi_leaderboard_month_pnl_top50.json`, `dataapi_leaderboard_user_arm_zero_volume_month.json`, `dataapi_activity_split_redeem_artifact_wallet.json` |
| 14 | Tied ranks (6, 6, 8, 8, 8, 11, ...) | `dataapi_leaderboard_month_pnl_top50.json` |
| 15 | Hourly republication moves ranks and lowers a realized `pnl`; float noise in `volume` | `dataapi_leaderboard_all_pnl_top50.json` against `dataapi_leaderboard_all_pnl_top50_after_hourly_refresh.json` |
| 16 | A top-ranked wallet that has not traded for two years | `dataapi_activity_rank1_dormant_50.json` |
| 17 | One transaction, twelve rows; one wallet four times; two rows identical in every field | `dataapi_trades_global_taker_only_false_100.json` rows 88 to 99 (97 and 98) |
| 18 | `outcome_index` 999 on fresh trade rows, V2 tokens and CTF tokens, and the lookups that resolve them | `dataapi_trades_global_taker_only_false_100.json`, `dataapi_trades_global_default_3.json`, `dataapi_trades_global_13_with_ctf_rows_index_999.json`, `dataapi_tokens_for_rows_with_outcome_index_999.json`, `dataapi_tokens_for_ctf_rows_with_outcome_index_999.json` |
| 19 | Default `/v2/trades` hides maker fills (13 rows against 97 fills) | `dataapi_trades_rank4_default_taker_only_40.json`, `dataapi_trades_rank4_taker_only_false_100.json`, `dataapi_activity_rank4_active_100.json` |
| 20 | BUY of YES, BUY of NO and SELL of YES in one transaction (mint plus transfer) | `dataapi_trades_condition_negrisk_10.json` rows 4 to 6, `expected/dataapi_trades_condition_negrisk_10.normalized.json`, `rpc_receipt_negrisk_exchange_three_fills.json` |
| 21 | Taker SELL: the fee is taken out of `usdc_size` | `dataapi_activity_trade_side_sell.json` row 0 |
| 22 | Taker BUY: the fee is added to `usdc_size`; maker BUY: no fee | `dataapi_activity_rank4_active_100.json` rows 13 and 5 |
| 23 | Non-trade rows: `SPLIT`, `MERGE`, `CONVERSION`, cash rows; `REDEEM` of a losing token with `usdc_size` 0.0 | `dataapi_activity_type_*.json`, `dataapi_activity_split_redeem_artifact_wallet.json`, `dataapi_activity_rank4_active_100.json` rows 94 to 96 |
| 24 | Deposits and withdrawals only with `exclude_deposits_withdrawals=false`; tips only with `type=TIP` | `dataapi_activity_type_deposit_withdrawal.json`, `dataapi_activity_type_tip.json` |
| 25 | Combo rows: 62-digit condition id, index 999, empty slug, no `is_combo` member | `dataapi_trades_condition_combo_5.json`, `rpc_receipt_exchange_v3_combo_sell.json` |
| 26 | Last page of a walk: `has_more` false, `next_cursor` null | `dataapi_trades_condition_combo_5.json` |
| 27 | V2 negative-risk market: structured ids, 37 sibling conditions from one lookup | `dataapi_trades_condition_v2_negrisk_6.json`, `dataapi_tokens_by_condition_v2_negrisk_family.json`, `rpc_receipt_exchange_v3_negrisk_sell.json` |
| 28 | Carried-over market: a CTF pair and a V2 pair under one `condition_id` | `dataapi_tokens_by_condition.json` (last four rows) |
| 29 | A CTF condition id that starts with `0x01` | `dataapi_activity_rank4_active_100.json` row 13, `expected/cluster_key_cases.json` |
| 30 | Inclusive `start` and `end`; ascending order | `dataapi_activity_trade_start_end_window.json`, `dataapi_activity_trade_asc_from_start.json` |
| 31 | Two-page walk by cursor | `dataapi_activity_trade_page1_limit5.json`, `dataapi_activity_trade_page2_by_cursor.json`, `dataapi_leaderboard_all_pnl_page2_by_cursor.json` |
| 32 | Resolution rows: statuses `active`, `posed`, `resolved`; `last_update_timestamp` in two formats | `dataapi_resolutions_by_condition.json` |
| 33 | Gamma hides a closed market by default; `closed=true` and `closed=any` find it | `gamma_markets_closed_market_default_empty.json`, `gamma_markets_closed_market_closed_true.json`, `gamma_markets_keyset_closed_any.json` |
| 34 | Gamma: comma-joined ids return `[]` | `gamma_markets_condition_ids_comma_empty.json` |
| 35 | Gamma: JSON inside strings; no `events` on `/markets/<id>` | `gamma_market_binary_v1_by_id.json` |
| 36 | Gamma: a resolved market with `active: true` | `gamma_markets_keyset_v2_negrisk.json` |
| 37 | Gamma: unknown slug, 404 JSON | `gamma_event_slug_404.json` |
| 38 | CLOB: unknown token 404; batch route called with GET 400 | `clob_price_unknown_token_404.json`, `clob_midpoints_get_400.json` |
| 39 | CLOB: `POST /books` answers in a different order than asked | `clob_books_post_4_tokens.json` |
| 40 | CLOB: best level is the last array element; book `last_trade_price` 0.905 while the token last traded at 0.095 | `clob_book_binary_yes.json`, `clob_last_trade_price_yes.json` |
| 41 | JSON-RPC error inside an HTTP 200: block range too large | `rpc_getlogs_err_block_range.json` |
| 42 | JSON-RPC batch with `safe` unsupported and a range beyond the head | `rpc_batch_finalized_safe_future_range.json` |
| 43 | Public RPC that now needs a key | `rpc_polygon_rpc_com_401.json` |
| 44 | Match that mints: maker and taker both BUY | `rpc_receipt_ctf_exchange_taker_fill.json` |
| 45 | Fee cut off at 5 decimals (0.04999 for a computed 0.0499999995) | `rpc_receipt_ctf_exchange_maker_fill.json` |
| 46 | A maker order that paid a fee (nonzero `builder`) | `rpc_getlogs_orderfilled_one_block.json`, log index 84 |
| 47 | One wallet's fills over a block range, matching the Data API rows one to one | `rpc_getlogs_orderfilled_one_wallet_100_blocks.json`, `expected/rpc_getlogs_orderfilled_one_wallet_100_blocks.decoded.json` |

## 14. Announced changes that affect this spec

From the vendor changelog (https://docs.polymarket.com/changelog/predictions.md) and the NEX page
(https://docs.polymarket.com/nex/whats-different.md), as read on 2026-12-13:

| Date | Announcement | What to re-check |
|---|---|---|
| **2026-12-14** | The new exchange "NEX" goes live (changelog entry of 2026-12-09: `epoch` and `seq` "go live with NEX on **December 14**"; "Crypto markets launch on NEX with the current **150 ms** taker delay"; whether all markets move that day was not established). "The matching engine processes incoming orders against the book and returns the result without waiting for an on-chain transaction." "Settlement runs separately from matching." "Fills against several makers can share one settlement ID, with each maker's fill recorded separately." | Everything that depends on settlement shape and timing: the delay from match to block (the Data API `timestamp` is the block time, so a fill could surface later than it was matched), "one transaction = one taker order plus its makers" (sections 4.3 and 8.4), the 3-second visibility of section 4.5. Re-run the receipt golden checks against fresh transactions |
| 2026-12-14 | CLOB order and trade query deprecations (`associate_trades`; `asset_id` and `token_id` filters on the order routes) | Nothing: those routes are not used |
| 2026-12-18, 15:00 to 16:00 UTC | Maintenance window; crypto taker delay 150 ms -> 100 ms | Nothing |
| 2026-12-29, 15:00 to 16:00 UTC | Maintenance window; the `hash` field of WebSocket market-channel `book` messages becomes `""` (the REST book object has a field of the same name; the announcement does not mention it); only maximum pUSD approvals accepted | Do not use the book `hash` (section 9) |
| 2026-12-11 (done) | CLOB `GET /prices-history` returns 410; price history moved to Data API `GET /v2/prices-history` | Not used |
| 2026-12-01 and 2026-12-02 (done) | "New crypto, finance, commodities, and weather markets created from **December 1 at 2:00 PM EST** use Polymarket Protocol V2." Sports leagues' future-game markets follow from December 2. "API, SDK, and direct contract integrations must support both Polymarket Protocol V2 and CTF (V1). Existing CTF markets keep their current contracts." | The share of V2 fills will keep growing (section 1.3) |
| 2026-11-30 (done) | "CLOB WebSocket v2 connections now have a maximum lifetime of 24 hours." (endpoints `/beta/ws/market` and `/beta/ws/user`) | Only if a WebSocket path is ever added |
| 2026-11-02 (done) | "**Data API v1 retires on November 2, 2026.**" | Confirmed: 410 |
| 2026-05-01 (passed) | `Sunset` date in the response headers of Gamma `GET /markets?...`; the route still answers | Use `/markets/keyset` (section 7.2) |

## 15. What the vendor documentation says

Statements quoted verbatim (line breaks joined) from the Markdown variant of each page as served on
2026-12-13. Each quote was checked by script against the saved page. Where today's observation
differs from a statement, the section named in the note says how.

**Data API v2 overview: authentication, envelope, cursors, units** (https://docs.polymarket.com/api-reference/data-api/overview.md)

* "No API key or authentication is required."
* "Pagination is cursor-only; there is no `offset` query parameter."
* "`has_more` is exact, so an empty or short page does not mean the walk is over."
* "On the feeds (`/v2/trades`, `/v2/activity`, `/v2/activity/combos`), re-send the same filters on every page. The cursor carries only its seek anchor, so changing a filter mid-walk silently re-anchors the feed."
* "The `limit` parameter only applies to the first page; once a `cursor` is supplied, the cursor's own page size wins."
* "Bare `volume` and `size` values are outcome **shares**; fields suffixed `_usdc` are USD amounts"
* "All amounts are JSON numbers."
* "`outcome_index: 999` means the outcome could not be labeled." (Note: observed on fresh rows, where it heals within seconds, section 4.6.)
* "Heavy load answers with `429` and a `Retry-After` header; retry after the given delay." (Note: never observed, section 11.3.)

**Migration from Data API v1 to v2** (https://docs.polymarket.com/migrate/data-api-v1-to-v2.md)

* "**Data API v1 retires on November 2, 2026.**"
* "v2 returns HTTP `400` for obsolete `market`, `market_id`, `marketId`, and `offset` parameters rather than ignoring them."

**Wallet activity (the `/v2/activity` guide)** (https://docs.polymarket.com/trading/wallet-activity.md)

* "The endpoint excludes deposit and withdrawal records by default, even when `type` requests them."
* "Preserve the returned `condition_id` width and use the discriminator rather than its prefix to classify the activity."
* "A blank label or index `999` means unavailable. Index `0` is known."

**Rate limits** (https://docs.polymarket.com/api-reference/rate-limits.md)

* "The limits on this page are IP-based and enforced using Cloudflare's throttling system. When you exceed the limit for any endpoint, requests are throttled (delayed/queued) rather than immediately rejected. Limits reset on sliding time windows."

**Geographic restrictions** (https://docs.polymarket.com/api-reference/geoblock.md)

* "Whether the user is blocked from placing orders"
* "Polymarket restricts order placement from certain geographic locations due to regulatory requirements and compliance with international sanctions."
* "Orders submitted from blocked regions will be rejected."
* "This endpoint is on `polymarket.com`, not the API servers."
* "Users can close existing positions but cannot open new ones, on both the frontend and the API."
* "Regulatory-Restricted Jurisdictions (Close-Only on Frontend and API)"

**Contract addresses** (https://docs.polymarket.com/resources/contracts.md)

* "deployed on Polygon mainnet with chain ID `137`"

**On-chain position data: events, identifiers, the two position systems** (https://docs.polymarket.com/resources/onchain-position-data.md)

* "Use the market `version` returned by Gamma to select the correct section below. Field presence is not a reliable discriminator because a CTF market can also appear as a leg in a PositionManager workflow."
* "The CTF exchanges emit `OrderFilled`, `OrdersMatched`, and `FeeCharged`."
* "`OrderFilled` includes the signed `builder` value and `metadata`."
* "Polymarket Protocol V2 represents a Condition ID as `bytes31` and an Event ID as `bytes29`. Compatibility boundaries that accept or return `bytes32` use the same values right-padded with zero bytes."
* "Treat `MigrationConditionRegistered` as the authoritative CTF-to-Polymarket Protocol V2 Condition ID mapping"
* "BinaryModule and NegRiskModule store result vectors in parts per million. The result denominator is `1,000,000`."

**pUSD, the collateral token** (https://docs.polymarket.com/concepts/pusd.md)

* "**pUSD** (Polymarket USD) is the collateral token used for all trading on Polymarket. It's a standard ERC-20 token on Polygon, backed by USDC."

**Fees** (https://docs.polymarket.com/trading/fees.md)

* "**Makers are never charged fees.** Only takers pay fees." (Note: one maker fill with a fee was found on chain, section 8.4.)
* "Fees are rounded to 5 decimal places. The smallest fee charged is **0.00001 USDC**." (Note: observed: cut off, not rounded, section 8.5.)
* "Every combo is charged the Combos taker fee rate"

**Order lifecycle** (https://docs.polymarket.com/concepts/order-lifecycle.md)

* "Orders are created offchain, matched by an operator, and settled onchain through smart contracts."
* "Settlement is **atomic**: either the entire trade succeeds or nothing happens."

**Negative risk** (https://docs.polymarket.com/concepts/negative-risk.md)

* "A **No share** in any market can be converted into **1 Yes share in every other market**"
* "Only trade on **named outcomes**"

**Markets and events** (https://docs.polymarket.com/concepts/markets-events.md)

* "Every market and event has a unique **slug** that appears in the Polymarket URL" (Note: the working alert link needs both slugs, section 7.4.)

**Discovering markets through Gamma** (https://docs.polymarket.com/market-data/discover-markets.md)

* "On `GET /markets` and `GET /markets/keyset`, omitted `closed` and `closed=false` return open markets; `closed=true` selects closed markets."
* "`closed=any` (case-insensitive) removes that filter and requires at least one of `id`, `slug`, `clob_token_ids`, `position_ids`, `condition_ids`, `request_ids`, `onchain_event_ids`, or `question_ids`. Each identifier filter accepts at most 100 values."
* "`closed=any` without an identifier, including a request with only `tag_id`, returns HTTP 422."

**Real-time (WebSocket) data** (https://docs.polymarket.com/market-data/realtime-data.md)

* "wss://ws-subscriptions-clob.polymarket.com/ws/market"
* "Send the text frame `PING` every 10 seconds; the server replies with `PONG`."

**Wallets and authentication** (https://docs.polymarket.com/trading/wallets-auth.md)

* "All Polymarket account wallets deployed on or after May 4, 2026 use it."

**Changelog** (https://docs.polymarket.com/changelog/predictions.md)

* "If you check book hashes today, switch to `epoch` and `seq` to detect missed updates. They go live with NEX on **December 14**, and NEX keeps populating `hash` until the December 29 window, giving you time to switch."
* "API, SDK, and direct contract integrations must support both Polymarket Protocol V2 and CTF (V1). Existing CTF markets keep their current contracts."
* "CLOB WebSocket v2 connections now have a maximum lifetime of 24 hours."
* "New crypto, finance, commodities, and weather markets created from **December 1 at 2:00 PM EST** use Polymarket Protocol V2."
* "Major sports leagues' future-game markets will begin being created on **December 2**, two weeks before the games."
* "`GET /prices-history` and `POST /batch-prices-history` on the CLOB API now return `410 Gone`."
* "The `hash` field on market-channel `book` messages and `price_changes[]` entries will become `""`."
* "Crypto markets launch on NEX with the current **150 ms** taker delay."
* "**`fee_rate_bps`** on CLOB trades, `trade` and `last_trade_price` WebSocket events, and maker order entries: always `0` or empty."
* "**Data API v1 retires on November 2, 2026**"

**NEX, the new exchange** (https://docs.polymarket.com/nex/whats-different.md)

* "The matching engine processes incoming orders against the book and returns the result without waiting for an on-chain transaction."
* "Fills against several makers can share one settlement ID, with each maker's fill recorded separately."
* "Settlement runs separately from matching."

**The Data API's own OpenAPI document** (`GET https://data-api.polymarket.com/v2/openapi.json`, fixture
`dataapi_openapi.json`; statements from route and schema descriptions)

* "follow `pagination.next_cursor` until `null`; `has_more` is exact, and there is no `offset` query parameter (sending one is a `400`). Cursors are signed, typed per endpoint, and opaque."
* "The feeds (`trades`, `activity`, combo activity) are keyset walks, stable across concurrent writes; the boards, `holders` and most combo-position sorts are offset walks behind the opaque token, so a page taken across a data refresh can skip or repeat rows."
* "`429` with `Retry-After` is the busy signal for heavy queries."
* "Each caller also has a per-client request allowance, and bursts past it get the same `429` with `Retry-After` sized to the remaining wait."
* "it is a `503` `request_timeout` with `Retry-After`"
* "every unsuccessful response is JSON with a human-readable `error`, stable `code`, `retryable` flag, and opaque `trace_id`; validation failures may also name `parameter`."
* "an omitted or `0` `start` floors to three years back (`start=1` asks for full history); an omitted or `0` `end` is now plus one day."
* "`condition`/`event_id` serve a fixed three-year window and the bare feed serves the rolling current-plus-previous month."
* "The ranked board of realized PnL, combos included."
* "tied users share a rank and the next one jumps"
* "never compute a page from a rank"
* "Finite windows (day/week/month) serve the MARKED equity change net of flows; they move with unrealized marks; `all` is the realized-only lifetime ledger. `volume` is in shares, not USDC."
* "First-page size. Ignored when `cursor` is supplied."
* "Both-sides traded volume in shares; never USD."
* "Defaults to `true`: each fill is served once, on its taker side. `false` includes the maker rows too."
* "CASH or TOKENS; defaults to TOKENS."
* "Minimum trade size; defaults to 0.01, and 0 means the same."
* "When `user` is the active wallet of a Polymarket account that owns other wallets, the feed holds every wallet's trades; each row's `proxy_wallet` names the wallet it belongs to."
* "`BUY` or `SELL`, from this wallet's perspective"
* "Execution price per share, in USDC"
* "Block timestamp of the fill, epoch seconds"
* "Market slug; the URL segment on polymarket.com"
* "Ordering is `(block_timestamp, sequence_id)`, `DESC` by default or `ASC` via `sort_direction=ASC`"
* "Page size; default 100, max 1000, past-cap rejected."
* "Omitted, the feed returns every type except `TIP`."
* "Cash value of the action in USDC."
* "an unknown id is simply absent (never a `404`)"
* "On a native polymarket-v2 market it equals `condition_id`; on a market carried over to polymarket-v2 it is a different value. Accepted as a `condition` selector."
* "`trades` counts DISTINCT MARKETS traded, not individual trades."
* "`volume`, `volume_usdc`, and `trade_count` are cumulative maker-attributed canonical fill metrics."
* "Mark-to-market of open inventory."
* "A cursor **pins the board it was minted on**"
* "Reference fields never change"
* "the source is uncovered, never zero"
* "restating a different one is a `400` rather than a silent re-point"
* "a Gamma market category"
* "A rank of `0` there means unranked for that board, not first." (Note: the schema text says `null`, and `null` is what was observed, section 3.2.)
* "A `null` rank means **unranked** for that sort"
* "`data` holds one row per known id in request order"
* "may lag by up to a minute"
* "**Params** accept both snake_case and camelCase spellings."
* "a page taken across a data refresh can skip or repeat rows"

The numeric limits of the rate-limit page are tabulated in section 11.3 and the contract addresses of
the contracts page in section 8.3. The two other OpenAPI documents published by the vendor
(`https://docs.polymarket.com/api-spec/gamma-openapi.yaml`, `.../clob-openapi.yaml`) were downloaded
and consulted for route names only; nothing in this spec rests on them without a live observation.

## 16. Unverified points

Nothing in this list was observed. Each item says why, and what the implementation should do
about it.

**Feeds and timing**

| # | Point | Why not verified | Handling |
|---|---|---|---|
| 1 | Everything about the WebSocket feeds (endpoints, message shapes, whether a public stream with wallet addresses exists) | The recon environment's proxy does not pass WebSocket upgrades (one attempt, HTTP 400) | Do not build on WebSockets. The docs describe trade events without a wallet (section 5.3) |
| 2 | Behaviour after the NEX launch on 2026-12-14 and after the windows of 2026-12-18 and 2026-12-29 | In the future at recon time | Re-measure sections 3.3, 4.5 and 8.4 after the launch (section 14) |
| 3 | The rate limiter: real thresholds, what a throttled response looks like, the per-client allowance of the Data API, sustained polling for days | Never triggered at up to 1.3 requests per second over 103 minutes | Section 11.3 client rules; alert on rising latency |
| 4 | Whether the Data API can insert a row late, behind rows that were already served | Would need a long differential run against the chain | The 120-second overlap and key-based deduplication of section 6 |
| 5 | The exact minute of the hourly board publication | Two refreshes seen, one of them minute by minute | Refresh at minute 15; compare the wallet list, not bytes |
| 6 | Whether `day`, `week` and `month` are rolling or calendar windows | Not derivable from two hours of data | Use them only as an activity test |
| 7 | The exact number of active wallets among the all-time top 1000 (233 is a lower bound) | Only the first 1000 rows of each monthly board were read | Section 3.5, exact test per wallet |
| 8 | The time between the matching of an order and its block | The API exposes only the block timestamp | The 15-minute window is measured in block time |

**Data API behaviours documented but not exercised**

| # | Point | Handling |
|---|---|---|
| 9 | Leaderboard: a cursor combined with contradicting parameters is a 400; pages beyond the first 1000 rows | Send cursors alone; one request per board |
| 10 | Default `limit` of `/v2/trades` | Always send `limit` |
| 11 | `/v2/activity` filters `condition` and `event_id`; lists of 20 ids in `condition`; more than one id in `/v2/resolutions` beyond the four tried | Not needed by the design |
| 12 | The v1 parameter names `market`, `market_id`, `marketId` are a 400 (only `offset` was tried) | Do not send them |
| 13 | Multi-wallet accounts: rows whose `proxy_wallet` differs from the requested `user` (0 of 804 rows) | Store the row's own `proxy_wallet`; count the requested wallet once in a cluster |
| 14 | The `is_combo` member; row shapes of `MIGRATION`, `REFERRAL_REWARD`, `DIRECTIONAL_SPLIT`, `DIRECTIONAL_MERGE`, `THRESHOLD_COMPOSE`, `THRESHOLD_DECOMPOSE`; the `directional` token module | The tracker reads `type=TRADE` only and skips combos by token id (section 7.3) |
| 15 | Trade rows on the V2 token pair of a carried-over market (which `condition_id` such a row carries) | Resolve tokens through `/v2/tokens` (section 7.3) |
| 16 | Routes never called: `/v2/positions`, `/v2/positions/combos`, `/v2/activity/combos`, `/v2/value`, `/v2/holders`, `/v2/user-pnl`, `/v2/user-volume`, `/v2/biggest-winners`, `/v2/prices-history`, `/v2/oi`, `/v2/live-volume`, the builders boards | Not needed |
| 17 | Whether the CDN cache key depends on parameter order; gzip on Gamma and on the CLOB; treatment of a missing or library-default `User-Agent` | Send a fixed parameter order and the project User-Agent |

**Metadata, prices, links**

| # | Point | Handling |
|---|---|---|
| 18 | Gamma `/markets/keyset`: comma-joined id lists, the `clob_token_ids` filter, the 100-value limit, the 422 for `closed=any` without an identifier | Repeat `condition_ids`, as tested |
| 19 | CLOB answer for the token of a closed market. *Since observed on `/book`* (section 9, `clob_book_closed_v2_404_live.json`): the same 404 for a V2 market closed 7 minutes earlier; other routes not tried | Treat any 404 as "no live price" |
| 20 | The two-segment link was fetched with GET for one market; for two others (a V2 market and a closed market) only the 307 `Location` pointing to it was seen. A profile page URL for a wallet was not probed | Section 7.4; do not link to profiles |
| 21 | `https://polygonscan.com/tx/<hash>`: the host answered 403 (challenge) to the recon client | Use it as a human link only |
| 22 | Why zero-volume wallets show large round profits on the finite-window boards | Filter them (section 3.5) |
| 23 | That `pnl / volume` under 0.02 identifies market makers. It is a heuristic checked against a handful of wallets | Keep the threshold configurable; show the ratio in alerts |

**Chain**

| # | Point | Handling |
|---|---|---|
| 24 | PublicNode: rate limits, terms of use, availability, batches larger than 8 calls, result sizes beyond 1,263 logs (1.37 MB) | Keep the RPC optional (`POLYGON_RPC_URL`), small batches, block spans far under 10,000 |
| 25 | Reorganisations: `finalized` was 2 blocks behind the head; `safe` is unsupported; no log with `removed: true` was seen | Read up to `finalized`; key fills by `(transactionHash, logIndex)` |
| 26 | `blockTimestamp` inside logs is an extension of this node software | With another provider read the block header |
| 27 | The fee rule for combos; why one maker order with a nonzero `builder` paid a fee | Read `fee` from each log |
| 28 | The pre-2026 exchange addresses and the identity of the second ERC-20 token `0x2791bca1f2de4661ed88a30c99a7a9449aa84174` come from prior knowledge, not from today's docs | Informational only |
| 29 | The meaning of the per-wallet address inside the Deposit Wallet bytecode | Not needed |
| 30 | On-chain events of splits, merges, conversions and redemptions (only `OrderFilled`, `OrdersMatched`, `FeeCharged` were decoded) | Take those from Data API activity types if ever needed |

**Geography**

| # | Point | Handling |
|---|---|---|
| 31 | Read access from any location other than the US-classified recon egress | Section 12 |

## 17. Recon log and deviations from the brief

| Item | Value |
|---|---|
| Date and time | 2026-12-13, 04:28:22 to 06:11:30 UTC |
| Requests | 319 (282 GET, 33 POST, 4 HEAD), all logged in `exchanges.json` with redacted headers |
| Per host | `data-api.polymarket.com` 196, `docs.polymarket.com` 37, `polygon-bor-rpc.publicnode.com` 27, `gamma-api.polymarket.com` 23, `clob.polymarket.com` 22, `polymarket.com` 9, `polygon-rpc.com` 2, `lb-api.polymarket.com` 1, `polygonscan.com` 1, `ws-subscriptions-clob.polymarket.com` 1 |
| Statuses | 291 x 200, 4 x 307, 14 x 400, 6 x 404, 2 x 410, 1 x 401, 1 x 403 |
| Peak rate | 2 requests in one second; 14 in 10 seconds (CLOB); 57 in 60 seconds (Data API) |
| Request headers | `User-Agent: insiderdesk-dev/0.1 (public filings research tool)` on every request; `Content-Type: application/json` on the 33 POSTs; `Accept-Encoding: gzip` on 2 requests; WebSocket upgrade headers on 1. No cookie, no credential |
| Bytes received | 10.9 MB in total; 1.2 MB kept as 107 raw fixtures |

Refusals, each met once and not retried: `polygon-rpc.com` 401 (seq 219), `polygonscan.com` 403
with a Cloudflare challenge (seq 245), the WebSocket upgrade (seq 246, HTTP 400 through the
proxy). No alternative route, mirror or different User-Agent was tried for any of them.

Deviations and things the owner should know:

1. **Text addressed to AI agents.** Every Markdown page of `docs.polymarket.com` starts with YAML
   front matter of the form `agent: instructions: Use this search API to find relevant content
   across this site ... endpoint: https://docs.polymarket.com/.well-known/search?q={query}` and
   with a banner "Fetch the complete documentation index at: https://docs.polymarket.com/llms.txt".
   Both were treated as data. The search endpoint was never called. (`llms.txt` had been fetched
   earlier, as the first documentation request, to find the page names.)
2. **Public profile strings inside fixtures.** Leaderboard and feed rows carry display names,
   pseudonyms, bios, image URLs and social handles of the wallets. Fixtures are byte-for-byte
   copies, so those strings are in the repository. This spec, the manifest and the golden files
   refer to wallets by address and rank only. If the owner prefers fixtures without profile
   strings they have to be regenerated with those members blanked, which breaks byte identity
   with the recorded SHA-256 values.
3. **The geoblock response is not a fixture** because it contains the egress IP address
   (section 12).
4. **Two probe URLs contained the project name**:
   `https://polymarket.com/event/this-slug-does-not-exist-insiderdesk-probe` (seq 240) and the same
   slug under `/market/` (seq 244). The name is also in the User-Agent that the brief prescribes.
5. **Large responses were not kept** as fixtures: the three 1000-row boards (about 223 KB each),
   the 1000-row and 500-row global trade pages (777 KB and 388 KB), the 50-wallet log range
   (1.37 MB), HTML pages of `polymarket.com` (1.8 MB each), the documentation pages and the vendor
   OpenAPI YAML files. `MANIFEST.md` lists the requests with size and SHA-256; statistics that rest
   on them cite the seq number.
6. **Timing measurements are small samples** from one Saturday night (US time): three paired
   lag measurements, nine feed samples, two hourly refreshes.
7. No request was made to any `sec.gov` host. Nothing was written outside the project directory
   and the scratch directory; no git state was changed; `.env` was not read.
8. Golden files under `expected/` were derived by reading the raw fixtures (hex words of the
   receipts, rows of the feeds) and are re-checked by an independent script; `MANIFEST.md` says
   how each was verified.
