# Senate eFD fixtures: manifest

Source: U.S. Senate eFD search, host `efdsearch.senate.gov`. Everything was captured on
2026-12-13 (server `Date` headers; that is the evening of 2026-12-12 in Washington), in two
sessions:

| Session | Time (UTC) | Requests | Agreement |
|---|---|---|---|
| 1 | 04:08 to 04:15 | 19, all listed in `exchanges.json` | not accepted |
| 2 | 04:37 to 04:42 | 52 | accepted at the start of the session (see below) |

Client header in both sessions: `User-Agent: insiderdesk-dev/0.1 (public filings research tool)`.
Session 1 kept at least 1.6 s between requests; within a run of requests, session 2 kept 1 to 2 s.
Spec that explains these files: `docs/sources/senate.md`.

## Scope: the agreement was accepted for testing, in a separate step

Session 1 did **not** submit the agreement form on `/search/home/`. The command that would have
submitted it was refused by the permission system of the agent session that ran the capture,
because accepting the agreement in the owner's name needs the owner's own approval, and it was
not retried or worked around. That session therefore holds only what the site serves before the
agreement.

The agreement was accepted on **2026-12-13 by the owner of the project, for testing, in a
separate step**: session 2. Before the form was submitted there, the fingerprint of the text the
site showed was compared with
`a28497d13861e886c61c800339d2956bc3cdcab9e3610e973f0c74952ba5a9d8` (the text printed in
`docs/SENATE_AGREEMENT.md`). The files of session 2 exist only because of that acceptance.

What follows from that:

- The session-2 files are public filings as the site serves them to any visitor who has accepted
  the agreement. They name filers and list their transactions. They are in the repository so the
  parser is tested against real pages, and for nothing else.
- The agreement restates legal limits on obtaining and using the reports
  (`docs/SENATE_AGREEMENT.md`). Those limits are not lifted by the files being here.
- Running the tests never contacts the site and never accepts anything. The one test that does
  talk to the site is marked `live` and is skipped unless `SENATE_EFD_ACCEPT_AGREEMENT` is true in
  the environment of the person who runs it.
- No file here contains a cookie value, a session id or a form token (see "Changes made to stored
  files"). The scanned images that paper filings link to were not downloaded.

## Session 1: response bodies from before the agreement

| File | Bytes | SHA-256 of the stored file | Request | Server `Date` | Case it represents |
|---|---|---|---|---|---|
| `home_agreement.html` | 12028 | `04747ab1ddbf8769eb68269249d8a0e0648833e6b59a20cc30caa8821e13799f` | `GET https://efdsearch.senate.gov/search/home/`; no cookies; headers `User-Agent`, `Accept: */*`; no `Accept-Encoding` (identity transfer). Exchange 2. | Sun, 13 Dec 2026 04:08:36 GMT | Agreement page as a first-time visitor gets it: status 200, the full agreement text, the form `agreement_form`. |
| `home_agreement_gate_notice.html` | 12337 | `1f56d850ad33ce17aa18a161fe81386df5d1728a70d01970c59884c3d19e5473` | `GET https://efdsearch.senate.gov/search/home/` sent right after `GET /search/` answered 302 (exchange 10), carrying the `messages` cookie that redirect set (plus the load-balancer and `bm_*` cookies); extra header `Accept-Encoding: gzip, deflate, br`. Exchange 11. | Sun, 13 Dec 2026 04:13:04 GMT | Agreement page after the gate bounced a request: same page plus the notice `div#errorMessage`. The response came with `Content-Encoding: gzip`; the file is the **decoded** body. |
| `data_403_agreement_required.txt` | 53 | `854bedd40129f511167b1d75433619592bf4526f3c137a7fc9b6bfc644ca5fa5` | `POST https://efdsearch.senate.gov/search/report/data/`; cookies `csrftoken` (from a prior `GET /search/home/`), load-balancer cookie, `bm_s`, `bm_so`; headers `Referer: https://efdsearch.senate.gov/search/`, `X-CSRFToken: <csrftoken cookie value>`, `X-Requested-With: XMLHttpRequest`; form `start=0`, `length=1`, `report_types=[11]`, `filer_types=[]`, `submitted_start_date=12/01/2026 00:00:00`, `submitted_end_date=`, `candidate_state=`, `senator_state=`, `office_id=`, `first_name=`, `last_name=`. Exchange 7. | Sun, 13 Dec 2026 04:11:19 GMT | Data endpoint answer when CSRF is satisfied but the agreement has not been accepted: status 403, `Content-Type: text/html; charset=utf-8`, body is one line of plain text with no trailing newline. The same 53 bytes came back for exchanges 12 and 13 (other CSRF variants) and for a cookieless `GET` of the same URL (exchange 15). |
| `data_403_csrf_failed.html` | 1852 | `d093ea2970fce2853bedb1f0f9675163c2952c1e3bbfd03396b98779064f9279` | `POST https://efdsearch.senate.gov/search/report/data/`; no cookies, no `Referer`, no `Origin`, no token; form `start=0`, `length=1`. Exchange 9. | Sun, 13 Dec 2026 04:11:22 GMT | CSRF rejection: status 403, the framework's stock "CSRF verification failed" page, here with the "no Referer" explanation. |
| `not_found_404.html` | 7546 | `8aea0a9a9af4a69cece11b805255d2693a67d35d22d2210b4e6a2fc06913bdfb` | `GET https://efdsearch.senate.gov/robots.txt`; no cookies. Exchange 1. | Sun, 13 Dec 2026 04:08:17 GMT | The site's 404 page (title `eFD: Page Not Found`). It doubles as the robots.txt finding: there is no robots.txt. Byte-identical bodies came back for `GET /search/view/bogus/00000000-0000-0000-0000-000000000000/` (exchange 16) and `GET /search/nonexistent-path/` (exchange 18). |

Notes on these files:

- The three files without a form (`data_403_*`, `not_found_404.html`) are byte-for-byte as
  received. The two home pages differ from what was received in one value each (see "Changes made
  to stored files").
- The last `<script>` tag of both home pages is injected by the CDN (bot-manager sensor). Its
  path was the same in all three home fetches; only its `?v=<uuid>` query differed. The 404 page
  and the two 403 bodies do not contain it.
- Two fetches of the home page made without cookies (exchanges 2 and 6) differed only in the
  token value and that `?v=` value. Exchange 6 is not stored.
- Responses with empty bodies (all seven 302 redirects) have no body file; their status and
  headers are in `exchanges.json`.
- Nothing addressed to automated agents was found in any captured body.

## Session 2: response bodies from behind the agreement

All 22 answers had status 200. Every request carried the cookies `csrftoken`, the load-balancer
cookie `33a5c6d97f299a223cb6fc3925909ef7`, `sessionid`, `bm_s` and `bm_so`, and the header
`Accept: */*`. On top of that:

- report pages (`GET /search/view/...`) were sent with `Referer: https://efdsearch.senate.gov/search/`;
- the search form page (`GET /search/`) was sent without a `Referer`;
- searches (`POST /search/report/data/`) were sent with `Referer: https://efdsearch.senate.gov/search/`,
  `X-CSRFToken: <csrftoken cookie value>`, `X-Requested-With: XMLHttpRequest` and a
  form-encoded body. Every search sent `report_types=[11]`, `filer_types=[]` and empty
  `submitted_end_date`, `candidate_state`, `senator_state`, `office_id`, `first_name`, `last_name`;
  the table lists only the fields that differ.

"Captured" is the time the request was sent, in UTC on 2026-12-13. All paths are under
`https://efdsearch.senate.gov`. Report pages are `text/html; charset=utf-8`, search answers
`application/json`.

| File | Bytes | SHA-256 of the stored file | Request | Captured | Case covered |
|---|---|---|---|---|---|
| `search_form_page.html` | 57719 | `b0530f188aa824ce2701e36d2e82641e9edbb1bacd37ee77a243c54cb76bf90d` | `GET /search/` | 04:37:06 | Search form page as an agreed session gets it: title `eFD: Find Reports`, the report type and filer type codes, the inline table setup. In the tests it is also the example of an eFD page that is neither a report nor the agreement. |
| `search_30d_newest_first.json` | 2286 | `f0f0cb598f1b9b73e0f17a3d5f35a60bc6d3fba086ae4127bf77afdc2e24294c` | `POST /search/report/data/`; `start=0`, `length=25`, `submitted_start_date=11/13/2026 00:00:00`, `order[0][column]=4`, `order[0][dir]=desc` | 04:37:44 | Baseline search: PTRs filed since 11/13/2026, newest first. 11 rows, `recordsTotal` 11, all electronic. |
| `search_12mo_page1.json` | 20504 | `6118843557a90fc59b5885b7649c639426c8e6456b0f677d7f74744f61f07397` | `POST /search/report/data/`; `start=0`, `length=100`, `submitted_start_date=12/13/2025 00:00:00`, `order[0][column]=4`, `order[0][dir]=desc` | 04:37:47 | Paging, page 1: the first 100 of 156 rows for 12 months. Holds 5 paper rows, all 17 amendments (N = 1 and 2) and the name quirks (`Moran,  `, `King, Jr.`, `Justice, II`, `RICHARD `). |
| `search_12mo_page2.json` | 11451 | `62984b857cbaac7965908f5045e52a8bc9eddc28fab4be6ff77e241552918bd0` | `POST /search/report/data/`; `start=100`, `length=100`, `submitted_start_date=12/13/2025 00:00:00`, `order[0][column]=4`, `order[0][dir]=desc` | 04:38:05 | Paging, page 2: rows 101 to 156 (56 rows), 5 of them paper rows. |
| `search_bad_date_filter_ignored.json` | 684 | `ee109523c65c622b6bf09707e61bbe4e81ee62e72f89852aad734ea0e41565f0` | `POST /search/report/data/`; `start=0`, `length=25`, `submitted_start_date=2026-12-01` | 04:38:12 | A date the site cannot read is ignored without any error: `recordsTotal` 2442, which is every PTR since 2012, newest first. Stored with 3 of the 25 rows that came back (see "Changes made to stored files"). |
| `search_empty_result.json` | 80 | `b5add1a5d624430894b0f3370b73001d1d16f1b00fcfe73c99a95bb81f0bdaca` | `POST /search/report/data/`; `start=0`, `length=25`, `submitted_start_date=12/12/2026 00:00:00` | 04:38:13 | No match: `recordsTotal` 0, `data` `[]`, `result` `ok`. |
| `ptr_municipal_bonds_self_and_spouse.html` | 20916 | `61fc0ee1f780ed2af512a65c915595784517d697b964f1c81d37252ac3fa7101` | `GET /search/view/ptr/5bd12135-e879-4644-b658-8b2732c1ea80/` | 04:38:53 | The newest filing at capture time (`Filed 12/09/2026 @ 6:39 PM`). 7 `Municipal Security` rows with `Rate/Coupon` and `Matures`; owners Self and Spouse; purchases and full sales; brackets from $100,001 to $1,000,000. |
| `ptr_ticker_inside_asset_name.html` | 14989 | `5bd8ff904e407fb236d796bd6e763b70d926dd1e0149f572c3406e3d10cccd48` | `GET /search/view/ptr/66d86a8b-53af-49e8-b99d-95da7b3bdbe6/` | 04:38:55 | 3 `Stock` rows whose ticker cell is `--` while the asset name starts with the symbol (`AAPL - Apple Inc. - Common Stock`, `GOOGL - ...`, `ORCL - ...`). Sale (Partial); owners Self and Joint. Filed in the noon hour (`12:28 PM`). |
| `ptr_filed_late_evening_utc_next_day.html` | 22794 | `0b19d98841d17dab399515f350f8ac2478e4c5b6b06bd07300e580b773eec47b` | `GET /search/view/ptr/2c6aa6e3-1d8d-4ac5-a68a-f9b181eec9f1/` | 04:38:58 | `Filed 12/02/2026 @ 11:32 PM` (winter time): the search row's date column says 12/02/2026, its link text 12/03/2026, the UTC date. 9 Spouse rows: 5 municipal bonds and 4 rows typed `Stock` that have no ticker anywhere (structured notes). |
| `ptr_longest_33_rows.html` | 73708 | `288a651b46a2c125b7bfbf5fda4028d922ce2173cb870f3f929e5f14e43d2b6a` | `GET /search/view/ptr/9d3510cc-b11b-4777-a8a8-f0a58e886290/` | 04:39:03 | The longest report in the sample: 33 rows, all Spouse, every one with a comment. 32 rows typed `Other` with a `Company` / `Description` block, 1 `Stock` row with a linked ticker. Six different amount brackets. |
| `ptr_amendment_2.html` | 26342 | `5df59be61d8873217524f17e7b9107f859be3446198ffd02c9221b015457139f` | `GET /search/view/ptr/2b076d77-6bc1-4b67-8be9-8f45a787479f/` | 04:39:11 | Amendment 2: heading and link text read `Periodic Transaction Report for 11/15/2024 (Amendment 2)`, the date of the report being amended; filed 08/05/2026. 12 Joint `Stock` rows, full and partial sales, 2 of them with `--` and no symbol in the name. |
| `ptr_amendment_1.html` | 22707 | `c335c8c2f7bfe9f1b8b29a1cc1cdf0023d04855ceaa7792f112eb4220e449e9e` | `GET /search/view/ptr/f727289a-4d72-4c90-a3ea-63d5bcd23398/` | 04:39:14 | Amendment 1 of a report dated 05/14/2025, filed 08/20/2026. 9 Joint purchases, each with a linked ticker, among them an ETF typed `Stock` (`HYG`) and a six-letter symbol (`COLPAL`). |
| `paper_scanned_4_pages.html` | 19831 | `bd09fd2dcc4b8abfbe482b17b216b1fb278b646d31dbe69913e25c31b440f654` | `GET /search/view/paper/ec20cd93-6702-4a29-b3a6-983f4b17f365/` | 04:39:17 | A paper filing: title `eFD: View Report`, heading `Filing Document - Print View`, four `img.filingImage` on `efd-media-public.senate.gov`, captions `Page N of 4`, no machine-readable row. Its search row is upper case with a trailing space (`RICHARD `, `BLUMENTHAL`, office `Senator`). The images were not downloaded. |
| `ptr_corporate_bonds_child_owner.html` | 14173 | `e4faa99a53ffe86a6a89ed59b03399cc320ebff8e4e394952b603c7f49e2fabb` | `GET /search/view/ptr/0541be4f-4f96-4d84-8d6f-d349f218bb2a/` | 04:39:22 | Owner `Child` (the only 2 such rows in the sample) and asset type `Corporate Bond` with `Rate/Coupon` and `Matures`. 2 purchases. |
| `ptr_non_public_stock_over_50m.html` | 13508 | `f3ada4b100c28edaecf511645010e59e64d605a5a8fff3e50f3ac5c2f5c4312c` | `GET /search/view/ptr/0a93a20c-2a0f-4979-80ca-cc2f61297527/` | 04:39:23 | Asset type `Non-Public Stock` with the open-ended top bracket `Over $50,000,000`; Sale (Partial); owner Self. A name with a suffix: heading `Mr. James Conley Justice II (Justice II, James Conley)`, search row last name `Justice, II`, office string with a double space. |
| `ptr_one_row_stock_sale.html` | 12690 | `199c5aee143d806327e94cee197e81b587b330efa701eb4c6cf7441c1d4760e7` | `GET /search/view/ptr/e67c6e56-c81e-4e74-b960-849a460165e2/` | 04:39:27 | The smallest kind of report: one row (Stock, Sale (Full), Spouse). The ticker cell is `--` although the asset name starts with the symbol (`EA - Electronic Arts Inc`). Heading `The Honorable Angus S King Jr. (King, Angus)`; search row last name `King, Jr.`. |
| `ptr_exchange_row.html` | 13087 | `2eb918f57b4ceb062b170621b7eb0cca573c1a8242547ee437c5b9465f5565b4` | `GET /search/view/ptr/5ecc9b5c-07c1-4ec1-bd4a-2db759eff299/` | 04:39:33 | The only `Exchange` row in the sample: two lines in the ticker cell (`--`, then a linked symbol) and two in the asset cell (given up, received). `Filed 08/08/2026 @ 8:05 PM` in summer time is 9 August in UTC: date column 08/08/2026, link text 08/09/2026. The transaction is 465 days older than the filing. |
| `ptr_filed_stamp_without_minutes.html` | 15609 | `605a89b5d42394492aef388906c20336b022c5a624d69d5485fd9593c25ade30` | `GET /search/view/ptr/bccf83ce-dd72-4ab6-8564-b3bbb1d2ee55/` | 04:39:36 | `Filed 07/24/2026 @ 3 PM`: a time on the full hour is printed without minutes (once in 36 pages). 2 Self rows typed `Other` with `Company` and `Description`; comments that contain `&amp;`. Courtesy title `Mr.`. |
| `ptr_courtesy_title_ms.html` | 16557 | `bf6f4407e99876c12dd5699c9e1ead52b12f4eed0e274abb61e5f6dd52ccb103` | `GET /search/view/ptr/3f315067-5f69-42b3-b32d-063ce735957b/` | 04:39:43 | Courtesy title `Ms.` (one page in 36). 4 Spouse `Stock` rows with linked tickers, full and partial sales, all `$100,001 - $250,000`. |
| `ptr_non_public_stock_joint_1m_5m.html` | 13484 | `48fc4702309e1970bb2791a64cce561f919b8fc5b23497314b307f6a88371933` | `GET /search/view/ptr/374c35de-6615-4f76-85b9-7f8922bdcc37/` | 04:39:44 | The only `$1,000,001 - $5,000,000` row in the sample: `Non-Public Stock`, Joint, Sale (Full), with `Company`, `Description` and a comment. Filed 208 days after the transaction. Heading `Mr. M. Michael Rounds (Rounds, Mike)`. |
| `ptr_courtesy_title_mrs.html` | 12796 | `549f44a1a96cd6788f5407fa564177d6fac6ee2fc57f6018f53005f3f39deced` | `GET /search/view/ptr/37900303-65bf-467d-962b-76555d510b28/` | 04:39:51 | Courtesy title `Mrs.` (one page in 36). One `Stock` row with a linked ticker: Sale (Full), Spouse. |
| `ptr_treasury_bills_and_bond_etfs.html` | 17872 | `3207f2b4b36ad5f6971e7772e2519d62505460c244eb3c8885a6cc5be61b4a90` | `GET /search/view/ptr/89777dd7-42ff-4095-bc54-7204a14232d4/` | 04:39:52 | `Filed 01/06/2026 @ 9:21 AM` (winter time, morning). 5 Self rows: 3 bond ETFs typed `Stock` with linked tickers and 2 Treasury bills typed `Other` without a detail block. Short comments (`IRA`). Rows are not in date order. |

Notes on these files:

- They are a subset: session 2 stored 36 electronic report pages, 2 paper filing pages and 9
  search answers. The subset was chosen so that every owner, asset type, transaction type, amount
  bracket, courtesy title and layout variant that occurred in the 36 pages appears at least once
  (a test checks that). The remaining captures were used for the counts in
  `docs/sources/senate.md` and are not in the repository.
- The 15 report pages and the search form page end with the CDN's injected script tag, as the
  home pages do. Its path here is `/Xt2zhCNdY4wM9si-UQ/rhLuQr3f/TVwBGXI5AQ/Di/0WOVdWbBV6AQ` with a
  `?v=<uuid>` query: the last two path segments differ from session 1. The paper page has no such
  tag.
- The long opaque strings in the pages are the `integrity` hashes of three static scripts; they
  are the same in every page of both sessions.
- Nothing addressed to automated agents was found in these bodies either.

## Changes made to stored files

Stored files are the bytes the site sent, with these exceptions and no others:

| File | Change | As received | As stored |
|---|---|---|---|
| `home_agreement.html` | the value of its one `csrfmiddlewaretoken` input (64 characters) replaced with 64 `x` | 12028 bytes, `398a10002938aaf248da7bd2947622b1a4e85fcd6844d869296f180fb5cc6948` | 12028 bytes, `04747ab1ddbf8769eb68269249d8a0e0648833e6b59a20cc30caa8821e13799f` |
| `home_agreement_gate_notice.html` | the same | 12337 bytes, `8e8932765469b721c61d537ab8abf311141a94152d1aead543147d24be442419` | 12337 bytes, `1f56d850ad33ce17aa18a161fe81386df5d1728a70d01970c59884c3d19e5473` |
| `search_form_page.html` | the same | 57719 bytes, `4d4c2081217ccccb212fcfb8b6a0518e4c9f1a63467660a04788c0b93bdce3c1` | 57719 bytes, `b0530f188aa824ce2701e36d2e82641e9edbb1bacd37ee77a243c54cb76bf90d` |
| `search_bad_date_filter_ignored.json` | `data` cut from the 25 rows that came back to the first 3; `recordsTotal` and `recordsFiltered` (2442) kept | 5185 bytes, `2def966886ba7a7bc7b5a101d78648bc8d7a55e36ca052d8d298e03a735cff6c` | 684 bytes, `ee109523c65c622b6bf09707e61bbe4e81ee62e72f89852aad734ea0e41565f0` |

- Token values: every `csrfmiddlewaretoken` input in every stored page now holds 64 `x`. The
  replacement has the same length as the original, so sizes, line numbers and every other byte
  are unchanged. The two home-page tokens belonged to anonymous visits that never accepted the
  agreement; the token of the search form page belonged to the agreed session. The report pages
  and the paper page contain no form and no token. A test (`test_no_fixture_keeps_a_form_token_value`)
  keeps it that way.
- The trimmed search answer: before cutting, it was checked that serialising the parsed answer
  again reproduces the site's bytes exactly, so the stored file is what the site would have sent
  for those three rows. It is trimmed because the case needs only the total and a few rows that
  are older than the date asked for.

## Derived file (not a raw capture)

| File | What it is |
|---|---|
| `exchanges.json` | Transcript of the 19 exchanges of session 1 in order: request method, URL, non-secret request headers, names of cookies sent, form fields; response status, headers, `Set-Cookie` names with their attributes, body length and SHA-256, and the fixture file that holds the body when one was kept. **Redacted**: every cookie value and CSRF token value is removed. Built by a scratch script from the request log; use it to build mocked responses (status + `Location` + cookie attributes) for the gate tests. The body length and hash of exchange 11 refer to the decoded body. The hashes it records for the two home pages (exchanges 2 and 11) are the as-received values in the table above, from before the token values were replaced. Session 2 has no transcript in the repository; its requests are described in the session-2 table. |

## Golden files (`expected/`)

One JSON file per parsed fixture, with the same stem. The tests require each fixture to parse to
exactly its golden file (`tests/test_senate.py`).

### Agreement pages

| File | Derived from | Content |
|---|---|---|
| `expected/home_agreement.json` | `home_agreement.html` | Page title, form (id, method, action, inputs), the agreement text split into lead, citation, two numbered items (the first with four sub-items) and the checkbox label, `notice: null`, and `canonical_text_sha256`. |
| `expected/home_agreement_gate_notice.json` | `home_agreement_gate_notice.html` | Same, with `notice` holding the element id, CSS classes and text of the gate notice. |

`canonical_text_sha256` is the SHA-256 of the UTF-8 encoding of these nine strings joined with a
single `\n`, each with runs of whitespace collapsed to one space and trimmed: lead, citation,
item 1, its four sub-items, item 2, checkbox label. Value:
`a28497d13861e886c61c800339d2956bc3cdcab9e3610e973f0c74952ba5a9d8` (1000 characters, 1001 bytes;
the one non-ASCII character is the section sign U+00A7).

How these two were verified: every string was typed by hand while reading the raw HTML (lines
207 to 252 of `home_agreement.html`; lines 172 to 173 and 213 to 258 of
`home_agreement_gate_notice.html`), not copied from parser output. A separate scratch script then
extracted the same pieces from the raw HTML with BeautifulSoup and compared them one by one with
the hand-typed values, and recomputed the hash from both sides: all comparisons matched for both
files. The `value_length: 64` and `value_charset` entries describe the hidden token as it was
received rather than pin its value, because the value changes on every fetch (and is replaced
with `x` in the stored files).

### Report pages and search answers

| Files | Content |
|---|---|
| `expected/ptr_*.json` (15), `expected/paper_scanned_4_pages.json` | `fixture`, `report_id`, `search_row` (the five strings of the search row that listed the report, copied from the captured 12-month search answers), `ref` (what the search row says: source, id, URL, names, filing date, amendment number, date of the amended report, paper flag, and the raw strings) and `report` (filer name, filing time in UTC with its precision, every row with raw and normalised values, warnings, and page-level `extra`). |
| `expected/search_*.json` (5) | `fixture`, `records_total`, `warnings`, and `refs`: one `ref` per row, in the answer's order. |

How they were derived. **Not with the parser under test.** A separate throwaway script
(`derive_goldens.py`, kept outside the repository) produced them with a different technique:

- regular expressions over the raw text only (`<thead>`, `<tr>`, `<td>`, `<em>Label:</em>`, the
  ticker link, `img.filingImage`), tags stripped with a regex, entities decoded with the standard
  library; no HTML parser, and no import from `insiderdesk`;
- owners, asset types, transaction types and amount brackets mapped through tables typed by
  hand, so a value outside them stops the script instead of being guessed;
- the "Filed" stamp converted from US Eastern time to UTC with the script's own daylight-saving
  rule (second Sunday of March to first Sunday of November), not with a time zone library;
- `ref` built from the stored search row with its own regular expressions.

Correction made after the manual check: the first run of that script matched the ticker link
with a pattern that expected the link's attributes on one line. The pages break the tag after
`href`, so no link matched and every golden said `"ticker": null`. The manual check found it: the
raw HTML of the exchange row shows a linked symbol where the golden said null. The pattern was
fixed, two assertions were added (as many links matched as there are `<a` tags in the cell; the
linked symbol is consistent with the cell's lines) and all files were derived again. The result
has 29 rows with a ticker, which is the number of ticker links in the 15 pages.

Checked by hand, cell by cell, against the raw HTML (reading the file, not running code):

| Golden | What was compared |
|---|---|
| `ptr_exchange_row.json` | the exchange row: both lines of the ticker cell and of the asset cell, owner, type, amount, comment placeholder; heading; `Filed 08/08/2026 @ 8:05 PM` against `2026-08-09T00:05:00Z` |
| `ptr_corporate_bonds_child_owner.json` | both bond rows: dates, owner `Child`, names, `Rate/Coupon`, `Matures`, type, amount; `Filed 10/07/2026 @ 6:13 PM` against `22:13Z` |
| `ptr_filed_stamp_without_minutes.json` | the "@ 3 PM" report: both rows with `Company`, `Description` and comments (including the decoded `&amp;`); `Filed 07/24/2026 @ 3 PM` against `2026-07-24T19:00:00Z`; courtesy title |
| `ptr_non_public_stock_over_50m.json` | the row with `Over $50,000,000` (minimum 50,000,001, no maximum); the heading with the name suffix |
| `ptr_treasury_bills_and_bond_etfs.json` | all five rows: three linked tickers, two rows without a detail block, the comments; `Filed 01/06/2026 @ 9:21 AM` (winter time) against `14:21Z` |
| `ptr_one_row_stock_sale.json` | the single row, the `--` ticker cell, the heading |
| `paper_scanned_4_pages.json` | title, the four image URLs, the `Page N of 4` captions |
| `search_bad_date_filter_ignored.json` | the three rows against the stored JSON |

The other golden files were produced by the same script and were not read line by line. Two
further checks cover them: the parser was run over all 36 electronic pages, both paper pages and
all 9 search answers of session 2 and produced no warning, 193 rows and the same counts per
owner, asset type, transaction type and amount bracket as an independent tally of the raw cells;
and on every one of the 36 pages the number of rows equals the page's own "(N transactions
total)".
