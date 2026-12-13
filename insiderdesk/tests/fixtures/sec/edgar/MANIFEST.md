# SEC EDGAR fixtures: manifest

Fixtures for `src/insiderdesk/sources/edgar.py`, used by `tests/test_edgar.py`. The spec that
explains them is `docs/sources/sec.md`.

Three kinds of file live here, and the difference matters:

| Kind | Files | What they are |
|---|---|---|
| Real captures | `efts_*.json`, `submissions_*` | Bodies received from `efts.sec.gov` and `data.sec.gov` on 2026-12-13, stored byte for byte or trimmed as stated below |
| Derived | `recon_exchanges.json`, `acceptance_times.json` | Computed from the captures; not received from anyone |
| Synthetic | every file named `*_synthetic.*` | Hand-written from the published format. **Not captures.** Every name, CIK and accession number in them is made up |

**Nothing in this folder was received from `www.sec.gov`.** That host refuses automated clients
that do not declare a contact address, none was configured when these files were made, and no
request was sent to it. The three formats it serves (the "latest filings" Atom feed, the complete
submission text file, `company_tickers.json`) are therefore represented by synthetic files only.
The tests marked `live` in `tests/test_edgar.py` check the real formats once a contact is
configured; until one of them has run, the synthetic files are an informed guess.

Real submission text files do exist elsewhere in the repository: `tests/fixtures/sec/real/` holds
documents copied from public GitHub mirrors, never fetched from `sec.gov` by this project and not
part of this folder (`docs/sources/sec.md`, section 0.3). The parser reads them correctly, and
`tests/test_edgar.py` keeps minimal copies of three of them inline, cut down line by line with
their tabs and spacing. Nothing from them was added here.

## The capture

One recon of twelve `GET` requests, 2026-12-13 05:20:54 to 05:27:56 UTC (shortly after midnight
on Sunday 13 December in Washington, with EDGAR closed). Six went to `efts.sec.gov` and six to
`data.sec.gov`.

- Client headers: `User-Agent: insiderdesk/0.1.0 (public filings monitor)` and
  `Accept-Encoding: gzip, deflate`. No cookies, redirects not followed, no retries.
- More than nine seconds between any two requests: the shortest pause, from the end of one to the
  start of the next, was 9.5 seconds (the allowance asked for at least 1.5).
- Statuses: eleven `200`, one `404` (request 11, a deliberate probe for a CIK that does not exist).
  No `403`, no `429`.
- Neither host sent `ETag`, `Last-Modified`, `Cache-Control` or `Expires`.

`recon_exchanges.json` is the transcript: time, URL, status, size and SHA-256 of each body as
received, and the response headers that matter.

## Real captures

"Received" is the size of the decoded body as it arrived; "Bytes" and the SHA-256 describe the
stored file. Where the two sizes differ the file was trimmed (see the next section).

| File | Bytes | Received | SHA-256 of the stored file | Request | Status | Case it represents |
|---|---|---|---|---|---|---|
| `efts_form4_2026-12-11_p1.json` | 26930 | 75521 | `91ce0c9f448ce54548079dd6a3bdae9d0a8f8a5d141b5b89ac3f728e4cb00b8b` | 1, 05:20:54. `https://efts.sec.gov/LATEST/search-index?q=&forms=4&dateRange=custom&startdt=2026-12-11&enddt=2026-12-11` | 200 | First page of a business day (Friday). `hits.total` is `{"value": 717, "relation": "eq"}`. Keeps 31 of its 100 hits: positions 0-29 and 60. Among them one `4/A` (position 7), a hit about NVIDIA that is cross-checked against the submissions captures (position 1), an issuer with two tickers in its display name (position 29) and an issuer without a ticker (position 60) |
| `efts_form4_2026-12-11_p2.json` | 24149 | 76224 | `c94234f0fb0bdad70f545654db7968548f9ebca34932977953950297473a0421` | 2, 05:21:42. The same URL with `&from=100` | 200 | Second page. Keeps 26 of its 100 hits: positions 0-19, 58, 73 and 96-99. Position 58 is a second NVIDIA hit, position 73 a filing with nine filers (one of them with a parenthesis in its own name), positions 96 and 99 are `4/A` |
| `efts_form4_2026-12-11_p8_last.json` | 16931 | 16931 | `dd314c02964700c2b4516a54890a1e11922e54e0bdc99b64abbd46ff4cf4f188` | 8, 05:26:27. The same URL with `&from=700` | 200 | Last page of the day: 17 hits (700 + 17 = 717) |
| `efts_form4_2026-12-12_saturday_empty.json` | 1105 | 1105 | `d8e9c53909ecc857873c1ff8bf169dd3a75df40ea1c146f4871d5787f84a4e95` | 7, 05:26:17. `...&startdt=2026-12-12&enddt=2026-12-12` | 200 | A day without filings (Saturday): total 0, no hits, still HTTP 200 |
| `efts_form4_30days_capped_total.json` | 8417 | 75396 | `3e2651154f3673be605e50a106f270310b8956ff57eec52806f027067da4ec1b` | 9, 05:26:40. `...&startdt=2026-11-12&enddt=2026-12-11` | 200 | A range with more than 10,000 matches: `hits.total` is `{"value": 10000, "relation": "gte"}` while `aggregations.form_filter` counts 13,831. Keeps the first 5 of its 100 hits |
| `efts_error_result_window.json` | 1169 | 1169 | `f857627e40ce07c5b12e002ec66c55f77bf6f245bcb987794ccd5fceaafbd098` | 10, 05:27:04. The 30-day URL with `&from=10000` | 200 | Paging past the 10,000-result window: HTTP 200 with an error object (`errorType`, `errorMessage`, `trace`, `requestId`) instead of results |
| `submissions_CIK0000320193_apple.json` | 7513 | 163883 | `fb0acf94ce9fea42584a967ab5167d4822b6c8716b1cdecbe0a75184b06c6e39` | 3, 05:22:16. `https://data.sec.gov/submissions/CIK0000320193.json` | 200 | An issuer with one ticker (Apple Inc., `AAPL`, Nasdaq, SIC 3571). First 40 of 1,002 rows |
| `submissions_CIK0001045810_nvidia.json` | 7763 | 160003 | `364ca66165a408971a31c422573aa5c412886ae03a71c61f7c545e0ac771c32a` | 4, 05:24:58. `.../CIK0001045810.json` | 200 | An issuer whose list holds the Form 4s found on the EFTS pages (NVIDIA CORP, `NVDA`, SIC 3674), and one `4/A`. First 40 of 1,002 rows |
| `submissions_CIK0002152188_owner.json` | 2066 | 2066 | `27f3bb954009bfec6af79ad72ec53456c072c3edeadd86f06d4a641a6e330578` | 5, 05:25:17. `.../CIK0002152188.json` | 200 | A reporting owner (a person): no ticker, `sic` is `""`, five filings, every one with `act: "34"` |
| `submissions_CIK0001937073_fund_no_ticker.json` | 8253 | 28586 | `8dbbe54ff58e185e726102c2c09c816959d6546650b10ac84b01ba34d0d31cd2` | 6, 05:25:33. `.../CIK0001937073.json` | 200 | An issuer without ticker and without SIC code (a closed-end fund). First 40 of 162 rows |
| `submissions_404_unknown_cik.xml` | 301 | 301 | `84d020051621681138a48ef93c118e799da1a7c86fceb023af13a617e4bb3dfe` | 11, 05:27:15. `.../CIK0000000000.json` | 404 | An unknown CIK: an XML error document (`NoSuchKey`) sent with `Content-Type: application/json`. The file is named `.xml` for what it is, not for what the header says |
| `submissions_CIK0001067983_berkshire.json` | 7836 | 164079 | `2dac60f2ebe0e6593bac5ad6b3a724bc6798ae8efd9a3ae4e3477bda0442fa43` | 12, 05:27:56. `.../CIK0001067983.json` | 200 | An issuer with two share classes (`BRK-B`, `BRK-A`, both NYSE, SIC 6331) that also files as a reporting owner: its list mixes both roles, and several acceptance times fall after midnight UTC. First 40 of 1,018 rows |

### How the trimmed files were made

Trimming removed list elements and changed nothing else:

- EFTS pages: `hits.hits` was reduced to the positions named above. `hits.total`, the
  aggregations and the echoed query are untouched, so a trimmed page still *reports* 717 (or
  10,000) matches while carrying fewer hits than the 100 that were sent.
- Submissions documents: every column of `filings.recent` was cut to its first 40 rows. The
  profile fields and `filings.files` are untouched.

Each of the seven trimmed bodies was parsed and written back with
`json.dumps(data, separators=(",", ":"))`. Before anything was removed, the same serialisation of
the *whole* body was compared with the bytes received and was identical in all seven cases, so a
trimmed file differs from what was received only by the removed elements. The stored files were
checked against the raw bodies once more after this manifest was written: the five untrimmed
files are byte-identical, and the seven trimmed files equal the raw body with the stated
elements removed. The original sizes and hashes are in `recon_exchanges.json`.

The trimmed captures are not suitable for counting: use `acceptance_times.json` for anything
that needs all 3,189 rows.

## Derived files

| File | Bytes | SHA-256 | What it is |
|---|---|---|---|
| `recon_exchanges.json` | 12621 | `ffa3a91db3d3a12bc794855817576af1772c63aad55e09aeeb80e2c7f90dd020` | The transcript of the twelve requests. Per request: number, time, method, URL, status, `body_bytes` and `body_sha256` of the complete decoded body, `wire_bytes`, the content and caching response headers by value, the names of the other response headers (request and trace identifiers, by name only), and the name, size, SHA-256 and trimming of the stored file |
| `acceptance_times.json` | 148040 | `8b64ebf60a0119c72a788eeee49673d55c92f95696279985615d9e255ef89dd0` | The `form`, `filingDate` and `acceptanceDateTime` columns of `filings.recent`, copied unchanged and in order from the five **complete** submissions captures (requests 3, 4, 12, 6, 5): 3,189 rows. It exists so that the evidence for "`acceptanceDateTime` is real UTC" in `docs/sources/sec.md` can be recomputed by `test_the_acceptance_clock_evidence_quoted_in_the_docs` |

## Synthetic files

Written by hand from the published formats, kept small, and labelled inside where the format
allows a comment. Their made-up identifiers (CIKs starting `0000999` and `00017000`, accession
numbers starting `0000999`) follow the ones the rest of the test suite uses for its made-up
issuer in `tests/factories.py`: issuer CIK `0000999001`, owner CIK `0001700001`, ticker `ACME`,
accession `0000999001-26-000010`.

| File | Bytes | SHA-256 | What it stands for |
|---|---|---|---|
| `current_feed_synthetic.atom` | 7087 | `70ace34b0f4106bf3ac4f2aac127c52dfe9e8b1b3c711fc8d4245a79eb286f18` | The "latest filings" Atom feed, encoding ISO-8859-1. Twelve entries. Eleven of them merge into five filings: one with two reporting owners and the issuer; the plain owner-plus-issuer case; a `4/A` whose first owner has a parenthesis in its name; a filing whose owner entry has no `<id>` and whose issuer entry has no `<category>`; an entry with neither `<id>` nor `<link>`. The twelfth is a `424B2` entry that sits in between and must be ignored |
| `current_feed_empty_synthetic.atom` | 679 | `86e74ed4891f5779007833e7c34f7fc61cc7a6fad443c07bc907260c0157a79f` | The same feed with no entry |
| `submission_form4_synthetic.txt` | 3747 | `f54a6cf933f8e1ee6cf3ca61c149ee237c4f7bb3c387bbc944504a6b16cc9b5e` | A complete submission text file for a Form 4 in the plainest published layout: tab-separated `KEY:` header lines, one `REPORTING-OWNER` block before the `ISSUER` block, one document. It is the same made-up filing as feed entry `0000999001-26-000010` |
| `submission_form4a_two_owners_synthetic.txt` | 6610 | `29c57881012866e4f94cf687c3d451c280af1475bf70e0492c711bebaa7a853e` | A `4/A` laid out differently: header fields in another order, the issuer block first, address and former-name blocks, one owner block written `REPORTING-OWNER:` with tabs and one written `REPORTING OWNER:` with spaces, and a second document (`EX-24`) after the ownership XML. It is the same made-up filing as feed entry `0000999002-26-000007` |
| `company_tickers_synthetic.json` | 411 | `b64d07a3d5c3ce3888dcdcb3c30e83f572df64da817a9860560e7bd8f4a7ad5f` | `company_tickers.json` with six rows. Four reuse real, verified facts (the CIK, tickers and names of Apple, NVIDIA and Berkshire Hathaway exactly as the submissions captures give them, including the `BRK-B` / `BRK-A` spelling); two are the made-up issuers `ACME` and `EXBT`. The *shape* of the file is the unverified part |

What is unverified about them:

- The ownership XML inside the two submissions follows the element names and nesting of the SEC
  ownership schema as published for earlier versions. The captures show that current filings
  declare `schema_version: "X0609"`, and the fixtures declare the same, but the X0609 element set
  itself was not fetched. Both documents say `Synthetic test fixture. Not a real filing.` in
  `<remarks>`. Compared on 2026-12-13 with the twelve real `X0609` documents of
  `tests/fixtures/sec/real/`: every element path of the two synthetic documents occurs in them,
  and no pair of sibling elements appears there in the reverse order. Unseen is only where the
  `4/A` puts `dateOfOriginalSubmission` relative to `notSubjectToSection16` and the
  non-derivative table, because the one real `X0609` amendment has neither.
- That `<ACCEPTANCE-DATETIME>` is Washington wall-clock time is taken from the published format.
  The fixtures are written so that the header stamp and the feed's `<updated>` name the same
  instant under that reading (`20261210160500` and `2026-12-10T16:05:00-05:00`). One real pair
  agrees with the reading: the header of `0000320193-22-000061` and its row in the submissions API,
  recorded together by another project (`docs/sources/sec.md`, section 0.3).
- Real headers carry more than the synthetic ones: tabs after block names, a `FILING VALUES`
  block in each owner block, blank or filled `ORGANIZATION NAME` lines. The parser handles them
  all; the minimal copies in `tests/test_edgar.py` keep the tabs, the `FILING VALUES` blocks and
  the blank `ORGANIZATION NAME` lines under test.
- Whether the real feed lists a filing once per filer, in which order, and with which optional
  elements missing in practice.

## What these files do not contain

- No cookie, token or credential. No request needed one.
- No contact address. The only at-signs in the captures are an npm package scope in the stack
  trace of `efts_error_result_window.json` (`node_modules/@opensearch-project/...`); the synthetic
  feeds carry `webmaster@example.org` in their `<author>` element. A test scans the folder for
  anything shaped like an address outside `example.org`.
- `submissions_404_unknown_cik.xml` does contain the `RequestId` and `HostId` that the storage
  service put in its error document. They identify that one refused request and nothing else, and
  are kept because the file is stored byte for byte.

The captures name real people: reporting owners of public Form 4 filings and the addresses a
registrant publishes in its own EDGAR profile. They are public records as EDGAR serves them to
anyone, and they are here so that the parsers are tested against real documents.

## Replacing the synthetic files

Once `SEC_USER_AGENT` is configured and the live tests pass, capture one small real example of
each `www.sec.gov` format, store it here under a name without `_synthetic`, add it to the tables
above with its request and hash, and point the parser tests at it. Keep the synthetic files only
for the cases a real capture does not show (missing `<id>`, alternative header layouts).
