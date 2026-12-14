# House Clerk financial disclosure: Periodic Transaction Reports (source key `house`)

Ground truth for the House PTR ingester, established by live reconnaissance on **2026-12-13**
(04:06 to 05:19 UTC, which is Saturday evening 23:06 to 00:19 U.S. Eastern time). Everything in
sections 1 to 8 was observed that day unless a sentence says otherwise; section 10 lists what could
not be verified. Fixtures, golden files and their manifest are in `tests/fixtures/house/`
(`MANIFEST.md` there lists every file with URL, method, parameters and case). Fixture paths below
are relative to that directory. Documents are referred to by DocID only.

## 0. Status

Recon is complete for the index, the search endpoint and the electronically filed PDF format. A
parser built from sections 4 and Appendix A reproduces all 15 golden files. The one thing that a
single weekend snapshot cannot answer is **how long after filing a report becomes publicly
visible** (section 5.1); the poller must measure it.

About 680 read-only requests were made at 1.2 requests per second or less, 512 of them in one HEAD
sweep. Every response was the expected 200, 206, 304, 404 or 405. No 403, 407 or 429, no challenge
page, no cookie or token needed anywhere. No downloaded file contained text addressed to an AI or
asking for actions.

### 0.1 Endpoints at a glance

Host: `https://disclosures-clerk.house.gov`. Send `User-Agent: insiderdesk-dev/0.1 (public filings
research tool)` on every request. No other header, cookie or credential is required.

| # | Purpose | Method and path | Use |
|---|---|---|---|
| 1 | Yearly index of all filings | `GET` or `HEAD /public_disc/financial-pdfs/{YYYY}FD.zip` | Reconciliation, filing dates |
| 2 | PTR document | `GET` or `HEAD /public_disc/ptr-pdfs/{Year}/{DocID}.pdf` | The transactions |
| 3 | Any non-PTR document | `GET` or `HEAD /public_disc/financial-pdfs/{Year}/{DocID}.pdf` | Not needed for PTRs |
| 4 | Member search | `POST /FinancialDisclosure/ViewMemberSearchResult` | Cheap new-item detector |
| 5 | Candidate search | `POST /FinancialDisclosure/ViewCandidateSearchResult` | Not needed (no PTRs) |
| 6 | Search form fragment | `GET /FinancialDisclosure/ViewSearch` | Only if the token ever becomes mandatory |
| 7 | Download list fragment | `GET /FinancialDisclosure/ViewReport` | Lists the ZIP links; not needed |
| 8 | UI shell page | `GET /FinancialDisclosure` | Not needed |

`{Year}` is always the index `Year` field (the year in the ZIP name), not the year of the filing
date. There is no JSON API, no RSS feed and no pagination anywhere.

### 0.2 What will bite an implementer

1. The index ZIP is a batch product, not a feed: on Saturday night its `Last-Modified` was Friday
   09:09 Eastern and it sat behind an edge cache with a 12 hour lifetime.
2. `If-None-Match` is ignored (full 200). Only `If-Modified-Since` gives a 304.
3. PTR PDFs live under `ptr-pdfs/`, everything else under `financial-pdfs/`. The wrong directory or
   the wrong year is a 404.
4. 13% of PTRs are scanned paper forms with no text layer (7-digit DocID). They need OCR.
5. Small-caps headings and labels come out of pdfplumber as a capital letter followed by NUL
   characters (`F\x00\x00\x00\x00\x00 S\x00\x00\x00\x00\x00: New`), and out of pdftotext as lone
   capitals. Nothing in the text says "Filing Status".
6. A transaction row spans at least two text lines and often five or more; the asset text and
   the amount wrap separately and are merged into the same extracted line
   (`Stock (STT) [ST] $100,000`).
7. The cap-gains checkbox is vector graphics. No text extraction contains it.
8. PDFs filed before late September 2026 are RC4-encrypted with an empty user password.
9. The filing date is a U.S. Eastern calendar date. Using the GMT date of the PDF `Last-Modified`
   mis-dates 35 of 444 e-filed PTRs.
10. Amendments are not flagged in the index or the search (every PTR is type `P` /
    `PTR Original`); only the PDF rows say `Amended`.

## 1. Host, transport, manners

- All responses came back as HTTP/2 through the session proxy. Static files (`/public_disc/...`)
  are served IIS-style: quoted ETags such as `"1595453d7989dd1:0"`, the stock IIS 404 page
  (`index/2027FD.zip.404.html`, 1,245 bytes, `text/html`). The `/FinancialDisclosure...` routes are
  an ASP.NET Core application (cookie name `.AspNetCore.Antiforgery.*`). Both sit behind a shared
  edge cache (section 2.2). No `server`, `via` or `age` header is sent.
- Every response carries `strict-transport-security: max-age=31536000; includeSubDomains; preload`.
- `GET /robots.txt` returns 404 (the same IIS page). There is no robots policy to honour.
- Observed politeness envelope: about 680 requests in 73 minutes, bursts of one request per second
  for nine minutes, no throttling signal of any kind (no 429, no `retry-after`, no slowdown).
  Thresholds are unknown; stay at or below 1 request per second.
- Timestamps in headers (`date`, `last-modified`, `expires`) are RFC 7231 dates in GMT.

### 1.1 Statutory use notice shown on the search page

The search form fragment (`search/ViewSearch.html`) shows this notice above the forms. It is quoted
verbatim because it constrains what a product may do with the data. It is a notice to human users,
not an instruction to software; the project owner should read it.

> It is unlawful to use the information contained in these Financial Disclosure Statements for (A)
> any unlawful purpose, (B) any commercial purpose, other than by news and communications media for
> dissemination to the general public, (C) determining or establishing the credit rating of any
> individual, or (D) use, directly or indirectly, in the solicitation of money for any political,
> charitable, or other purpose. See 5 U.S.C. app. § 105(c)(1),(2). In conformity with 2 U.S.C. §
> 104e(b)(3), certain personally identifiable information in these reports, not required to be
> disclosed, has been redacted.

## 2. Yearly index ZIP

### 2.1 Request and response

```
GET /public_disc/financial-pdfs/2026FD.zip HTTP/2
Host: disclosures-clerk.house.gov
User-Agent: insiderdesk-dev/0.1 (public filings research tool)
```

Response headers, complete (`headers/2026FD.zip.GET.200.headers.txt`):

```
HTTP/2 200
content-type: application/x-zip-compressed
last-modified: Fri, 11 Dec 2026 14:09:30 GMT
accept-ranges: bytes
etag: "1595453d7989dd1:0"
strict-transport-security: max-age=31536000; includeSubDomains; preload
content-length: 67954
cache-control: max-age=12714
date: Sun, 13 Dec 2026 04:07:06 GMT
```

- `HEAD` returns the same headers including `content-length` (`headers/2026FD.zip.HEAD.200.headers.txt`).
- Years 2008 to 2026 exist (HEAD 200 for each). `ViewReport.html` links exactly those 19 files as
  `/public_disc/financial-pdfs/{YYYY}FD.zip`.
- Sizes on 2026-12-13: `2026FD.zip` 67,954 bytes, `2025FD.zip` 107,686 bytes.

### 2.2 Caching and conditional requests

All tests below are on `2026FD.zip`; the 304 was also confirmed on a PDF.

| Request | Result | Evidence |
|---|---|---|
| `If-Modified-Since:` exactly the `last-modified` value | **304**, no body | `headers/2026FD.zip.GET.if-modified-since.304.headers.txt` |
| `If-Modified-Since:` later than `last-modified` | 304 | recon log |
| `If-Modified-Since:` earlier than `last-modified` | 200, full body | recon log |
| `If-None-Match:` the exact current ETag | **200, full 67,954 bytes (validator ignored)** | `headers/2026FD.zip.GET.if-none-match.200.headers.txt` |
| `If-None-Match:` weak form `W/"..."`, or a wrong ETag | 200, full body | recon log |
| Both headers, both matching | 304 | recon log |
| `Range: bytes=0-99` | 206, `content-range: bytes 0-99/67954` | recon log |
| `HEAD` | 200, headers only | fixture above |

The 304 response carries `content-type`, `last-modified`, `etag`, `cache-control` and `date`.

`cache-control: max-age=N` is not a constant: N is the remaining lifetime of the edge cache entry
and counts down. For `2026FD.zip` five observations between 04:06:58 and 05:13:48 UTC (12722,
12714, 12477, 9626, 8712) all point at the same expiry instant, 07:39:00 UTC. A request with a
throwaway query string created a new cache entry and returned exactly `max-age=43200`. So:

- The edge keeps a 200 response for **12 hours** from the moment it fetched it, and other clients'
  requests share that entry (each year's ZIP had a different remaining lifetime).
- A ZIP regenerated at the origin may therefore be invisible through the edge for up to 12 hours.
  This was not observed across a regeneration (section 10); assume it.
- Do not use throwaway query strings to defeat the cache in routine operation. The search endpoint
  (section 3) is never cached and is the right tool for freshness.

### 2.3 Freshness observed

| Fact | Value |
|---|---|
| Capture time | Sun 13 Dec 2026 04:07 UTC (Sat 12 Dec 23:07 Eastern) |
| `2026FD.zip` `last-modified` | Fri 11 Dec 2026 14:09:30 GMT (Fri 09:09:30 Eastern) |
| ZIP member timestamps | 2026-12-11 09:09:30 (local Eastern wall clock; equals the header) |
| Newest `FilingDate` inside | 12/10/2026 (Thursday) |
| Newest PTR PDF `last-modified` | Thu 10 Dec 2026 23:44:04 GMT (DocID 20036867, Thu 18:44 Eastern) |
| ZIP age relative to newest listed PDF | 14.4 hours |
| `last-modified` of the 2015 to 2026 ZIPs | Fri 11 Dec 2026 14:09:30 to 14:09:33 GMT (all twelve within four seconds) |
| `last-modified` of the 2008 to 2014 ZIPs | Sat 12 Dec 2026 13:12:24 to 13:12:26 GMT |

The ZIPs are regenerated in batches, all years together, not once per filing. The cadence and
trigger are not known from one snapshot.

### 2.4 ZIP contents

Two members, deflate-compressed, no directories:

| Member | Bytes (2026) | Bytes (2025) | Format |
|---|---|---|---|
| `{YYYY}FD.txt` | 98,267 | 155,215 | Tab-separated text, UTF-8 **without** BOM, CRLF line ends, final line ends with CRLF |
| `{YYYY}FD.xml` | 518,027 | 810,360 | XML, UTF-8 **with** BOM, CRLF, two-space indent, no trailing newline |

The XML holds exactly the same rows in exactly the same order as the TXT (verified field by field:
1,922 of 1,922 and 2,981 of 2,981). **Parse the TXT and ignore the XML.** For reference the XML is
`<FinancialDisclosure>` containing one `<Member>` per row with child elements named like the TXT
columns; empty values are self-closing with a space (`<Prefix />`, `<StateDst />`,
`<FilingDate />`); there is no DOCTYPE and no entity reference. If it is ever parsed, use
`defusedxml`.

### 2.5 TXT schema

Header line, exactly these nine names separated by single tab characters: `Prefix`, `Last`,
`First`, `Suffix`, `FilingType`, `StateDst`, `Year`, `FilingDate`, `DocID`. Every line of both
files has exactly nine fields and no field has leading or trailing whitespace.

| Column | Content | Observed values and examples |
|---|---|---|
| `Prefix` | Honorific, often empty | 2026 counts: empty 1,242, `Hon.` 514, `Mr.` 110, `Dr.` 31, `Ms.` 16, `Mrs.` 9 |
| `Last` | Family name | May contain spaces, hyphens, apostrophes, parentheses and non-ASCII letters |
| `First` | Given names | May contain middle initials, commas, parentheses and a nickname in **double quotes** |
| `Suffix` | Name suffix, usually empty | `III`, `Jr`, `Jr.`, `II`, `IV`, `Sr`, `Sr.` (not normalised: both `Jr` and `Jr.` occur) |
| `FilingType` | One capital letter | Section 2.6 |
| `StateDst` | State or territory code plus two-digit district | `OH02`, `CA16`, `AK00`; empty on some `W` rows |
| `Year` | Index year | Equals the year in the ZIP name on every row |
| `FilingDate` | `M/D/YYYY`, **no zero padding** | `12/10/2026`, `6/12/2026`, `1/1/2026`; empty on some `W` rows |
| `DocID` | Decimal digits, 4, 7 or 8 of them | `20038015`, `9116421`, `8163` |

Real row with the name fields replaced (DocID 20038015):

```
Hon.<TAB><Last><TAB><First><TAB><TAB>P<TAB>OH02<TAB>2026<TAB>12/10/2026<TAB>20038015<CR><LF>
```

Parsing rules:

- Decode as UTF-8 (non-ASCII letters occur in names), split on `\r\n`, split each line on `\t`.
  Do not use a CSV reader with quote handling: `First` contains double quotes (7 rows in 2026, 13
  in 2025, all mid-field today). With Python's `csv`, pass `quoting=csv.QUOTE_NONE`.
- Keep `DocID` as a string.
- `FilingDate` is a calendar date in U.S. Eastern time (section 4.1 shows why). There is no time.
- Tolerate empty `StateDst` and `FilingDate`: 38 rows in 2026 and 15 in 2025, all type `W` with a
  7-digit DocID, have both empty. The PDF of one of them exists (HEAD 200 for
  `/public_disc/financial-pdfs/2026/9115794.pdf`).

### 2.6 FilingType codes

Labels come from the `Filing` column of the search results joined on DocID (4,739 joined rows,
no contradiction).

| Code | Search label | Rows in 2026FD | Rows in 2025FD | PDF directory |
|---|---|---|---|---|
| `P` | PTR Original | 512 | 515 | `ptr-pdfs` |
| `C` | Candidate/Misc | 902 | 934 | `financial-pdfs` |
| `X` | Extension | 247 | 714 | `financial-pdfs` |
| `W` | Withdrawal | 107 | 50 | `financial-pdfs` |
| `D` | FEC Non-Filer | 102 | 135 | `financial-pdfs` |
| `A` | FD Amendment | 48 | 133 | `financial-pdfs` |
| `O` | FD Original | 0 | 432 | `financial-pdfs` |
| `T` | Termination | 2 | 53 | `financial-pdfs` |
| `H` | New Filer | 2 | 3 | `financial-pdfs` |
| `E` | Term. Exemption | 0 | 5 | `financial-pdfs` |
| `G` | Gift Waiver | 0 | 5 | `financial-pdfs` |
| `B` | not established (2 paper rows, absent from every search run) | 0 | 2 | not checked |

Total rows: 1,922 in 2026FD, 2,981 in 2025FD. **Every PTR is `P`.** There is no separate code or
label for an amended PTR; `A` is an amendment to an annual statement, not to a PTR. The ingester
needs only `FilingType == "P"`.

### 2.7 DocID formats, and telling e-filed from paper

| Shape | Seen on | Meaning |
|---|---|---|
| 8 digits starting `20` | `P` only (444 in 2026: 20019182 to 20038015; 449 in 2025) | **Electronically filed PTR**, text PDF |
| 7 digits starting `82` or `91` | every type; `P`: 68 in 2026 (7 + 61), 66 in 2025 (51 + 15) | **Paper filing**, scanned image PDF |
| 8 digits starting `10` | `A`, `C`, `H`, `O`, `T` | Electronically filed statements |
| 8 digits starting `30` | `X` | Electronically filed extensions |
| 8 digits starting `40` | `D`, `E` | Electronic notices |
| 4 digits (`8001` to `8163`) | `W` only | Not examined |

Rules for the ingester:

- `FilingType == "P"` and DocID matches `^20\d{6}$`: e-filed, parse as text (section 4).
- `FilingType == "P"` and DocID matches `^\d{7}$`: paper, no text layer (section 4.11).
- Anything else for a `P` row: treat as unknown, fetch, and decide by whether the PDF has text.
- The e-filed PDF repeats the DocID as `Filing ID #<DocID>` on its first line (32 of 32).
- E-filed DocIDs are **not** ordered by filing time. 20020055 was filed on 6/12/2026, 20033705 on
  1/1/2026, and 20035340 on 12/1/2026 after 20035821 on 11/11/2026. Never infer "newer" from a
  larger DocID and never guess the next DocID.
- No DocID appears in both 2025FD and 2026FD.

### 2.8 PDF URL mapping

```
FilingType P      ->  https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{Year}/{DocID}.pdf
any other type    ->  https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{Year}/{DocID}.pdf
```

Evidence: all 512 `P` rows of 2026FD answered HEAD 200 under `ptr-pdfs/2026/`; the search links
use exactly these two directories (section 3.3); in the candidate search all 2,868 rows found in
an index had a link year equal to the index `Year`. Probes of the wrong combinations returned 404:
`financial-pdfs/2026/20038015.pdf`, `ptr-pdfs/2025/20038015.pdf`, `ptr-pdfs/2026/10084321.pdf`
(a `C` document), and `ptr-pdfs/2026/8221285.pdf` (a paper PTR filed 1/6/2026 whose index `Year`
is 2025; `ptr-pdfs/2025/8221285.pdf` is 200).

### 2.9 What `Year` means

- For annual statements, `Year` is the reporting year: 2025FD holds 1,140 rows with a 2026
  `FilingDate` (for example `O` rows filed in May 2026), up to 12/9/2026.
- For e-filed PTRs, `Year` equals the year of the filing date in every row seen. DocID 20033705,
  filed 1/1/2026 with December 2025 trades, is in 2026FD; 20026489, filed 1/1/2025, is in 2025FD.
- **Exception:** five paper PTRs filed 1/6/2026 to 1/16/2026 (DocIDs 8221285, 8221287, 8221297,
  8221302, 8221310) are listed in 2025FD with `Year` 2025 and are served from `ptr-pdfs/2025/`.
  So the previous year's index keeps receiving PTRs for some weeks into the new year.

### 2.10 `StateDst`

- Pattern `^[A-Z]{2}\d{2}$` on every non-empty value. The district is zero-padded.
- At-large states and non-state jurisdictions use district `00`: `AK00`, `DE00`, `ND00`, `SD00`,
  `VT00`, `WY00`, `DC00`, `GU00`, `AS00`, `MP00`, `PR00`, `VI00`.
- Values are not validated at the source: 2025FD contains `CA00` (DocID 8162) and `PA35`
  (DocID 40003731). Do not reject unknown districts.
- For e-filed PTRs it equals the `State/District:` line of the PDF (32 of 32).

### 2.11 Duplicates, amendments, ordering

- 2026FD has no repeated DocID. 2025FD has four DocIDs listed more than once with identical rows
  (10072224 three times; 10072657, 10073290, 10078188 twice): 2,981 rows, 2,976 distinct DocIDs.
  **Upsert by DocID.**
- Rows are sorted by `Last`, then `First`, then `FilingType`, then `FilingDate`, with a
  dictionary-style collation (three adjacent pairs in 2026 and five in 2025 are out of plain
  case-folded name order; one group in 2025 is out of date order). The file is **not**
  chronological and not in DocID order. Find new filings by set difference on DocID, never by
  position.
- An amended PTR is a new document with a new DocID and type `P`. See section 4.9.

### 2.12 A year that does not exist yet

`GET` or `HEAD /public_disc/financial-pdfs/2027FD.zip` returns **404** with the IIS error page
(`index/2027FD.zip.404.html`, `headers/2027FD.zip.GET.404.headers.txt`):

```
HTTP/2 404
content-type: text/html
strict-transport-security: max-age=31536000; includeSubDomains; preload
content-length: 1245
cache-control: max-age=43200
date: Sun, 13 Dec 2026 04:38:13 GMT
```

- The 404 says `max-age=43200` (12 hours). At the edge it was held only for seconds: a repeat after
  6 seconds counted down (43194), repeats after 12 seconds and after one hour were fresh (43200).
  A caching HTTP client or intermediate proxy would be entitled to keep the 404 for 12 hours, so
  **never let the client cache a 404 from this host**.
- 404s on PDF paths carry `cache-control: max-age=604800` (7 days) and behaved the same way at the
  edge (a repeat 40 minutes later was fresh). Same rule, and one more reason never to request a
  PDF URL that has not been listed.

## 3. Search endpoints

### 3.1 How the web UI works

`GET /FinancialDisclosure` is a shell page (`search/FinancialDisclosure.html`) that loads HTML
fragments by script: `/FinancialDisclosure/ViewSearch` (the two search forms) and
`/FinancialDisclosure/ViewReport` (the ZIP links). `/FinancialDisclosure/ViewDownload` is named in
the page but returns 404. Submitting a form posts it by script and injects the returned HTML
fragment into `<div id="search-result">`; paging and sorting are done in the browser.

`GET /FinancialDisclosure/ViewSearch` (`search/ViewSearch.html`, headers in
`headers/ViewSearch.GET.200.headers.txt`) sets one anonymous cookie,

```
set-cookie: .AspNetCore.Antiforgery.irol_7OdSko=REDACTED; path=/; samesite=strict; httponly
```

and returns two forms, each with a hidden `__RequestVerificationToken` (155 characters, the same
value in both forms).

Member form: `action="/FinancialDisclosure/ViewMemberSearchResult" method="post"`

| Field | Control | Values |
|---|---|---|
| `LastName` | text | free text |
| `FilingYear` | select | empty, `2008` ... `2026` |
| `State` | select | empty plus 56 codes: `AL AK AS AZ AR CA CO CT DC DE FL GA GU HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND MP OH OK OR PA PR RI SC SD TN TX UT VT VI VA WA WV WI WY` |
| `District` | text | two digits, `00` for at-large |
| `__RequestVerificationToken` | hidden | 155-character token |

Candidate form: `action="/FinancialDisclosure/ViewCandidateSearchResult" method="post"`, same
fields except `ElectionYear` (empty, `2011` ... `2027`) instead of `FilingYear`.

### 3.2 Member search request

The antiforgery token and cookie are **not enforced**. A request with neither returns the same
bytes as a request with both (same SHA-256 for the full 2026 result).

```
POST /FinancialDisclosure/ViewMemberSearchResult HTTP/2
Host: disclosures-clerk.house.gov
User-Agent: insiderdesk-dev/0.1 (public filings research tool)
Accept-Encoding: gzip
Content-Type: application/x-www-form-urlencoded

FilingYear=2026
```

- Minimal body `FilingYear=2026` works; omitted fields behave like empty ones. Filters combine:
  `FilingYear=2026&State=NV` (2 rows, `search/member_2026_NV.html`),
  `FilingYear=2026&State=CA&District=16` (3 rows, `search/member_2026_CA16.html`),
  `FilingYear=2026&State=AK&District=00` (2 rows, `search/member_2026_AK00.html`).
- `GET` on the same path returns **405** (`headers/ViewMemberSearchResult.GET.405.headers.txt`).
- Never send `LastName`: it is not needed and would put a person's name into a request.
- If the token is ever enforced, the fallback is: `GET /FinancialDisclosure/ViewSearch`, keep the
  cookie, copy the hidden token from the member form, post both. That path was exercised once
  (`search/member_2026_all.html` was fetched that way).

Response headers (`headers/ViewMemberSearchResult.POST.gzip.200.headers.txt`), security headers
omitted:

```
HTTP/2 200
content-type: text/html; charset=utf-8
vary: Accept-Encoding, Cookie
content-encoding: gzip
expires: Sun, 13 Dec 2026 04:14:45 GMT
cache-control: max-age=0, no-cache, no-store
pragma: no-cache
date: Sun, 13 Dec 2026 04:14:45 GMT
content-length: 7130
```

- Never cached: every response is generated by the application. No `last-modified`, no `etag`, so
  no conditional request; change detection is by hashing the body.
- Size of the full-year answer for 2026: 247,777 bytes of HTML, **7,130 bytes gzipped**. Response
  time 0.6 to 0.9 seconds.
- The body is deterministic: two requests 44 minutes apart returned identical bytes. A SHA-256 of
  the decompressed body is a valid "nothing changed" test.
- There is no server-side pagination: all 521 rows arrive in one response.

### 3.3 Response body and row schema

An HTML fragment, UTF-8, no BOM, CRLF line ends. Complete fixture for an empty result
(`search/member_2027_empty.html`, 736 bytes, HTTP 200):

```html
<div class="dataTables_wrapper no-footer library-table_wrapper">
    <h2>
        Search Results
    </h2>
    <table data-paging="true" data-ordering="true" data-order='[[ 0, "asc" ], [ 2, "asc" ]]' class="library-table table dataTable no-footer table-striped"
           role="grid" aria-describedby="Financial Disclosure Search Results">
        <caption class="sr-only">Financial Disclosures</caption>
        <thead>
            <tr role="row">
                <th scope="col">Name</th>
                <th scope="col">Office</th>
                <th scope="col">Filing Year</th>
                <th scope="col">Filing</th>
            </tr>
        </thead>
        <tbody>
        </tbody>
    </table>
</div>
```

One data row (`search/member_2026_CA16.html`, name text replaced):

```html
                    <tr role="row">
                        <td data-label="Name" class="memberName">
                            <a href="public_disc/ptr-pdfs/2026/20037958.pdf" target="_blank"><Last>, Hon.. <First> </a>
                        </td>
                        <td data-label="Office">CA16</td>
                        <td data-label="Filing Year">2026</td>
                        <td data-label="Filing">PTR Original</td>
                    </tr>
```

| Cell (`data-label`) | Content | Quirks |
|---|---|---|
| `Name` | `<a href>` whose text is `Last, Prefix. First Suffix.` | The site appends a dot to the prefix and to the suffix, so `Hon.` prints as `Hon..`; with no suffix the text ends with a space; with no prefix there is no double dot. Do not parse names from here; take them from the index. |
| `Name` href | `public_disc/ptr-pdfs/{Year}/{DocID}.pdf` or `public_disc/financial-pdfs/{Year}/{DocID}.pdf` | **Relative, no leading slash.** Resolve against the site root: `https://disclosures-clerk.house.gov/` + href. `urljoin` with the POST URL gives a wrong path. All 4,764 rows seen match the pattern given below the table. |
| `Office` | District | Four shapes: `AA99` (513 of 521 in 2026), `AA99` followed by six spaces (3), `Former Member (AA99      )` (5), and in 2025 also `Former Member (AA99)`. Extract with `[A-Z]{2}\d{2}`. Matches the index `StateDst` on all 521 rows. |
| `Filing Year` | `2026`, or a range `2025 - 2026` | The range appears on some `Extension`, `Termination` and `Term. Exemption` rows; all 1,026 PTR rows seen carry a single year. |
| `Filing` | Label of the filing type | Section 2.6. PTRs are `PTR Original`. |

Pattern of the href (groups: directory, index year, DocID):

```
^public_disc/(ptr-pdfs|financial-pdfs)/(\d{4})/(\d+)\.pdf$
```

There is **no filing date and no DocID column**: the DocID is only in the href, and the filing date
is only in the index and in the PDF.

Full-year result for `FilingYear=2026` (`search/member_2026_all.html`): 521 rows = 512
`PTR Original` (all linking to `ptr-pdfs/2026/`), 5 `Extension`, 2 `New Filer`, 2 `Termination`
(linking to `financial-pdfs/2026/`). Rows are in the same order as the index.

### 3.4 Candidate search (documented for completeness)

`POST /FinancialDisclosure/ViewCandidateSearchResult` with `ElectionYear=2026` and optionally
`State`, `District`. Same fragment, except that there is no `<caption>`, the third column is
`Election Year`, `data-order` is `[[ 0, "asc" ], [ 1, "asc" ]]`, and `Office` reads
`Congressional Candidate (NV01)` (sometimes padded with six spaces inside the parentheses).
`search/candidate_2026_NV.html` has 36 rows. The all-state answer for 2026 had 2,893 rows
(1,464,641 bytes, 53,736 gzipped, 1.9 seconds): `Candidate/Misc` 1,801, `Extension` 632,
`FEC Non-Filer` 225, `FD Amendment` 142, `Withdrawal` 92, `FD Original` 1; links go to
`financial-pdfs/2025` (1,519), `/2026` (1,349), `/2024` (23), `/2020` (1), `/2021` (1); three
DocIDs are listed more than once (two twice, one three times: 2,889 distinct DocIDs).
`ElectionYear=2027` returned an empty table. No PTR appears in the candidate search.

### 3.5 Search compared with the index

| Check (2026-12-13) | Result |
|---|---|
| PTR DocIDs in member search 2026 vs `P` rows of 2026FD | Identical sets, 512 and 512 |
| Anything in a search that is newer than the ZIP | Nothing: member 2026, candidate 2026 and the 2026 ZIP all stop at filing date 12/10/2026 (the 2025 ZIP at 12/9/2026) |
| PTR DocIDs in member search 2025 vs `P` rows of 2025FD | Search has 514; index has 515. **DocID 20029046 (filed 4/21/2025, PDF exists) is in the index but not in the search** |
| Duplicated index row | DocID 10078188 appears twice in 2025FD and twice in the 2025 search |
| Prior-year paper PTRs filed in January | The five DocIDs of section 2.9 are in the `FilingYear=2025` search, linked to `ptr-pdfs/2025/` |
| `FilingYear` vs index `Year` | Equal for every joined row |

So the search is a complete enough list of PTRs to drive polling, but it can miss a row that the
index has. The index must stay in the loop as the reconciliation source.

## 4. PTR documents

### 4.1 Fetching

```
GET /public_disc/ptr-pdfs/2026/20038015.pdf
```

```
HTTP/2 200
content-type: application/pdf
last-modified: Thu, 10 Dec 2026 14:52:41 GMT
accept-ranges: bytes
etag: "424e371bb688dd1:0"
strict-transport-security: max-age=31536000; includeSubDomains; preload
content-length: 93023
cache-control: max-age=466971
date: Sun, 13 Dec 2026 04:26:51 GMT
```

- `cache-control: max-age=N` is again the remaining edge lifetime, here out of **7 days**
  (604800). `If-Modified-Since` works (304 confirmed on this URL); `If-None-Match` should be
  assumed ignored as on the ZIP; `Range` works (206).
- A PDF needs to be fetched once. Nothing observed suggests that published PDFs change, but that
  is not verified; keep `last-modified` and `content-length` with the stored bytes.
- Sizes (HEAD sweep of all 512 PTRs of 2026): e-filed 61,452 to 266,047 bytes, median 69,430;
  paper 19,583 to 1,534,853 bytes, median 43,929.

**`last-modified` of an e-filed PTR is its filing instant.** Converted to `America/New_York`, its
date equals the index `FilingDate` for all 444 e-filed PTRs of 2026. Using the GMT date instead is
wrong for 35 of them (example: DocID 20037958, `last-modified` Fri 04 Dec 2026 03:48:32 GMT, index
`FilingDate` 12/3/2026). E-filing times of day, Eastern: 88.7% between 07:00 and 18:59, 9.5%
between 19:00 and 23:59, 1.8% between 00:00 and 06:59; 6.5% (29 of 444) on Saturdays and Sundays.

**`last-modified` of a paper PTR is its scan or posting time**, which is 0 to 17 days after the
index `FilingDate` (n = 68: median 2 days, mean 3.2, 90th percentile 8, maximum 17). Paper PDFs are
posted on weekdays between 10:00 and 18:00 Eastern, often several in the same second.

### 4.2 Container facts of an e-filed PTR

- Producer `EO.Pdf 21.3.18.0`, Creator `EO.Pdf`, PDF 1.4, US Letter 612 x 792 pt. The `Info`
  dictionary holds only those two entries: **no creation date anywhere** in the file.
- Fonts: Georgia and Georgia-Bold (embedded CID TrueType), sometimes CambriaMath for the arrow
  `⇒` (U+21D2) used in vehicle names.
- One small logo image (JPEG, 72 x 67 pixels) on page 1. No form fields, no JavaScript.
- Two container variants with identical page content:
  - **Filed up to 2026-09-09 (22 of 32 examined): encrypted**, standard security handler V=2
    R=3, RC4 128-bit, empty user password, permissions `P=-1849` (printing allowed; copying and
    changing not allowed). pdfplumber 0.11.10, pypdf 6.17.0 and poppler 24.02 all open these
    without a password and extract text. A library that honours the "no copy" bit, or that lacks
    RC4, will fail.
  - **Filed from 2026-09-25 (10 of 32 examined): not encrypted**, with `MarkInfo`, an XMP
    metadata stream (no dates in it) and a `GTS_PDFA1` output intent; `pdfinfo` reports
    `Tagged: yes` but there is no structure tree to exploit.
  - The variant follows the filing time, not the DocID: 20035408, filed 9/9/2026, is encrypted,
    while the lower DocID 20035340, filed 12/1/2026, is not.
- The 2025 documents examined (20026489, 20030594) have the same layout as 2026.

### 4.3 Text as pdfplumber returns it

`page.extract_text()` with default arguments, complete output for DocID 20036867
(`ptr/20036867.pdfplumber.txt`). `~` stands for one NUL character (U+0000); the filer name and
the account name are replaced.

```
Filing ID #20036867
P~~~~~~~ T~~~~~~~~~~ R~~~~~
Clerk of the House of Representatives • Legislative Resource Center • B81 Cannon Building • Washington, DC 20515
F~~~~ I~~~~~~~~~~
Name: <Prefix First Last>
Status: Member
State/District: MA04
T~~~~~~~~~~~
ID Owner Asset Transaction Date Notification Amount Cap.
Type Date Gains >
$200?
SP State Street Corporation Common S (partial) 11/17/2026 11/17/2026 $50,001 -
Stock (STT) [ST] $100,000
F~~~~~ S~~~~~: New
S~~~~~~~~~ O~: <account name>
* For the complete list of asset type abbreviations, please visit https://fd.house.gov/reference/asset-type-codes.aspx.
I~~~~~~~~~ V~~~~~~ D~~~~~~
<account name> (Owner: SP)
I~~~~~~ P~~~~~ O~~~~~~~~
Yes No
C~~~~~~~~~~~~ ~~~ S~~~~~~~~
I CERTIFY that the statements I have made on the attached Periodic Transaction Report are true, complete, and correct to the best of
my knowledge and belief. Further, I CERTIFY that I have disclosed all transactions as required by the STOCK Act.
Digitally Signed: <Prefix First Last> , 12/10/2026
```

Small caps are drawn as a full-size capital followed by smaller glyphs that have no usable Unicode
mapping; each such glyph becomes one NUL. pypdf produces the same NULs, so this is a property of
the PDF, not of pdfplumber. The NUL counts are stable across all 32 documents and identify every
heading and label:

| Extracted text (`~` = NUL) | Key | Meaning | Font size |
|---|---|---|---|
| `P~~~~~~~ T~~~~~~~~~~ R~~~~~` | `P7 T10 R5` | PERIODIC TRANSACTION REPORT (title) | 21.0 bold |
| `F~~~~ I~~~~~~~~~~` | `F4 I10` | FILER INFORMATION | 12.0 bold |
| `T~~~~~~~~~~~` | `T11` | TRANSACTIONS | 12.0 bold |
| `I~~~~~~~~~ V~~~~~~ D~~~~~~` | `I9 V6 D6` | INVESTMENT VEHICLE DETAILS | 12.0 bold |
| `C~~~~~~~` (heading line, no colon) | `C7` | COMMENTS (document level) | 12.0 bold |
| `I~~~~~~ P~~~~~ O~~~~~~~~` | `I6 P5 O8` | INITIAL PUBLIC OFFERINGS | 12.0 bold |
| `C~~~~~~~~~~~~ ~~~ S~~~~~~~~` | `C12 3 S8` | CERTIFICATION AND SIGNATURE | 12.0 bold |
| `F~~~~~ S~~~~~: New` | `F5 S5` | FILING STATUS label | 8.5 |
| `S~~~~~~~~~ O~: ...` | `S9 O1` | SUBHOLDING OF label | 8.5 |
| `L~~~~~~~: ...` | `L7` | LOCATION label | 8.5 |
| `D~~~~~~~~~~: ...` | `D10` | DESCRIPTION label | 8.5 |

Other sizes: `Name:`, `Status:`, `State/District:` lines 9.7; column header 9.4 bold; transaction
row text **9.0**; label lines and their wrapped continuations **8.5**; footnote 8.2.

Document skeleton, in order:

1. `Filing ID #<DocID>`, title, Clerk address line.
2. FILER INFORMATION: `Name: <Prefix First Last Suffix>`, `Status: Member` (the only value seen),
   `State/District: AA99`.
3. TRANSACTIONS: a three-line column header, then the rows (section 4.4). The three header lines
   are repeated at the top of every page the table continues on.
4. The footnote line starting `* For the complete list of asset type abbreviations`. It ends the
   table in every document.
5. Optional INVESTMENT VEHICLE DETAILS: one line per account named in `Subholding Of`, possibly
   followed by its own `L~~~~~~~:` and `D~~~~~~~~~~:` lines. Absent when no row has a subholding
   (`ptr/20033725.pdfplumber.txt`). These label lines come **after** the footnote and must not be
   attached to the last transaction.
6. Optional document-level COMMENTS: heading then free text (`ptr/20035003.pdfplumber.txt`).
7. INITIAL PUBLIC OFFERINGS: heading, then the line `Yes No` (the answer is a drawn radio button).
8. CERTIFICATION AND SIGNATURE: two fixed lines, then
   `Digitally Signed: <name> , MM/DD/YYYY`. There is a space before the comma unless the name ends
   with a suffix (`ptr/20035003.pdfplumber.txt`, `ptr/20020055.pdfplumber.txt`). The date equals
   the index `FilingDate` in 32 of 32 documents.

A page break can fall anywhere: inside a row, between a row and its labels, between the IPO
heading and `Yes No` (`ptr/20035821.pdfplumber.txt`), or before the signature line alone
(`ptr/20033705.pdfplumber.txt`).

### 4.4 Grammar of a transaction row

First physical line of a row, as extracted (single spaces):

```
[ID ][OWNER ]<asset text, first part> <TYPE> <MM/DD/YYYY> <MM/DD/YYYY> <amount, first part>
```

| Part | Values seen (1,220 rows in 32 documents) |
|---|---|
| ID | Blank on 1,218 rows. A 10-digit number on the two amended rows (`2000154444`, `2000140313`) |
| OWNER | Blank 636, `SP` 315, `JT` 160, `DC` 109. Blank means the filer; by the form's convention `SP` is spouse, `JT` joint, `DC` dependent child (the e-filed PDF prints only the codes) |
| TYPE | `P` 488, `S` 430, `S (partial)` 299, `E` 3 (purchase, sale, partial sale, exchange) |
| First date | Transaction date, zero-padded `MM/DD/YYYY` |
| Second date | Notification date, same format |
| Amount | Section 4.6 |

Lines that follow, in this order:

1. Zero to four **continuation lines at 9.0 pt** carrying the rest of the asset text and, on the
   first of them, the rest of the amount. The two cells wrap independently and are fused by the
   extractor: `Stock (STT) [ST] $100,000`. The ticker `(XXX)` and the type code `[XX]` can land on
   any continuation line, alone or together (`[VA]` alone on a third line in
   `ptr/20033705.pdfplumber.txt`; municipal bond names over three to five lines in
   `ptr/20035491.pdfplumber.txt`).
2. `F~~~~~ S~~~~~: New` or `: Amended`. Present on every row.
3. Optional `S~~~~~~~~~ O~: <account>` (1,079 of 1,220 rows).
4. Optional `L~~~~~~~: <location>` (5 rows), before the description.
5. Optional `D~~~~~~~~~~: <free text>` (259 rows). It wraps onto further 8.5 pt lines, and a
   wrapped line can start with anything, including a date-like token (`1/16/26.` in
   `ptr/20033725.pdfplumber.txt`).

A per-row comments label was never seen; the parsers map key `C7` followed by a colon to
`comments` by analogy.

Asset text ends with a type code in square brackets on every row seen, optionally preceded by a
ticker in parentheses:

- Ticker regex, applied after removing the type code: `\(([A-Z][A-Z0-9]{0,5}(?:[./-][A-Z0-9]{1,3})?)\)$`.
  1,075 of 1,220 rows have a ticker; the only one with punctuation is `BRK.B`
  (`ptr/20035563.pdfplumber.txt`).
- A CUSIP in parentheses is not a ticker: `US Treasury Note 3.5% DUE 1/31/30 (91282CGJ4) [GS]`
  (`ptr/20035821.pdfplumber.txt`). The regex above rejects it because it starts with a digit.
- The ticker names the underlying, not the instrument. `Alphabet Inc. - Class A Common Stock
  (GOOGL) [OP]` is an **option** trade; the strike and expiry are only in the description
  (`ptr/20033725.pdfplumber.txt`). Always read the type code before treating a row as a stock
  trade.
- Type codes seen: `ST` 1,069, `GS` 100, `CS` 36, `OP` 4, `OT` 4, `HN` 3, `CT` 1, `PS` 1, `VA` 1,
  `AB` 1. Regex `\[([A-Z0-9]{2})\]$`. Their official meanings are on a reference page that was out
  of scope (section 10); from the assets they are attached to: `ST` stocks, `GS` government and
  municipal securities, `CS` corporate notes, `OP` options, `CT` a crypto token, `VA` an annuity,
  `HN` and `PS` private fund and private company interests. One row is
  `AllianceBernstein Holding L.P. Units (AB) [AB]`: ticker and code are parsed separately.
- The asset name can contain dates: `US Treas Bill Mat 10/29/2026 DTD` on the row line and
  `10/30/2025 [GS]` on the next (`ptr/20034589.pdfplumber.txt`). The transaction dates are the
  two dates immediately after the type code, not the first two dates on the line.

Page breaks inside a row, as extracted (`<FF>` is the page separator used in the fixture files):

```
SP U.S Treasury Bills [GS] S (partial) 04/13/2026 04/30/2026 $250,001 -
<FF>
ID Owner Asset Transaction Date Notification Amount Cap.
Type Date Gains >
$200?
$500,000
F~~~~~ S~~~~~: New
```

(`ptr/20034579.pdfplumber.txt`, lines 109 to 115.) The same happens with an asset continuation
(`Stock (TEM) [ST] $100,000` after the repeated header, `ptr/20033725.pdfplumber.txt` line 80)
and with a label (`D~~~~~~~~~~: Sold 20,000 shares.` after the repeated header, same file line 40).

Rows are not unique. `ptr/20035491.pdf` rows 70 and 71 are identical in every field, and three
more identical pairs exist in documents outside the fixtures (20030977 rows 196 and 197; 20035776
rows 164 and 165, and rows 158 and 160, which are not adjacent). **Do not deduplicate
transactions**; identify a transaction by (DocID, row number in document order).

### 4.5 Column geometry and the two graphical answers

Column header word positions (`x0` in points) are not constant, because a 10-digit ID widens the
first column:

| Header word | Normal document (20036867) | Amended row with ID (20034452) |
|---|---|---|
| `ID` | 25.3 | 25.3 |
| `Owner` | 65.8 | 81.6 |
| `Asset` | 104.8 | 120.6 |
| `Transaction` | 262.3 | 266.8 |
| `Date` | 326.8 | 331.3 |
| `Notification` | 381.6 | 386.1 |
| `Amount` | 446.1 | 450.6 |
| `Cap.` | 524.8 | 526.3 |

Cell text starts within 0.2 pt of its header word. Take the column edges from the header line of
the document being parsed (`x0 - 3`), never from constants.

**Cap. Gains > $200?** is a drawn checkbox about 9.4 x 9.4 pt at x0 of about 545, on the first
line of each row. In `page.curves`:

- unchecked: three curves of 22 points each (grey fill 0.6627, white fill, outline 0.4627);
- checked: four curves, the fourth being a **three-point** stroked polyline (the tick, about
  5.9 x 4.9 pt), and the outline drawn as a dark fill.

Rule used by the reference parser: collect curves with `x0 >= cap column edge` and
`abs(curve.top - (row_line.top + 1.1)) <= 4.5`; the box is checked if any of them has exactly three
points. Verified by eye on rendered pages for all 223 fixture rows (60 checked, 163 unchecked).
When a page break slices a row, the box is drawn, clipped, on both pages (1,235 boxes for 1,218
rows in the thirty 2026 documents); the rule still gave the right answer on the three sliced rows
checked by eye.

**Initial Public Offerings** is a pair of drawn radio buttons, circles of 36 points at x0 25.6
(Yes) and 59.4 (No) beside the words `Yes No`. The selected one contains an extra small filled
circle (width between 5 and 6.6 pt). All 32 documents answer No; the Yes rendering is inferred.

### 4.6 Amounts

| Printed amount | Count in 1,220 rows | Parse |
|---|---|---|
| `$1,001 - $15,000` | 950 | range |
| `$15,001 - $50,000` | 141 | range |
| `$50,001 - $100,000` | 47 | range |
| `$100,001 - $250,000` | 38 | range |
| `$250,001 - $500,000` | 23 | range |
| `$500,001 - $1,000,000` | 9 | range |
| `$1,000,001 - $5,000,000` | 5 | range |
| `$5,000,001 - $25,000,000` | 4 | range |
| `Spouse/DC Over $1,000,000` | 1 | open-ended: min 1,000,001, no max (`ptr/20034579.pdf` row 2) |
| `$15.00` | 1 | exact amount, with cents (`ptr/20033725.pdf` row 16, an exchange) |
| `$344.99` | 1 | exact amount (`ptr/20035563.pdf` row 23, a sale) |

- Wrapping: `$1,001 - $15,000` was complete on the row line in all 950 rows. Every larger range
  wrapped (the row line ends with `$50,001 -` and the upper bound is the last token of the next
  9.0 pt line), except `$15,001 - $50,000`, which wrapped in 139 rows and fitted on the row line
  in 2. `Spouse/DC Over` wraps the same way. So test for a trailing ` -`, not for the bracket.
- Regexes on the re-joined string: `\$([\d,]+) - \$([\d,]+)`; `(?:Spouse/DC )?Over \$([\d,]+)`;
  `\$([\d,]+(?:\.\d+)?)`.
- Golden convention: exact amounts give `amount_min = floor`, `amount_max = ceil`, and keep the
  printed decimals as the string `amount_exact`.
- Higher brackets certainly exist (the scanned paper form shows `$25,000,001 - $50,000,000` and
  `Over $50,000,000` columns) but were not seen in e-filed text. Treat an unparsed amount as a
  warning, keep the raw string, and do not drop the row.

### 4.7 What `pdftotext -layout` returns

Same document (`ptr/20036867.pdftotext-layout.txt`), name replaced:

```
                                                                                                                              Filing ID #20036867

                           P                               T                                             R
               Clerk of the House of Representatives • Legislative Resource Center • B81 Cannon Building • Washington, DC 20515


F          I
Name:                 <Prefix First Last>
Status:               Member
State/District: MA04


T
ID         Owner Asset                                            Transaction Date                 Notification Amount                 Cap.
                                                                  Type                             Date                                Gains >
                                                                                                                                       $200?

           SP          State Street Corporation Common            S (partial)       11/17/2026     11/17/2026         $50,001 -
                       Stock (STT) [ST]                                                                               $100,000
                       F      S      : New
                       S            O : <account name>

* For the complete list of asset type abbreviations, please visit https://fd.house.gov/reference/asset-type-codes.aspx.
```

- Small-cap glyphs vanish: headings become lone capitals (`P ... T ... R`, `F I`, `T`,
  `I V D`, `I P O`, `C S`) and labels become `F      S      : New`, `S            O : ...`,
  `D           : ...`, `L       : ...`, with variable spacing. No NULs.
- Column positions are not faithful. The gap between asset and type can be a single space
  (`JP Morgan 3-year auto callable buffer P                      12/30/2025`,
  `ptr/20033705.pdftotext-layout.txt`), so columns cannot be cut at fixed offsets or at runs of
  two spaces.
- Each page ends with a form feed, which is glued to the first line of the next page.

### 4.8 Which extraction to build on

**pdfplumber, using words with coordinates and font sizes** (`page.extract_words(extra_attrs=["size"])`),
not either flat text.

| Criterion | pdfplumber words | pdfplumber `extract_text()` | `pdftotext -layout` |
|---|---|---|---|
| Headings and labels identifiable | Yes, by NUL count | Yes, by NUL count | Only as lone capitals with unstable spacing |
| Asset vs amount on fused lines | Yes, by column | By "last token is a dollar figure" heuristic | Same heuristic |
| Owner vs first word of the asset | Yes, by column | By code list (`SP`, `JT`, `DC`) | Same |
| Wrapped description vs new row | Yes, by font size 8.5 vs 9.0 | By line shape only | By line shape only |
| Cap-gains checkbox, IPO answer | Yes (`page.curves`) | No | No |
| Dependencies | Pure Python | Pure Python | External binary |
| Result on 1,220 rows | Reference | 0 differences in text fields | 0 differences in text fields |

Three independent parsers were written (coordinates; regex over `extract_text()`; regex over
`pdftotext -layout`). They agree on every text field of every row, so flat text is workable, but
only the coordinate parser has structural reasons to stay right on unseen layouts and only it can
read the checkbox. Recommended production design: coordinate parser as the source of truth
(Appendix A), the `extract_text()` parser (Appendix B) as an automatic cross-check, and a
`needs_review` flag whenever they disagree or the coordinate parser emits a warning.

### 4.9 Parsing algorithm (as proven)

For each page, group words into lines (sort by `top`, then `x0`; a word joins the current line if
its `top` is within 2.0 pt of the line's first word). Line font size = the largest word size,
rounded to 0.1. Then, line by line:

1. On page 1 before the table: `Filing ID #(\d+)`, `Name: `, `Status: `, `State/District:`.
2. A line whose NUL key is a section key and whose size is at least 11 switches section.
3. The header line is the one whose words are exactly
   `ID Owner Asset Transaction Date Notification Amount Cap.`; set the column edges from it.
   Skip lines within 26 pt below it that consist only of header vocabulary
   (`Type`, `Date`, `Gains`, `>`, `$200?`).
4. The footnote line ends the table.
5. Inside the table, assign each word to the rightmost column whose edge is at or left of its `x0`.
   - **Row start**: size 9.0 (within 0.2), no label, exactly one word in the transaction-date
     column and one in the notification-date column, both `\d{2}/\d{2}/\d{4}`.
   - **Label**: the leading words up to the first one ending in `:` form a known NUL key.
     Sets the field and remembers it as the current label.
   - **9.0 pt line with no current label**: continuation. Words in the asset column extend the
     asset; words in the amount column extend the amount.
   - **8.5 pt line with a current label**: wrapped label value.
   - Anything else is a warning.
6. After the table: collect COMMENTS text; read the IPO radio; match
   `Digitally Signed: (.*?)\s*, (\d{2}/\d{2}/\d{4})`.
7. Post-process each row: collapse whitespace, split ticker and type code, parse the amount.

Validation that must hold, else flag the document:

- `Filing ID` equals the DocID in the URL; `State/District` equals the index `StateDst` when the
  index row is known; signature date equals the index `FilingDate` when known.
- Every row has a filing status of `New` or `Amended`, a known type, a known owner code or blank,
  a type code, a parsed amount and a checkbox.
- Zero parser warnings. All 32 documents pass with zero warnings.

Amended rows (`ptr/20034452.pdf`, `ptr/20030594.pdf`): the row carries `Filing Status: Amended`
and a 10-digit number in the ID column. What that number points to, and how to find the row it
corrects, is not known (section 10). Store `transaction_id` and `filing_status` and show amended
rows as amendments; do not try to net them against earlier rows yet.

Data quality in the source that the parser must pass through unchanged:

- A transaction dated **after** the filing (`ptr/20035563.pdf` row 32: transaction 10/28/2026,
  filed 10/27/2026).
- A notification date in the wrong year (DocID 20035776 row 126: transaction 04/29/2026,
  notification 04/29/2029; not in the fixtures).
- Notification before transaction (DocID 20030977 rows 187 and 195; not in the fixtures).

### 4.10 What breaks a naive regex

| Trap | Fixture |
|---|---|
| Amount upper bound fused to asset continuation (`Stock (STT) [ST] $100,000`) | `ptr/20036867.pdfplumber.txt` |
| Type code alone on a third line | `ptr/20033705.pdfplumber.txt` |
| Dates inside the asset name, and a continuation line starting with a date | `ptr/20034589.pdfplumber.txt` |
| Description continuation starting with a date-like token | `ptr/20033725.pdfplumber.txt` |
| CUSIP in parentheses | `ptr/20035821.pdfplumber.txt` |
| Ticker with a dot | `ptr/20035563.pdfplumber.txt` |
| Exact amounts with cents | `ptr/20033725.pdfplumber.txt`, `ptr/20035563.pdfplumber.txt` |
| Open-ended amount split over two lines | `ptr/20034579.pdfplumber.txt` |
| 10-digit ID shifting every column | `ptr/20034452.pdfplumber.txt`, `ptr/20030594.pdfplumber.txt` |
| Blank owner (no token at all before the asset) | `ptr/20020055.pdfplumber.txt` |
| Repeated header and page break inside a row | `ptr/20034579.pdfplumber.txt`, `ptr/20033725.pdfplumber.txt`, `ptr/20035491.pdfplumber.txt` |
| Label lines after the footnote that belong to the vehicle list | `ptr/20035821.pdfplumber.txt`, `ptr/20035003.pdfplumber.txt` |
| Two fully identical rows | `ptr/20035491.pdfplumber.txt` (rows 70 and 71) |
| Option trades carrying the underlying's stock ticker | `ptr/20033725.pdfplumber.txt` |
| NUL characters in the text (break `grep`, C strings, some JSON and database layers) | every `*.pdfplumber.txt` |
| Encrypted container | `ptr/20034452.pdf` and eight more (see `MANIFEST.md`) |

### 4.11 Paper PTRs

- 68 of 512 PTRs in 2026 (13.3%) and 66 of 515 in 2025 (12.8%). They come from a small group of
  filers: the 68 of 2026 carry 11 distinct `StateDst` values, the 444 e-filed ones 104.
- Fixtures `ptr_paper/8221321.pdf` (2 pages) and `ptr_paper/9116421.pdf` (1 page): PDF 1.5,
  landscape 792 x 610.55 pt, one 2200 x 1696 one-bit CCITT image per page (200 dpi), **no fonts and
  no text layer**. `page.extract_text()` returns an empty string for every page; `pdftotext`
  returns only form feeds. A third one examined (9116437) has 28 pages.
- 9116421 was produced by `OmniPage CSDK 22`; 8221321 has no producer entry. Both carry a
  creation date equal to their HTTP `last-modified`.
- Detection: no words on any page. The reference parser returns `status: "needs_ocr"`.
- OCR was not attempted (tesseract is not installed here). The scan is a hand-completed form with
  a different layout (check-box columns for the amount brackets). Until an OCR path exists, emit
  the filing itself as an event: who (from the index), filing date (from the index), link to the
  PDF, "paper filing, transactions not machine-readable".

## 5. Polling strategy

### 5.1 What is known about publication timing

- E-filed PDFs are written at the filing instant (section 4.1), at any hour and on weekends.
- Between Saturday 23:07 and Sunday 00:18 Eastern (12 to 13 December 2026), the newest document
  in the 2026 ZIP, in the member search and in the all-state candidate search was filed on
  Thursday 12/10 (the 2025 ZIP ends at 12/9), and every search row linking to a 2025 or 2026
  document was already in that year's ZIP (all 521 rows of the 2026 member search, all 1,350 of
  the 2025 member search and 2,868 of the 2,893 candidate rows; the other 25 link to older years).
  Only one of the 49 earlier Fridays of 2026 has no index row of any type, and 7 of 49 have no
  e-filed PTR on that Friday or the Saturday after it. So it is likely, but not proven, that the
  public lists are refreshed in batches (the last one about Friday 09:09 Eastern, the ZIP
  timestamp) and that the search is not updated at the moment of filing.
- Consequence: the delay between filing and public visibility may be a day, and over a weekend
  about three days. Polling faster than the publication step cannot beat it. **Measure it** (5.4)
  before promising users a latency.

### 5.2 Recommended loop

State per index year: the set of known DocIDs, the SHA-256 of the last search body, the ZIP
`last-modified`.

```
every 10 minutes, around the clock (5 to 15 minutes is reasonable; see 5.4):
    for year in years_to_watch():                      # 5.3
        r = POST /FinancialDisclosure/ViewMemberSearchResult
                 body "FilingYear=<year>", Accept-Encoding: gzip
        if r.status != 200 or "<table" not in r.text:
            log, back off, and do NOT conclude "no filings"
        if sha256(r.body) == last_sha[year]: continue  # nothing changed
        rows = parse(r.text)                           # 3.3
        for row in rows where row.filing == "PTR Original"
                          and row.doc_id not in known[year]:
            pdf = GET https://disclosures-clerk.house.gov/ + row.href   # once
            if doc_id matches ^20\d{6}$: parse (section 4), filing date = signature date,
                                         cross-checked with Last-Modified in America/New_York
            else:                         paper: emit a "paper PTR" event, filing date unknown
                                         until the index row arrives
            record first_seen_at, Last-Modified, then add doc_id to known[year]

every 12 hours and at start-up:
    for year in years_to_watch():
        r = GET /public_disc/financial-pdfs/<year>FD.zip
                with If-Modified-Since: <stored last-modified>
        304 -> nothing;  404 -> year not published yet (do not cache);  200 -> unzip in memory,
        parse the TXT, upsert by DocID. This fills FilingDate for paper PTRs and catches PTRs
        the search does not list (one such case exists: DocID 20029046).
```

Cost per year watched: 144 search requests a day (about 1 MB a day for 2026), two conditional ZIP
requests a day, plus one PDF of about 70 KB per new PTR (about two per business day).

Why the search and not the ZIP as the detector: the search answer is never cached and is 7 KB;
the ZIP sits behind a 12 hour edge cache and has to be downloaded and diffed to learn anything.
Why keep the ZIP: it is the only source of the filing date for paper PTRs, it is the authoritative
list, and the search has been seen to omit a row.

Hard rules:

- Never request a PDF URL that has not appeared in a search result or in the index. No DocID
  guessing (DocIDs are not sequential in time, and 404s are sent with a 7 day cache lifetime).
- Never send `LastName`.
- On 403, 407 or 429: stop polling this host, back off (start at 15 minutes, double up to a day),
  keep the same User-Agent, and surface the condition to the operator.
- At most one request per second to this host, including during a backfill.
- Mark a DocID as known only after its PDF is stored, so that a crash re-fetches instead of
  skipping.

### 5.3 Year rollover

- `years_to_watch()` = the current year in U.S. Eastern time, plus the previous year until the end
  of January at the full cadence and once a day after that. In 2026, paper PTRs filed up to 1/16
  were listed under 2025 (section 2.9).
- A search for a year with no rows returns HTTP 200 with an empty `<tbody>` (verified for 2027),
  so polling the new year can start on 1 January without any special case. Whether the `2027`
  option has to exist in the form first is not known; if the answer is not a table, fall back to
  the ZIP.
- `2027FD.zip` is a 404 until it exists. Retry at the 12 hour cadence.

### 5.4 Measuring and then tuning

For every new DocID record three timestamps: when the poller first saw it, the PDF `last-modified`
(the filing instant for e-filed PTRs), and the `last-modified` of the first ZIP that contains it.
After two weeks this shows the real publication schedule. If new rows only ever appear in a narrow
window (for example business days shortly after 09:00 Eastern), tighten the interval inside that
window and relax it to hourly outside. Until then keep a flat 10 minutes; the e-filing clock
(section 4.1) says nothing about the publication clock.

### 5.5 Initial backfill

Download `<year>FD.zip`, take the `P` rows, fetch each PDF once at one request per second. For
2026 that is 444 e-filed PDFs (34.1 MB) and 68 scans (12.5 MB).

## 6. Disclosure lag

Definition used: `lag_days = filing date - transaction date`, in calendar days, where the filing
date is the index `FilingDate` (equal to the PDF signature date) and the transaction date is the
first date of the row. The brief states that the STOCK Act allows up to 45 days.

**Sample.** All 1,218 transaction rows of 30 electronically filed PTRs from the 2026 index: the 13
fixture PTRs of 2026 plus 17 more examined in scratch (DocIDs in `MANIFEST.md`). That is 30 of 444
e-filed PTRs (6.8%), filed between 2026-01-01 and 2026-12-10, from 28 districts. The documents
were hand-picked for layout variety (smallest and largest files, amendments, special features),
**not drawn at random**, and large filings dominate: six documents hold 788 of the rows. Paper
PTRs are excluded. Transaction dates of the 221 fixture rows were verified by eye; the other 997
were produced by three independent parsers that agree.

| Slice | n | min | median | mean | p90 | max | over 45 days |
|---|---|---|---|---|---|---|---|
| **All sampled transactions** | 1,218 | -1 | **35** | **104.26** | **354** | 679 | 391 (32.1%) |
| Without three bulk late filings (20030977, 20035776, 20035147) | 793 | -1 | 25 | 28.66 | 38 | 679 | 11 (1.4%) |
| Fixture PTRs only (test oracle, `expected/lag/fixture_ptrs_2026.json`) | 221 | -1 | 24 | 22.99 | 39 | 140 | 6 (2.7%) |
| Per PTR, each report counted once (median lag of its rows) | 30 | 1 | 26 | 50.63 | - | 347 | 6 of 30 reports have a row over 45 |

Percentiles are nearest-rank (linear interpolation gives the same p90 for the first row). Other
figures for all 1,218 rows: 25th percentile 24, 75th percentile 168, 95th percentile 447; 67.9% of
rows were disclosed within 45 days and 45.9% within 30.

How to read it:

- The headline row is dominated by three reports that disclosed many old trades at once: 380 of
  the 391 late rows come from 20030977 (211 of 224 rows late, median lag 347 days), 20035776 (147
  of 169, median 208) and 20035147 (22 of 32, median 213.5). In the other 27 reports the typical
  trade is disclosed after 25 days and 98.6% are within 45.
- 24 of the 30 reports have every transaction within 45 days. The other three with a late row:
  20035340 (5 rows, up to 679 days), 20034452 (one amended row, 140 days) and 20034579 (5 rows at
  exactly 46 days: day 45 was Sunday 2026-05-17 and the report was filed on Monday).
- The minimum is negative because one row is dated the day after its report was filed (section
  4.9). Keep negative lags visible as data errors; do not clamp them.
- Related measures on the same rows: notification date minus transaction date, median 12 days;
  filing date minus notification date, median 15 days (its minimum, -888, is the wrong-year
  notification date).
- Paper PTRs add a publication delay on top: the scan appears 0 to 17 days (median 2) after the
  filing date (section 4.1).

**Do not show the sample figures to users as "the House disclosure lag".** They describe a small,
deliberately unrepresentative sample. insiderdesk should compute the statistic from its own parsed
store (all e-filed PTRs of the period), state n and the period next to the number, show the median
and the share over 45 days rather than the mean, and report per transaction and per report
separately. A deadline falling on a weekend can make an on-time report read as 46 or 47 days.

## 7. Volume

PTR rows (`FilingType == "P"`) in `2026FD.zip` as generated on 2026-12-11, by month of
`FilingDate`. Paper means a 7-digit DocID.

| Month of 2026 | PTRs | e-filed | paper |
|---|---|---|---|
| January | 48 | 48 | 0 |
| February | 38 | 34 | 4 |
| March | 46 | 41 | 5 |
| April | 41 | 38 | 3 |
| May | 52 | 41 | 11 |
| June | 43 | 38 | 5 |
| July | 56 | 49 | 7 |
| August | 44 | 36 | 8 |
| September | 36 | 32 | 4 |
| October | 45 | 36 | 9 |
| November | 41 | 34 | 7 |
| December (1 to 10 only) | 22 | 17 | 5 |
| **Total** | **512** | **444** | **68 (13.3%)** |

- 115 distinct filers (by name and district). January has no paper PTR in 2026FD because the five
  paper PTRs filed that month were listed under 2025 (section 2.9).
- 2025FD: 515 PTRs, 449 e-filed, 66 paper (12.8%), 108 filers; 28 to 55 per month.
- Rate to plan for: about 45 PTRs a month, of which about 39 are e-filed.

Daily counts, by e-filing day (PDF `last-modified` in Eastern time) of the 444 e-filed PTRs between
1 January and 10 December 2026: Monday 70, Tuesday 86, Wednesday 88, Thursday 88, Friday 83,
Saturday 14, Sunday 15. At least one PTR was e-filed on 196 of 246 weekdays and on 20 of 98 weekend
days; no day had more than 5.

Transactions per e-filed PTR vary from 1 to 224 in the sample (1,218 rows in 30 reports; not
representative).

## 8. Golden files and how the parser was proven

- `expected/ptr/<DocID>.json`: 15 documents, 223 transactions. Every transaction was read by eye
  against the raw extracted lines, every checkbox and IPO answer against rendered page images.
- The coordinate parser in Appendix A reproduces all 15 golden files exactly (every field) with
  zero warnings, and parses the 17 further documents (997 rows) with zero warnings.
- The text parser in Appendix B agrees with the golden files on every text field (223 rows) and
  with the coordinate parser on all 1,220 rows of the 32 documents.
- `expected/ptr_paper/*.json`: expected classification of the two scans.
- `expected/search/*.json`: expected rows of the four small search fixtures.
- `expected/index/*.json`: structure facts, counts and edge-case sample rows of both indexes.
- `expected/lag/fixture_ptrs_2026.json`: per-transaction lag for the fixture PTRs (test oracle).

Schema of `expected/ptr/<DocID>.json`. `parse_ptr` in Appendix A returns the same structure
without `source`, plus `status` and `warnings`.

| Field | JSON type | Content |
|---|---|---|
| `doc_id` | string | The `Filing ID #` of the PDF; equals the index DocID |
| `source` | object | Golden files only: `pdf` (fixture path), `url`, `index_year` (integer), `index_filing_type` (`"P"`), `index_filing_date` (ISO date), `index_state_dst` |
| `page_count` | integer | |
| `filer` | object | `name` (as printed after `Name:`), `status` (`"Member"`), `state_district` (`AA99`) |
| `signed_name` | string | Name on the `Digitally Signed:` line |
| `signed_date` | string | ISO date `YYYY-MM-DD` from the same line |
| `ipo` | boolean | Initial Public Offerings answer; `false` is No |
| `document_comments` | string or null | Document-level COMMENTS text |
| `transactions` | array | One object per row, in document order, with the fields below |
| `n` | integer | Row number in the document, starting at 1 |
| `transaction_id` | string or null | The 10-digit ID printed on an amended row |
| `owner` | string or null | `SP`, `JT`, `DC`; null when the column is blank (the filer) |
| `asset_raw` | string | Asset cell, lines re-joined with single spaces |
| `asset_name` | string | `asset_raw` without ticker and type code |
| `ticker` | string or null | Section 4.4 |
| `asset_type` | string | Two-character code from the square brackets |
| `transaction_type` | string | `P`, `S`, `S (partial)`, `E` |
| `transaction_date`, `notification_date` | string | ISO dates |
| `amount_raw` | string | Amount cell, lines re-joined |
| `amount_kind` | string | `range`, `over`, `exact` (section 4.6) |
| `amount_min` | integer | Lower bound; `1000001` for `Over $1,000,000`; floor of an exact amount |
| `amount_max` | integer or null | Upper bound; null for an open-ended amount; ceiling of an exact amount |
| `amount_exact` | string or null | Decimal string such as `"344.99"` for an exact amount |
| `cap_gains_over_200` | boolean | The drawn checkbox |
| `filing_status` | string | `New` or `Amended` |
| `subholding_of`, `location`, `description`, `comments` | string or null | Label values; `comments` is null in every fixture |

Tool versions used: python 3.13.18, pdfplumber 0.11.10 (pdfminer.six 20260107), pypdf 6.17.0,
poppler 24.02.0.

## 9. Edge cases, with the fixture that shows each

| Case | Fixture |
|---|---|
| Index ZIP, current year | `index/2026FD.zip` |
| Index with duplicate DocIDs, 12 filing types, January paper PTRs under the old year, territories, unvalidated districts | `index/2025FD.zip`, `expected/index/2025FD.json` |
| Index rows with empty `StateDst` and `FilingDate` | `index/2026FD.zip` (38 `W` rows), `expected/index/2026FD.json` |
| Missing year: 404 with a long cache lifetime | `index/2027FD.zip.404.html`, `headers/2027FD.zip.GET.404.headers.txt` |
| 304 on `If-Modified-Since` | `headers/2026FD.zip.GET.if-modified-since.304.headers.txt` |
| `If-None-Match` ignored | `headers/2026FD.zip.GET.if-none-match.200.headers.txt` |
| Edge lifetime countdown in `cache-control` | `headers/2026FD.zip.HEAD.200.headers.txt` vs `headers/2026FD.zip.GET.200.headers.txt` |
| Search without token or cookie | `search/member_2026_NV.html`, `headers/ViewMemberSearchResult.POST.gzip.200.headers.txt` |
| Search GET not allowed | `headers/ViewMemberSearchResult.GET.405.headers.txt` |
| Empty search result | `search/member_2027_empty.html` |
| Full-year result, office and name quirks, non-PTR rows | `search/member_2026_all.html` |
| Paper PTR in a search result; at-large district | `search/member_2026_CA16.html`, `search/member_2026_AK00.html` |
| Candidate search shape | `search/candidate_2026_NV.html` |
| Smallest e-filed PTR, blank owner, no ticker, name suffix | `ptr/20020055.pdf` |
| Spouse partial sale, checked box, fused continuation line | `ptr/20036867.pdf` |
| Filed on 1 January with prior-year trades; signature alone on page 2 | `ptr/20033705.pdf` |
| Options, exchange with exact amount, page-split rows | `ptr/20033725.pdf` |
| Amended row with 10-digit ID (2026 and 2025) | `ptr/20034452.pdf`, `ptr/20030594.pdf` |
| Open-ended amount, location label, sliced checkbox | `ptr/20034579.pdf` |
| Dates inside the asset name | `ptr/20034589.pdf` |
| Document-level comments | `ptr/20035003.pdf` |
| 99 rows over 13 pages, all owner codes, identical rows, exchanges | `ptr/20035491.pdf` |
| Exact amount, dotted ticker, transaction dated after filing | `ptr/20035563.pdf` |
| CUSIP in parentheses, page break inside the IPO section | `ptr/20035821.pdf` |
| `last-modified` on the next GMT day | `ptr/20037958.pdf`, `headers/ptr_20037958.pdf.GET.200.headers.txt` |
| Rows differing only in subholding; nested subholding | `ptr/20038015.pdf` |
| 2025 format check, crypto asset | `ptr/20026489.pdf` |
| Scanned paper PTRs | `ptr_paper/8221321.pdf`, `ptr_paper/9116421.pdf` |

## 10. Unverified points

Not observed, or observed only once, on 2026-12-13. Each needs confirmation before it is relied on.

Timing and caching:

1. **When a new filing becomes visible** in the search and in the ZIP relative to its filing
   instant, and whether the search is updated at filing time or in batches. One weekend snapshot;
   the reasoning in 5.1 is indirect.
2. The regeneration schedule and trigger of the ZIPs (one snapshot: Friday 09:09 Eastern for 2015
   to 2026, Saturday 08:12 Eastern for 2008 to 2014).
3. Whether a regenerated ZIP is served at once or only after the cached copy's 12 hours expire.
4. Whether the caching and ETag behaviour described here is the Clerk's edge or is influenced by
   this session's outbound proxy. All traffic went through that proxy, as HTTP/2.
5. Whether a PDF is reachable at its URL before it is listed. Not tested, and not to be tested by
   guessing URLs.
6. Whether a published PDF or index row can later change or disappear.
7. Behaviour on 1 January: when `2027FD.zip` and the `2027` form option appear, and for how long
   prior-year PTRs keep arriving (one year observed: until 16 January).
8. Rate limits. None was hit; the thresholds are unknown.
9. Whether the 304 on `If-Modified-Since` is answered by the edge or by the origin, and whether
   `If-None-Match` is ignored on PDFs too (tested on the ZIP only).

Search:

10. Whether antiforgery enforcement can be switched on (today it is off).
11. `LastName` matching semantics, a search with no `FilingYear`, `District` without `State`.
    Not tested; the first would need a person's name in a request.

Index:

12. The meaning of `FilingType` `B`, and codes beyond the twelve seen.
13. Whether 4-digit and 7-digit DocIDs of non-PTR types are all paper documents.
14. Whether `FilingDate` follows daylight saving time exactly (the data cannot distinguish
    `America/New_York` from a fixed UTC-5; both give 444 of 444).

PDF content:

15. Official meanings of the asset type codes (the footnote points to
    `https://fd.house.gov/reference/asset-type-codes.aspx`, a host outside this recon's scope) and
    the full code list. The owner and transaction-type code meanings are the form's convention,
    not text found in the e-filed PDFs.
16. Amount strings above `$5,000,001 - $25,000,000` in e-filed text, and any open-ended form other
    than `Spouse/DC Over $1,000,000`.
17. `Status:` values other than `Member`.
18. A per-transaction comments label (never seen; mapped by analogy).
19. How an IPO answer of Yes is drawn (all 32 documents say No).
20. What the 10-digit ID of an amended row refers to and how to link it to the original row.
21. The cap-gains answer on rows sliced by a page break: checked by eye on 3 of 17 occurrences.
22. The exact date between 2026-09-09 and 2026-09-25 on which PDFs stopped being encrypted, and
    whether encrypted output can return.
23. Behaviour of other pdfplumber or pdfminer versions on the small-caps glyphs. If a version maps
    them to something other than NUL, every key in section 4.3 changes; assert the keys on the
    fixtures in CI.
24. Paper PTRs: no OCR was run and the form layout was not transcribed.
25. The 997 non-fixture rows of the lag sample were not read by eye.

Law:

26. The 45-day figure comes from the brief. The companion rule usually cited with it (report
    within 30 days of notification) was not checked against any source today.

## 11. Recon log and deviations from the brief

- Requests: 2 index ZIP downloads plus about 20 header and conditional probes; 19 HEADs on yearly
  ZIPs; one HEAD on each of the 512 PTR PDFs of 2026; about 15 HEAD probes of URL patterns; 35 PDF
  downloads; 9 search and UI fetches plus 3 follow-ups; `/scripts/main.min.js`; `/robots.txt`.
- The brief asked for about 12 PTRs from 2026, 2 from 2025 and 2 paper ones. **35 PDFs were
  downloaded** (30 e-filed from 2026, 2 from 2025, 3 paper) to survey layout variety and to give
  the lag sample some breadth; 17 are kept as fixtures, the rest stayed in scratch space.
- Filer names appear only in the raw public records and in `expected/ptr/*.json`, where the golden
  schema requires them. No name was put into any request, into the manifest or into this file.
- `fd.house.gov` and `www.sec.gov` were not contacted.
- The only notice-like text found in any download is the statutory use notice of section 1.1.

## Appendix A. Reference coordinate parser

Proven on 2026-12-13: equals all 15 golden files and produces zero warnings on all 32 text PDFs.
It is recon code to start from, not the production module.

```python
"""Reference parser for electronically filed House PTR PDFs (pdfplumber: word coordinates + font size).

parse_ptr(path) returns the structure used by tests/fixtures/house/expected/ptr/<DocID>.json (minus "source"),
plus "status" ("ok" or "needs_ocr") and "warnings" (empty for every PDF examined on 2026-12-13).
Tested with python 3.13, pdfplumber 0.11.10.
"""
import math
import re

import pdfplumber

NUL = "\x00"
DATE = re.compile(r"\d{2}/\d{2}/\d{4}")
HEADER = ["ID", "Owner", "Asset", "Transaction", "Date", "Notification", "Amount", "Cap."]
HEADER_VOCAB = set(HEADER) | {"Type", "Gains", ">", "$200?"}
COLUMNS = ["id", "owner", "asset", "type", "tdate", "ndate", "amount", "cap"]
FOOTNOTE = "* For the complete list of asset type abbreviations"
# Small caps arrive as CAPITAL + one NUL per small-cap glyph. Key = capitals with their NUL counts.
SECTIONS = {"P7 T10 R5": "title", "F4 I10": "filer", "T11": "transactions", "I9 V6 D6": "vehicles",
            "C7": "comments", "I6 P5 O8": "ipo", "C12 3 S8": "certification"}
LABELS = {"F5 S5": "filing_status", "S9 O1": "subholding_of", "L7": "location",
          "D10": "description", "C7": "comments"}


def nul_key(text):
    """'F' + 5 NUL + ' S' + 5 NUL -> 'F5 S5'; None when the text has no NUL."""
    return re.sub(NUL + "+", lambda m: str(len(m.group(0))), text) if NUL in text else None


def iso(mdy):
    month, day, year = mdy.split("/")
    return f"{year}-{month}-{day}"


def page_lines(page, tolerance=2.0):
    lines = []
    for word in sorted(page.extract_words(extra_attrs=["size"]), key=lambda w: (w["top"], w["x0"])):
        if lines and abs(word["top"] - lines[-1]["top"]) <= tolerance:
            lines[-1]["words"].append(word)
        else:
            lines.append({"top": word["top"], "words": [word]})
    for line in lines:
        line["words"].sort(key=lambda w: w["x0"])
        line["text"] = " ".join(w["text"] for w in line["words"])
        line["size"] = round(max(w["size"] for w in line["words"]), 1)
    return lines


def column_of(x0, cols):
    """Rightmost column whose left edge is at or before x0 (words left of the ID column count as ID)."""
    name = "id"
    for column in COLUMNS:
        if x0 >= cols[column]:
            name = column
    return name


def parse_amount(raw):
    """-> (kind, min, max, exact). Exact amounts keep the printed decimals as a string."""
    m = re.fullmatch(r"\$([\d,]+) - \$([\d,]+)", raw)
    if m:
        return "range", int(m.group(1).replace(",", "")), int(m.group(2).replace(",", "")), None
    m = re.fullmatch(r"(?:Spouse/DC )?Over \$([\d,]+)", raw)
    if m:
        return "over", int(m.group(1).replace(",", "")) + 1, None, None
    m = re.fullmatch(r"\$([\d,]+(?:\.\d+)?)", raw)
    if m:
        value = float(m.group(1).replace(",", ""))
        return "exact", math.floor(value), math.ceil(value), m.group(1).replace(",", "")
    return "unparsed", None, None, None


def split_asset(raw):
    """'Name (TICK) [ST]' -> (name, ticker, type code). A CUSIP in parentheses is not a ticker."""
    name, code, ticker = raw, None, None
    m = re.search(r"\s*\[([A-Z0-9]{2})\]$", name)
    if m:
        code, name = m.group(1), name[:m.start()].rstrip()
    m = re.search(r"\s*\(([A-Z][A-Z0-9]{0,5}(?:[./-][A-Z0-9]{1,3})?)\)$", name)
    if m:
        ticker, name = m.group(1), name[:m.start()].rstrip()
    return name, ticker, code


def parse_ptr(path):
    out = {"status": "ok", "doc_id": None, "page_count": 0,
           "filer": {"name": None, "status": None, "state_district": None},
           "signed_name": None, "signed_date": None, "ipo": None, "document_comments": None,
           "transactions": [], "warnings": []}
    warn = out["warnings"].append
    rows = out["transactions"]
    section = None        # current 12 pt small-caps section
    cols = None           # left edge of each table column, from the most recent header line
    cur = None            # transaction being filled
    last_label = None     # label whose value may continue on the next 8.5 pt line
    comment_lines = []
    any_text = False
    with pdfplumber.open(path) as pdf:
        out["page_count"] = len(pdf.pages)
        for page_no, page in enumerate(pdf.pages, start=1):
            lines = page_lines(page)
            any_text = any_text or bool(lines)
            curves = page.curves
            header_top = None
            for line in lines:
                if [w["text"] for w in line["words"]] == HEADER:
                    header_top = line["top"]
                    cols = {c: w["x0"] - 3 for c, w in zip(COLUMNS, line["words"])}
                    break
            for line in lines:
                text, key = line["text"], nul_key(line["text"])
                if page_no == 1 and section in (None, "title", "filer"):
                    m = re.fullmatch(r"Filing ID #(\d+)", text)
                    if m:
                        out["doc_id"] = m.group(1)
                        continue
                    if text.startswith("Name: "):
                        out["filer"]["name"] = text[len("Name: "):].strip()
                        continue
                    if text.startswith("Status: "):
                        out["filer"]["status"] = text[len("Status: "):].strip()
                        continue
                    if text.startswith("State/District:"):
                        out["filer"]["state_district"] = text[len("State/District:"):].strip()
                        continue
                if key in SECTIONS and line["size"] >= 11:
                    section, last_label = SECTIONS[key], None
                    continue
                if (header_top is not None and header_top - 1 <= line["top"] <= header_top + 26
                        and all(w["text"] in HEADER_VOCAB for w in line["words"])):
                    continue                                  # the 3-line column header, repeated on every table page
                if text.startswith(FOOTNOTE):
                    section, cur, last_label = "after_table", None, None
                    continue
                if section == "transactions":
                    if cols is None:
                        warn(f"p{page_no}: table line before any header: {text!r}")
                        continue
                    cells = {c: [] for c in COLUMNS}
                    for word in line["words"]:
                        cells[column_of(word["x0"], cols)].append(word["text"])
                    label = None
                    if key is not None:
                        tokens = text.split(" ")
                        for n in range(1, min(4, len(tokens)) + 1):
                            if tokens[n - 1].endswith(":"):
                                field = LABELS.get(nul_key(" ".join(tokens[:n])[:-1]))
                                if field:
                                    label = (field, " ".join(tokens[n:]))
                                break
                    is_row = (label is None and abs(line["size"] - 9.0) <= 0.2
                              and len(cells["tdate"]) == 1 and len(cells["ndate"]) == 1
                              and DATE.fullmatch(cells["tdate"][0]) and DATE.fullmatch(cells["ndate"][0]))
                    if is_row:
                        cur = {"n": len(rows) + 1,
                               "transaction_id": " ".join(cells["id"]) or None,
                               "owner": " ".join(cells["owner"]) or None,
                               "asset_raw": " ".join(cells["asset"]),
                               "transaction_type": " ".join(cells["type"]),
                               "transaction_date": iso(cells["tdate"][0]),
                               "notification_date": iso(cells["ndate"][0]),
                               "amount_raw": " ".join(cells["amount"]),
                               "cap_gains_over_200": None,
                               "filing_status": None, "subholding_of": None, "location": None,
                               "description": None, "comments": None}
                        if cells["cap"]:
                            warn(f"p{page_no}: text in the cap-gains column: {cells['cap']!r}")
                        box = [c for c in curves
                               if c["x0"] >= cols["cap"] and abs(c["top"] - (line["top"] + 1.1)) <= 4.5]
                        if box:   # unchecked: 3 closed curves; checked: one more curve, a 3-point tick
                            cur["cap_gains_over_200"] = any(len(c.get("pts", [])) == 3 for c in box)
                        else:
                            warn(f"p{page_no}: no cap-gains checkbox near top={line['top']:.1f}")
                        rows.append(cur)
                        last_label = None
                    elif label is not None:
                        if cur is None:
                            warn(f"p{page_no}: label before any row: {text!r}")
                            continue
                        field, value = label
                        if cur[field] is None:
                            cur[field] = value
                        else:
                            warn(f"p{page_no}: second {field} label in one transaction")
                            cur[field] += " " + value
                        last_label = field
                    elif key is not None:
                        warn(f"p{page_no}: unknown small-caps line in the table: {text!r}")
                    elif cur is None:
                        warn(f"p{page_no}: continuation before any row: {text!r}")
                    elif last_label is None and line["size"] >= 8.8:
                        # 9 pt line under a row: rest of the asset text and/or the amount's upper bound
                        if any(cells[c] for c in COLUMNS if c not in ("asset", "amount")):
                            warn(f"p{page_no}: continuation with words outside asset/amount: {text!r}")
                        if cells["asset"]:
                            cur["asset_raw"] += " " + " ".join(cells["asset"])
                        if cells["amount"]:
                            cur["amount_raw"] += " " + " ".join(cells["amount"])
                    elif last_label is not None and line["size"] < 8.8:
                        cur[last_label] += " " + text          # 8.5 pt line: the label value wrapped
                    else:
                        warn(f"p{page_no}: unexpected line (size {line['size']}): {text!r}")
                elif section == "comments":
                    comment_lines.append(text)
                elif section == "ipo":
                    if text == "Yes No":
                        dots = [c for c in curves if c.get("fill") and 5 < c["x1"] - c["x0"] < 6.6
                                and abs(c["top"] - line["top"]) < 6]
                        if len(dots) == 1:
                            yes_x, no_x = line["words"][0]["x0"], line["words"][1]["x0"]
                            out["ipo"] = abs(dots[0]["x0"] - yes_x) < abs(dots[0]["x0"] - no_x)
                        else:
                            warn(f"p{page_no}: {len(dots)} IPO radio dots")
                elif section == "certification":
                    m = re.fullmatch(r"Digitally Signed: (.*?)\s*, (\d{2}/\d{2}/\d{4})", text)
                    if m:
                        out["signed_name"], out["signed_date"] = m.group(1), iso(m.group(2))
    if not any_text:
        out["status"] = "needs_ocr"                            # scanned paper PTR: no text layer at all
        return out
    if comment_lines:
        out["document_comments"] = " ".join(comment_lines)
    for row in rows:
        row["asset_raw"] = re.sub(r"\s+", " ", row["asset_raw"]).strip()
        row["amount_raw"] = re.sub(r"\s+", " ", row["amount_raw"]).strip()
        row["asset_name"], row["ticker"], row["asset_type"] = split_asset(row["asset_raw"])
        row["amount_kind"], row["amount_min"], row["amount_max"], row["amount_exact"] = parse_amount(row["amount_raw"])
        if row["amount_kind"] == "unparsed":
            warn(f"row {row['n']}: unparsed amount {row['amount_raw']!r}")
        if row["transaction_type"] not in ("P", "S", "S (partial)", "E"):
            warn(f"row {row['n']}: unknown transaction type {row['transaction_type']!r}")
        if row["owner"] not in (None, "SP", "JT", "DC"):
            warn(f"row {row['n']}: unknown owner {row['owner']!r}")
        if row["asset_type"] is None:
            warn(f"row {row['n']}: no [XX] asset type code")
        if row["filing_status"] not in ("New", "Amended"):
            warn(f"row {row['n']}: filing status {row['filing_status']!r}")
    if out["doc_id"] is None or out["signed_date"] is None or out["ipo"] is None:
        warn("missing Filing ID, signature line or IPO answer")
    return out
```

## Appendix B. Reference text parser (cross-check only)

Works on `page.extract_text()` output. It cannot read the checkbox and has no font sizes, so a
wrapped description that happened to look like a row would fool it; use it to cross-check
Appendix A.

```python
"""Text-only cross-check parser for e-filed House PTRs: regexes over pdfplumber page.extract_text().

No coordinates, no font sizes, so it cannot read the cap-gains checkbox and it trusts line shapes.
Use it to cross-check the coordinate parser; flag the document when the two disagree.
"""
import re

NUL = "\x00"
FOOTNOTE = "* For the complete list of asset type abbreviations"
HEADER_LINES = {"ID Owner Asset Transaction Date Notification Amount Cap.", "Type Date Gains >", "$200?"}
LABELS = {"F5 S5": "filing_status", "S9 O1": "subholding_of", "L7": "location",
          "D10": "description", "C7": "comments"}
LABEL = re.compile("^((?:[A-Z]" + NUL + "+ ?)+):\\s?(.*)$")
ROW = re.compile(
    r"^(?:(?P<id>\d{6,}) )?(?:(?P<owner>SP|JT|DC) )?(?P<asset>.*?) ?"
    r"(?P<type>P|S \(partial\)|S|E) (?P<tdate>\d{2}/\d{2}/\d{4}) (?P<ndate>\d{2}/\d{2}/\d{4}) (?P<amount>.+)$")
OPEN_AMOUNTS = ("Spouse/DC Over", "Over", "Spouse/DC")


def iso(mdy):
    month, day, year = mdy.split("/")
    return f"{year}-{month}-{day}"


def parse_ptr_text(pages):
    """pages: list of page.extract_text() strings, in page order -> list of transaction dicts."""
    rows, cur, last_label, in_table = [], None, None, False
    for line in "\n".join(pages).split("\n"):
        if not line.strip():
            continue
        if not in_table:
            in_table = line == "T" + NUL * 11            # the TRANSACTIONS heading
            continue
        if line.startswith(FOOTNOTE):
            break
        if line in HEADER_LINES:
            continue
        m = LABEL.match(line) if NUL in line else None
        field = LABELS.get(re.sub(NUL + "+", lambda k: str(len(k.group(0))), m.group(1))) if m else None
        if field and cur is not None:
            cur[field] = m.group(2) if cur[field] is None else cur[field] + " " + m.group(2)
            last_label = field
            continue
        m = ROW.match(line)
        if m:
            cur = {"transaction_id": m.group("id"), "owner": m.group("owner"),
                   "asset_raw": m.group("asset").strip(), "transaction_type": m.group("type"),
                   "transaction_date": iso(m.group("tdate")), "notification_date": iso(m.group("ndate")),
                   "amount_raw": m.group("amount").strip(),
                   "filing_status": None, "subholding_of": None, "location": None,
                   "description": None, "comments": None}
            rows.append(cur)
            last_label = None
            continue
        if cur is None:
            continue
        if last_label is not None:
            cur[last_label] += " " + line                 # wrapped label value
            continue
        tokens = line.split(" ")                          # rest of the asset text and/or the amount's upper bound
        if (cur["amount_raw"].endswith("-") or cur["amount_raw"] in OPEN_AMOUNTS) and re.fullmatch(r"\$[\d,]+", tokens[-1]):
            cur["amount_raw"] += " " + tokens.pop()
        if tokens:
            cur["asset_raw"] = (cur["asset_raw"] + " " + " ".join(tokens)).strip()
    return rows
```

## 12. Corrections found while implementing

Added on 2026-12-13, when `src/insiderdesk/sources/house.py` and `src/insiderdesk/sources/house_pdf.py`
were finished. Sections 0 to 11 and the appendices are left as the recon wrote them. Where they are
wrong, silent or overtaken, this section says so and says what the code does.

### 12.1 Corrections and gaps

1. **Row start (Appendix A, section 4.9).** The reference parser starts a row only on a 9.0 pt line
   with exactly one valid date in each date column. A row whose dates cannot be read would be glued
   to the row above as more asset text, which merges two transactions. The module starts a row on a
   9.0 pt line with any word in the type column or in either date column, and on a 9.0 pt line that
   follows the labels of the row above. A cell that cannot be read becomes `None` with a warning
   naming the row, the field and the raw text. A row that reaches the next one without its
   filing-status label raises `HouseParseError`. On the 36 e-filed documents of 12.2 the module and
   Appendix A give the same output, field for field.
2. **The self-check.** The brief asks for an independent row count; the notes do not name one. The
   module counts the filing-status label (small-caps key `F5 S5`) in the flat `Page.extract_text()`
   of every page, with no columns, sizes or sections. The count equals the number of parsed rows in
   36 of 36 e-filed documents. A mismatch raises `HouseParseError` naming both counts.
3. **Names from the search (section 3.3, row `Name`: "Do not parse names from here").** Names still
   come from the index whenever it lists the DocID. A document that the search lists before the
   index has no other source of a name, so for that case only the link text is read as
   `Last, Prefix. First Suffix.` without the dots the site adds. This reading gives back the four
   name columns of the index for all 521 rows of the 2026 answer, and the rule holds for all 4,903
   rows of the 2025 and 2026 indexes. A text outside the rule is shown as printed, with a log
   warning; nothing is cut off a name.
4. **Filing time without a signature date (section 4.1).** The rules cover an e-filed document with
   and without `Last-Modified`, not one whose signature line cannot be read. The module then uses
   the index filing date at 00:00 U.S. Eastern (precision `date`) and says so in a warning. The
   signature date and the index date were equal in 36 of 36 documents. With `Last-Modified` but
   neither date, the header is used (precision `minute`) with a warning that nothing checked it.
5. **Date-only stamps.** The comment on `PtrReport.filed_at` in `src/insiderdesk/sources/ptr.py`
   says midnight UTC. The brief, this module and the fallback in CONGRESS RADAR use 00:00 U.S.
   Eastern expressed in UTC (`2026-12-03T05:00:00Z` for 3 December 2026).
6. **Amounts (section 4.6).** `ptr.parse_amount` reads all eleven House amount strings correctly,
   but it searches the text, so it would also accept an amount glued to other words. The module
   first requires the whole cell to be one of the three verified shapes (a range, `Over` with or
   without `Spouse/DC`, an exact amount). Anything else becomes `None` with a warning.
7. **pdfplumber versions (section 10, point 23).** pdfplumber 0.11.11 needs Python 3.11 or later
   (through pillow 13). On Python 3.10 the resolver installs pdfplumber 0.11.10 with pdfminer.six
   20260107 and pillow 12.3.0. The two give byte-identical output (every row field, detail and
   extra key) on 39 PDFs: the recon's 35 and the four of 12.2. The point stays open for other
   versions; `tests/test_house_pdf.py` asserts the small-caps keys on a fixture.
8. **Manners (section 1; replaced by 12.3 point 4).** `Http.request` retries 5xx answers and
   follows redirects unless told otherwise (when this was written it retried a 429 too; it no
   longer does: a 429 pauses the host at once). `HouseClerk` sends every request with `retries=0`
   and `follow_redirects=False`. HTTP 403, 407 and 429 pause the feed (15 minutes, then twice the
   last pause, at most a day, kept in the store); a redirect is an error; a 5xx or a transport
   error is a failed poll.
9. **What a refusal looks like (section 10, point 8).** Never observed, so only HTTP 403, 407 and
   429 start the pause. Any other answer without the expected shape (an HTML page instead of the
   result table, the ZIP or the PDF) is logged as a failed poll or raised as a parse error. Nothing
   is retried at once, and the other list still answers.

### 12.2 Evidence added at the end of the build

- **Live check on 2026-12-13**, through the project's `Http` (at most one request per second, the
  generic User-Agent): 7 requests, each answered as expected; no refusal, challenge or redirect.
  - 09:55:36 UTC, the search POST with `FilingYear=2026`: 200, 247,777 bytes, the same SHA-256 as
    `search/member_2026_all.html`, captured about 6 hours earlier.
  - The index GET of `2026FD.zip` with `If-Modified-Since: Fri, 11 Dec 2026 14:09:30 GMT`: 304.
  - The PTR GET of DocID 20038015: 200, byte-identical to `ptr/20038015.pdf`.
  - 09:59:27 to 09:59:32 UTC, PTR GETs of four DocIDs that the search and the index listed but that
    had not been examined, 200 each: 20034285 (17 pages, 139 rows, encrypted), 20033762 (15 pages,
    121 rows, encrypted), 20037975 (1 page, 1 row) and 20037974 (2 pages, 5 rows).

  The five documents parse with zero warnings and a label count equal to the row count. Their
  `filed_at` is the `Last-Modified` instant at minute precision; its Eastern date equals the
  signature date and the index filing date.
- **Robustness on the recon's 35 PDFs** (Python 3.13, pdfplumber 0.11.11): 32 e-filed documents,
  1,220 rows, zero warnings, 15 of 15 goldens equal; the three scans read as paper with one warning
  each. 16.1 s in all, at most 2.46 s for one document (26 pages, 224 rows); peak traced memory
  6.8 MB. Each e-filed PDF was also cut short at about 70 points (2,238 cuts): 2,173 cuts raised
  `HouseParseError`, 65 gave the full result (they removed only bytes after `%%EOF`), none gave a
  partial result.
- **`Last-Modified` captured by the recon**, given to the parser with the 32 e-filed documents:
  every `filed_at` is the header instant at minute precision with no warning, including DocIDs
  20026489 and 20037958, whose GMT date is the day after the Eastern date.
- **Against Appendix A**: on all 36 e-filed documents (1,486 rows) the module and the reference
  parser give the same header fields and the same rows, field for field, and Appendix A gives no
  warning.
- **Row checks on all 39 PDFs** (dates in order, amount bounds in order, known codes) find only the
  four source anomalies listed in section 4.9 (DocID 20035563 row 32, DocID 20035776 row 126,
  DocID 20030977 rows 187 and 195), each printed as parsed, and nothing in the four new documents.
  They are passed through unchanged, as section 4.9 asks.

### 12.3 Corrections after the review of 2026-12-13

Two read-only reviews of the finished modules (one of the parsers, one of the poller) reported 13
findings. Each was reproduced on the code as it stood before it was changed. This section says what
the code does now, and with what evidence. Points 8 and 9 of 12.1 are replaced by points 4 and 5
below; the rest of 12.1 stands.

1. **A damaged PDF read as a shorter one (HOUSE-DATA-1).** Reproduced: with the tail of one content
   stream of DocID 20035491 zeroed (same length, same cross-reference table), the parser returned
   92, 94 or 96 of 99 rows with no warning, and with every content stream damaged it returned a
   paper report. The self-check could not see it, because both counts read the same decoded text.
   The cause is in pdfminer.six 20260107: outside its process-wide strict mode, `PDFStream.decode`
   keeps whatever inflates before a damaged byte and raises nothing, an object whose cross-reference
   entry points elsewhere resolves to `None`, and a page whose content is missing is a blank page.
   `house_pdf` now checks the file before pdfplumber lays out a page: it refuses a file that
   pdfminer could only read from recovered fragments, a page count that differs from the page tree's
   `/Count`, an object of the cross-reference data that cannot be read or is not where its entry
   says, a stream whose `/Length` is not a number followed by `endstream`, a font, XObject or
   content stream that a page names but the file lacks, and a filter that no PTR uses (only
   FlateDecode, DCTDecode and CCITTFaxDecode were seen) or more than one. It inflates every
   FlateDecode stream except images itself, to its end, so that zlib checks the Adler-32 sum, and
   refuses a stream that does not inflate, stops early or is followed by other bytes. After reading,
   it refuses text drawn by content it could not verify, and a document without text unless every
   page shows an image (the three scans show one per page). The table lines that the parser cannot
   place are now errors instead of warnings: an unknown small-caps line, a line of an unexpected
   size, words outside the asset and amount columns, and a label before the first row. None of these
   occurs in the 36 e-filed documents. `pdfminer.settings.STRICT` was not used, because it is global
   to the process and its messages quote the document's bytes. Evidence: 3,959 damaged copies of the
   36 e-filed PDFs (each cut at about 69 points, the tail of every content stream and form zeroed
   from 30, 70 and 95 %, one byte flipped at 25, 50 and 75 %): 3,850 raise `HouseParseError`, 109
   give the full result (the cuts that remove only the line end after `%%EOF`), and none gives
   anything else; the same counts on the final code.
2. **Container facts and limits (the survey behind points 1 and 3).** Over the 39 PDFs, every PDF
   has one cross-reference section, every e-filed PTR has a classic cross-reference table, every
   content stream and form is FlateDecode and inflates to its end with no byte after it, no stream
   has more than one filter, every `/Length` is a number in the stream's dictionary and is followed
   by at most 2 bytes of line end and `endstream`, and `/Count` always equals the pages found. The
   scans use a cross-reference stream and one object stream, which pdfminer decodes while it opens
   the file; both are read and checked before it does (point 3). Every font a page names is a Type0
   font, an object of its own, with the encoding Identity-H and a ToUnicode map, over a CIDFontType2
   font with an embedded TrueType program; the scans name no font. No object is nothing but a
   reference to another, every glyph width is a number, every font descriptor names its font with a
   name, the document information holds at most 4 values (none an array or a dictionary), and no PDF
   has page labels; the values the libraries resolve in full number at most 276 in one document and
   nest 1 deep. The 24 encrypted PTRs use RC4 with a 128-bit key (V 2, R 3). The limits of the
   second group are about 4 times the most seen on a page and 3 times the most seen in a document;
   those of the first and third groups have wider margins because a file at the limit still costs
   little (point 3) and an 80-page document would have about 3 times the counts of the 26-page one.
   The limit on codes leaves room for one map of every 2-byte code in a single range, a form no PTR
   uses. The limits on what the libraries resolve in full and decrypt are 4 to 80 times the most
   seen:

   | What | Most seen | Limit |
   |---|---|---|
   | Cross-reference sections | 1 | 8 (`MAX_XREF_SECTIONS`) |
   | Objects the cross-reference data lists | 146 | 2,000 (`MAX_OBJECTS`) |
   | Bytes read for one section or object (4 KiB blocks) | 12,288 | 64 KiB (`MAX_OBJECT_SYNTAX`) |
   | The same, over the document | 627,220 | 8 MiB (`MAX_SYNTAX_BYTES`) |
   | Tokens of syntax outside the streams, over the document | 3,342 | 100,000 (`MAX_SYNTAX_TOKENS`) |
   | Arrays and dictionaries inside one another | 3 | 16 (`MAX_NESTING`) |
   | Filters on one stream | 1 | 1 |
   | One stream, inflated | 63,794 bytes | 1 MiB (`MAX_STREAM_BYTES`) |
   | All compressed streams of a document, inflated | 1,574,096 bytes | 16 MiB (`MAX_INFLATED_BYTES`) |
   | Content one page runs, a form counted once per `Do` | 63,794 bytes | 256 KiB (`MAX_PAGE_CONTENT`) |
   | The same, over the document | 1,463,688 bytes | 4 MiB (`MAX_DOC_CONTENT`) |
   | Bytes of text shown, page / document | 3,392 / 73,082 | 16,384 / 220,000 |
   | Path segments plus paths painted, page / document | 1,716 / 33,656 | 8,000 / 100,000 |
   | XObjects drawn, page / document | 2 / 28 | 16 / 160 |
   | Forms drawn inside forms | 1 | 4 (`MAX_FORM_DEPTH`) |
   | Fonts the pages and their forms name, per document | 3 | 16 (`MAX_FONTS`) |
   | One ToUnicode map | 960 bytes | 64 KiB (`MAX_CMAP_BYTES`) |
   | Codes the maps give a text for (ranges in full, each font counted) | 155 | 65,536 (`MAX_CMAP_ENTRIES`) |
   | Glyph widths the fonts declare, counted the same way | 203 | 65,536 (`MAX_WIDTH_ENTRIES`) |
   | Arrays inside one another in content and in maps | 1 | 16 (`MAX_NESTING`) |
   | Operands waiting for an operator | 6 | 64 (`MAX_OPERANDS`) |
   | Values resolved in full, references followed each time, per document | 276 | 10,000 (`MAX_RESOLVED`) |
   | Arrays and dictionaries inside one another in those values | 1 | 16 (`MAX_NESTING`) |
   | One stream of an encrypted PDF, as stored | 31,072 bytes | 128 KiB (`MAX_ENCRYPTED_STREAM`) |
   | One string of an encrypted PDF | 52 bytes | 4 KiB (`MAX_ENCRYPTED_STRING`) |
   | All streams and strings of an encrypted PDF, as stored | 244,696 bytes | 1 MiB (`MAX_ENCRYPTED_BYTES`) |

3. **No bound on parse time or memory (F3).** Reproduced with the reviewer's files: four of them,
   3,156 to 12,833 bytes, took 3.5 to 23.6 s and 210 to 1,081 MB before the change. Every limit of
   point 2 is checked before pdfplumber lays out a page, so the cost of a document is bounded before
   it is paid. The reviewer's six files are now refused in at most 0.03 s with at most 37 MiB of
   peak RSS, and the hostile files built here (a 64 MiB deflate bomb, a form drawn 64 times, 80
   pages of text) in at most 0.2 s. Checking this fix found four more gaps, all in what pdfminer
   does before any check could run. It decodes a cross-reference stream and the object streams while
   it opens a file, measures a chain of filters only by decoding all of it, and lists every entry a
   `/Index` declares: a 262 KB file took 547 MB, a 616-byte one 2.3 GB (a `MemoryError` under a 2 GB
   limit), and a 1,193-byte page compressed twice 3.6 s and 547 MB. And it reads PDF syntax without
   any bound, which was already true before the review: a 1 MB page resource of opening brackets
   took 2.2 s and 197 MB with the original code, a 9 MB array of numbers 2.4 s and 182 MB, and with
   the code that read every object to check it (point 1) a 20 MB string took 27 s and a 20 MB array
   5.7 s and 372 MB (20 MB of brackets, by extrapolation, about 3 GB). Now `house_pdf` reads, before
   pdfminer opens the file, the cross-reference sections, the syntax of every object they place in
   the file and the objects of every object stream, with pdfminer's own parser bounded by the first
   group of limits of point 2 (`_Syntax`; it takes a stream only where its `/Length` ends at
   `endstream`, and looks for `startxref` only in the last 1 KiB); it checks every stream pdfminer
   decodes while opening (one FlateDecode filter at most, inflated to its end within the stream
   limits) and refuses any stream with more than one filter. Each of those files is now refused in
   at most 0.16 s with at most 59 MiB of peak RSS, most of it the 20 MB file itself. A fifth gap,
   also in the original code, is in what pdfminer builds for each font a page names and holds while
   it reads content: it adds the codes of every range of a ToUnicode map and the glyphs of every
   range of the widths of a CID font one by one, reads the character map of an embedded TrueType
   program when a font has no ToUnicode map and the header of an embedded Type 1 program when a
   font has no encoding, keeps every open array, and keeps the operands that no operator takes,
   copying them at every operator. A 1,390-byte file whose map has one range of 16.8 million codes
   took 14 s and 2.2 GB with the original code, and 19 s and 2.9 GB, a `MemoryError` under a 3 GB
   limit, with the code that interprets every page twice (point 1); 4,000 ranges of 2-byte codes in
   1,620 bytes ran for more than 90 s; a TrueType map of 4 billion codes in 1,221 bytes took 2.4 s
   and 2.0 GB, and one of 2,000 subtables in 1,285 bytes more than 90 s; 1 MB of opening brackets in
   a map or a Type 1 header took 5.6 s and 245 MB; 64 K numbers and then 32 K operators on one page
   of an 858-byte file took 5.4 s. Now `house_pdf` checks every font the pages and their forms name
   before pdfminer builds one (`_Fonts`, the third group of limits): a font must be an object of its
   own; a Type0 or CID font must have the encoding Identity-H and a ToUnicode map; a font with an
   embedded Type 1 program must have an encoding; and each map is read first by pdfminer's own
   parser with bounds (`_MapSyntax`), which counts every range before pdfminer would expand it and
   refuses a map that includes another by name. The content is first interpreted by pdfminer's own
   interpreter code reading through a parser that refuses nesting deeper than 16, and refusing to
   hold more than 64 operands (`_Interpreter`). Each of these files is now refused in at most
   0.01 s with at most 37 MiB of peak RSS, and the costliest fonts that pass every limit (16 fonts,
   64 KiB maps, 65,536 codes and 65,536 widths in all) take 0.25 s and 67 MiB. A sixth gap is in
   what the libraries resolve in full. pdfminer's `resolve1` follows an object that is nothing but a
   reference to another with no guard, so an object that names itself hung the parse for good (646
   bytes, also with the original code). pdfplumber resolves the document information while it opens
   a file, the rotation and boxes of a page when it makes it, what pdfminer copies from an image each
   time it is drawn and the font name for every character; pdfminer resolves the bounding box and the
   widths of every font and reads the page label tree when it lists the pages. Each follows every
   reference every time it meets it, so a chain of 40 arrays, each naming the next twice, is 2**40
   values: files of 2.7 to 2.9 KB built so (the document information, a page rotation or box, a font
   bounding box) ran for more than 20 to 40 s, and files of 1.5 to 2.1 KB of 8 arrays each naming the
   next 10 times (the document information, four page boxes, a font bounding box, name and widths,
   three values of an image) for more than 30 s, as did a 1.6 KB page label tree built the same way;
   five of these ran for more than 20 s with the original code too. Checking this fix also showed
   that pdfplumber's `PDF.close()`, which ends its `with` block, makes a `Page` of every page, so a
   file a check had refused still had every box resolved. Now `house_pdf` refuses an object that is
   nothing but a reference before pdfminer opens the file, walks every value the libraries resolve in
   full before they do, following the same references (`_Resolved`: at most `MAX_RESOLVED` values in
   a document, nested at most 16 deep, counted before they are read), refuses a width that is not a
   number and a font name that is an array or a dictionary, counts the widths of every font, reads
   the document information with pdfminer's recovery off, and closes pdfplumber only once every check
   has passed. Each of these files is now refused in at most 0.08 s with at most 40 MiB of peak RSS
   (a 3.5 KB file of 16 fonts sharing 95,000 widths in 0.45 s and 54 MiB). A seventh gap is in
   decryption: pdfminer decrypts RC4, the cipher of the 24 encrypted PTRs, in pure Python and builds
   the result one byte at a time, so the time grows with the square of the length (64 KiB took
   0.06 s, 256 KiB 1.2 s and 1 MiB 43 s), and the stream check of point 1 decrypts every compressed
   stream: a 2 MiB encrypted file took 165 s, and with the original code a page whose content stream
   holds 1 MB took 20 s. Now `house_pdf` counts what pdfminer would decrypt before it opens the file
   (`_encrypted_bytes`) and refuses a stream longer than 128 KiB, a string longer than 4 KiB and more
   than 1 MiB in all; those files are refused in at most 0.01 s, and the most an encrypted file may
   store (eight streams just under 128 KiB) takes 3.8 to 4.3 s to decrypt and read. The costliest
   file that passes every limit (16,206 bytes, 38 pages) takes 20 to 24 s and 75 MiB of peak RSS
   before it is refused for its layout (20.1 and 20.4 s on the final code); encrypted, it would take
   about 4 s more (inferred, not built). There is no timeout and no child process: Python cannot stop
   a thread, `asyncio.wait_for` would give up waiting while the parse went on and would release the
   lock that keeps parses one at a time, and the brief asks for a worker thread. The checks add 35
   to 65 % to the parse time of a real PTR (best of two runs, each alternated with the old code:
   2.4 s became 3.3 s for the 26-page document).
4. **Refusals (F1; replaces 12.1 point 8).** Reproduced: when the search answered 200 and a PTR or
   the index answered 403 or 429 in the same poll, the 200 deleted the pause record, so every pause
   was 15 minutes; a `Retry-After` of 7,200 s gave a 15-minute pause. Now the client reads 403, 407
   and 429 itself (it passes them to `Http.request` as accepted statuses with `retries=0`), so the
   2-minute cool-down of `Http` no longer starts for this host and `Retry-After` can be read.
   `Http.request` hands such an answer back with only the start of its page (64 KiB, read for 20
   seconds at most), so a page that trickles, breaks off or comes in a coding it does not read
   cannot hide the refusal; before, it ended as an error of status 0 and no pause was recorded. The
   pause record (`house:pause`) is cleared only by an answer of the site to the same kind of request
   that was refused (the search, the yearly index or a PTR). A refusal that comes less than a day
   after the end of the last pause doubles it, up to a day; after a day without a refusal the next
   pause is 15 minutes again. A longer `Retry-After` (seconds or an HTTP date) is followed, up to a
   day. A refused index is also recorded as a failed index read, so it waits for its back-off
   instead of being asked again after every pause. Evidence: the two cases above now pause 15, 30,
   60, 120, 240, 480 and 960 minutes, and `Retry-After: 7200` pauses 120 minutes.
5. **Answers that are not the site's own (F9; replaces 12.1 point 9).** A search answer that cannot
   be read (or is over the size limit), a PTR answer that is not a PDF, and a redirect of any
   request are counted per kind of request; the second in a row within a day is handled as a
   refusal (point 4). Such an answer never clears a pause. The site's own answer of that kind resets
   the count; for the search, an answer for another year than the one that had the odd answer
   resets it only when the next poll does not ask about that year. In January both years are asked
   at every poll, and before, the table of one year reset the count between two odd answers for the
   other, which therefore never counted as a refusal: a failed search at every poll and a pass note
   of "nothing new" while that year's index still answered (S39, reproduced with a challenge page
   for one year). From February the old year is asked about once a day, so an odd answer for it in
   the last poll of January no longer holds the count while the new year's tables come in: it did,
   and one odd answer for the new year hours later paused the feed, each later one for twice as
   long (R3X-02). A year holds the count for a day at most after its own last odd answer: before, a
   year whose search kept failing afterwards (HTTP 500 or a timeout, so it stayed due) held it for
   days, renewed by every odd answer for the other year, and the pauses kept doubling (found in the
   review of the R3X-02 fix). An index answer that is not the ZIP stays with the index back-off.
   What a challenge page from this site looks like is still unknown (section 10, point 8): this
   rule is inferred.
6. **Filing dates lost with an index row (F2).** Reproduced: on a new desk whose first index read
   failed, discover returned 512 undated references instead of 66; an index listing half the PTRs
   gave 256 undated references, and one unreadable index row turned that old PTR into an undated
   one. An undated reference is returned whatever the `since` date, and CONGRESS RADAR shows it as
   new. Now a DocID keeps the filing date of the last index row that listed it: rows that a newer
   index leaves out are kept in the stored record (`dropped`) with their dates, and one warning per
   new index names them. While a year's index has never been read (and is not a 404), the DocIDs
   that only its search lists are held back: they are not returned, `state()` counts them under
   `held_back` and names them in `problems`, and discover raises `HouseError` when the search
   answered but the index was never read, so the bot records a failed pass instead of passing old
   PTRs off as new. Evidence: in the first case discover raises until the index is read and then
   returns 66 dated references; the other two return 66 dated references, and the DocID whose row
   was skipped keeps its date. A row that `parse_index` skips on the very first index read of a desk
   still has no stored date: if the search lists that DocID, it is returned undated.
7. **The previous year (F4, F5).** The daily look at the previous year is noted whenever its search
   answered, whatever its index did, so a broken previous-year index no longer makes the search run
   at every poll (in February 2027 with a 2026 index the parser refuses: 1 search of 2026 a day
   instead of 144). A failure of a year looked at once a day is a log warning and a `problems` entry;
   discover raises only when a year watched at every poll could not be read (a new 2027 PTR was
   returned at none of 144 polls before, at every poll now). A previous-year search that fails is
   still retried at every poll until it answers.
8. **Index timing kept in the store (F6).** The time of the last index answer, its status, and the
   count and time of failures are kept in `house:checks:{year}`, not in the process. A new process
   asks for the index no sooner than 12 hours after its last answer (a 404 is not trusted longer
   than that), and the back-off of a failing index survives restarts. This departs from the brief's
   "first call of a process", because the shipped deployment starts a new process every 15 minutes.
   Evidence, 96 one-pass runs in 24 hours: a healthy index is asked 2 times (was 96), a broken one 7
   (was 96), and in January 2 times each for 2027 and 2026 (was 96 each).
9. **State (F7).** `state()` gives, per year, `search_failures`, `search_failed_at`, `search_error`,
   `index_failures`, `index_failed_at` and `index_error`, a `problems` list (a search failing in a
   row, PTRs held back) and `counts.held_back`.
10. **Logging (F8, F10).** Anomalies are logged once, when a new search or index answer is stored:
    names outside the verified shape, an address under another year, a DocID in two indexes, rows a
    newer index leaves out, search rows that link to a PTR under a label other than `PTR Original`,
    and a search that lists filings but no PTR where the last one listed some. Building references,
    `discover` and `state()` log nothing.
11. **pdfminer.six is imported directly (F11)** but only pdfplumber is declared in `pyproject.toml`,
    which this module does not own; the change was reported. pdfplumber 0.11.10 and 0.11.11 both
    pin pdfminer.six 20260107, the only version these checks were run with.

Evidence after the changes: `tests/test_house_pdf.py` 262 tests and `tests/test_house.py` 160 (plus
the live test), all passing under Python 3.13 (pdfplumber 0.11.11) and 3.10 (0.11.10) and in the
time zones Asia/Tokyo and America/Los_Angeles; 31 of the poller tests fail on the code before the
change, 23 of the 24 tests of the checks made before opening fail on the parser as committed before
them (the 24th, a scan that must still be read, passes on both), each of the 10 bounds of those
checks, disabled alone, fails at least one test, and so does each of the 40 checks of the fonts, the
content, the references, the values resolved in full, the decryption and the closing of pdfplumber.
On the 39 PDFs (35 from the recon and the 4 of 12.2): 36 e-filed documents and 1,486 rows, a label
count equal to the row count in each, no warning, 15 of 15 goldens equal, and the three scans read
as paper with one warning each. 0.70 s a document on average (median 0.39 s, at most 3.5 s for the
26-page document; 0.76 s, 0.46 s and 3.8 s in an earlier run), of which the checks made before
opening take at most 16 ms; at most 6.7 MiB of traced memory, and at most 55 MiB of peak RSS for a
fresh process that parses one document, at most 3.6 MiB above what it holds after its imports. The
3,959 damaged copies of point 1 and the 82 hostile files of point 3 give the same results on the
final code: 3,850 refused, 109 read in full, none partly; 81 refused and the one valid scan among
them read.
