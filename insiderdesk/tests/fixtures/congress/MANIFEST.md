# Fixtures for source `congress` (roster, committees, name matching, sector mapping)

Everything here was captured on **2026-12-13** between 05:49 and 06:39 UTC by the live recon for
`docs/sources/congress.md`. Times below are UTC on that day.

## Conventions

- Raw fixtures are the response body exactly as received (byte for byte), one file per request. All requests
  were `GET` with the single request header `User-Agent: insiderdesk-dev/0.1 (public filings research tool)`,
  no cookies, no body, and no query parameters other than those visible in the URL. The one exception is
  marked in its row (`Accept-Encoding: gzip`).
- `<file>.headers.txt` next to a raw fixture holds the response headers of that same request. The first line,
  `HTTP/1.1 200 Connection Established`, is the local proxy's answer to CONNECT; the server's status line
  follows the blank line. The two files under `jurisdiction/` have no header file on purpose (the responses
  set bot-manager cookies, which are not worth keeping).
- A file whose name contains `.slice` or `.derived` is **not** a server response. Each one is explained under
  "Slices and derived files" with the full URL, size and SHA-256 of what it was cut from.
- `expected/` holds golden files. How each was verified is stated under "Golden files".
- No script lives in this directory. The scripts that produced the slices and assembled the golden files stayed
  in the recon scratch space; the golden content was checked by reading, as described below.
- Nothing in these files was found to contain text addressed to an automated reader. They are data.

## Raw fixtures

### `roster/`

| File | Bytes | Request (GET) | Time | Case represented |
|---|---:|---|---|---|
| `legislators-current.json` | 1,470,654 | `https://unitedstates.github.io/congress-legislators/legislators-current.json` | 05:50:34 | Current members of both chambers, 539 records (439 `rep` including 6 non-voting members, 100 `sen`). Shows: a member who changed chamber on 2026-11-30 (H001082, last term `sen`, earlier terms `rep`); special-election and appointment terms (`how`); the one term that ends before 2027-01-03 (H001104, `end` 2026-12-15, `end-type`); surname/official_full disagreement (G000608); accents as `\uXXXX` escapes; 12 at-large or delegate seats as `district` 0. |
| `legislators-current.csv` | 182,601 | `https://unitedstates.github.io/congress-legislators/legislators-current.csv` | 05:50:35 | Same 539 people as a flat 36-column CSV (CRLF, UTF-8, no BOM): current term only, no term dates. Kept to show that the CSV cannot drive date-aware matching. |
| `committees-current.json` | 74,732 | `https://unitedstates.github.io/congress-legislators/committees-current.json` | 05:50:39 | 49 committees (23 house, 21 senate, 5 joint) with 181 subcommittees; `thomas_id` 4 characters, subcommittee `thomas_id` 2 digits. Shows upstream quirks: SSFI `jurisdiction_source` pointing at another committee's site, HSAG `jurisdiction` without source, committees with no jurisdiction text at all. |
| `committee-membership-current.json` | 482,605 | `https://unitedstates.github.io/congress-legislators/committee-membership-current.json` | 05:49:57 | 230 keys (49 committees + 181 subcommittees, key = committee id + subcommittee id), 3,915 rows. Shows: `title` variants (Chair / Chairman / Ranking Member / Vice Chair / Ex Officio), `chamber` on joint committees only, and a stale assignment: H001082 is a senator since 2026-11-30 but is still listed on HSWM, HSWM02, HSWM05; two members seated in autumn 2026 have no rows. |

### `house_index/`

| File | Bytes | Request (GET) | Time | Case represented |
|---|---:|---|---|---|
| `2026FD.zip` | 67,954 | `https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2026FD.zip` | 05:54:00 | House Clerk yearly index for 2026 (2026FD.txt tab-separated + 2026FD.xml): 1,922 rows with filing dates 2026-01-01 to 2026-12-10, 512 PTR rows (FilingType P) under 115 distinct name keys. Input of `expected/house_index_2026_to_bioguide.json`. Byte-identical to `tests/fixtures/house/index/2026FD.zip`. |
| `2025FD.zip` | 107,686 | `https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2025FD.zip` | 06:38:10 | House Clerk yearly index for 2025 as served today (still being appended to: filing dates run from 2025-01-01 to 2026-12-09): 2,981 rows, 515 PTR rows under 109 name keys. Used out-of-sample for the matcher and as input of `expected/house_index_2025_hard_cases_to_bioguide.json`. Byte-identical to `tests/fixtures/house/index/2025FD.zip`. |

### `sec/`

| File | Bytes | Request (GET) | Time | Case represented |
|---|---:|---|---|---|
| `CIK0000936468.json` | 149,194 | `https://data.sec.gov/submissions/CIK0000936468.json` | 06:03:23 | Sector example 1, defense: Lockheed Martin, `sic` 3760, tickers [LMT]. |
| `CIK0000036104.json` | 161,484 | `https://data.sec.gov/submissions/CIK0000036104.json` | 06:05:03 | Sector example 2, banking: U.S. Bancorp, `sic` 6021; several tickers (common stock plus preferred series) in `tickers`. |
| `CIK0000078003.json` | 145,943 | `https://data.sec.gov/submissions/CIK0000078003.json` | 06:03:36 | Sector example 3, pharmaceuticals: Pfizer, `sic` 2834. |
| `CIK0001045810.json` | 160,003 | `https://data.sec.gov/submissions/CIK0001045810.json` | 06:03:38 | Sector example 4, semiconductors: NVIDIA, `sic` 3674. |
| `CIK0000027904.json` | 154,601 | `https://data.sec.gov/submissions/CIK0000027904.json` | 06:03:39 | Sector example 5, airlines: Delta Air Lines, `sic` 4512. |
| `CIK0002115436.json` | 10,867 | `https://data.sec.gov/submissions/CIK0002115436.json` | 06:05:02 | Sector example 6, oil and gas: ExxonMobil Holdings Corp, `sic` 2911, tickers [XOM]. A new registrant (short `filings.recent`) that now carries the ticker of a much older company. |
| `CIK0000034088.json` | 162,976 | `https://data.sec.gov/submissions/CIK0000034088.json` | 06:03:37 | Edge: the old Exxon Mobil Corp registrant, `sic` 2911 but `tickers: []` and `exchanges: []`. A CIK cached for XOM before the reorganisation now has no ticker. |
| `CIK0001679788.json` | 159,118 | `https://data.sec.gov/submissions/CIK0001679788.json` | 06:03:40 | Edge: Coinbase, `sic` 6199 'Finance Services' with `ownerOrg` '09 Crypto Assets' (the only crypto signal in the record). |
| `CIK0000884394.json` | 49,573 | `https://data.sec.gov/submissions/CIK0000884394.json` | 06:03:41 | Edge: SPDR S&P 500 ETF Trust, `entityType` 'other', `sic` '' and `sicDescription` '' (empty strings, not null). |
| `CIK0001980994.json` | 13,886 | `https://data.sec.gov/submissions/CIK0001980994.json` | 06:21:29 | Edge: iShares Bitcoin Trust ETF, `entityType` 'operating', `sic` 6221 'Commodity Contracts Brokers & Dealers', `ownerOrg` '09 Crypto Assets'. Requested with `Accept-Encoding: gzip` (curl --compressed): the header file shows `content-encoding: gzip`, `content-length: 3438`; the body saved here is the decoded JSON (13,886 bytes). |
| `errors/404_unknown_cik_CIK0000000000.json` | 301 | `https://data.sec.gov/submissions/CIK0000000000.json` | 06:05:03 | Error: unknown CIK. HTTP 404, S3 XML `<Error><Code>NoSuchKey</Code>` body served with `content-type: application/json`. |
| `errors/404_unpadded_cik_CIK936468.json` | 297 | `https://data.sec.gov/submissions/CIK936468.json` | 06:05:04 | Error: valid CIK without zero padding. Same 404 as an unknown CIK: the 10-digit padding is mandatory. |
| `errors/404_files_company_tickers.json` | 317 | `https://data.sec.gov/files/company_tickers.json` | 06:05:05 | Error: the ticker file does not exist on data.sec.gov (it lives on www.sec.gov, which this project does not call). HTTP 404, `cache-control: max-age=0, no-cache, no-store`. |

### `efts/`

| File | Bytes | Request (GET) | Time | Case represented |
|---|---:|---|---|---|
| `keysTyped_XOM.json` | 1,886 | `https://efts.sec.gov/LATEST/search-index?keysTyped=XOM` | 06:04:22 | Ticker to CIK: top hit `_id` 2115436 (new ExxonMobil registrant), `_source.tickers` 'XOM'. |
| `keysTyped_NVDA.json` | 699 | `https://efts.sec.gov/LATEST/search-index?keysTyped=NVDA` | 06:04:38 | Ticker to CIK: single-ticker registrant, one strong hit. |
| `keysTyped_JPM.json` | 2,316 | `https://efts.sec.gov/LATEST/search-index?keysTyped=JPM` | 06:04:38 | Ticker to CIK: registrant with many tickers; `_source.tickers` is one comma-separated string. |
| `keysTyped_BRK.B.json` | 509 | `https://efts.sec.gov/LATEST/search-index?keysTyped=BRK.B` | 06:04:39 | Class share written with a dot: `hits.total.value` 0. Dots must be turned into hyphens. |
| `keysTyped_BRK-B.json` | 2,509 | `https://efts.sec.gov/LATEST/search-index?keysTyped=BRK-B` | 06:04:40 | Class share written with a hyphen: hit `_id` 1067983. |
| `keysTyped_SPY.json` | 2,210 | `https://efts.sec.gov/LATEST/search-index?keysTyped=SPY` | 06:04:41 | ETF that is its own registrant: hit `_id` 884394. |
| `keysTyped_lmt.json` | 1,905 | `https://efts.sec.gov/LATEST/search-index?keysTyped=lmt` | 06:04:42 | Lower-case input: same top hit as upper case (`_id` 936468). |
| `keysTyped_ZZZZQQ.json` | 514 | `https://efts.sec.gov/LATEST/search-index?keysTyped=ZZZZQQ` | 06:04:43 | No match: `hits.total.value` 0, `hits.max_score` null, `hits.hits` []. |
| `keysTyped_V.json` | 2,541 | `https://efts.sec.gov/LATEST/search-index?keysTyped=V` | 06:20:30 | One-letter ticker: correct registrant first (`_id` 1403161) but the runner-up score is high ('MKC, MKC-V'); a score threshold is not safe, exact ticker membership is. |
| `keysTyped_QQQ.json` | 1,296 | `https://efts.sec.gov/LATEST/search-index?keysTyped=QQQ` | 06:25:47 | Fund ticker that the entity index does not carry: 4 hits, none has QQQ in `_source.tickers`. The top hit is an unrelated fund with ticker QQQX; the trust itself (`_id` 1067839, 'INVESCO QQQ TRUST, SERIES 1') is third, matched by name only, with no `tickers` field. |
| `keysTyped_XLE.json` | 1,009 | `https://efts.sec.gov/LATEST/search-index?keysTyped=XLE` | 06:25:48 | Fund-series ticker (a series of a multi-fund trust): 3 hits, all unrelated entities whose names start with the same letters, none with a `tickers` field. |

### `jurisdiction/`

| File | Bytes | Request (GET) | Time | Case represented |
|---|---:|---|---|---|
| `houserules119thupdated.pdf` | 333,623 | `https://rules.house.gov/sites/evo-subsites/rules.house.gov/files/documents/houserules119thupdated.pdf` | 06:16:21 | Rules of the House of Representatives, 119th Congress. Rule X clause 1 (a) to (t) is the jurisdiction text quoted in `docs/sources/committee_sectors.draft.yaml`. Found through https://rules.house.gov/rules-and-resources (301 to /resources). Response headers: `last-modified: Tue, 21 Jan 2025 14:59:20 GMT`, `etag: "51737-62c389f260b40"`. |
| `rules-of-the-senate.html` | 362,857 | `https://www.rules.senate.gov/rules-of-the-senate` | 06:15:15 | Standing Rules of the Senate as published by the Senate Rules Committee. Rule XXV paragraph 1 is the jurisdiction text quoted in the draft mapping. The rule text sits inside a JavaScript string (escaped HTML) in the page, not in the visible markup. |

### Header-only captures

- `roster/legislators-historical.json.headers.txt`: Response headers of the full `legislators-historical.json` (GET https://unitedstates.github.io/congress-legislators/legislators-historical.json, 05:50:37 UTC): 13,484,000 bytes, too large to keep; see the slice below.
- `sec/CIK0000019617.json.headers.txt`: Response headers of the full JPMorgan Chase submissions response (GET https://data.sec.gov/submissions/CIK0000019617.json, 06:03:36 UTC); see the slice below.

## Slices and derived files

- `roster/legislators-historical.slice-last-term-ended-2019-01-03-or-later.json` (1,013,654 bytes, sha256 `26460101eba96e5671a8ac587ecac7acc2bf9b68c6106543bafdaaad150f043e`): SLICE of https://unitedstates.github.io/congress-legislators/legislators-historical.json (GET, 05:50:37 UTC). Full response: 13,484,000 bytes, sha256 `ed21f3d3362c957c980d330c43015e138a256fbe4a926bf192415c44c24f319f`, 12,232 records. The slice keeps the 357 records whose last term ended on or after 2019-01-03. Each kept record is the verbatim byte range of the full file; records are joined with `,\n` and wrapped in `[\n` ... `\n]`, so the slice parses as the same JSON array type. Cases inside: every member who left during the 119th Congress (resignations, deaths, moves to other offices), members who left in January 2025 and still file, a senator who served 2026-03-24 to 2026-11-30 only (A000383). (The 4 records of the full file that carry `id.bioguide_previous` are older and are not in the slice.)
- `sec/CIK0000019617.json.first-4096-bytes.slice` (4,096 bytes, sha256 `e486384ee2973ae484db54d777687f3bbd8a81d3bc4d259694a3bbced6947909`): SLICE: first 4,096 bytes of GET https://data.sec.gov/submissions/CIK0000019617.json (06:03:36 UTC). Full response: 4,631,206 bytes, sha256 `85fc8ce482a56c972a625cdc7b3a5bfd70a99705e50ac44f25d2de31112465cb`. Not valid JSON on its own. Case: the head of the largest submissions response met (the header fields `cik`, `entityType`, `sic`, `sicDescription`, `ownerOrg`, `name`, `tickers`, `exchanges` come first, so the fields this project needs sit in the first kilobytes; but the server ignores `Range`, see the spec).
- `sec/observed_registrants.derived.json` (24,061 bytes, sha256 `9a489c17b0e303bc6e46e57205e1fa1089be906a9bacc890a5fbb66cde49e460`): DERIVED table, not a server response: for each of the 76 registrants whose submissions response was fetched today (the 10 kept above, JPMorgan, and 65 more that were fetched with gzip and not kept), the fields `cik, name, tickers, exchanges, sic, sicDescription, ownerOrg, entityType, category` copied verbatim from the response. Produced by a scratch script; spot-checked against the kept raw responses. Input of `expected/sec_sector_classification.json`.

## Golden files (`expected/`)

### `expected/house_index_2026_to_bioguide.json`

153 records standing for 551 index rows of `house_index/2026FD.zip`: one record for each of the 115 distinct PTR name keys (all 512 PTR rows of the year so far) plus 38 hard-case rows of other filing types.

Verification: Every record was checked by reading it: the index row (name, suffix, state and district, filing date) against the roster entry named by `identity` (official name, first, middle, nickname, surname, the House term that covers or is nearest to the filing date). 101 records are trivial (same surname, index first name equals the roster first name or nickname, same seat, sitting on the filing date); the other 52 were each reasoned through and carry a note. `expected_bioguide` is what the prototype matcher returns under the documented rules; `acceptable` was written by hand: the bioguide alone where the filer was a sitting member on the filing date or filed a PTR within 400 days of leaving, `[id, null]` where naming the person is right but not required (candidate filings before being seated, former members long after leaving), `[null]` where the filer is not a member. Three identities are probable rather than proven by the two files (a former member's name reappearing as a candidate in another district, or with a 'Hon.' prefix on a different district): those records accept null as well.

### `expected/house_index_2025_hard_cases_to_bioguide.json`

89 records standing for 101 rows of `house_index/2025FD.zip`: every kind of difficulty met in the 2025 index (all filing types), including the one row no rule can resolve (alias table).

Verification: Same method, all 89 read one by one against the roster entry. They were selected from a complete run over the 2025 index (2,981 rows) in which every non-trivial match and every refusal next to a member's seat was read.

### `expected/house_alias_table.starter.json`

The alias table the two House goldens assume: one entry.

Verification: Checked against the roster: R000600 is the delegate for American Samoa, `name.first` 'Aumua Amata', `name.last` 'Radewagen'; the Clerk index files her as Last 'Amata', First 'Aumua', StateDst AS00, so no surname rule can reach her.

### `expected/senate_names_to_bioguide.json`

Surname collisions among sitting and recent senators for four windows, and the bioguide id for each of the 33 distinct (first, last, office) strings found in `tests/fixtures/senate/search_*.json` (170 rows; those files belong to the Senate fixtures and were only read).

Verification: Collisions are computed from the roster fixtures by a scratch script and were confirmed by reading the roster entries of the eight senators involved. The 33 mappings were written by hand from the roster entries (name, state, Senate service dates against the dates of the rows) and the script only confirmed that the prototype agrees.

### `expected/sec_sector_classification.json`

Expected sector for each of the 76 registrants of `sec/observed_registrants.derived.json` under the classification order of `docs/sources/committee_sectors.draft.yaml`.

Verification: Read row by row: for every registrant the SIC code, the SEC's own `sicDescription` and the company were compared with the assigned sector; the 12 nulls are deliberate (index and gold funds, and industries no committee mapping needs: beverages, steel, small arms, construction machinery, recreational boats and vehicles, consumer navigation devices, lab instruments, online retail, entertainment). The six issuer overrides exist because the SIC code alone is wrong or ambiguous for those companies.

Reading the House goldens: `row` is one index row verbatim; `rows_in_group` says how many rows with the same
name key, filing type and outcome it stands for; `acceptable` lists every answer a correct matcher may give
(anything else is a wrong match); `expected_bioguide`, `expected_method` and `expected_confidence` are what the
rules of `docs/sources/congress.md` section 5 produce with the starter alias table, a 400-day grace period after
a term ends and a 60-day lead before a term starts. A test should assert `result in acceptable` for every
record, and may additionally pin `expected_bioguide` if the implementation follows the documented rules.

## Checksums of the raw bodies

```
5e9fce0acb6c1a7cccd3ef23e739940d7bed149cde25c5dad149ae18fb017029    1470654  roster/legislators-current.json
d13494e56009c5a1b2b28219ff9cf90cbd0cb8b289b2e55288a51bfa4e051b2b     182601  roster/legislators-current.csv
640ab5c262dd47b462f3a781d07dc417db8606a324f3b0a5422e7629c38e34ec      74732  roster/committees-current.json
edfbe31115e92625a079fb35eeb9c65248bc604be82b804f9888eb267a1d69ba     482605  roster/committee-membership-current.json
c697f5d9c243699f02c7a65eaaf780e3f7a9e3aa361251ca99ee2aae855737e0      67954  house_index/2026FD.zip
6b62b159e0004d0211e0db40f367676109cb49a2f4314b59cdca83d80505df64     107686  house_index/2025FD.zip
5401993bec0d5e0a6abf972ddec8996dbe24801e0e95e5ac00cc507addd3ed59     149194  sec/CIK0000936468.json
6012bce867917ef20e24e7e1ef9735b609220d71cac97229c794b40cdd93c76a     161484  sec/CIK0000036104.json
66931597c5924afa6c79cc78e8c2404e8bafea3ff985606508e36d2d1698c549     145943  sec/CIK0000078003.json
08999b65bb2ed5f666b24f8467293648f296cd27cc75130714311d9bc30ad614     160003  sec/CIK0001045810.json
0c925671122e7a248fd02b52cf79fe0c74e2acad285d3b93dacaba2c23dc126f     154601  sec/CIK0000027904.json
d005ad094727d7d8d9484cc2823bc7c20e7cbf6a48c4e3fc13512147b0d4c940      10867  sec/CIK0002115436.json
79aacad669ef044bf654934b659b9fda89514e0ba5514838dbfb787d53e48773     162976  sec/CIK0000034088.json
898386d92ce5b0d8ceefa32e1fa75f7ec9d2b5da449b8704003ade9ab9760ad5     159118  sec/CIK0001679788.json
54398bef107f4399e17c418f63621f63c5156440f5a3ec0c2e13342172970011      49573  sec/CIK0000884394.json
0f04110fb81ffad2132124612279a84e0965666a55e563fad0d4524eb0d57a54      13886  sec/CIK0001980994.json
f20dbc901b71101d8b2825d3b496faeb03ec272b0b13d71b430e4886020a4f2d        301  sec/errors/404_unknown_cik_CIK0000000000.json
0c66e1173d9e3205576814fb15aac52e7cb34cd60b29882de319fd3b73fd1c20        297  sec/errors/404_unpadded_cik_CIK936468.json
1afb02acafc95b0da61fb445be3a35c6615a563eec1293ff009e19142e865d64        317  sec/errors/404_files_company_tickers.json
4aeca4df03d7bcbc06a945de725970b28fe587400dde5d0996f19886b1dd3339       1886  efts/keysTyped_XOM.json
5d076c4eb4f330b624ebbe71895f041c99a5ab6a12a9e4bf8436e44566d94297        699  efts/keysTyped_NVDA.json
8fe7d68f0a8e0ff46ee8eb455db4cfb8f78dc410fb2b28a33003d616f5be59b5       2316  efts/keysTyped_JPM.json
4010329be595a258a7d0b94c2544339feb5a6cfda39d22a4c4399f3b58483966        509  efts/keysTyped_BRK.B.json
f3ab460c7e095bd5d03568cfa19164f1fb551e7bd8d47b96c4d5b661bea352f8       2509  efts/keysTyped_BRK-B.json
67ca4ebf082ec09546d31e14d5f738c85bc3cee664882f3ea06d495d90516db6       2210  efts/keysTyped_SPY.json
a6a892ca31a4afd7c41e08952dc31df5e8d9ba7a785dd8e6102e1c1e4e8162eb       1905  efts/keysTyped_lmt.json
e5f0599e0dc3467103cc134ec4dfedac2fbc54c9df68703630926dca4c10fe0f        514  efts/keysTyped_ZZZZQQ.json
94a4db4796b35d3717aba76f21c1221485d858004b68a50c5431db48a9063c3b       2541  efts/keysTyped_V.json
01b799fc5da7ae0674ad690685d29c84f37751f471e60a386bff64aefebd1c30       1296  efts/keysTyped_QQQ.json
b35258d6c3f2dcc4e9bb7435d06f5ffccd060be06936e212873334d5bb5c256c       1009  efts/keysTyped_XLE.json
2b13be7c56689c1a5c225b6ecfe7c5c646227e4f68dd2f66247b3be38bea90d6     333623  jurisdiction/houserules119thupdated.pdf
7e2b1c306e4926fb70a2adf662991cb063cc784919bcad226c1180e02e136f8b     362857  jurisdiction/rules-of-the-senate.html
```

## Requests that left no file

The recon made 205 requests in total (unitedstates.github.io 34, raw.githubusercontent.com 7, api.github.com 1,
disclosures-clerk.house.gov 2, data.sec.gov 81, efts.sec.gov 76, www.rules.senate.gov 1, rules.house.gov 3).
Those without a fixture were HEAD and conditional-request probes, YAML/CSV variants, the 65 extra submissions
and typeahead lookups summarised in `sec/observed_registrants.derived.json`, and one request to
`https://api.github.com/repos/unitedstates/congress-legislators/commits?per_page=10`, which the session's
egress proxy refused with HTTP 403 (not retried). Their results are recorded in `docs/sources/congress.md`.
