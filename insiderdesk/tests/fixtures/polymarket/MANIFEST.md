# Polymarket fixtures: manifest

Source key `polymarket`. Hosts: `data-api.polymarket.com` (Data API v2), `gamma-api.polymarket.com`
(market metadata), `clob.polymarket.com` (order book and prices), `polygon-bor-rpc.publicnode.com`
(keyless Polygon JSON-RPC, on-chain ground truth), the documentation site `docs.polymarket.com`,
plus a few probes of `polymarket.com`, `polygon-rpc.com`, `polygonscan.com`,
`lb-api.polymarket.com` and the CLOB WebSocket host.
Captured: 2026-12-13, 04:28 to 06:12 UTC (server `Date` headers; in US Eastern time that is 23:28
on 2026-12-12 to 01:12 on 2026-12-13). The main run ended at 05:12; the later requests are two
short probe rounds (05:32 and 05:49) and a watch of the hourly leaderboard refresh (28 requests,
05:58 to 06:12). 319 requests in total over all hosts, all listed in `exchanges.json` (`seq` 1 to
319). Client header on every request:
`User-Agent: insiderdesk-dev/0.1 (public filings research tool)`. No cookie was stored or sent, no
API key was used, nothing was written to any service.
Spec that explains these files: `docs/sources/polymarket.md`.

Requests per host: data-api.polymarket.com 196, docs.polymarket.com 37,
polygon-bor-rpc.publicnode.com 27, gamma-api.polymarket.com 23, clob.polymarket.com 22,
polymarket.com 9, polygon-rpc.com 2, lb-api.polymarket.com 1, polygonscan.com 1,
ws-subscriptions-clob.polymarket.com 1.
Status codes: 291 x 200, 4 x 307, 14 x 400, 1 x 401, 1 x 403, 6 x 404, 2 x 410. No 429 was seen.

Contents: 107 raw response bodies (1,144,517 bytes as committed; 1,208,648 as received), one derived request log (`exchanges.json`), ten
golden files in `expected/`, and 2 live answers captured later the same day while the client was built (listed at the end,
not in `exchanges.json`). The whole directory is about 1.7 MB.

## Reading rules

* Every file in the table below is a **whole response body as received**, with one deliberate change in
  35 files: public profile strings were blanked (see the bullet on profile fields below). No file is a
  slice and none was reformatted. No `Accept-Encoding` header was sent for any kept file, so the bodies arrived with identity
  encoding. The Bytes and SHA-256 columns describe the files as committed; `exchanges.json` keeps the size
  and SHA-256 of every body as it was received (`body_bytes`, `body_sha256`), so the 35 blanked files differ
  from it there and every other file matches it.
* The `Date` column is the response's `Date` header. For responses served from a CDN cache the
  hosts differ: on `gamma-api.polymarket.com` a cache hit carries the `Date` of the moment the
  cached copy was generated (the request was sent `age` seconds later, up to 300); on
  `data-api.polymarket.com` a cache hit carries the current time and the copy is `age` seconds
  older. `started_utc` in `exchanges.json` is always the time the request was sent.
* "Seq" is the request's position in `exchanges.json`, which holds the exact request (method, full
  URL, headers, POST body) and the allowlisted response headers of every exchange, including the
  ones whose bodies were not kept.
* Wallets are referred to by address and by their rank on the all-time profit board captured at
  04:31 UTC. "Rank 4 wallet" is `0x2005d16a84ceefa912d4e380cd32e7ff827875ea` (the very active
  one), "rank 1" is `0x56687bf447db6ffa42ffe2204a05edaa20f55839` (dormant since November 2024),
  "rank 30" is `0x5966db1fe50763c9e3c014d756369bad07e1f804`, "rank 2" is
  `0x204f72f35326db932158cba6adff0b9a1da95e14`.
* Public profile fields were blanked on 2026-12-13, after capture and before the files entered the
  repository: in leaderboard rows `user_name`, `x_username` and `profile_image`; in activity and trade rows
  `name`, `pseudonym`, `bio`, `profile_image` and `profile_image_optimized`; in `gamma_public_profile.json`
  the profile's `name`, `pseudonym`, `bio`, image and X-handle fields and the account `id` of each entry in
  `users`. Each such string value was replaced by `""` in the file's text; every other byte (numbers, key
  order, whitespace, the `verified` flag, addresses) is exactly as served. 1,823 strings in 35 files. The
  product identifies wallets by address and board rank only and never shows a profile name, so no golden
  file, test or spec pointer depends on those values.
* All JSON-RPC fixtures are responses to `POST https://polygon-bor-rpc.publicnode.com/` with the
  header `Content-Type: application/json`; the table shows the request body.

## Raw response bodies

| File | Bytes | SHA-256 | Request and status | Server `Date` | Case it represents |
|---|---|---|---|---|---|
| `dataapi_leaderboard_all_pnl_top50.json` | 9360 | `8c1ec6a37e0d968a3b9665e10f0deb1ce9ec26610d166189aa816cdd2cd50efd` | `GET https://data-api.polymarket.com/v2/leaderboard?time_period=all&sort_by=PNL&limit=50` -> 200. Seq 20. | Sun, 13 Dec 2026 04:31:27 GMT | Leaderboard top 50, all-time, by PnL (the 04:00 UTC hourly snapshot). Row schema; `volume` in shares; cursor in `pagination`. Golden: `expected/dataapi_leaderboard_all_pnl_top50.ranks.json`. |
| `dataapi_leaderboard_all_pnl_page2_by_cursor.json` | 9369 | `04e3c68c9d991a725ae494be3a43ee9b31043c7888a882288cf4d0a2d4f71016` | `GET https://data-api.polymarket.com/v2/leaderboard?cursor=eyJkYXRhIjp7InR5cGUiOiJsZWFkZXJib2FyZCIsInBhcmFtcyI6eyJsIjo1MCwibyI6NTAsInMiOiJQTkwiLCJ0IjoiYWxsIiwiYyI6Im92ZXJhbGwifX0sInNpZyI6ImRkOWVjYWE3OWRhYTdkMzBhZTdjODUwOWM3NWM1ZjA0In0` -> 200. Seq 257. | Sun, 13 Dec 2026 04:58:47 GMT | Page 2 (ranks 51 to 100) fetched with `cursor` alone, no other parameter. |
| `dataapi_leaderboard_all_pnl_top50_after_hourly_refresh.json` | 9360 | `4273f3ea7d2781e4218f66466ba63eaead1ec947eb5bc5b875caf05f37de76d0` | `GET https://data-api.polymarket.com/v2/leaderboard?time_period=all&sort_by=PNL&limit=50` -> 200. Seq 274. | Sun, 13 Dec 2026 05:10:03 GMT | Same request as the first file, 39 minutes later, after the 05:00 UTC refresh: different bytes, different order inside the top 50, PnL of active wallets changed. |
| `dataapi_leaderboard_month_pnl_top50.json` | 8841 | `123da739569f8c63be1636b9dd3739701cbd113677fb16e329e392aa2482291e` | `GET https://data-api.polymarket.com/v2/leaderboard?time_period=month&sort_by=PNL&limit=50` -> 200. Seq 21. | Sun, 13 Dec 2026 04:32:04 GMT | Month board by PnL: 31 of 50 rows have `volume` 0.0 (split/redeem artifacts, not traders); tied ranks. |
| `dataapi_leaderboard_week_pnl_top50.json` | 8778 | `82c62fcfde7abd404a28255c0be4b1f31b7f56139a1cb9c25f979345a84d5447` | `GET https://data-api.polymarket.com/v2/leaderboard?time_period=week&sort_by=PNL&limit=50` -> 200. Seq 22. | Sun, 13 Dec 2026 04:32:04 GMT | Week board: rank ties and skips (4, 4, 6, 6, ...). |
| `dataapi_leaderboard_day_pnl_top50.json` | 9325 | `be01b629296ee68a02101a670c4c50d7807b73bd8bcaf7f90b5571c01a802590` | `GET https://data-api.polymarket.com/v2/leaderboard?time_period=day&sort_by=PNL&limit=50` -> 200. Seq 23. | Sun, 13 Dec 2026 04:32:05 GMT | Day board (the default window). |
| `dataapi_leaderboard_all_volume_top50.json` | 9355 | `d41ab5ea42c1158b7bf34c1022eb55da14eb8747fa459f3665a66a79a8fa179c` | `GET https://data-api.polymarket.com/v2/leaderboard?time_period=all&sort_by=VOLUME&limit=50` -> 200. Seq 25. | Sun, 13 Dec 2026 04:32:06 GMT | All-time board sorted by VOLUME: market-maker profiles (huge share volume, thin PnL). |
| `dataapi_leaderboard_user_arm_rank4_all.json` | 210 | `e009b6c78bf79a701eefaa399009cbc23d58d813b5b7711f44091373c69dc7e6` | `GET https://data-api.polymarket.com/v2/leaderboard?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&time_period=all` -> 200. Seq 262. | Sun, 13 Dec 2026 04:59:15 GMT | `?user=` arm: one object with `rank_pnl` and `rank_volume` (captured at 04:59 UTC, before the 05:00 refresh: same values as the board row of the first file). |
| `dataapi_leaderboard_user_arm_zero_volume_month.json` | 193 | `4b37d2fb12af2b6d2307164991edb80fb8df4d21d5f846f35a38957930b23010` | `GET https://data-api.polymarket.com/v2/leaderboard?user=0x58625c791e715d3a015bc25036710739b0aca2d4&time_period=month` -> 200. Seq 119. | Sun, 13 Dec 2026 04:37:03 GMT | `?user=` arm for a zero-volume artifact wallet: `rank_volume` is `null` (the OpenAPI text says 0). |
| `dataapi_leaderboard_unknown_category_empty.json` | 83 | `587969336f5e861def16bfb3ff5105d97ce7d0901f2bf737472a0fd312c7f9df` | `GET https://data-api.polymarket.com/v2/leaderboard?category=bogus&limit=2` -> 200. Seq 27. | Sun, 13 Dec 2026 04:32:23 GMT | Unknown `category` gives 200 with an empty page, not an error. |
| `dataapi_leaderboard_err_400_time_period.json` | 175 | `7ad91e7d20a19daeb3f9cbdcdf791817d1c69eda5b067697a573f06547a6c0eb` | `GET https://data-api.polymarket.com/v2/leaderboard?time_period=year&limit=2` -> 400. Seq 28. | Sun, 13 Dec 2026 04:32:24 GMT | 400 error body shape (`error`, `code`, `parameter`, `retryable`, `trace_id`). |
| `dataapi_leaderboard_err_400_offset_param.json` | 216 | `86bc2b5b4fb80ee7e917c24af56341c042444de1c2ce72862164160efa7a1920` | `GET https://data-api.polymarket.com/v2/leaderboard?limit=2&offset=0` -> 400. Seq 30. | Sun, 13 Dec 2026 04:32:25 GMT | `offset` is rejected: cursor-only pagination. |
| `dataapi_leaderboard_err_400_limit_1001.json` | 176 | `deea0341fef8bf2f3949f029f4a232a35e6f26b6989d23d67641b50ad1e627a7` | `GET https://data-api.polymarket.com/v2/leaderboard?limit=1001` -> 400. Seq 29. | Sun, 13 Dec 2026 04:32:25 GMT | `limit` above 1000 is rejected. |
| `dataapi_activity_rank4_active_100.json` | 77956 | `cc46ba071cffcdccad8cfd4bc33156643bd40400ccd1f3c3f8acfbf2a632d753` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&limit=100` -> 200. Seq 154. | Sun, 13 Dec 2026 04:41:07 GMT | Very active wallet (all-time rank 4): 97 TRADE and 3 REDEEM rows; maker and taker fills; `usdc_size` with and without fee; CTF and V2 rows. Used by five golden files. |
| `dataapi_trades_rank4_taker_only_false_100.json` | 74413 | `3b595254e698427ca38801ee1315dcc1cb8b30ca39b9528606306990e8424991` | `GET https://data-api.polymarket.com/v2/trades?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&taker_only=false&limit=100` -> 200. Seq 155. | Sun, 13 Dec 2026 04:41:08 GMT | `/v2/trades` for the same wallet with `taker_only=false`: same fills as the activity TRADE rows, without `usdc_size`. |
| `dataapi_trades_rank4_default_taker_only_40.json` | 29744 | `32eb83db76682123b2aeb901d17f463ee45242db9c8c7bb35f453227ad9999de` | `GET https://data-api.polymarket.com/v2/trades?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&limit=40` -> 200. Seq 156. | Sun, 13 Dec 2026 04:41:08 GMT | `/v2/trades` default (`taker_only=true`): only this wallet's taker fills, so most of its recent fills are missing. |
| `dataapi_activity_rank1_dormant_50.json` | 43519 | `147aee526cf629864d8413d10365395b1a3fe76fe739986b71a81104dece5e5c` | `GET https://data-api.polymarket.com/v2/activity?user=0x56687bf447db6ffa42ffe2204a05edaa20f55839&limit=50` -> 200. Seq 157. | Sun, 13 Dec 2026 04:41:09 GMT | Dormant wallet (all-time rank 1): newest rows are from November 2024 (REDEEM, MERGE, TRADE, REWARD). |
| `dataapi_activity_rank30_100.json` | 71967 | `f53ea3c89a9bc111fd047d1091bc0f79a6b08eae269602fd38e7438974edb752` | `GET https://data-api.polymarket.com/v2/activity?user=0x5966db1fe50763c9e3c014d756369bad07e1f804&limit=100` -> 200. Seq 158. | Sun, 13 Dec 2026 04:41:10 GMT | All-time rank 30 wallet: TRADE, REDEEM and TAKER_REBATE rows. |
| `dataapi_activity_trade_page1_limit5.json` | 4187 | `e70ca95f83ff449f9767f28e2f1a1a62cc340c2c525616ab7efabdbbf2eb5e51` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=TRADE&limit=5` -> 200. Seq 141. | Sun, 13 Dec 2026 04:40:21 GMT | Pagination page 1 (`type=TRADE&limit=5`); its `next_cursor` decodes to block 98954178, transaction index 6, log index 66 (see spec section 4.4). |
| `dataapi_activity_trade_page2_by_cursor.json` | 4186 | `6c3bd2f5127703719e4823189ad25e6b5d5a4421c2e37e488c747a627dfd3453` | `GET https://data-api.polymarket.com/v2/activity?user=...&type=...&limit=...&cursor=...` (parameter values shortened here; the exact URL is under "Exact long requests" below) -> 200. Seq 142. | Sun, 13 Dec 2026 04:40:22 GMT | Pagination page 2 via `cursor` (the `user` parameter must be repeated); no overlap with page 1. |
| `dataapi_activity_err_400_cursor_without_user.json` | 160 | `0b7a459504c79c20084cad2785d646d615dab7c7241eb47f99d062e6efb3a4b0` | `GET https://data-api.polymarket.com/v2/activity?cursor=eyJkYXRhIjp7InR5cGUiOiJhY3Rpdml0eSIsInBhcmFtcyI6eyJsIjo1LCJ0cyI6MTc5NzEzNjc4Mywic3EiOiI5ODk1NDE3ODAwMDA2MDA2NjAiLCJkIjo1LCJ1IjoiMHgyMDA1ZDE2YTg0Y2VlZmE5MTJkNGUzODBjZDMyZTdmZjgyNzg3NWVhIn19LCJzaWciOiI5NzgxYzY2ZjgwZjBkZWI0YmMyODU5NDczZjM3MTUxMCJ9` -> 400. Seq 143. | Sun, 13 Dec 2026 04:40:23 GMT | A cursor without `user` is a 400. |
| `dataapi_activity_trade_asc_from_start.json` | 3436 | `e9847ad311deef6b5e5e7e5badaf465ddddfbda6a21fc18e843cbcdba9c8ee43` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=TRADE&limit=4&sort_direction=ASC&start=1797136730` -> 200. Seq 145. | Sun, 13 Dec 2026 04:40:36 GMT | Forward polling shape: `sort_direction=ASC&start=<ts>` returns the oldest rows at or after `start`. |
| `dataapi_activity_trade_start_end_window.json` | 2379 | `fb4dbc9a2199ce23ee90641312cee323da8400760262d76f76b238c74e425689` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=TRADE&limit=10&start=1797136741&end=1797136751` -> 200. Seq 148. | Sun, 13 Dec 2026 04:40:38 GMT | `start` and `end` are both inclusive (rows at 1797136741 and 1797136751 are present). |
| `dataapi_activity_trade_side_sell.json` | 2529 | `5cfe807981aac45ba7e5c066149a0cb760541f6c5ba0c598109e34cd68c78ffe` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=TRADE&side=SELL&limit=3` -> 200. Seq 149. | Sun, 13 Dec 2026 04:40:39 GMT | `side=SELL` filter; SELL rows where `usdc_size` is proceeds net of the fee. |
| `dataapi_activity_type_merge.json` | 1637 | `90d49a6e87cb77cb1ec29852dc85fdf8e1b7847e7442f837e185e26f8584918b` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=MERGE&limit=2` -> 200. Seq 161. | Sun, 13 Dec 2026 04:41:34 GMT | MERGE rows: `token_id` "", `outcome_index` 999, `side` "". |
| `dataapi_activity_type_conversion.json` | 659 | `e41a8248fc651fcec72dc7133a5b1e86b6c2c3a6f5b0a392e3ff81cd2592117e` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=CONVERSION&limit=2` -> 200. Seq 162. | Sun, 13 Dec 2026 04:41:35 GMT | CONVERSION row (negative-risk conversion). |
| `dataapi_activity_type_reward.json` | 1205 | `b7e5c605132cf02506eabde97c87a0b5a0fb53397edc4319dfb772b9ba6f82ba` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=REWARD&limit=2` -> 200. Seq 163. | Sun, 13 Dec 2026 04:41:35 GMT | REWARD rows: no market fields. |
| `dataapi_activity_type_maker_rebate.json` | 1223 | `bb50570f4b4a3686d948dcce05229df10c5f3c6a26d576b6085cee6e7a70aabe` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=MAKER_REBATE&limit=2` -> 200. Seq 164. | Sun, 13 Dec 2026 04:41:36 GMT | MAKER_REBATE rows (a market-maker signal). |
| `dataapi_activity_type_taker_rebate.json` | 1221 | `4a1f4af890d759d48f3067c8611c5a6c0873f7cf0a1d435016834c6220a90dba` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=TAKER_REBATE&limit=2` -> 200. Seq 165. | Sun, 13 Dec 2026 04:41:37 GMT | TAKER_REBATE rows. |
| `dataapi_activity_type_yield.json` | 956 | `cba006911f5a00e04927f3029ff48b57446f01aad043669a36e44f4e154df1ec` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=YIELD&limit=2` -> 200. Seq 166. | Sun, 13 Dec 2026 04:41:37 GMT | YIELD rows. |
| `dataapi_activity_type_deposit_withdrawal.json` | 1205 | `0df0963ed308554cc457c86f214aa2dbf26b1ffa8baa5ae589a6544a0784465e` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=DEPOSIT,WITHDRAWAL&exclude_deposits_withdrawals=false&limit=2` -> 200. Seq 169. | Sun, 13 Dec 2026 04:41:39 GMT | DEPOSIT/WITHDRAWAL rows, only served with `exclude_deposits_withdrawals=false`. |
| `dataapi_activity_type_tip.json` | 1191 | `22fafe7b03619515a920da884fc52299d02e86094c10e4bb390dd7469e14e095` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=TIP&limit=2` -> 200. Seq 170. | Sun, 13 Dec 2026 04:41:40 GMT | TIP rows (`side` is "IN" or "OUT"); TIP is excluded from the default type set. |
| `dataapi_activity_split_redeem_artifact_wallet.json` | 6770 | `1ba9ba9a309ad76ee5ed342ab7d4feca8a6081b71542488101d131c1b8148822` | `GET https://data-api.polymarket.com/v2/activity?user=0x58625c791e715d3a015bc25036710739b0aca2d4&limit=8` -> 200. Seq 118. | Sun, 13 Dec 2026 04:37:02 GMT | Wallet that tops the week/month PnL boards with zero volume: only SPLIT and REDEEM rows of 1,005,000 on long-resolved markets; empty profile fields. |
| `dataapi_activity_err_400_no_user.json` | 160 | `a16a821733c0b54bae9c75a2dcd07d5d286851437041d51f44b03dc44218d85b` | `GET https://data-api.polymarket.com/v2/activity?limit=1` -> 400. Seq 67. | Sun, 13 Dec 2026 04:35:45 GMT | `/v2/activity` without `user` is a 400. |
| `dataapi_activity_err_400_unknown_type.json` | 148 | `9e8c1486ef3258ec2e2785e8eb7c26ab7d82f523305bcf9a3b6ce52ea464400c` | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=BOGUS&limit=3` -> 400. Seq 150. | Sun, 13 Dec 2026 04:40:39 GMT | Unknown activity type is a 400. |
| `dataapi_trades_global_taker_only_false_100.json` | 72015 | `b5764c4079c250165de2fae26d006571b3ec45685decb367f508de19ee1a156b` | `GET https://data-api.polymarket.com/v2/trades?taker_only=false&limit=100` -> 200. Seq 248. | Sun, 13 Dec 2026 04:58:01 GMT | Global recent-trades feed, one page of 100 rows with `taker_only=false` (CloudFront miss, 3 s behind the server clock). The 100 rows span only 3 seconds; 34 transactions; 30 rows carry `outcome_index` 999 and an empty `event_slug`. |
| `dataapi_trades_global_default_3.json` | 2366 | `455b3c4118e8bbd5967ac56e9ce59d4c8f9a875e01b1b2037d91d659d9cd7f4e` | `GET https://data-api.polymarket.com/v2/trades?limit=3` -> 200. Seq 54. | Sun, 13 Dec 2026 04:33:58 GMT | Global feed with default parameters (taker rows only). |
| `dataapi_trades_global_13_with_ctf_rows_index_999.json` | 9579 | `0de4b84249bd5a6202bd80bab29597ad1d56ac6b5889ee432aef8a1459ed3ce9` | `GET https://data-api.polymarket.com/v2/trades?taker_only=false&limit=13` -> 200. Seq 137. | Sun, 13 Dec 2026 04:39:59 GMT | Global page whose rows 2 to 5 are CTF rows with `outcome_index` 999 (index cannot be derived from the token id). |
| `dataapi_trades_condition_negrisk_10.json` | 8878 | `056c91c9fa2823af212cdf8bd89164901167dd4cdccf0bdbd4600cc95ff6e49b` | `GET https://data-api.polymarket.com/v2/trades?condition=0xf6e7c89ec4b5d3c887ed9b70dfbcac9392e287367783ce475d32e8c16ed9f61c&taker_only=false&limit=10` -> 200. Seq 223. | Sun, 13 Dec 2026 04:51:36 GMT | `condition=` filter on the global feed for the CTF negative-risk market; rows 4 to 6 are the three fills of the transaction in `rpc_receipt_negrisk_exchange_three_fills.json`. Golden: `expected/dataapi_trades_condition_negrisk_10.normalized.json`. |
| `dataapi_trades_condition_combo_5.json` | 3125 | `d094191e68b026df9a3b957205d5eb257457b37cec332f2930db18634ea4126b` | `GET https://data-api.polymarket.com/v2/trades?condition=0x03d6700d27ec42e609a664878e56421ca70000000000000000000000000000&taker_only=false&limit=10` -> 200. Seq 266. | Sun, 13 Dec 2026 05:01:55 GMT | Combo rows: `condition_id` of `0x` + 62 hex digits (64 characters; ordinary condition ids have 66), empty `slug`/`outcome`/`event_slug`, `outcome_index` 999, title joined with " AND ". Last page shape (`has_more` false, `next_cursor` null). Rows 0 and 1 belong to the transaction in `rpc_receipt_exchange_v3_combo_sell.json`. |
| `dataapi_trades_condition_v2_negrisk_6.json` | 4302 | `0fb84bd53213441ee2e04159144d41a465dfc0c77f77f3261ea0cb667962295e` | `GET https://data-api.polymarket.com/v2/trades?condition=0x02e4a824611feb0f7eb307c450050bbc5b002500000000000000000000000000&taker_only=false&limit=6` -> 200. Seq 269. | Sun, 13 Dec 2026 05:09:18 GMT | Native V2 negative-risk rows (token id top byte 0x02). Rows 0 and 1 belong to the transaction in `rpc_receipt_exchange_v3_negrisk_sell.json`. |
| `dataapi_trades_filter_cash_5000.json` | 3885 | `718d833ad335a3086a5b8ea7c59c188278a24a0fe51439aff4052f25779f8bcf` | `GET https://data-api.polymarket.com/v2/trades?filter_type=CASH&filter_amount=5000&limit=5` -> 200. Seq 250. | Sun, 13 Dec 2026 04:58:02 GMT | `filter_type=CASH&filter_amount=5000`: only fills of at least 5,000 USD notional. |
| `dataapi_trades_two_users_comma_empty.json` | 83 | `587969336f5e861def16bfb3ff5105d97ce7d0901f2bf737472a0fd312c7f9df` | `GET https://data-api.polymarket.com/v2/trades?user=0x204f72f35326db932158cba6adff0b9a1da95e14,0x2005d16a84ceefa912d4e380cd32e7ff827875ea&limit=2` -> 200. Seq 61. | Sun, 13 Dec 2026 04:35:41 GMT | Two wallets comma-separated in `user`: 200 with an EMPTY page (silently unsupported). |
| `dataapi_trades_err_400_user_repeated.json` | 159 | `43325baf09e30e9408517e03dcc6de5120a840b6de76d5f00ab546079d7d0b6a` | `GET https://data-api.polymarket.com/v2/trades?user=0x204f72f35326db932158cba6adff0b9a1da95e14&user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&limit=2` -> 400. Seq 62. | Sun, 13 Dec 2026 04:35:42 GMT | `user` given twice: 400 (duplicate field). |
| `dataapi_trades_err_400_user_is_protocol_contract.json` | 199 | `abbfde3aa2943e91fde1cd52374beab03953730286e3e50dc9c0a3d8fb2887d5` | `GET https://data-api.polymarket.com/v2/trades?user=0xE111180000d2663C0091e4f400237545B87B996B&limit=1` -> 400. Seq 66. | Sun, 13 Dec 2026 04:35:45 GMT | `user` set to an exchange contract address: 400. |
| `dataapi_tokens_by_condition.json` | 7606 | `488450fd3cb0557dd9d5daa75d0857d94d70d1e9abc78167d33442d8f1c5d716` | `GET https://data-api.polymarket.com/v2/tokens?condition=0x2745c38ff0617cb345c1d2df19b4f74ea777508e07411e88eeb6ab3affcda2a2,0xf6e7c89ec4b5d3c887ed9b70dfbcac9392e287367783ce475d32e8c16ed9f61c,0x0114402d1f2c8cf2e5416d08b90412687d000000000000000000000000000000,0x3add6be7d7fea149ed394d603cb6c16689f0dbbf686a5a3eb9d555630c0e6661` -> 200. Seq 216. | Sun, 13 Dec 2026 04:45:39 GMT | `/v2/tokens?condition=` for four conditions (10 rows): CTF binary, CTF negative-risk, V2 binary, and a resolved CTF negative-risk market that also has a V2 `neg_risk` pair under the same `condition_id`. |
| `dataapi_tokens_by_token_id_50.json` | 32679 | `5c1be07bca3daf69984c95aaefa6702e0e23c669be979ccd190f4c6dc821df5e` | `GET https://data-api.polymarket.com/v2/tokens?token_id=...` (parameter values shortened here; the exact URL is under "Exact long requests" below) -> 200. Seq 173. | Sun, 13 Dec 2026 04:42:19 GMT | `/v2/tokens?token_id=` with the maximum of 50 ids. |
| `dataapi_tokens_for_rows_with_outcome_index_999.json` | 4315 | `ba1c24ee7406c917e02466a1ecf1c773f0544a8b32604d589a4b921a41a49e50` | `GET https://data-api.polymarket.com/v2/tokens?token_id=...` (parameter values shortened here; the exact URL is under "Exact long requests" below) -> 200. Seq 268. | Sun, 13 Dec 2026 05:05:29 GMT | Lookup of six V2 tokens whose trade rows carried `outcome_index` 999: the lookup has the real index and the `event_slug`. |
| `dataapi_tokens_for_ctf_rows_with_outcome_index_999.json` | 1900 | `4a393e546848f1efa621ebbf24c1f6589e9ca4c254edb80468816ee8c16a2908` | `GET https://data-api.polymarket.com/v2/tokens?token_id=88898018467830970438023993437421201246865897733576199023573775146850031433135,33860324353308642581436881392459127708216528528688554729075373972017879317919,69397491822586345597616896373310525110249945762270041670978342044661753003532` -> 200. Seq 276. | Sun, 13 Dec 2026 05:11:54 GMT | Lookup of the three CTF tokens of rows 2 to 5 of `dataapi_trades_global_13_with_ctf_rows_index_999.json`. |
| `dataapi_tokens_by_condition_v2_negrisk_family.json` | 54677 | `bb0faad546936b3a8472a050b48866616e0b52a08f9458fae20455201f1f0a1c` | `GET https://data-api.polymarket.com/v2/tokens?condition=0x02e4a824611feb0f7eb307c450050bbc5b002500000000000000000000000000` -> 200. Seq 270. | Sun, 13 Dec 2026 05:09:18 GMT | `/v2/tokens?condition=` with ONE native V2 negative-risk condition returns all 37 sibling conditions of the event (74 rows). |
| `dataapi_resolutions_by_condition.json` | 1998 | `fa556d7e94451457cb8f47d5b5e75f12126548958a989205791381621f245c0f` | `GET https://data-api.polymarket.com/v2/resolutions?condition=0x2745c38ff0617cb345c1d2df19b4f74ea777508e07411e88eeb6ab3affcda2a2,0xf6e7c89ec4b5d3c887ed9b70dfbcac9392e287367783ce475d32e8c16ed9f61c,0x0114402d1f2c8cf2e5416d08b90412687d000000000000000000000000000000,0x3add6be7d7fea149ed394d603cb6c16689f0dbbf686a5a3eb9d555630c0e6661` -> 200. Seq 217. | Sun, 13 Dec 2026 04:45:40 GMT | `/v2/resolutions`: statuses active, posed and resolved; `payouts`; mixed timestamp formats in `last_update_timestamp`. |
| `dataapi_user_stats_rank4.json` | 883 | `2591ea8cd8c648bca7c464dab96cdea46c6b9ad9179b2bb835983e5887af7117` | `GET https://data-api.polymarket.com/v2/user-stats?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea` -> 200. Seq 265. | Sun, 13 Dec 2026 05:00:55 GMT | `/v2/user-stats` for the rank 4 wallet at 05:00:55 UTC: `all_time_pnl.timestamp` 1797134449 (04:00:49 UTC snapshot). |
| `dataapi_user_stats_rank4_after_hourly_refresh.json` | 887 | `69053c6a15e061e219c20bbd402fb5ec000625d43f44b82fd5dd8ad5cca76916` | `GET https://data-api.polymarket.com/v2/user-stats?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea` -> 200. Seq 275. | Sun, 13 Dec 2026 05:10:04 GMT | Same request at 05:10:04 UTC: `all_time_pnl.timestamp` 1797138053 (05:00:53 UTC snapshot). Evidence for the hourly PnL refresh. |
| `dataapi_user_stats_rank2.json` | 876 | `e86b2bb6e3e3b369653e242b9aa7fede8d9e0c73150c44804977a0387c382958` | `GET https://data-api.polymarket.com/v2/user-stats?user=0x204f72f35326db932158cba6adff0b9a1da95e14` -> 200. Seq 58. | Sun, 13 Dec 2026 04:34:59 GMT | `/v2/user-stats` for the rank 2 wallet: rebate, reward and trade-count fields used to spot market makers. |
| `dataapi_user_stats_null.json` | 13 | `ba5f3ea40e95f49bce11942f375ebd3882eb837976eda5c0cb78b9b99ca7b485` | `GET https://data-api.polymarket.com/v2/user-stats?user=0x58625c791e715d3a015bc25036710739b0aca2d4` -> 200. Seq 121. | Sun, 13 Dec 2026 04:37:04 GMT | `/v2/user-stats` for the artifact wallet: `{"data":null}`. |
| `dataapi_status.json` | 896 | `03a744cadcbb1fb346dc58bc037edd78c6d956b8977f7a6a9f0ea078f7a627a4` | `GET https://data-api.polymarket.com/v2/status` -> 200. Seq 249. | Sun, 13 Dec 2026 04:58:01 GMT | `/v2/status`: ingestion lag in seconds and blocks. |
| `dataapi_v1_trades_410_retired.json` | 159 | `b189f371d49ae8ce63b3cca021837d76ee66fdb8b075e154c3a144ec845b58cd` | `GET https://data-api.polymarket.com/trades?limit=1` -> 410. Seq 1. | Sun, 13 Dec 2026 04:28:22 GMT | Data API v1 path: 410 with a migration pointer. |
| `lbapi_root_410_retired.json` | 111 | `c8c1af8e721c2b5afd72d765ce283de238aff270a7a3e135877a4707796ebc9d` | `GET https://lb-api.polymarket.com/` -> 410. Seq 2. | Sun, 13 Dec 2026 04:28:22 GMT | Old leaderboard host: 410. |
| `dataapi_v2_root_404.json` | 104 | `68c263fe79905e6e610bc8da6e45760c675928e1849732a61358c15ce927a964` | `GET https://data-api.polymarket.com/v2/` -> 404. Seq 3. | Sun, 13 Dec 2026 04:28:29 GMT | 404 error body of the v2 API. |
| `dataapi_openapi.json` | 173424 | `d158c405145143acd78e01ee04310ad5ff51c5fd9e07c7fb13bd1fa5ea3ab330` | `GET https://data-api.polymarket.com/v2/openapi.json` -> 200. Seq 5. | Sun, 13 Dec 2026 04:28:48 GMT | The API's own OpenAPI 3.1 document (reference for parameters and schemas; quoted in the spec). |
| `gamma_market_binary_v1_by_id.json` | 4055 | `eddb3e3cb529dfd6fa37bbbea3c20cce6beb2038a5ccc61360e3085e069f37ac` | `GET https://gamma-api.polymarket.com/markets/701503` -> 200. Seq 176. | Sun, 13 Dec 2026 04:39:42 GMT | Binary CTF market (`version` v1), by numeric id; no `events` key on this route. |
| `gamma_market_negrisk_v1_by_id.json` | 4710 | `224c21915d2c7891ddf874d2f985b14912ff605a5a73c150080a5905df0f77ff` | `GET https://gamma-api.polymarket.com/markets/3215012` -> 200. Seq 177. | Sun, 13 Dec 2026 04:39:40 GMT | CTF negative-risk market: `negRisk` true, `negRiskMarketID`, `questionID` ending in the question index. |
| `gamma_market_binary_v2_by_id.json` | 6318 | `4f9059d58c48b7683c7bb15e7992b25b09d66c65afa47ba71b116955b36e1d22` | `GET https://gamma-api.polymarket.com/markets/7770281` -> 200. Seq 178. | Sun, 13 Dec 2026 04:39:52 GMT | V2 binary market (`version` v2): `positionIds` equal `clobTokenIds`; 31-byte padded `conditionId`; sports fields. |
| `gamma_event_negrisk_by_slug.json` | 28164 | `c53de63698651f6f14368b25583fe9b1bceb70a5bc9707f116f3d2bdcddefe20` | `GET https://gamma-api.polymarket.com/events/slug/fed-decision-in-january-20260729233815502` -> 200. Seq 193. | Sun, 13 Dec 2026 04:44:14 GMT | Negative-risk event with its five markets and tags. |
| `gamma_markets_by_two_condition_ids.json` | 19894 | `ec36f0122dd1a4b0de50312b5f25711e12d822690acecdc6558d40eb4607d069` | `GET https://gamma-api.polymarket.com/markets?condition_ids=0x0114402d1f2c8cf2e5416d08b90412687d000000000000000000000000000000&condition_ids=0xf6e7c89ec4b5d3c887ed9b70dfbcac9392e287367783ce475d32e8c16ed9f61c` -> 200. Seq 182. | Sun, 13 Dec 2026 04:43:32 GMT | `condition_ids` repeated twice: two markets, each with an `events` array (event slug for URLs). |
| `gamma_markets_condition_ids_comma_empty.json` | 3 | `37517e5f3dc66819f61f5a7bb8ace1921282415f10551d2defa5c3eb0985b570` | `GET https://gamma-api.polymarket.com/markets?condition_ids=0x0114402d1f2c8cf2e5416d08b90412687d000000000000000000000000000000,0xf6e7c89ec4b5d3c887ed9b70dfbcac9392e287367783ce475d32e8c16ed9f61c` -> 200. Seq 183. | Sun, 13 Dec 2026 04:43:32 GMT | Comma-separated `condition_ids`: `[]`. |
| `gamma_markets_by_clob_token_id_v2.json` | 11575 | `54ac93e018764eb3a6948ef315361bd4bc0ae466954a229b48ed7a7d70e76c58` | `GET https://gamma-api.polymarket.com/markets?clob_token_ids=488092718125636780688129190267734127870793235582006449163993344593157423105` -> 200. Seq 180. | Sun, 13 Dec 2026 04:43:30 GMT | Lookup by `clob_token_ids` works with a V2 position id. |
| `gamma_markets_closed_market_default_empty.json` | 3 | `37517e5f3dc66819f61f5a7bb8ace1921282415f10551d2defa5c3eb0985b570` | `GET https://gamma-api.polymarket.com/markets?condition_ids=0x3add6be7d7fea149ed394d603cb6c16689f0dbbf686a5a3eb9d555630c0e6661` -> 200. Seq 188. | Sun, 13 Dec 2026 04:43:49 GMT | A CLOSED market queried by `condition_ids` without `closed=true`: `[]`. |
| `gamma_markets_closed_market_closed_true.json` | 8489 | `3528527a826336ebfacc6ae74deaf0064ab94708ec8cf87bc8ea95ca1d9ac814` | `GET https://gamma-api.polymarket.com/markets?condition_ids=0x3add6be7d7fea149ed394d603cb6c16689f0dbbf686a5a3eb9d555630c0e6661&closed=true` -> 200. Seq 189. | Sun, 13 Dec 2026 04:43:50 GMT | Same query with `closed=true`: the resolved market (`umaResolutionStatus` resolved, `outcomePrices` ["1", "0"], `closedTime`). |
| `gamma_markets_keyset_closed_any.json` | 8501 | `3f24c5b3d4cb61fb5d6a4509abdf98fa20a013f433fb50d221c9aeb1c659fe98` | `GET https://gamma-api.polymarket.com/markets/keyset?condition_ids=0x3add6be7d7fea149ed394d603cb6c16689f0dbbf686a5a3eb9d555630c0e6661&closed=any` -> 200. Seq 190. | Sun, 13 Dec 2026 04:43:51 GMT | `/markets/keyset?...&closed=any`: object with a `markets` array; finds open and closed markets alike. |
| `gamma_markets_keyset_v2_negrisk.json` | 11494 | `068323e8e6f1a348d33e521353c5250c88793288efa116d2ec2a91fd6beecfe3` | `GET https://gamma-api.polymarket.com/markets/keyset?condition_ids=0x02e4a824611feb0f7eb307c450050bbc5b002500000000000000000000000000&closed=any` -> 200. Seq 271. | Sun, 13 Dec 2026 05:09:19 GMT | Native V2 negative-risk market: `version` v2, `negRisk` true, `negRiskMarketID` and `questionID` null, `resolutionStatus` resolved. |
| `gamma_markets_keyset_two_condition_ids.json` | 16807 | `53165991dc00fdc296b1e455ef0a1e08496375165eab499621375fd9c90d7604` | `GET https://gamma-api.polymarket.com/markets/keyset?condition_ids=0xf6e7c89ec4b5d3c887ed9b70dfbcac9392e287367783ce475d32e8c16ed9f61c&condition_ids=0x3add6be7d7fea149ed394d603cb6c16689f0dbbf686a5a3eb9d555630c0e6661&closed=any` -> 200. Seq 282. | Sun, 13 Dec 2026 05:49:21 GMT | `/markets/keyset` with `condition_ids` repeated twice and `closed=any` (probe at 05:49 UTC): one open and one closed market in one call, each with its `events` array; no deprecation headers. The recommended batch metadata request. |
| `gamma_event_slug_404.json` | 52 | `fa8c7d156f1bbf62c6ac0cd41297f1cf597b54084eed8705a3ce644c48fc3676` | `GET https://gamma-api.polymarket.com/events/slug/fed-decision-in-january-202607292338` -> 404. Seq 192. | Sun, 13 Dec 2026 04:44:05 GMT | 404 body for an unknown event slug. |
| `gamma_public_profile.json` | 331 | `aa4bc404b19e161ac483a0b3b4ce1b1b7addedc8ffd9eb8b26dcec63f6877aa4` | `GET https://gamma-api.polymarket.com/public-profile?address=0x204f72f35326db932158cba6adff0b9a1da95e14` -> 200. Seq 60. | Sun, 13 Dec 2026 04:33:57 GMT | `/public-profile?address=`: `proxyWallet`, `createdAt`, tier fields (no wallet-type field). |
| `clob_book_binary_yes.json` | 8592 | `cc60392fb8621eaa28aac0aa18172bdf433311b1ec1d66683033b3832e1bf69a` | `GET https://clob.polymarket.com/book?token_id=19830138103155427354579425893303398904208550475895360582465715721785944321950` -> 200. Seq 195. | Sun, 13 Dec 2026 04:44:28 GMT | Order book of the YES token: bids ascending and asks descending, so the best level is the LAST element of each; market-level `last_trade_price`. |
| `clob_books_post_4_tokens.json` | 22500 | `170de87e3527a4a145fe2a8c994ddbc0fafb852fc8c8e55997feb62ae5bdcbb8` | `POST https://clob.polymarket.com/books` body `[{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950"},{"token_id":"106725919441008051918080506395399719013818419425017982342714970506626839446049"},{"token_id":...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 215. | Sun, 13 Dec 2026 04:45:23 GMT | Batch books for four tokens (YES and NO of the binary market, negative-risk YES, V2): response order differs from request order; V2 book has a `version` field. |
| `clob_price_side_buy.json` | 18 | `f9dc0abf5d90712241764632c6ee7770e70fbb2484e3918a442c0dc6b9b4d19d` | `GET https://clob.polymarket.com/price?token_id=19830138103155427354579425893303398904208550475895360582465715721785944321950&side=BUY` -> 200. Seq 198. | Sun, 13 Dec 2026 04:44:43 GMT | `/price?side=BUY` is the best bid. |
| `clob_price_side_sell.json` | 18 | `127111a5193f06282fd6068c336b1b825fc9048500a58d37db80092f2bb10f99` | `GET https://clob.polymarket.com/price?token_id=19830138103155427354579425893303398904208550475895360582465715721785944321950&side=SELL` -> 200. Seq 199. | Sun, 13 Dec 2026 04:44:43 GMT | `/price?side=SELL` is the best ask. |
| `clob_midpoint.json` | 17 | `4b55db687d1ece598f75b1d08a6a7c82deabc21b3da9f3fab22c40bc532e2363` | `GET https://clob.polymarket.com/midpoint?token_id=19830138103155427354579425893303398904208550475895360582465715721785944321950` -> 200. Seq 200. | Sun, 13 Dec 2026 04:44:44 GMT | Midpoint (string). |
| `clob_spread.json` | 19 | `c1e81fc3937e3eb58fd711b38ad3d39d60553408c4fa271be68a90e1ffced12a` | `GET https://clob.polymarket.com/spread?token_id=19830138103155427354579425893303398904208550475895360582465715721785944321950` -> 200. Seq 201. | Sun, 13 Dec 2026 04:44:45 GMT | Spread (string). |
| `clob_last_trade_price_yes.json` | 31 | `6aaf7828eb5c97887657bebbe19c132eed403d03f79ec201b77d376cf2f4d354` | `GET https://clob.polymarket.com/last-trade-price?token_id=19830138103155427354579425893303398904208550475895360582465715721785944321950` -> 200. Seq 196. | Sun, 13 Dec 2026 04:44:41 GMT | Token-level last trade price of YES (0.095). |
| `clob_last_trade_price_no.json` | 31 | `121d588a6c08f33528690344701491d2d55b0780b08af7c4348c7991cd87a861` | `GET https://clob.polymarket.com/last-trade-price?token_id=106725919441008051918080506395399719013818419425017982342714970506626839446049` -> 200. Seq 197. | Sun, 13 Dec 2026 04:44:42 GMT | Token-level last trade price of NO (0.906); compare with the book's market-level value. |
| `clob_tick_size.json` | 28 | `1b23b56e58d9d8126a4a07269673e7ffaf9f98e4dc9e02bc17e3f6f40ea2f165` | `GET https://clob.polymarket.com/tick-size?token_id=19830138103155427354579425893303398904208550475895360582465715721785944321950` -> 200. Seq 202. | Sun, 13 Dec 2026 04:44:45 GMT | Tick size (number). |
| `clob_neg_risk_false.json` | 19 | `ec88cbf39b274f9c3ec642e677bbbb389012ebc2a08a18b340aa452d2633df36` | `GET https://clob.polymarket.com/neg-risk?token_id=19830138103155427354579425893303398904208550475895360582465715721785944321950` -> 200. Seq 203. | Sun, 13 Dec 2026 04:44:46 GMT | `/neg-risk` for the binary market. |
| `clob_neg_risk_true.json` | 18 | `fb02f660d6fa8bd73195422fe857dcc3e11a17f0950982c9b55b703d8cdbcbcc` | `GET https://clob.polymarket.com/neg-risk?token_id=63563009510989471204377539732457086916124654411092982704760023438039220215330` -> 200. Seq 204. | Sun, 13 Dec 2026 04:44:47 GMT | `/neg-risk` for the negative-risk market. |
| `clob_time.txt` | 10 | `189f53ce2c5ef50a6415e017ea317f93f08878964c15003d82cf253197675f5d` | `GET https://clob.polymarket.com/time` -> 200. Seq 194. | Sun, 13 Dec 2026 04:44:27 GMT | Server time: plain text epoch seconds. |
| `clob_markets_by_token.json` | 287 | `0c3d27f3a3d442c9840bb6cc2043452bdd26557c808da007517a61d421750d9c` | `GET https://clob.polymarket.com/markets-by-token/19830138103155427354579425893303398904208550475895360582465715721785944321950` -> 200. Seq 205. | Sun, 13 Dec 2026 04:44:48 GMT | Token to condition and sibling token (primary is the NO token here). |
| `clob_clob_markets_by_condition.json` | 443 | `285a378a65d6b8493a23c45ee06a6a48f77b026d4494ac8def124b0c35eff08c` | `GET https://clob.polymarket.com/clob-markets/0x2745c38ff0617cb345c1d2df19b4f74ea777508e07411e88eeb6ab3affcda2a2` -> 200. Seq 206. | Sun, 13 Dec 2026 04:44:48 GMT | Compact market info by condition id (tokens with outcome names, tick, fee schedule, version). |
| `clob_midpoints_post.json` | 355 | `dbb66b611ff09b6b37b3e73d0ea647a3fb512bcb51302b2c2da117cdba7038e9` | `POST https://clob.polymarket.com/midpoints` body `[{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950"},{"token_id":"106725919441008051918080506395399719013818419425017982342714970506626839446049"},{"token_id":...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 211. | Sun, 13 Dec 2026 04:45:20 GMT | Batch midpoints (JSON object keyed by token id). |
| `clob_prices_post.json` | 328 | `b2dc1b0705bcc681d6b7895c02a55fc1128d0ee24b909c62fd397fe1cd23b9f7` | `POST https://clob.polymarket.com/prices` body `[{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950","side":"BUY"},{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950","...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 212. | Sun, 13 Dec 2026 04:45:21 GMT | Batch prices: `BUY` is the bid and `SELL` the ask, values are strings. |
| `clob_spreads_post.json` | 351 | `53a606762dc3a3a17bf8074c4bea487e3f041845825d347c4a327bed27aa5ee9` | `POST https://clob.polymarket.com/spreads` body `[{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950"},{"token_id":"106725919441008051918080506395399719013818419425017982342714970506626839446049"},{"token_id":...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 214. | Sun, 13 Dec 2026 04:45:22 GMT | Batch spreads. |
| `clob_last_trades_prices_post.json` | 486 | `4791de58e6430586a05f848484be539b3a3e9ffb204f7c8b07740315a2c0c71b` | `POST https://clob.polymarket.com/last-trades-prices` body `[{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950"},{"token_id":"106725919441008051918080506395399719013818419425017982342714970506626839446049"},{"token_id":...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 213. | Sun, 13 Dec 2026 04:45:22 GMT | Batch last trade prices (array). |
| `clob_price_unknown_token_404.json` | 59 | `db4e9a718fd2ff3d1b0075604fb6e2d7208d53ce17e76e47a7e19f9649e35a96` | `GET https://clob.polymarket.com/price?token_id=123456&side=BUY` -> 404. Seq 209. | Sun, 13 Dec 2026 04:44:50 GMT | Unknown token id: 404 body. |
| `clob_midpoints_get_400.json` | 28 | `8efd8963c0852ffe88a0938e6cb9c0a2f2ec8314f02d1393005ad38895241568` | `GET https://clob.polymarket.com/midpoints?token_ids=...` (parameter values shortened here; the exact URL is under "Exact long requests" below) -> 400. Seq 207. | Sun, 13 Dec 2026 04:44:49 GMT | GET form of the batch endpoint: 400 `Invalid payload` (use POST). |
| `rpc_receipt_ctf_exchange_taker_fill.json` | 16865 | `da687addee1d7c462b4b38597b3c5d2429c7a9b0340a3f25f2ce6f74ceb0a353` | `POST https://polygon-bor-rpc.publicnode.com/` body `{"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":["0x9dd8a0f48792587ceb118a54adb2813279d5a9d2b5ff0c6b5405f3b7f696a9a9"]}` -> 200. Seq 222. | Sun, 13 Dec 2026 04:50:01 GMT | Receipt of a CTF Exchange match where the rank 4 wallet is the taker (20 logs). PRIMARY end-to-end example. Golden: `expected/rpc_receipt_ctf_exchange_taker_fill.decoded.json`. |
| `rpc_receipt_ctf_exchange_maker_fill.json` | 16824 | `306f0544859764ca0511b514f45ad9978804fbd8aa4e9f8f3a1ba93f3b298ca6` | `POST https://polygon-bor-rpc.publicnode.com/` body `{"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":["0xbc1cb07d80dc624f75b4ad7265dcf448a48e040fea77c03b6881618083c0aec8"]}` -> 200. Seq 225. | Sun, 13 Dec 2026 04:51:57 GMT | Receipt of a CTF Exchange match where the rank 4 wallet is a maker. Golden file of the same stem. |
| `rpc_receipt_exchange_v3_taker_fill.json` | 12592 | `16633d3f392596b7a8eb3e7c241d5a3d0be2028ab0422f77eb6f3fa1e2a295a3` | `POST https://polygon-bor-rpc.publicnode.com/` body `{"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":["0xa2afc9961634a18035f1cc90310484d8529cb77acbd00dbdc62f039577740ec0"]}` -> 200. Seq 224. | Sun, 13 Dec 2026 04:51:56 GMT | Receipt of an ExchangeV3 (Protocol V2, binary module) match. Golden file of the same stem. |
| `rpc_receipt_negrisk_exchange_three_fills.json` | 23633 | `850a0154f81669925ea032bbc3630d493c9e40bd2f2ca814365e71614b5066b5` | `POST https://polygon-bor-rpc.publicnode.com/` body `{"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":["0x3438da06cf8e7804244a2d6ea73ba687544ea44c5f4e5b8e55708811825cfb60"]}` -> 200. Seq 226. | Sun, 13 Dec 2026 04:51:58 GMT | Receipt of a Neg Risk CTF Exchange match with a SELL maker, a BUY maker and the BUY taker. Golden file of the same stem. |
| `rpc_receipt_exchange_v3_combo_sell.json` | 9120 | `fcd7e1d7ed7bdac8109210eb86606030ed504dbc0bc1414647518f08c2d7bdc6` | `POST https://polygon-bor-rpc.publicnode.com/` body `{"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":["0x665850edb8c29754fdd99ec36a676a3343a4ef6cb5b17cc2e9cac01d812a912b"]}` -> 200. Seq 258. | Sun, 13 Dec 2026 04:58:59 GMT | Receipt of an ExchangeV3 combo fill (SELL taker, fee out of proceeds, nonzero `builder`). Golden file of the same stem. |
| `rpc_receipt_exchange_v3_negrisk_sell.json` | 8244 | `bc3f00b0ebcedf7314c6cbaf7db0c71c6185e46b63bd6d9c9b7048ad9a13813e` | `POST https://polygon-bor-rpc.publicnode.com/` body `{"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":["0x8e77ae132e683d34606a5f21a2a4fd7642485da18f44b4cea6bec447af6f4bab"]}` -> 200. Seq 272. | Sun, 13 Dec 2026 05:09:42 GMT | Receipt of an ExchangeV3 fill of a native V2 negative-risk position. Golden file of the same stem. |
| `rpc_getlogs_orderfilled_one_wallet_100_blocks.json` | 23986 | `d7b5e90d76e125f62c8122a59d10eb2f288980f366612b2a9aa65a720a3c8378` | `POST https://polygon-bor-rpc.publicnode.com/` body `{"jsonrpc":"2.0","id":1,"method":"eth_getLogs","params":[{"fromBlock":"0x5e5eb5e","toBlock":"0x5e5ebc2","address":["0xe111180000d2663c0091e4f400237545b87b996b","0xe2222d279d744050d28e00520010520000310...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 228. | Sun, 13 Dec 2026 04:53:10 GMT | `eth_getLogs` over 101 blocks, three exchange addresses, `OrderFilled`, rank 4 wallet as indexed maker: 22 logs. Golden file of the same stem (each log matched to a Data API row). |
| `rpc_getlogs_orderfilled_one_block.json` | 71853 | `86d76a14f17e42f2b70b6e592bd87f87efafe0929f09b8855fea86559e790c59` | `POST https://polygon-bor-rpc.publicnode.com/` body `{"jsonrpc":"2.0","id":1,"method":"eth_getLogs","params":[{"fromBlock":"0x5e5eb88","toBlock":"0x5e5eb88","address":["0xe111180000d2663c0091e4f400237545b87b996b","0xe2222d279d744050d28e00520010520000310...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 227. | Sun, 13 Dec 2026 04:53:09 GMT | `eth_getLogs` for one block without a wallet filter: 66 `OrderFilled` logs from two exchanges. |
| `rpc_getlogs_err_block_range.json` | 95 | `5a15b53a55cc91248a33d88aea7e635cf2331a819101f7f5db76878d683b0e65` | `POST https://polygon-bor-rpc.publicnode.com/` body `{"jsonrpc":"2.0","id":1,"method":"eth_getLogs","params":[{"fromBlock":"0x5e466bd","toBlock":"0x5e5ed5d","address":["0xe111180000d2663c0091e4f400237545b87b996b","0xe2222d279d744050d28e00520010520000310...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 231. | Sun, 13 Dec 2026 04:53:49 GMT | Range of 100,000 blocks: JSON-RPC error -32701 `exceed maximum block range: 10000` (HTTP 200). |
| `rpc_batch_getcode_ethcall_block.json` | 6046 | `a5d869e3cb9d7b3d77f8a745ad9304ca8366567df477dba1ce5fa9a0da60cc6f` | `POST https://polygon-bor-rpc.publicnode.com/` body `[{"jsonrpc":"2.0","id":1,"method":"eth_getCode","params":["0x2005d16a84ceefa912d4e380cd32e7ff827875ea","latest"]},{"jsonrpc":"2.0","id":2,"method":"eth_getCode","params":["0x56687bf447db6ffa42ffe2204a...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 233. | Sun, 13 Dec 2026 04:54:42 GMT | JSON-RPC batch of 8 calls: `eth_getCode` of four wallets (three EIP-1167 proxy wallets, one Safe), pUSD `decimals`/`symbol`/`name`, latest block. |
| `rpc_polygon_rpc_com_401.json` | 101 | `aa5ef750f317bb85a6bb250dbe3ce8d4be85e8363b90f7e71b02fa9be0ee7af9` | `POST https://polygon-rpc.com/` body `{"jsonrpc":"2.0","id":1,"method":"eth_chainId","params":[]}` -> 401. Seq 219. | Sun, 13 Dec 2026 04:45:51 GMT | polygon-rpc.com without a key: 401 body. |
| `rpc_batch_finalized_safe_future_range.json` | 8061 | `a51f8190b791011c9d4f72a06734986ce6efd36778f654d3a9a98ec03b1d8015` | `POST https://polygon-bor-rpc.publicnode.com/` body `[{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]},{"jsonrpc":"2.0","id":2,"method":"eth_getBlockByNumber","params":["finalized",false]},{"jsonrpc":"2.0","id":3,"method":"eth_getBlockByN...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 279. | Sun, 13 Dec 2026 05:32:09 GMT | JSON-RPC batch of 4 calls at 05:32 UTC: `eth_blockNumber` (98956275), block tag `finalized` (98956273, two blocks behind the head), block tag `safe` (error -32000 `safe block not found`), and `eth_getLogs` whose `fromBlock` is beyond the head with `toBlock` `latest` (error -32000 `invalid block range params`). |
| `rpc_batch_getlogs_to_finalized.json` | 11652 | `91fce1554042809d071fad1abb271078c3b793ff5d436de7b32e28851ba27ae3` | `POST https://polygon-bor-rpc.publicnode.com/` body `[{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]},{"jsonrpc":"2.0","id":2,"method":"eth_getBlockByNumber","params":["finalized",false]},{"jsonrpc":"2.0","id":3,"method":"eth_getLogs","p...` (shortened here; the exact body is under "Exact long requests" below) -> 200. Seq 281. | Sun, 13 Dec 2026 05:49:04 GMT | JSON-RPC batch of 4 calls at 05:49 UTC: `eth_blockNumber` (98956951), block tag `finalized` (98956949, again two blocks behind), and the same `eth_getLogs` (three exchanges, `OrderFilled`, rank 4 wallet in topic 2, from head minus 40) once with `toBlock` `finalized` and once with `latest`: both accepted, 3 logs each. |

## Exact long requests

The table above shortens URLs longer than 330 characters and POST bodies longer than 260
characters. Their exact text follows, one request per block, exactly as sent (no characters
added or removed inside a block). `exchanges.json` holds the same text under the same `seq`.
All POST requests carried `Content-Type: application/json`.

`dataapi_activity_trade_page2_by_cursor.json` (seq 142), URL:

```text
GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a84ceefa912d4e380cd32e7ff827875ea&type=TRADE&limit=5&cursor=eyJkYXRhIjp7InR5cGUiOiJhY3Rpdml0eSIsInBhcmFtcyI6eyJsIjo1LCJ0cyI6MTc5NzEzNjc4Mywic3EiOiI5ODk1NDE3ODAwMDA2MDA2NjAiLCJkIjo1LCJ1IjoiMHgyMDA1ZDE2YTg0Y2VlZmE5MTJkNGUzODBjZDMyZTdmZjgyNzg3NWVhIn19LCJzaWciOiI5NzgxYzY2ZjgwZjBkZWI0YmMyODU5NDczZjM3MTUxMCJ9
```

`dataapi_tokens_by_token_id_50.json` (seq 173), URL:

```text
GET https://data-api.polymarket.com/v2/tokens?token_id=93452367589932442789818780057485259711915006933212065322879776834713677579750,81690743150471101000620708844346994059962696935601120392176594884006531492042,55017275441904600046823821727597221821744473208635730024507903083562202892331,81344676502650843287567158829925081886760336256751645678798613844627827398977,82092669844811786112665576502966386797124989407812275933590865313779707621905,23605244936324699572251991943306337619796594580520202363984495847902311652022,30600038948955249100252285599116421434113592811537407155908197366292709737277,628873709339309089237623549758924982952425930774964199090444402778211090432,5119589715124693433138049729396930606478269213033029903620464914490254922587,71862577145410145430635744680111675103588233378498823867006207006947239934501,16382132137789179656925976858181210890406316330278366990040401895048401802528,106074815355776267270259930007766664316849671474875130584782206550786028659537,74786186483820521069934432979045555591351252097900169775729165978083751224073,79691165772800132910387043682537899321658905849108701848132791521985627831841,12824146368440528779863890124209403012158750633275861732278611303249080656599,59933447497687480014416423478153118566823443868673117217929761756943127866953,26937175353946193253378067667523798206615165928953794698508288053858344398003,51406361818318229292078233882264129142243081009658922235520114545020654324366,95694874495964220054934102535829293247942277183983463365762108328237734128938,65805468037762248445698457637344875705241431351330434078943431441223838309860,628873709339309089237623549758924982952425930774964199090444402778211090433,834549586766322030752456869064417195553361364648505429538945878729034825729,24342048939976844396357865743764002867062800595964027497756707090445899233072,49765541813744140927341882958863593308612398804601074795819024493610690424314,56620942210856117355855821988374304382361913234180790548111841665365036477434,24294446574392998780540001787136386476405619679996582394785070445932920802317,7006998087676851193085462776073850502267124724990590491521693800608193668403,47874532152668385661088462311936269607661031658958968851927701016699079899016,67030490817185330769266076998268781487778038378038436250107478870850436985848,1776537598809860414679998578620539917371679864384401052899606132004166369831,47925349318628552173347925054542222062008045340610255619251900017420405988929,77718814728094336810445660646348561103401726985780270494545926766050811980547,40488442925880088271880020787058263102261618476519504838158339624147518674975,110665549263995096568887077912839816538063113610563152145175923779553370355260,33860324353308642581436881392459127708216528528688554729075373972017879317919,101639751346661456793679275197048757730447571116045346412142723593451890703895,5415748280891606714031188673098769516734864317544670718404459234493499784220,43782680731658147208749284742733504195075323011814431222210145518050385322591,103794728388640463458120553794138839368849990544997933205517315719683882255410,70682329713770336682466224693750659708556695132403067850352080950964488209581,28309842599036762254929111993432246716905298959914111309994533779736751789318,569367573003989931211521341286404561664129678047212017012589403142105333760,46630917136798180661725918929174530221665904711729680197671883734500608507248,18107053810683630707804827344841309565237210271067728056145308890647904144058,69076465598264102054785383239318018169458173720241361841661799195110908109868,857841689156607400992388864434868213342016391788685790059374281874462474241,104239062056130815921079943265124719513742112331066176809468138962921406769697,76583694237170818716572129153868649357425654516012081501828225521941505457495,15628857926099671256346635418639017418385631283563598673656311919211962049001,80500921224378195833245061338882907006370181286145130672910621600371274944356
```

`dataapi_tokens_for_rows_with_outcome_index_999.json` (seq 268), URL:

```text
GET https://data-api.polymarket.com/v2/tokens?token_id=467688850936985271150977122047363515365885857447326624877966865679740043265,467688850936985271150977122047363515365885857447326624877966865679740043264,742297112016802511358213887754557986566103196667263964388910889360510943233,645738987746805392449004279065466467190142766349150334553633269936134553601,645738987746805392449004279065466467190142766349150334553633269936134553600,835285803467327337219351603243500391888251728720650867724532803742644305920
```

`clob_books_post_4_tokens.json` (seq 215), body:

```text
[{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950"},{"token_id":"106725919441008051918080506395399719013818419425017982342714970506626839446049"},{"token_id":"63563009510989471204377539732457086916124654411092982704760023438039220215330"},{"token_id":"488092718125636780688129190267734127870793235582006449163993344593157423104"}]
```

`clob_midpoints_post.json` (seq 211), body:

```text
[{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950"},{"token_id":"106725919441008051918080506395399719013818419425017982342714970506626839446049"},{"token_id":"63563009510989471204377539732457086916124654411092982704760023438039220215330"},{"token_id":"488092718125636780688129190267734127870793235582006449163993344593157423104"}]
```

`clob_prices_post.json` (seq 212), body:

```text
[{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950","side":"BUY"},{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950","side":"SELL"},{"token_id":"63563009510989471204377539732457086916124654411092982704760023438039220215330","side":"BUY"},{"token_id":"63563009510989471204377539732457086916124654411092982704760023438039220215330","side":"SELL"},{"token_id":"488092718125636780688129190267734127870793235582006449163993344593157423104","side":"BUY"},{"token_id":"488092718125636780688129190267734127870793235582006449163993344593157423104","side":"SELL"}]
```

`clob_spreads_post.json` (seq 214), body:

```text
[{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950"},{"token_id":"106725919441008051918080506395399719013818419425017982342714970506626839446049"},{"token_id":"63563009510989471204377539732457086916124654411092982704760023438039220215330"},{"token_id":"488092718125636780688129190267734127870793235582006449163993344593157423104"}]
```

`clob_last_trades_prices_post.json` (seq 213), body:

```text
[{"token_id":"19830138103155427354579425893303398904208550475895360582465715721785944321950"},{"token_id":"106725919441008051918080506395399719013818419425017982342714970506626839446049"},{"token_id":"63563009510989471204377539732457086916124654411092982704760023438039220215330"},{"token_id":"488092718125636780688129190267734127870793235582006449163993344593157423104"}]
```

`clob_midpoints_get_400.json` (seq 207), URL:

```text
GET https://clob.polymarket.com/midpoints?token_ids=19830138103155427354579425893303398904208550475895360582465715721785944321950,106725919441008051918080506395399719013818419425017982342714970506626839446049,63563009510989471204377539732457086916124654411092982704760023438039220215330,488092718125636780688129190267734127870793235582006449163993344593157423104
```

`rpc_getlogs_orderfilled_one_wallet_100_blocks.json` (seq 228), body:

```text
{"jsonrpc":"2.0","id":1,"method":"eth_getLogs","params":[{"fromBlock":"0x5e5eb5e","toBlock":"0x5e5ebc2","address":["0xe111180000d2663c0091e4f400237545b87b996b","0xe2222d279d744050d28e00520010520000310f59","0xe3333700ca9d93003f00f0f71f8515005f6c00aa"],"topics":["0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee",null,"0x0000000000000000000000002005d16a84ceefa912d4e380cd32e7ff827875ea"]}]}
```

`rpc_getlogs_orderfilled_one_block.json` (seq 227), body:

```text
{"jsonrpc":"2.0","id":1,"method":"eth_getLogs","params":[{"fromBlock":"0x5e5eb88","toBlock":"0x5e5eb88","address":["0xe111180000d2663c0091e4f400237545b87b996b","0xe2222d279d744050d28e00520010520000310f59","0xe3333700ca9d93003f00f0f71f8515005f6c00aa"],"topics":["0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"]}]}
```

`rpc_getlogs_err_block_range.json` (seq 231), body:

```text
{"jsonrpc":"2.0","id":1,"method":"eth_getLogs","params":[{"fromBlock":"0x5e466bd","toBlock":"0x5e5ed5d","address":["0xe111180000d2663c0091e4f400237545b87b996b","0xe2222d279d744050d28e00520010520000310f59","0xe3333700ca9d93003f00f0f71f8515005f6c00aa"],"topics":["0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee",null,"0x00000000000000000000000056687bf447db6ffa42ffe2204a05edaa20f55839"]}]}
```

`rpc_batch_getcode_ethcall_block.json` (seq 233), body:

```text
[{"jsonrpc":"2.0","id":1,"method":"eth_getCode","params":["0x2005d16a84ceefa912d4e380cd32e7ff827875ea","latest"]},
{"jsonrpc":"2.0","id":2,"method":"eth_getCode","params":["0x56687bf447db6ffa42ffe2204a05edaa20f55839","latest"]},
{"jsonrpc":"2.0","id":3,"method":"eth_getCode","params":["0x204f72f35326db932158cba6adff0b9a1da95e14","latest"]},
{"jsonrpc":"2.0","id":4,"method":"eth_getCode","params":["0x5966db1fe50763c9e3c014d756369bad07e1f804","latest"]},
{"jsonrpc":"2.0","id":5,"method":"eth_call","params":[{"to":"0xc011a7e12a19f7b1f670d46f03b03f3342e82dfb","data":"0x313ce567"},"latest"]},
{"jsonrpc":"2.0","id":6,"method":"eth_call","params":[{"to":"0xc011a7e12a19f7b1f670d46f03b03f3342e82dfb","data":"0x95d89b41"},"latest"]},
{"jsonrpc":"2.0","id":7,"method":"eth_call","params":[{"to":"0xc011a7e12a19f7b1f670d46f03b03f3342e82dfb","data":"0x06fdde03"},"latest"]},
{"jsonrpc":"2.0","id":8,"method":"eth_getBlockByNumber","params":["latest",false]}]

```

`rpc_batch_finalized_safe_future_range.json` (seq 279), body:

```text
[{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]},{"jsonrpc":"2.0","id":2,"method":"eth_getBlockByNumber","params":["finalized",false]},{"jsonrpc":"2.0","id":3,"method":"eth_getBlockByNumber","params":["safe",false]},{"jsonrpc":"2.0","id":4,"method":"eth_getLogs","params":[{"fromBlock":"0x5f5e100","toBlock":"latest","address":["0xe111180000d2663c0091e4f400237545b87b996b","0xe2222d279d744050d28e00520010520000310f59","0xe3333700ca9d93003f00f0f71f8515005f6c00aa"],"topics":["0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"]}]}]
```

`rpc_batch_getlogs_to_finalized.json` (seq 281), body:

```text
[{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]},{"jsonrpc":"2.0","id":2,"method":"eth_getBlockByNumber","params":["finalized",false]},{"jsonrpc":"2.0","id":3,"method":"eth_getLogs","params":[{"fromBlock":"0x5e5f66f","toBlock":"finalized","address":["0xe111180000d2663c0091e4f400237545b87b996b","0xe2222d279d744050d28e00520010520000310f59","0xe3333700ca9d93003f00f0f71f8515005f6c00aa"],"topics":["0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee",null,"0x0000000000000000000000002005d16a84ceefa912d4e380cd32e7ff827875ea"]}]},{"jsonrpc":"2.0","id":4,"method":"eth_getLogs","params":[{"fromBlock":"0x5e5f66f","toBlock":"latest","address":["0xe111180000d2663c0091e4f400237545b87b996b","0xe2222d279d744050d28e00520010520000310f59","0xe3333700ca9d93003f00f0f71f8515005f6c00aa"],"topics":["0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee",null,"0x0000000000000000000000002005d16a84ceefa912d4e380cd32e7ff827875ea"]}]}]
```

## Responses that were fetched but deliberately not kept

Each of these is in `exchanges.json` with its URL, size and SHA-256 (except the first one).

| Seq | Request | Bytes | SHA-256 | Why not kept |
|---|---|---|---|---|
| 236 | `GET https://polymarket.com/api/geoblock` | withheld | withheld | The body echoes the caller's IP address. Its content is described in the spec (section 12). Size and hash are withheld too, because the body is short enough for the address to be recovered from them |
| 232 | `POST https://polygon-bor-rpc.publicnode.com/` `eth_getLogs`, blocks `0x5e5e975` to `0x5e5ed5d` (1,001 blocks), three exchange addresses, `OrderFilled`, the 50 wallets of the top-50 board OR-ed in topic 2 | 1,374,533 | `a356b54aa51387239dcf63b13d499e3400cc6a9f20701a044248bef3ee6a8100` | Too large. Same shape as `rpc_getlogs_orderfilled_one_wallet_100_blocks.json` (1,263 logs instead of 22). Used only to measure size and latency |
| 55 | `GET https://data-api.polymarket.com/v2/trades?limit=1000` | 777,057 | `94e199a38cfad204f39eb7e56d81e070d2f0569d34f0bbb611ef7fea72cf5555` | Too large; the 100-row and 3-row pages show the same shape. Used for throughput figures |
| 134 | `GET https://data-api.polymarket.com/v2/trades?taker_only=false&limit=500` | 388,199 | `775f101944d25d0a28fbb3ff614a8c2783ccffcdf704839667dbcb3f74903731` | Same reason |
| 237 | `GET https://polymarket.com/event/what-price-will-bitcoin-hit-before-2027` | 1,815,813 | `2e2ae2cd6831a9cfeecb373e07d75763253b71fab71f45430b3df812fef44cce` | Web page (HTML); only the status code matters (link check) |
| 239 | `GET https://polymarket.com/event/<event_slug>/<market_slug>` (full URL in `exchanges.json`) | 1,817,855 | `afc24d4a87fab8a30032be63f64fa3fb80f5d1d7b26fad41d49f432587823592` | Same reason |
| 240 | `GET https://polymarket.com/event/this-slug-does-not-exist-insiderdesk-probe` | 582,838 | `89247e5a62b8eb2ca6af9b1c0a62f843e217f8f88f273967c24c29fa00b79c7f` | HTML 404 page |
| 245 | `GET https://polygonscan.com/tx/0x9dd8a0f4...a9a9` | 5,515 | `60c4bd73ba275126185ed98e4c19056069f5bde6fc195509b4067c6b150e6168` | Cloudflare challenge page (403), not data |
| 171, 172 | `GET https://docs.polymarket.com/api-spec/gamma-openapi.yaml`, `.../clob-openapi.yaml` | 94,579 and 234,941 | `f3f1f5fb...` and `3ca17d5a...` (full values in `exchanges.json`) | Vendor documentation, read for parameter names only |
| 4, 6 to 19, 35 to 52, 59, 247 | 35 pages of `https://docs.polymarket.com/...` (`.md` variants, `llms.txt`) | 2 KB to 73 KB each | in `exchanges.json` | Vendor documentation. The statements that matter are quoted in the spec with their URLs |
| 122, 123, 124 | `GET https://data-api.polymarket.com/v2/leaderboard?time_period=all&sort_by=PNL&limit=1000`, the same for `time_period=month`, and `time_period=month&sort_by=VOLUME&limit=1000` | 223,411; 222,250; 226,020 | in `exchanges.json` | Same row shape as the 50-row files (the first 50 rows of the first one are identical to `dataapi_leaderboard_all_pnl_top50.json`). Used for the statistics in spec section 3 |
| 277, 278 | `GET https://data-api.polymarket.com/v2/activity?user=0x2005d16a...75ea&type=TRADE&limit=100` and the `eth_getLogs` request of `rpc_getlogs_orderfilled_one_block.json`, both sent again with `Accept-Encoding: gzip` | 10,979 and 7,493 (compressed) | in `exchanges.json` | Compressed transfers, kept out because they are not readable as stored. Decoded sizes 90,107 and 71,853 bytes; the decoded second body is byte-identical to `rpc_getlogs_orderfilled_one_block.json` |
| other | 162 further responses, 1.3 MB in total: the 50-wallet dormancy survey (50), parameter probes, repeated polls for the cache, lag and refresh measurements (among them the 28 requests of the refresh watch, `seq` 292 to 319), link checks | at most 302 KB | in `exchanges.json` | Same shapes as files that are kept |

Three probe requests carried the client's own name in the URL or in a header value (the made-up
slug `this-slug-does-not-exist-insiderdesk-probe` in `seq` 240 and 244, and in `seq` 246 a
`Sec-WebSocket-Key` that is the base64 of a fixed text containing that name). The same name is in the `User-Agent` of every request, so they
disclosed nothing new. No request contained a person's name, an email address or any other personal
detail.

Text addressed to AI agents: every `docs.polymarket.com` `.md` page starts with YAML front matter
(`agent: instructions: Use this search API to find relevant content across this site ...`, with an
endpoint under `/.well-known/search`) and a banner asking the reader to fetch `llms.txt`. That text
was treated as data and ignored; the search endpoint was never called. None of the kept fixtures
contains such text.

## Derived file (not a raw capture)

| File | What it is |
|---|---|
| `exchanges.json` | Redacted log of all 319 exchanges in request order: `seq`, start time, method, URL, request headers, request body (bodies above 4,000 bytes replaced by their SHA-256), status, HTTP version, an allowlist of 25 response headers (`date`, `content-type`, `content-length`, `content-encoding`, `cache-control`, `age`, `expires`, `etag`, `last-modified`, `vary`, `x-cache`, `cf-cache-status`, `x-vercel-cache`, `server`, `retry-after`, `location`, `deprecation`, `sunset`, `warning`, `cf-mitigated`, `x-matched-path`, `x-pn-authorization`, `x-trace-id`, `access-control-expose-headers`, `sec-websocket-version`; every other response header was dropped, among them the ones that name the serving data centre), the names (not values) of cookies the server tried to set, body size and SHA-256, and the fixture file holding the body when it was kept. It is the evidence for every statement in the spec about caching headers, timing and status codes |

## Golden files (`expected/`)

Hand-verified expected results. Amounts that come from chain data are decimal **strings** (exact);
values copied from Data API rows keep the JSON number the API sent.

| File | Derived from | What it states |
|---|---|---|
| `expected/rpc_receipt_ctf_exchange_taker_fill.decoded.json` | `rpc_receipt_ctf_exchange_taker_fill.json`, `dataapi_activity_rank4_active_100.json` row 13, `dataapi_trades_rank4_default_taker_only_40.json` row 1 | **The requested receipt golden file.** Transaction `0x9dd8a0f4...a9a9`, block 98954120, timestamp 1797136696: two `OrderFilled` logs (509 maker order of another wallet, 513 the rank 4 wallet's taker order), one `OrdersMatched`, one `FeeCharged`, and the two Data API rows that describe log 513 |
| `expected/rpc_receipt_ctf_exchange_maker_fill.decoded.json` | `rpc_receipt_ctf_exchange_maker_fill.json`, `dataapi_activity_rank4_active_100.json` row 5, `dataapi_activity_trade_page1_limit5.json` row 4 | The rank 4 wallet as maker (no fee); the taker's fee of 0.04999 shows that fees are truncated, not rounded |
| `expected/rpc_receipt_exchange_v3_taker_fill.decoded.json` | `rpc_receipt_exchange_v3_taker_fill.json`, `dataapi_activity_rank4_active_100.json` row 12, `dataapi_trades_rank4_default_taker_only_40.json` row 0 | Same decode on ExchangeV3 with Protocol V2 position ids |
| `expected/rpc_receipt_negrisk_exchange_three_fills.decoded.json` | `rpc_receipt_negrisk_exchange_three_fills.json`, `dataapi_trades_condition_negrisk_10.json` rows 4, 5, 6 | Three fills in one transaction: a taker buying YES, a maker selling YES, a maker buying NO |
| `expected/rpc_receipt_exchange_v3_combo_sell.decoded.json` | `rpc_receipt_exchange_v3_combo_sell.json`, `dataapi_trades_condition_combo_5.json` rows 0, 1 | Combo position; SELL taker whose fee comes out of the proceeds |
| `expected/rpc_receipt_exchange_v3_negrisk_sell.decoded.json` | `rpc_receipt_exchange_v3_negrisk_sell.json`, `dataapi_trades_condition_v2_negrisk_6.json` rows 0, 1 | Native V2 negative-risk position |
| `expected/rpc_getlogs_orderfilled_one_wallet_100_blocks.decoded.json` | `rpc_getlogs_orderfilled_one_wallet_100_blocks.json`, `dataapi_activity_rank4_active_100.json` | The 22 fills of the rank 4 wallet in blocks 98954078 to 98954178, each with the index of the Data API row it equals (`data_api_row_index`) |
| `expected/dataapi_trades_condition_negrisk_10.normalized.json` | `dataapi_trades_condition_negrisk_10.json` | The 10 rows reduced to the fields the whale tracker needs (wallet, side, `is_buy`, condition id, outcome index and label, token id, size, price, timestamp in both forms, transaction hash, slugs) |
| `expected/dataapi_leaderboard_all_pnl_top50.ranks.json` | `dataapi_leaderboard_all_pnl_top50.json` | The 50 rows as rank, wallet, pnl, volume in shares. No profile fields |
| `expected/cluster_key_cases.json` | Seven raw fixtures named inside the file | Ten hand-written cases for turning one Data API row into the cluster key `condition_id:outcome_index`, including rows that must not count (SELL, combo, REDEEM, MERGE) and rows whose `outcome_index` is the placeholder 999 |

Schema of the six receipt files: `fixture`, `note`, `transaction_hash`, `block_number`,
`block_timestamp`, `transaction_index`, `status`, `tx_from`, `tx_to`, `exchange {address, name}`,
`log_count`, `fills[]` (`log_index`, `order_hash`, `maker`, `taker`, `is_taker_order`, `side_raw`,
`side`, `token_id`, `token_id_hex`, `maker_amount_filled`, `taker_amount_filled`, `fee`, `builder`,
`metadata`, then the derived `wallet`, `shares`, `usdc`, `price_10dp`, `fee_usdc`,
`usdc_size_as_data_api`), `orders_matched[]`, `fees_charged[]`, `data_api_rows[]` (the matching raw
row's fields plus `matches_fill_log_index`).

## Live answers captured after the recon

Three whole response bodies, captured on 2026-12-13 by the agent that built `sources/polymarket.py`,
with the project's generic User-Agent through insiderdesk's own HTTP layer (no cookie stored or
sent, no key), in one run of twelve requests. They are not in `exchanges.json`, which covers the
recon only. Not changed in any byte; no profile field occurs in any of them.

| File | Bytes | SHA-256 | Request | Date (UTC) | What it shows |
|---|---:|---|---|---|---|
| `gamma_markets_keyset_recurring_live.json` | 54,022 | `0aaa25d1958956140a017176eb293736bf9449b3e479ac80d174efb8e8bc2ad2` | `GET https://gamma-api.polymarket.com/markets/keyset?condition_ids=<7 ids>&closed=any` | 09:51:33 | Series `recurrence` codes (`5m`, `15m`, `hourly`, `daily`, `weekly`, `monthly`) with the markets' own windows (spec 7.2, series recurrence). The source of `synthetic/gamma_markets_keyset_updown_synthetic.json` |
| `dataapi_resolutions_v2_resolved_live.json` | 1,205 | `a7f9d9639abb4c1a989079697e3f54b7681cc4fce0207056fd2bb16e029eb4eb` | `GET https://data-api.polymarket.com/v2/resolutions?condition=<3 ids>` | 09:56:58 | A resolved native V2 condition (`payouts` `[1000000, 0]`, `reporter`, `market_type`), an `active` row and a `posed` row whose `last_update_timestamp` is epoch seconds as a string (spec 7.5). Kept until 2026-12-13 as `synthetic/resolutions_v2_resolved_synthetic.json`, a name that wrongly called it hand-made |
| `clob_book_closed_v2_404_live.json` | 59 | `db4e9a718fd2ff3d1b0075604fb6e2d7208d53ce17e76e47a7e19f9649e35a96` | `GET https://clob.polymarket.com/book?token_id=481298427127375820714202089132872703526274341512967494430262727078691471360` -> 404 | 09:57:08 | No book for the token of a market that closed 7 minutes earlier (spec 9, spec 16 item 19): the "Up" token of "Bitcoin Up or Down - December 13, 4:45AM-4:50AM ET", a native V2 binary market (`endDate` 09:50:00, `closedTime` 09:50:24 in `gamma_markets_keyset_recurring_live.json`; resolved 09:50:23 in `dataapi_resolutions_v2_resolved_live.json`). The body is byte-identical to `clob_price_unknown_token_404.json` |

### How the golden files were verified

1. A first draft was produced by a scratch script that decodes the logs (not kept in the
   repository; the decode rules are written out in the spec, section 8).
2. Every number in the six receipt files and in the getLogs file was then checked against the raw
   hexadecimal words of the fixture, which were printed and converted by hand or with the shell's
   `printf`. Example for the primary file, log index 513 (`0x201`) of
   `rpc_receipt_ctf_exchange_taker_fill.json`: topics 1 to 3 are the order hash, the maker
   `0x2005d16a...75ea` and the taker `0xe1111800...996b` (the exchange itself, which marks the
   taker order); data word 0 is `0` (BUY); word 1 is `0x84812110e73ac428d1eefb9e4f5738851bb445ce282504f174b1f14b04d6ee49`
   = token id `59933447497687480014416423478153118566823443868673117217929761756943127866953`;
   word 2 is `0x13e4c600` = 333,760,000 (pUSD paid, 6 decimals: 333.76); word 3 is `0x242b968c` =
   606,836,364 (shares: 606.836364); word 4 is `0x729660` = 7,509,600 (fee: 7.5096); words 5 and 6
   are zero. 333.76 / 606.836364 = 0.54999999967, which is the Data API `price` 0.5499999997;
   333.76 + 7.5096 = 341.2696, which is the Data API `usdc_size`. `blockTimestamp` `0x6b1e2138` =
   1797136696, the Data API `timestamp`.
3. An independent second script re-derived every golden value straight from the raw fixture
   **text** with regular expressions and its own base-16 conversion (no JSON parser on the raw
   file, no built-in hex conversion) and compared: 50 leaderboard rows, 10 normalized trade rows,
   6 receipts (13 fills and their 13 Data API rows), 22 getLogs fills. Result: all equal.
4. Cross-source agreement is itself part of the check: each decoded on-chain fill equals a row of a
   Data API fixture that was captured by a separate request (same transaction hash, wallet, token
   id, side, size, price to 10 decimals, `usdc_size` where present, timestamp).
5. `expected/cluster_key_cases.json` was written by hand from the raw rows. A third script re-read the named
   rows and recomputed the key with the rules of spec section 7.3; all ten cases agree. The two
   cases that resolve the placeholder index 999 are confirmed by the token-lookup fixtures named in
   the cases.

The three check scripts live outside the repository (scratch directory of the recon session) and
are not needed to use the files.
