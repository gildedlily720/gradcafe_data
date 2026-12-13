# House Clerk PTR fixtures: MANIFEST

Source: U.S. House of Representatives, Office of the Clerk, financial disclosure reports
(`https://disclosures-clerk.house.gov`). Spec: `docs/sources/house.md`.

- Capture date: **2026-12-13**. Every file here was fetched between 04:06 and 04:39 UTC (Saturday
  evening, U.S. Eastern time); further recon requests whose responses are not stored here ran until
  05:19 UTC.
- Every request carried `User-Agent: insiderdesk-dev/0.1 (public filings research tool)` and went
  through the session's HTTPS proxy. No cookies or credentials were needed except where stated.
- `*.zip`, `*.pdf` and `*.html` files are **byte-for-byte response bodies**, unmodified.
- `headers/*.headers.txt` are unmodified `curl -D` dumps. Their first block
  (`HTTP/1.1 200 Connection Established` + blank line) is the local proxy's CONNECT reply, not a
  Clerk response; the Clerk's response starts at the `HTTP/2 ...` line. Line endings are CRLF.
- `*.pdfplumber.txt` and `*.pdftotext-layout.txt` are **derived** files (text extractions of the PDF
  next to them); see "Derived text files" below.
- Documents are referred to by DocID only. Filer names appear in the raw public records and, because
  the golden schema asks for them, in `expected/ptr/*.json`; nowhere else.
- Nothing in any downloaded file was addressed to an AI or asked for actions.
- Total size of this directory: about 2.3 MB.

## index/

| File | Request | Captured (UTC) | Bytes | Case |
|---|---|---|---|---|
| `index/2026FD.zip` | `GET https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2026FD.zip` | 04:07:06 | 67,954 | Current-year index ZIP. Members `2026FD.txt` (98,267 B) and `2026FD.xml` (518,027 B), both stamped 2026-12-11 09:09:30 (local Eastern time). 1,922 rows, 8 FilingType codes, 512 PTR rows (444 e-filed, 68 paper), 38 `W` rows with empty `StateDst` and `FilingDate`. Response headers: `headers/2026FD.zip.GET.200.headers.txt`. |
| `index/2025FD.zip` | `GET https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2025FD.zip` | 04:17:13 | 107,686 | Prior-year index ZIP. 2,981 rows, 12 FilingType codes (adds `O`, `E`, `G`, `B`), 4 DocIDs present 2 or 3 times, 5 paper PTRs filed in January 2026 but listed here, territory codes (`AS00`, `GU00`, `MP00`, `PR00`, `VI00`, `DC00`), unvalidated `StateDst` values (`CA00`, `PA35`). Headers: `headers/2025FD.zip.GET.200.headers.txt`. |
| `index/2027FD.zip.404.html` | `GET https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2027FD.zip` | 04:38:13 | 1,245 | Body of the HTTP 404 returned for a year whose ZIP does not exist yet (IIS error page, `text/html`). Headers: `headers/2027FD.zip.GET.404.headers.txt`. |

## headers/

| File | Request | Captured (UTC) | Case |
|---|---|---|---|
| `2026FD.zip.HEAD.200.headers.txt` | `HEAD .../public_disc/financial-pdfs/2026FD.zip` | 04:06:58 | HEAD works: 200 with `last-modified`, `etag`, `content-length`, `cache-control: max-age=<remaining edge TTL>`. |
| `2026FD.zip.GET.200.headers.txt` | `GET .../2026FD.zip` | 04:07:06 | Headers of the response whose body is `index/2026FD.zip`. |
| `2025FD.zip.GET.200.headers.txt` | `GET .../2025FD.zip` | 04:17:13 | Headers of the response whose body is `index/2025FD.zip`. |
| `2026FD.zip.GET.if-modified-since.304.headers.txt` | `GET .../2026FD.zip` with `If-Modified-Since: Fri, 11 Dec 2026 14:09:30 GMT` | 04:11:03 | Conditional request honoured: **304**, no body. |
| `2026FD.zip.GET.if-none-match.200.headers.txt` | `GET .../2026FD.zip` with `If-None-Match: "1595453d7989dd1:0"` (the exact current ETag) | 04:11:01 | ETag validator **ignored**: 200 with the full 67,954-byte body. |
| `2027FD.zip.HEAD.404.headers.txt` | `HEAD .../2027FD.zip` | 04:11:43 | Missing year: 404, `cache-control: max-age=43193` (negative-cached for 12 hours). |
| `2027FD.zip.GET.404.headers.txt` | `GET .../2027FD.zip` | 04:38:13 | Same for GET (`max-age=43200`); body is `index/2027FD.zip.404.html`. |
| `FinancialDisclosure.GET.200.headers.txt` | `GET https://disclosures-clerk.house.gov/FinancialDisclosure` | 04:09:11 | Headers of the search UI shell page (`search/FinancialDisclosure.html`); no cookie set. |
| `ViewSearch.GET.200.headers.txt` | `GET https://disclosures-clerk.house.gov/FinancialDisclosure/ViewSearch` | 04:09:40 | Headers of the search-form fragment (`search/ViewSearch.html`); sets the anonymous `.AspNetCore.Antiforgery.*` cookie (not a credential; the search endpoint works without it). The cookie value was replaced by `REDACTED` before committing. |
| `ViewMemberSearchResult.POST.200.headers.txt` | `POST https://disclosures-clerk.house.gov/FinancialDisclosure/ViewMemberSearchResult` (see `search/member_2026_all.html`) | 04:10:23 | Headers of the full-year search response: `cache-control: max-age=0, no-cache, no-store`, `vary: Accept-Encoding, Cookie`. |
| `ViewMemberSearchResult.POST.gzip.200.headers.txt` | Same URL, body `FilingYear=2026`, extra header `Accept-Encoding: gzip`, **no cookie, no token** | 04:14:45 | `content-encoding: gzip`, `content-length: 7130`. Body not saved: after decompression it is byte-identical to `search/member_2026_all.html` (same SHA-256). |
| `ViewMemberSearchResult.GET.405.headers.txt` | `GET https://disclosures-clerk.house.gov/FinancialDisclosure/ViewMemberSearchResult?FilingYear=2026` | 04:14:09 | GET is not allowed on the result endpoint: 405. |
| `ptr_<DocID>.pdf.GET.200.headers.txt` (17 files) | The `GET` of each PDF saved under `ptr/` and `ptr_paper/` | 04:26:39 to 04:36:42 | `last-modified` (e-filing timestamp for e-filed PTRs, scan/posting time for paper), `etag`, `content-length`, `cache-control: max-age=<remaining of 7 days>`. |

## search/

All from `https://disclosures-clerk.house.gov`. POST bodies are `application/x-www-form-urlencoded`.

| File | Request | Captured (UTC) | Bytes | Case |
|---|---|---|---|---|
| `FinancialDisclosure.html` | `GET /FinancialDisclosure` | 04:09:10 | 73,704 | Search UI shell page; inline script names the two partial views it loads (`/FinancialDisclosure/ViewSearch`, `/FinancialDisclosure/ViewReport`). |
| `ViewSearch.html` | `GET /FinancialDisclosure/ViewSearch` | 04:09:40 | 13,447 | Fragment with the Member form (`action=/FinancialDisclosure/ViewMemberSearchResult`) and the Candidate form (`action=/FinancialDisclosure/ViewCandidateSearchResult`), option lists, and a hidden `__RequestVerificationToken` in each form (both values replaced by `REDACTED` before committing; 13,741 bytes as received). |
| `ViewReport.html` | `GET /FinancialDisclosure/ViewReport` | 04:10:09 | 7,242 | Fragment listing the yearly ZIP download links (2008 to 2026 only). |
| `member_2026_all.html` | `POST /FinancialDisclosure/ViewMemberSearchResult`, fields `LastName=` `FilingYear=2026` `State=` `District=` `__RequestVerificationToken=<from ViewSearch.html>`, with the antiforgery cookie | 04:10:23 | 247,777 | Full-year member search: one HTML table, 521 rows, no server-side paging (512 `PTR Original`, 5 `Extension`, 2 `New Filer`, 2 `Termination`). Office formats `AA99`, `AA99` padded with 6 spaces, and `Former Member (AA99      )`. Filing Year `2026` and `2025 - 2026`. |
| `member_2026_NV.html` | Same endpoint, fields `LastName=` `FilingYear=2026` `State=NV` `District=`; **no token, no cookie** | 04:14:40 | 1,672 | State filter; 2 rows. Proves the antiforgery token is not enforced. |
| `member_2026_CA16.html` | Same endpoint, `LastName=` `FilingYear=2026` `State=CA` `District=16`; no token, no cookie | 04:14:42 | 2,157 | State + district filter; 3 rows, one of them a paper PTR (7-digit DocID). |
| `member_2026_AK00.html` | Same endpoint, `LastName=` `FilingYear=2026` `State=AK` `District=00`; no token, no cookie | 04:38:14 | 1,692 | At-large district is `00`; 2 rows; name with a suffix (`... III.`). |
| `member_2027_empty.html` | Same endpoint, `LastName=` `FilingYear=2027` `State=` `District=` with token and cookie | 04:14:10 | 736 | A year with no filings: HTTP 200 with an empty `<tbody>`. |
| `candidate_2026_NV.html` | `POST /FinancialDisclosure/ViewCandidateSearchResult`, fields `LastName=` `ElectionYear=2026` `State=NV` `District=`; no token, no cookie | 04:14:43 | 18,882 | Candidate search: 36 rows (22 `Candidate/Misc`, 8 `Extension`, 4 `FEC Non-Filer`, 1 `FD Amendment`, 1 `Withdrawal`), third column is `Election Year`, Office reads `Congressional Candidate (NV01)` (15 of 36 padded with 6 spaces inside the parentheses), links point to `public_disc/financial-pdfs/2026/...` (19) and `public_disc/financial-pdfs/2025/...` (17). |

## ptr/ (electronically filed PTRs, text PDFs)

URL pattern `GET https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/<Year>/<DocID>.pdf`, where
`<Year>` is the index `Year` field (2026 for the first 13 rows, 2025 for the last two). Each PDF has
two derived siblings, `<DocID>.pdfplumber.txt` and `<DocID>.pdftotext-layout.txt`, and its response
headers in `headers/ptr_<DocID>.pdf.GET.200.headers.txt`. "tx" = number of transaction rows.

| DocID | Year dir | Captured (UTC) | Bytes | Pages | tx | Case |
|---|---|---|---|---|---|---|
| 20020055 | 2026 | 04:26:39 | 61,452 | 1 | 1 | Smallest e-filed PTR of 2026. Single purchase, blank Owner (the filer), asset without ticker `[HN]`, amount wrapped onto a second line, at-large district `AK00`, filer name with a suffix (signature line has no space before the comma), DocID created long before filing (filed 6/12/2026). |
| 20036867 | 2026 | 04:26:52 | 69,987 | 1 | 1 | Spouse (`SP`) partial sale `S (partial)`; ticker and type code on the continuation line merged with the amount's upper bound; cap-gains box **checked**; `Subholding Of`; Investment Vehicle Details section. |
| 20033705 | 2026 | 04:26:49 | 67,813 | 2 | 2 | Filed 2026-01-01 with December 2025 trades (listed in 2026FD). `[CS]` and `[VA]` assets without tickers; `$5,000,001 - $25,000,000`; type code alone on a third line; `Description` lines; signature line alone on page 2. |
| 20038015 | 2026 | 04:26:51 | 93,023 | 2 | 4 | Rows identical except for `Subholding Of`; nested subholding written with `>` (and `⇒` in the vehicle list); 1 of 4 boxes checked; IPO section on page 2. |
| 20033725 | 2026 | 04:29:18 | 83,364 | 3 | 18 | Options `[OP]` (4 rows); exchange `E` with an **exact amount** `$15.00`; `(AB) [AB]`; two-line descriptions whose second line starts with a date-like token (`1/16/26.`); rows split by page breaks (description after the repeated header; asset name continued after the repeated header); 3 boxes checked. |
| 20034452 | 2026 | 04:29:15 | 64,828 | 1 | 1 | **Amended** row: 10-digit ID `2000154444` in the ID column (shifts all columns to the right); `Filing Status: Amended`; trade 12/26/2025, notified 01/21/2026, filed 5/15/2026 (lag 140 days). |
| 20034579 | 2026 | 04:29:22 | 96,316 | 5 | 40 | Open-ended amount `Spouse/DC Over $1,000,000`; municipal securities `[GS]` without tickers; `[OT]`; a row with `Location` + `Description`; an amount whose upper bound is separated from its row by a page break; 15 boxes checked, one of them sliced by a page break. |
| 20034589 | 2026 | 04:29:16 | 64,807 | 1 | 1 | Asset name containing two `MM/DD/YYYY` dates (`US Treas Bill Mat 10/29/2026 DTD 10/30/2025 [GS]`). |
| 20035003 | 2026 | 04:29:33 | 83,589 | 3 | 18 | Document-level `COMMENTS` section (free text after the vehicle list); filer suffix; 10 boxes checked; `[GS]` row whose name continues with a date-like token (`6/15/2028`). |
| 20035491 | 2026 | 04:26:45 | 164,376 | 13 | 99 | Long report. Owners `DC`, `JT` and blank; two exchanges `E` with range amounts and descriptions; municipal bond names wrapped over 3 to 5 lines; two fully identical rows (#70 and #71); vehicle list with its own `Description` lines; 12 page breaks, several inside rows. |
| 20035563 | 2026 | 04:29:23 | 101,594 | 5 | 32 | Exact amount `$344.99`; ticker with a dot (`BRK.B`); `SP` and blank owners; 28 boxes checked; rows without `Subholding Of`; **row 32 is dated one day after the filing date** (negative lag); vehicle list split by a page break. |
| 20035821 | 2026 | 04:29:19 | 95,941 | 2 | 3 | CUSIP in parentheses before `[GS]` (not a ticker); subholding containing `>` and `&`; vehicle list with `Location` lines; page break between the IPO heading and its `Yes No` line. |
| 20037958 | 2026 | 04:29:31 | 89,686 | 1 | 1 | `[GS]` without ticker, whole row on one line; description `Maturity Date: 12/03/46`; `last-modified` is 03:48 GMT on the day after filing (same day in Eastern time). |
| 20026489 | 2025 | 04:36:41 | 61,956 | 1 | 1 | 2025 format check (identical to 2026). Crypto asset `[CT]`; filed 2025-01-01 with a December 2024 trade. |
| 20030594 | 2025 | 04:36:42 | 65,747 | 1 | 1 | 2025 **Amended** row with 10-digit ID `2000140313`; `[PS]`; `Location` and `Description` lines; box checked. |

PDF container variants (both are in this set; the text layout is the same in both):

- **RC4-encrypted, permission-restricted** (standard security handler V=2 R=3, 128-bit key, empty
  user password, `P=-1849`: printing allowed, copying and changing not allowed; `pdfinfo` says
  `Tagged: no`): 20020055, 20026489, 20030594, 20033705, 20033725, 20034452, 20034579, 20034589,
  20035003. These are the nine fixtures filed up to 2026-07-15. pdfplumber, pypdf and poppler open
  them without a password.
- **Unencrypted** with `MarkInfo`, an XMP `Metadata` stream and a `GTS_PDFA1` output intent in the
  catalog (`pdfinfo` says `Tagged: yes`; there is no structure tree): 20035491, 20035563, 20035821,
  20036867, 20037958, 20038015. These are the six fixtures filed from 2026-09-25 on.

Neither variant has a creation or modification date in its metadata (`Info` holds only `Creator`
and `Producer`).

## ptr_paper/ (paper PTRs, scanned image PDFs)

Same URL pattern (`.../public_disc/ptr-pdfs/2026/<DocID>.pdf`).

| DocID | Captured (UTC) | Bytes | Pages | Case |
|---|---|---|---|---|
| 8221321 | 04:26:59 | 45,954 | 2 | Paper PTR, 7-digit DocID starting with 8 (index FilingDate 2/9/2026). One 2200x1696 1-bit CCITT image per page (200 dpi, landscape 792 x 610.55 pt), no fonts, no text layer. |
| 9116421 | 04:27:00 | 22,442 | 1 | Paper PTR, 7-digit DocID starting with 9 (index FilingDate 12/3/2026; PDF created 5 days later by `OmniPage CSDK 22`). Same structure, no text layer. |

Their derived text files show what the extractors return for a scan:
`8221321.pdfplumber.txt` = `"\n\f\n"` (two empty pages), `8221321.pdftotext-layout.txt` = `"\f\f"`,
`9116421.pdfplumber.txt` = empty file, `9116421.pdftotext-layout.txt` = `"\f"`.

## Derived text files

Produced on 2026-12-13 by a scratch script (not in the repository) with python 3.13.18,
pdfplumber 0.11.10 (pdfminer.six 20260107) and poppler 24.02.0. Regenerating them from the fixture
PDFs with those versions reproduces all 34 files byte for byte.

- `<DocID>.pdfplumber.txt`: for each page `page.extract_text()` with default arguments (empty string
  if `None`); pages joined with `"\n\f\n"`; written as UTF-8 with LF line endings and **no trailing
  newline**. NUL characters (U+0000) emitted by pdfplumber for small-caps glyphs are preserved, so
  these files look "binary" to `grep` (use `grep -a`).
- `<DocID>.pdftotext-layout.txt`: raw stdout bytes of `pdftotext -layout <pdf> -` (UTF-8; pages end
  with a form feed; no NULs).

## expected/ (golden files) and how each was verified

| File(s) | Content | Verification |
|---|---|---|
| `expected/ptr/<DocID>.json` (15 files, 223 transactions) | Expected parse of each PDF in `ptr/`: `doc_id`, `source` (fixture path, URL, index `Year`/`FilingType`/`FilingDate`/`StateDst`), `page_count`, `filer` (`name`, `status`, `state_district`), `signed_name`, `signed_date`, `ipo`, `document_comments`, and `transactions[]` with `n`, `transaction_id` (10-digit ID of an amended row, else null), `owner` (`SP`/`JT`/`DC`, null = blank column = the filer), `asset_raw`, `asset_name`, `ticker` (null when absent), `asset_type`, `transaction_type` (`P`, `S`, `S (partial)`, `E`), `transaction_date`, `notification_date` (ISO), `amount_raw`, `amount_kind` (`range`/`over`/`exact`), `amount_min`, `amount_max` (null for open-ended), `amount_exact` (decimal string for exact amounts, else null), `cap_gains_over_200`, `filing_status`, `subholding_of`, `location`, `description`, `comments`. | Drafted with a coordinate-based prototype parser, then **every one of the 223 transaction records was read by eye against the raw lines of `<DocID>.pdfplumber.txt`** printed next to the parsed fields (all text fields, both dates, amounts, labels, continuation lines, page-break joins). Header and signature fields were read against the raw text; `source` fields against the raw index rows. All 223 cap-gains flags and all 15 IPO radio buttons were checked by eye on page images rendered with `pdftoppm` at 175 dpi (60 boxes checked, 163 unchecked; IPO = No in all 15). Rows cut by page breaks were inspected on both pages. Two further independent parsers (regex over the pdfplumber text, regex over the `pdftotext -layout` text) agree with every text field. No discrepancy was found, so no draft value had to be corrected. Conventions: exact amounts use `amount_min = floor`, `amount_max = ceil` (`$344.99` gives 344/345, `$15.00` gives 15/15); `Spouse/DC Over $1,000,000` gives `amount_min = 1000001`, `amount_max = null`. |
| `expected/ptr_paper/<DocID>.json` (2 files) | Expected classification of the scanned PTRs: no text layer, no fonts, per-page image facts, `expected_parse_status: "needs_ocr"`, `transactions: null`. | From `pdfinfo`, `pdfimages -list`, `pdffonts` and the two extractors' output; one page of each was rendered and looked at (a scanned paper form). Scan contents were not transcribed. |
| `expected/search/member_2026_NV.json`, `member_2026_CA16.json`, `member_2026_AK00.json`, `member_2027_empty.json` | Expected rows of the four small search fragments: `href`, absolute `pdf_url`, `pdf_dir`, `url_year`, `doc_id`, `office`, `filing_year`, `filing`. Name text is intentionally left out. | Written by hand from the raw HTML, then compared with a BeautifulSoup parse of the same files (equal). |
| `expected/index/2026FD.json`, `expected/index/2025FD.json` | Structure facts of each index (members, encoding, header, row counts, FilingType counts, duplicate DocIDs, empty-date rows, PTR totals and per-month electronic/paper split) and a list of sample rows chosen as edge cases (non-name fields only, with the PDF URL each row maps to and the evidence for that URL). | Counts computed twice, by a Python script and independently with `awk`/`sort`/`uniq`; both agree. Each sample row was read by eye from the raw TSV line. `pdf_url_evidence` says whether the URL was confirmed with a live HEAD on 2026-12-13, taken from a search-result link, or only follows the pattern. |
| `expected/lag/fixture_ptrs_2026.json` | Per-transaction `lag_days = index FilingDate - transaction_date` for the 13 fixture PTRs of 2026FD (221 transactions) plus summary numbers. Test oracle for the lag function only; **not** the statistic to show users. | Computed by script from the verified PTR goldens; three values recomputed by hand (30, 140 and -1 days). |

## Examined but not saved

To keep the fixture set small, these were downloaded once into scratch space and are not in the
repository: 17 further e-filed 2026 PTR PDFs used for the layout survey and the disclosure-lag sample
(DocIDs 20030977, 20033789, 20033927, 20033983, 20034158, 20034274, 20034359, 20034498, 20034585,
20034998, 20035147, 20035204, 20035340, 20035408, 20035562, 20035585, 20035776), one further paper PTR
(9116437, 28 pages, no text layer), the site's script bundle `/scripts/main.min.js` (532,671 B), the
member search for FilingYear=2025, the all-state candidate searches for ElectionYear=2026 (2,893
rows, 1,464,641 B) and ElectionYear=2027 (empty table, 672 B), the response headers of 512 HEAD
requests (one per 2026 PTR PDF), the probes of wrong-directory and wrong-year PDF URLs, of the yearly
ZIPs 2008 to 2026 and 2099 (HEAD), the conditional-request and `Range` tests, and
`GET /robots.txt` (404). Their findings are in the spec.

## SHA-256 of every fixture file

Format: `sha256  bytes  path` (path relative to this directory; this file itself excluded). 116 files, 2,228,895 bytes in total.

```
3fd2d34ca85d1b884f8bdaa4c065d7fb858df406db65b167e9ed3e938c320503    12840  expected/index/2025FD.json
bc2e2563cff68bcbf0a3fd332bf89e746a19e3efc86ce5ced1946277cdf4088a     7397  expected/index/2026FD.json
07bf1bf262345944c96bd59c3b6a2cdaf93cc4e3df4856943d6dc3c732dbe87d     4635  expected/lag/fixture_ptrs_2026.json
c97c171e65f8b4bb50fb8f5933dcdbbef76495d9f9ce2b886472088e8d5f31e6     1223  expected/ptr/20020055.json
083e406630b623f1188ad9c2ad76e50c44e0f488765e840c42cb9529dee1d628     1195  expected/ptr/20026489.json
be1a4edaa471125db091e9604e67b75b3e09ce152ce15025675cbb5c66b84e20     1298  expected/ptr/20030594.json
1502def9199d5f32b0d65b07bdbf8374b0f50d94fcc61e7cdb51037d1cc92396     2134  expected/ptr/20033705.json
93c79bfdf8d8719192d580d0e970bc87bd02e0f89885c7bb4e8dc3c0b4651259    14321  expected/ptr/20033725.json
47cf60feca3ca357a65b57395c904f37087b37c31bc9d8fd6c21bb9e81761656     1244  expected/ptr/20034452.json
a27dc33a0801314ae9efe33ece2a2a0a9e284df349050af185ec75c034e6b7cc    27016  expected/ptr/20034579.json
59bae19de6c4b8b370a504ecbfd1a033e5599c9c0e3098feb4430067179f80fb     1271  expected/ptr/20034589.json
efbc317f6d857fb7f229331fe87aad568fee3a7434d39242b6a7cc3e6a661993    13575  expected/ptr/20035003.json
01f563c7c45f616603661c31e923ae4f86cb004cb59bf54acda89633a729d359    72283  expected/ptr/20035491.json
ef694fb23aec1dd5aa9958764e493d3a33fe93c52f0c17e008cb7bcd1c0d9f1b    22565  expected/ptr/20035563.json
83513486a2aa72f37dddb8f450775bd89b9d7dff9840fcd5e1e21b38c1e75156     2681  expected/ptr/20035821.json
b8426e7595206d764a329e34a3a42cb83f6d89d7f68f6d29f30d1b658ed70172     1282  expected/ptr/20036867.json
40a6297b9c5626e345f1ec2ba16ffc003e0c38faa5d4333450b408e81ba21872     1277  expected/ptr/20037958.json
2ca8ae58f91f88998b9773de7529ee28d42c12b8bd0d59dae7e451164102630d     3399  expected/ptr/20038015.json
fe9703dd06519f62e1bfc738cb0bbe49cff57c1660bb56db1b7490d22d0caa4e      890  expected/ptr_paper/8221321.json
f2e40db2dece0f56727c946ea2359b6577cd3c0963cedb8ff78cf68942521601      726  expected/ptr_paper/9116421.json
b477820c1038b9836ffe614f29bdfbd82d2d04def0d78fa38bdce429e0cb41d1     1046  expected/search/member_2026_AK00.json
dda651d7239978c204e5a9befa4aa5a492ee11375eccad2ba45ecebb8ad4ecb8     1372  expected/search/member_2026_CA16.json
66545d7b2bb5c80aeb5ea3e52417f1ccce89222772f6eb048228aa3be7acbc43     1042  expected/search/member_2026_NV.json
4bf3db5f1849ec2a8afe2a6f39b1175b26ddaae8d7e73d9dbe126555a427cb96      320  expected/search/member_2027_empty.json
d6d1668dd4ee23ac1e2e6c9927a535b6fa2cf32efc2294c9ca68867f899d9e2c      357  headers/2025FD.zip.GET.200.headers.txt
749d945c1e050911bf98fbb174f5f97f73ee95dc251f7d9c5103e03644b1c582      356  headers/2026FD.zip.GET.200.headers.txt
2c580e10e8eec8e5322e29c86a83aa2a0942620485c585b911af266fdc8228c4      238  headers/2026FD.zip.GET.if-modified-since.304.headers.txt
6b1c1400ae94f43f8a780a03a0f67e66daede01b618029ae04160d8948b1db5a      356  headers/2026FD.zip.GET.if-none-match.200.headers.txt
eb36268379581cb762b63ecd9585f5d9408481e7acd9487c7016c58a8d256267      356  headers/2026FD.zip.HEAD.200.headers.txt
918da68cf2ae9687869c26540d4f4a74ef8cb3fe04de16c51779e4d444221108      241  headers/2027FD.zip.GET.404.headers.txt
920fe4e429da1baee32cc017c6489e6d4faa2ae5ae57a757a10ff37b086404e6      241  headers/2027FD.zip.HEAD.404.headers.txt
2532d930aa4c144b6e47dd3fef2b5228ed71a693b702ce807ed39241b03099c5     1254  headers/FinancialDisclosure.GET.200.headers.txt
10fcfa4e3d0d7cf5ec40724f94c599dffaaebb51a31ac3c10980d1b0a7017125      308  headers/ViewMemberSearchResult.GET.405.headers.txt
4946c3e6c8d57d2e52328219ae924691e10ce2df5f43b810bb09280b9299a811     1262  headers/ViewMemberSearchResult.POST.200.headers.txt
84142e20a5551a580e724630e9de0e3dff94f4d5f81cd848c5121db7710d2c2f     1308  headers/ViewMemberSearchResult.POST.gzip.200.headers.txt
6227293ba3865214227eeca7c55a7ec7f3918c07cee75357dc99ab341a421c90     1378  headers/ViewSearch.GET.200.headers.txt
95477ecfa9d0709eb322a80cd7065b85fcde88d59d12bbb4c5c3755e8b7b8444      344  headers/ptr_20020055.pdf.GET.200.headers.txt
0a3cdc9c1c17136fb36ba4504532b07f1243e8295f818c4f99abadfb1f19f23d      334  headers/ptr_20026489.pdf.GET.200.headers.txt
d41d0fb18f582023697a753b9a8f5977b3df1ca7a0ef039a08a10b2bf3853a4f      334  headers/ptr_20030594.pdf.GET.200.headers.txt
5c928204b3de0bc8ea2520e41b3df8b24827c80c2e57bf103067c6e72cfc8dbf      344  headers/ptr_20033705.pdf.GET.200.headers.txt
94edf1eb311a11b1809018b6b6bd8805c8918478db016205d6f5e19596496444      343  headers/ptr_20033725.pdf.GET.200.headers.txt
30b694ed502b02646b87622586b57a53193e31aa5585134071d7839333847a91      344  headers/ptr_20034452.pdf.GET.200.headers.txt
bd8ea3788ad3444da12898844b1a20cec1565d0947eef3738de0606152b64555      342  headers/ptr_20034579.pdf.GET.200.headers.txt
a5a0119ed464e08bcf96e2a8375eb44e37a89dea484fb4f5b95dd0091836801e      343  headers/ptr_20034589.pdf.GET.200.headers.txt
cd3810a2b69729d58bc3485cbb03c99bae47784577e3cb7f378ee55d76ffa94f      344  headers/ptr_20035003.pdf.GET.200.headers.txt
e4eeeb21b395b9e1718e8825f0d581795127e4518f6a0b9860ef97147803b17d      344  headers/ptr_20035491.pdf.GET.200.headers.txt
3e736578e742a8c01dfd489f2ecb0bde25b042232dccb447cce5a1f55d9893f1      345  headers/ptr_20035563.pdf.GET.200.headers.txt
de3e104d8dbddf81e9e51ee0a20879675f237ff45f3420780002d5c2261e665f      344  headers/ptr_20035821.pdf.GET.200.headers.txt
defadd58f16772915ffd7b9366e8bf1e7416085683a6e09319f42fca0f982ffd      343  headers/ptr_20036867.pdf.GET.200.headers.txt
be95ee8fd69d03b3ecd51021f9063c82a05459b788909ea97e08f6f68b7cc818      344  headers/ptr_20037958.pdf.GET.200.headers.txt
2370c9de06541e2369e642e07f490a29cc01689e149dc721b549d65fd906730f      344  headers/ptr_20038015.pdf.GET.200.headers.txt
09c60406ae8411213a3fe9ade9bd255c704877cfa9bbf40ef4ee7f0c3d56044d      344  headers/ptr_8221321.pdf.GET.200.headers.txt
195d8c1d18cb24e1d5d4fc591c0b6f7c0eeef3f485adcad2837ad47f35f1317a      344  headers/ptr_9116421.pdf.GET.200.headers.txt
6b62b159e0004d0211e0db40f367676109cb49a2f4314b59cdca83d80505df64   107686  index/2025FD.zip
c697f5d9c243699f02c7a65eaaf780e3f7a9e3aa361251ca99ee2aae855737e0    67954  index/2026FD.zip
dc1d54dab6ec8c00f70137927504e4f222c8395f10760b6beecfcfa94e08249f     1245  index/2027FD.zip.404.html
4a12b888c2c89ebbfad5c280fa8a6af52489218dbec402ca2abc803436d8fa3f    61452  ptr/20020055.pdf
ef3c092e88a9ab636df79487fd1f1076b5003789ba0e73948038bbace7c05565      917  ptr/20020055.pdfplumber.txt
80a6076072726dfc91ab10b2d75c9f45e6e7e2734166b8e345ce9b3fa1cdb1a7     1746  ptr/20020055.pdftotext-layout.txt
caeb2b7977bda06dc0a7e82dd6c60a22ba166361361017ee119c8c7de7f53f12    61956  ptr/20026489.pdf
781865432a7df4f343ed0da791f0907adf70e3f3af001887d2f616f694af0bbe      903  ptr/20026489.pdfplumber.txt
1dbcdda6ed2abe645de21ed26697faa09b0cdee56d34361b62fb5cf387906284     1627  ptr/20026489.pdftotext-layout.txt
fb44d41d91bbc12f28a1065bcbab2af5206e410719fe9a857f1b01a721e696d9    65747  ptr/20030594.pdf
99d59230181ec1e4e221b967f34c193f0019421f985de23922dd390e1e553ee0     1117  ptr/20030594.pdfplumber.txt
66aa2dbbfcae8c8ba7f2d5ebe7df5b0d7bb3096fb752f130d0d67cf3996200d0     1970  ptr/20030594.pdftotext-layout.txt
a031c9c6244b26d42671102f35fa376442703afad53ef9debb5eced89c62fa71    67813  ptr/20033705.pdf
e3f99bca0c21ac7e7c4ed7d4909d114916cda18325f8b07cbb75bf2b353683b8     1366  ptr/20033705.pdfplumber.txt
25fb671aae8055590287dfac48ce7b0f01e9d9c8b8ee9e6ee32c66a65aa4794b     2482  ptr/20033705.pdftotext-layout.txt
8ddf562e617976594595f2e921d63f9aab8dfd898524673d4560dfe495cfd28f    83364  ptr/20033725.pdf
7f6fd21d21e789cfa4d815edd4df43fae20146923711536c5b02ef3c7c83b784     4635  ptr/20033725.pdfplumber.txt
49cc42b1a2c0665101a1b115aeac3548e54d4559eb4464d25d30781bc712b3f2     9181  ptr/20033725.pdftotext-layout.txt
1f05c5e87fdbb5e558c850d6244f6ad0d2b1b4b1bd37efaa385c09c6730ca1f3    64828  ptr/20034452.pdf
bf2fefca5c978e117b7824e73ba5f6fe6dc37f796a7ae6acb5a1ebf6b46b9738     1001  ptr/20034452.pdfplumber.txt
185a537f530d397467a204a41b6afecad869eb020fc2a9a694ad6656a1761a78     1810  ptr/20034452.pdftotext-layout.txt
880d03a0d2f87615d2bbacc69ba7c3ba85891cbf6d0a7c2be8d86e9fc88f0c62    96316  ptr/20034579.pdf
d8b905401eecfaaa4728945cf99cdaf6abdb77f70ef000ed38fde9a67a8decce     4977  ptr/20034579.pdfplumber.txt
85b3212820e49e12fa973e571ac7e64cb5381eda59348a86b0fcdcf605c3995d    12391  ptr/20034579.pdftotext-layout.txt
d2409a12eb43477f2f4a039d608e40d41a31ec260f0b14b403e2ed62155eadf9    64807  ptr/20034589.pdf
11e185d73e98b223635257052ade4358618252676a1ae9d7c8cc5f80b7e30fec     1031  ptr/20034589.pdfplumber.txt
ff2bd1691e77e66bcee02bff520298043807f20ce050f0308dabd412f6d76f70     1892  ptr/20034589.pdftotext-layout.txt
de4533ebba86cbd6ce4a9fbd505f00570d46fc1fcdd5cbeb551399ab27e96fc3    83589  ptr/20035003.pdf
6e7528b99c91e4e416abb3f11e57b716d1df17bf8f25f3d835a4fa70b00dc2b9     3997  ptr/20035003.pdfplumber.txt
436877bb35086935bfa51c220658e0b8403691f1fed6a773854fee1ed58bbae0     6985  ptr/20035003.pdftotext-layout.txt
ed79fd9e424e68499cc924d888446f8c5aff735c528f0671917389126ee2ff95   164376  ptr/20035491.pdf
9984acbca15dffec129c9870c3acc04294b9cab2baeae43062fb13f399b18ae7    18000  ptr/20035491.pdfplumber.txt
ea03794eca334d5a09e1ac56910c1f7ae86510413deabe7d35e1979c50624dea    32428  ptr/20035491.pdftotext-layout.txt
0108442fd08e35ac04cfbaf84f9ed004d6831c0bc830b197f809951ac31131a5   101594  ptr/20035563.pdf
2156fab7212188c3d8565b074ee3c90c4437d7baff6e00e0a34f3b5e1506855d     5302  ptr/20035563.pdfplumber.txt
a82f9864a2803c2b0293562926ff889b421238036130dbd8aa3cfd3d6ef46980    11006  ptr/20035563.pdftotext-layout.txt
16256718abd30eb7d39e3dc38b80378d862da285cd581126e78678d8ab549156    95941  ptr/20035821.pdf
b44b328d0b11cafd0520e684601e7442b5e45ce3f95e07ddce661886ec1659ae     1477  ptr/20035821.pdfplumber.txt
0eb9d9ea60f977e4da62c095ee816e92b3a546d062943f8c2ba4e04f9e5f1ed8     2711  ptr/20035821.pdftotext-layout.txt
b5cd3f0c38cf303299c5991af1c15b90ea611a67a70f9e8961171bcab605a5e8    69987  ptr/20036867.pdf
50defbed91a913a3c127087b7a7a346439ff3551bb46a4a80fcbacb1d396190f     1047  ptr/20036867.pdfplumber.txt
4c6a4ceea72dd69efbf84dce2959c7e1717eca28120979df00410ac754a4a15b     1889  ptr/20036867.pdftotext-layout.txt
f4893260b2f5b3aa52c8fffff1f1703b9f587a2452f13e8f6fb7fbe5a915a820    89686  ptr/20037958.pdf
48189594ecd74a3e8a624856a4efd1902af51ebb659aa803d3c9e5f061a327a2     1087  ptr/20037958.pdfplumber.txt
56f3ce712fb3fc300196bc7dc5fa6e3d46c8e841d46611b243df8904d1e8d34a     1878  ptr/20037958.pdftotext-layout.txt
b9fd203721dc096526e67ff600448423727ac55694bba12242150a54b84538eb    93023  ptr/20038015.pdf
ca99a0ceeabe8f009a1758704ae4cd5402d7d4d5be4ead4dcc0afab5c5a23679     1643  ptr/20038015.pdfplumber.txt
587a6429d499909b1158ab6076e1663e29f8b86d5b060a712b0eafb98015c549     2813  ptr/20038015.pdftotext-layout.txt
a11a8608a49ddd4dc599c5c7cdd00c08d4a18849bd5ca9157f5678f8de83e67b    45954  ptr_paper/8221321.pdf
8e41877cbb42f04b2943396935a2cab96094dc95465e27d2e3d5cd2513476812        3  ptr_paper/8221321.pdfplumber.txt
7060584c3e59f0b2f12f34aa0b40faadf4aa5790a0459f3319852bcd63262cbb        2  ptr_paper/8221321.pdftotext-layout.txt
0540ac29ae16095f03a2e25a4a63afb94da5617ee710299eb2dfcbab833e5e45    22442  ptr_paper/9116421.pdf
e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855        0  ptr_paper/9116421.pdfplumber.txt
ef6cbd2161eaea7943ce8693b9824d23d1793ffb1c0fca05b600d3899b44c977        1  ptr_paper/9116421.pdftotext-layout.txt
541a7a364803ee52adf2b693de491a3c129ee10442c407f80b3cd91d99c5a19b    73704  search/FinancialDisclosure.html
c361a6e9a30c8ee7a35c24d01a3c7516f304323196b38b136b17613998732e5e     7242  search/ViewReport.html
4b2b3d93197e2b502322d1711e20f4b8cda80a61f0bd8e7262e81bba1f14cc00    13447  search/ViewSearch.html
7c0dbd31f2325045f837b1c5401baa96c3c4f276562853c9359666a3b998b67e    18882  search/candidate_2026_NV.html
cbf59b66110c75f8a82ae955cf6db4ef265a635abb52703a2595ea174c9a9201     1692  search/member_2026_AK00.html
e72010426297f730ec3fc344bd5e46038d4920ef903b017a7828ad5e9ac61714     2157  search/member_2026_CA16.html
c9ecae8a0a896b2bd3cd39893665ed1c569d66c61ab7cb98f57763d6b7993501     1672  search/member_2026_NV.html
c4cdca8f160c2a9d06ec3e3fffdfc78d5ce575d3e4b151a8d40328ef782748e2   247777  search/member_2026_all.html
5c1cd6002ceab79502e43bab8a51075cbb6a3983275e466638cc63c7354f64ea      736  search/member_2027_empty.html
```
