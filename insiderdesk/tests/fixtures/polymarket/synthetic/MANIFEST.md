# Hand-made Polymarket test cases

These files are not raw captures. Each one was made on 2026-12-13 for `tests/test_polymarket.py`,
for a case that no raw capture in the parent folder shows: from a raw capture there, or (the two
Gamma files and the resolutions file) from a live response captured the same day with the project
User-Agent. Every change to a source is listed below; everything else is copied value for value,
numbers with their served text. Profile fields (`name`, `pseudonym`, `bio`, `profile_image`,
`profile_image_optimized`) are empty strings in every file whose rows have them. No file holds a
cookie, a token or a contact address.

## activity_unreadable_rows_synthetic.json

A `/v2/activity` page (`has_more` false) with rows the parser must report as unreadable instead
of raising or guessing (the service changes on 2026-12-14). Sources:
`dataapi_activity_rank4_active_100.json` rows 0, 1 and 2.

| Row | Source row | Change | Expected reason |
|---|---|---|---|
| 0 | 0 | none (a normal fill) | read as a fill |
| 1 | 0 | `transaction_hash` set to `""` | `no_transaction_hash` |
| 2 | 1 | `transaction_hash` removed | `no_transaction_hash` |
| 3 | 1 | `side` set to `"HOLD"` | `bad_side` |
| 4 | 1 | `type` set to `"SETTLEMENT"` | `unknown_type` |
| 5 | 1 | extra field `"settlement_id": "s-1"` | `unknown_field` |
| 6 | 1 | `size` set to the string `"abc"` | `bad_size` |
| 7 | 1 | `price` set to `0.0` | `bad_price` |
| 8 | 2 (a V2 token whose low byte is 0) | `outcome_index` set to `1` | `outcome_index_conflict` |
| 9 | 1 (a CTF token) | last two hex digits of `condition_id` removed (62 digits, a combo sign) | `combo_signs_disagree` |
| 10 | 1 | `timestamp` served as a string | `bad_timestamp` |
| 11 | none | the JSON string `"not a row"` | `not_an_object` |
| 12 | 1 | `usdc_size` set to `-1.0` | `bad_usdc_size` |

## trades_healed_rows_synthetic.json

A `/v2/trades` page holding two rows as they would look once their `outcome_index` 999
placeholder has healed (spec 4.6: seen at age 2 to 3 seconds, labelled 14 to 17 seconds later; no
raw capture holds the same row in both states).

| Row | Source | Change |
|---|---|---|
| 0 | `dataapi_trades_global_13_with_ctf_rows_index_999.json` row 2 (CTF token) | `outcome_index` 999 -> 1 and `event_slug` "" -> `nba-den-uta-2026-12-12`, both from `dataapi_tokens_for_ctf_rows_with_outcome_index_999.json` |
| 1 | `dataapi_trades_global_taker_only_false_100.json` row 0 (V2 token) | `outcome_index` 999 -> 1 and `event_slug` "" -> `hype-updown-5m-1797137700`, both from `dataapi_tokens_for_rows_with_outcome_index_999.json` |

## activity_identical_rows_page1_synthetic.json, activity_identical_rows_page2_synthetic.json, activity_identical_rows_single_page_synthetic.json

The four maker rows of wallet `0xbd0f6c867e2a852807ef8fcdd76d696053da48fd` in transaction
`0xe6f6232b...b264` (`dataapi_trades_global_taker_only_false_100.json` rows 98, 97, 90, 89, in
that order: ascending log order, the order of `sort_direction=ASC`). Rows 97 and 98 are identical
in every field (spec 4.3). Changes: each row gets `"type": "TRADE"` and a `usdc_size` equal to
`size * price` rounded to 6 decimals (a maker fill pays no fee, spec 4.3), so that it has the shape
of a `/v2/activity` row; no activity capture holds identical rows. Page 1 holds row 98 with
`has_more` true and the made-up cursor `synthetic-cursor-1`; page 2 holds rows 97, 90, 89 with
`has_more` false; the single page holds all four. The page split falls between the two identical
rows.

## gamma_markets_keyset_updown_synthetic.json

Trimmed from the live answer to
`GET https://gamma-api.polymarket.com/markets/keyset?condition_ids=<7 ids>&closed=any`
(200, 2026-12-13T09:51:33Z, sent with the project User-Agent). Kept: five of the seven markets
(`btc-updown-5m-1797155100`, `btc-updown-15m-1797155100`, `btc-updown-1h-1797152400`,
`highest-temperature-in-munich-on-december-13-2026-7c`,
`will-anthropic-have-the-best-ai-model-at-the-end-of-december-2026`) and, of each, only `id`,
`question`, `conditionId`, `slug`, `startDate`, `endDate`, `eventStartTime`, `createdAt`,
`closed`, `acceptingOrders`, `liquidity`, `volume`, `negRisk`, `version`, `closedTime`,
`resolutionStatus`, `clobTokenIds`, `outcomes` (where served) and, of its event, `slug`,
`seriesSlug` and the `slug`, `seriesType`, `recurrence` of each series. Values are unchanged. The
full response can be promoted to a raw fixture by the main session. As served, the 15-minute
market has no `volume` field (it had not traded yet) and the closed 5-minute market has
`liquidity` `"0"`.

## gamma_market_two_series_synthetic.json

The first market of `gamma_markets_keyset_updown_synthetic.json` with a second, made-up series
(`synthetic-daily-series`, recurrence `daily`) added to its event, to show that two series that
disagree give no recurrence at all. No served market had two series.

## clob_book_one_sided_synthetic.json

`clob_book_binary_yes.json` with its `asks` array emptied (`[]`); everything else, including the
74 bid levels, is unchanged. An empty side must give `None` for that side (spec 9); no raw book
capture has an empty side.

## resolutions_v2_resolved_synthetic.json

A verbatim copy of the live answer to
`GET https://data-api.polymarket.com/v2/resolutions?condition=<3 ids>` (200,
2026-12-13T09:56:58Z, sent with the project User-Agent), not changed in any byte. It is here
because `dataapi_resolutions_by_condition.json` has no resolved native V2 condition: its first row
is the BTC 5-minute up/down market of 09:45-09:50 UTC, `resolved` with `payouts`
`[1000000, 0]` and a `reporter` field the spec does not list; the others are an `active` row and a
`posed` row whose `last_update_timestamp` is epoch seconds as a string. It can be promoted to a raw
fixture by the main session.

## resolutions_two_rows_one_condition_synthetic.json

`dataapi_resolutions_by_condition.json` with its third row (the resolved condition
`0x3add6be7...e6661`) appended a second time at the end, unchanged. The route serves one row per
condition (OpenAPI); two rows for one condition cannot be told apart and must be an error.
