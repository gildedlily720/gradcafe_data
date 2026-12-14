# SEC EDGAR: Form 4 filings (client `sources/edgar.py`)

How insiderdesk reads insider filings from the U.S. Securities and Exchange Commission: which
endpoints, in which format, how often, within which limits, and how much of that has been seen
working.

The client is `src/insiderdesk/sources/edgar.py`. It fetches and parses; it decides nothing. The
ownership XML inside a filing is read by `sources/form4_xml.py`, and what a filing means for the
desk is the bot's business.

## 0. Status: half verified, half written from the published format

On **2026-12-13** a live recon of twelve requests established how `efts.sec.gov` and
`data.sec.gov` behave (section 2). The third host, **`www.sec.gov`, was not contacted at all**: it
refuses automated clients that do not declare a contact address, and none was configured. Three
of the five endpoints live there. Their code is written from the published formats, their test
fixtures are synthetic and labelled as such, and section 9 lists exactly what still has to be
checked. The live tests of section 8 do that check in a few seconds once `SEC_USER_AGENT` is set.

For one of the three, the complete submission text file, there is a second kind of evidence that
is not a live check: fourteen real files taken from public mirrors of EDGAR documents, which the
parser reads correctly, one of them recorded together with its submissions document (section 0.3).

| | Endpoint | Host | Status |
|---|---|---|---|
| A | "Latest filings" Atom feed | `www.sec.gov` | Published format. **Not verified** |
| B | Complete submission text file | `www.sec.gov` | Published format. **Not verified live**; parser checked against 14 real files from public mirrors (0.3) |
| C | `company_tickers.json` | `www.sec.gov` | Published format. **Not verified** |
| D | Full-text search (EFTS), used as a dated list | `efts.sec.gov` | **Verified live** 2026-12-13 |
| E | Submissions API (one filer's profile and filings) | `data.sec.gov` | **Verified live** 2026-12-13 |

### 0.1 The recon

Twelve `GET` requests between 05:20:54 and 05:27:56 UTC on 2026-12-13, which is shortly after
midnight on a Sunday in Washington: six to `efts.sec.gov`, six to `data.sec.gov`, more than nine
seconds apart, no retries. Eleven answered `200` and one `404` (a deliberate probe for a CIK that
does not exist). There was no `403` and no `429`.

The recon identified itself as `insiderdesk/0.1.0 (public filings monitor)`, without a contact
address, because none existed. Both hosts answered that at this rate. That is an observation
about one night, not a permission: the client itself contacts no `sec.gov` host without a
declared contact (section 1.1).

The transcript is `tests/fixtures/sec/edgar/recon_exchanges.json`; the bodies are the fixtures in
the same folder, described one by one in its `MANIFEST.md`.

### 0.2 What was verified, and how

Every row of this table is backed by a captured response and by a test in `tests/test_edgar.py`.
Request numbers refer to the transcript. Counts over "217 hits" were made on the three complete
EFTS pages of one day before the fixtures were trimmed to 74 hits; the tests repeat the checks on
the hits that were kept.

| Finding | How it was verified |
|---|---|
| EFTS request shape: `q=&forms=4&dateRange=custom&startdt=..&enddt=..`, later pages with `from=N` | Requests 1, 2, 8: all answered 200 with the expected page |
| EFTS serves 100 hits a page, pages do not overlap | Pages `from=0` and `from=100` held 100 hits each, 200 distinct filings; the echoed query says `"size":100`; `from=700` returned the last 17 of 717 |
| `forms=4` also returns `4/A` | The echoed filter is `root_forms: ["4"]`; 3 of the 217 hits are `4/A` |
| EFTS order is filing date descending, then hit id descending | Echoed `sort`; every captured page is in that order. Within a day it is therefore *not* chronological |
| A hit names every filer with its CIK, the issuer last, and the ownership XML file | `display_names[i]` carries `ciks[i]` in all 217 hits; 216 have two filers, one has nine; the ticker group, present in 215 hits, is always on the last name; the id is `<accession>:<xml file>` |
| A hit carries no acceptance time | No such field in any hit |
| A day without filings answers 200 with total 0 | Request 7 (a Saturday) |
| `hits.total` is capped at 10,000; the exact count is in `aggregations.form_filter` | Request 9 (30 days): total `{"value":10000,"relation":"gte"}`, bucket `{"key":"4","doc_count":13831}` |
| Paging past 10,000 results answers **HTTP 200 with an error body** | Request 10 (`from=10000`): `errorType: ResponseError`, "Result window is too large" |
| An issuer's submissions list contains the Form 4s its insiders file | Two EFTS hits about NVIDIA are rows of NVIDIA's list; one of them is also a row of its reporting owner's list, with the identical stamp |
| **`acceptanceDateTime` is real UTC** | 3,189 rows of five filers; section 4 |
| For Form 3, 4 and 5 the Eastern date of acceptance equals `filingDate` | 1,562 of 1,562 rows |
| A filer's list mixes issuer-role and owner-role filings | Berkshire Hathaway's newest 40 rows: 11 Form 4 rows without a file number, 7 under the file numbers of three other registrations (section 3.5) |
| `tickers` and `exchanges` are parallel; share classes use a dash; no SIC is `""` | Berkshire: `["BRK-B","BRK-A"]` / `["NYSE","NYSE"]`; the fund and the person have `"sic": ""` |
| An unknown CIK answers 404 | Request 11: 404, an XML error document under `Content-Type: application/json` |
| Neither host offers cache validators | No `ETag`, `Last-Modified`, `Cache-Control` or `Expires` in any of the twelve responses |
| `filings.recent` comes newest first by filing date, then by acceptance time | No exception among the 3,184 pairs of adjacent rows of the five complete lists (section 2.2) |

### 0.3 Real documents from public mirrors (not fetched by this project)

`tests/fixtures/sec/real/` holds 18 real EDGAR documents copied from public GitHub mirrors (each
subfolder is named after its source). None was fetched from `sec.gov` by this project, so they are
not a live check: they show what real files looked like when someone else downloaded them.
Nothing in the folder was changed. `tests/test_form4_real.py` runs the Form 4 code over every file
in it: `parse_form4` and the role and name helpers (every field and role class against values a
person read off the raw text), the kill rules (`form4_rules.evaluate`, against the verdict of every
row and filing, stated before the code was run) and `parse_submission`. A case where the code
disagrees with a document would be marked `xfail(strict=True)`; none is. This client was also run
over the folder on 2026-12-13, and `tests/test_edgar.py` keeps minimal copies of the instructive
cases, cut from the originals line by line with their tabs and spacing.

| Files | What they are | Result |
|---|---|---|
| 13 `*.txt`: 12 filings of October and November 2026, one of January 2025 | complete submission text files (B) | all read; form type, period and issuer CIK agree with the filing's own XML, and so does the set of owners (their order does not, below); the numbers of documents and owner blocks agree with the header's own counts |
| 1 VCR cassette (`*.yaml`) | two responses recorded by another project on 2026-06-19: a text file from `www.sec.gov` (a filing of May 2022) and its reporting owner's submissions document from `data.sec.gov` | read; it ties the header's clock to the API's (below) |
| 1 `*.nc` | the dissemination format of EDGAR's daily feed archives | refused, as designed: another format, without `<SEC-HEADER>` or acceptance stamp |
| 3 bare ownership XML files | input for `form4_xml`, not for this client | not applicable |

What the fourteen submission bodies show:

- **The header layout is the published one**, with details the synthetic files lacked: tabs after
  the colon of a block name in 13 of the 14 (`REPORTING-OWNER:\t`, `ISSUER:\t\t`), a `FILING
  VALUES` block inside every owner block, `ORGANIZATION NAME:` lines that are blank in owner blocks
  and name an SEC office in issuer blocks (`06 Technology`), `FORMER COMPANY` and `FORMER NAME`
  blocks, `DATE AS OF CHANGE`. All of it is read or passed over correctly.
- **`<ACCEPTANCE-DATETIME>` is Eastern time.** The cassette holds the header of
  `0000320193-22-000061`, stamped `20220506183057`, and the same filing's row in the submissions
  API, `2022-05-06T22:30:57.000Z`. Read as Eastern (daylight) time the stamp is exactly that
  instant; read as UTC it would be four hours off. The archive's `Last-Modified` for the file,
  22:31:27 GMT, is thirty seconds later. All fourteen stamps fall inside 06:00-22:00 read as
  Eastern time, while read as UTC one of them (`20261013080006`) would be 04:00 in Washington.
- **Owner order.** The header lists the reporting owners in an order of its own. In both
  multi-owner filings (five owners, four owners) it differs from the order of the
  `reportingOwner` elements of the XML; the set is the same. `Submission.owner_ciks` keeps the
  header's order, so the first owner of a filing (the brief's `actor`) has to come from the XML.
- **No classification.** The issuer block of a trust has no `STANDARD INDUSTRIAL CLASSIFICATION`
  line at all; `issuer_sic` is `None` then, and `issuer_profile` is the fallback.
- **Several documents.** Three files carry a second document after the ownership XML (`EX-24` as
  text or HTML, `EX-99.1` as HTML); the XML is always that of the document of type 4 or 4/A.
- **Under the owner's folder.** The cassette's request asked for the file under the reporting
  owner's CIK (`/data/1462356/`, with an accession number of Apple's) and received it: one real
  instance of the same file being served under another filer's folder than the issuer's.
- **Validators.** That `www.sec.gov` response carried `ETag` and `Last-Modified`. The
  `data.sec.gov` response in the same cassette carried `Cache-Control: max-age=0, no-cache,
  no-store`, `Expires` and `Pragma: no-cache`, which the recon of 2026-12-13 did not receive, but
  no validator either.
- **The synthetic ownership XML holds up.** Twelve of the bodies declare schema `X0609`. Every
  element path of the two synthetic ownership documents occurs in them, and no pair of sibling
  elements of the synthetic files appears in the reverse order in a real one. Two pairs of the
  synthetic amendment are never seen together, because the one real `X0609` amendment at hand has
  neither a non-derivative table nor `notSubjectToSection16`.

## 1. Access rules

### 1.1 SEC's fair-access policy

Published by SEC for everyone who reads EDGAR with a program (stated here from the published
policy; the page is on `www.sec.gov` and was not re-read on 2026-12-13):

- **Declare who you are.** The `User-Agent` header must name the requester and a contact e-mail
  address. Undeclared automated clients are refused.
- **At most 10 requests a second** in total, whatever the hostname.
- Download only what is needed.

What insiderdesk does with that, all of it in `insiderdesk.http.Http` rather than in the client:

- `SEC_USER_AGENT` (in the form `Example Desk ops@example.org`, with your own organisation and
  address) is sent to hosts under `sec.gov` and to nobody else. It is never logged or shown.
- Without it, **no request is sent to any `sec.gov` host**: `Http` raises `ConfigurationError`
  first, and the client lets that propagate. This covers `efts.sec.gov` and `data.sec.gov` too.
- All `sec.gov` hosts share one pace of **4 requests a second**, under SEC's ceiling of 10.
- A refusal pauses every `sec.gov` host for 11 minutes (`HostBlocked`): a `403` or a `429`, at
  once; the HTTP layer does not retry a `429`, and a longer `Retry-After` on it lengthens the
  pause (at most an hour). The client adds no retry of its own and never changes its identity.
- No request of the client is conditional: the two verified hosts sent no validators, and
  `www.sec.gov` has not been checked live (another project's recording shows `ETag` and
  `Last-Modified` on an archive file: section 0.3, section 9).

### 1.2 EDGAR operating hours

EDGAR accepts filings from **06:00 to 22:00 Eastern time on business days** (Monday to Friday
except U.S. federal holidays). Outside those hours nothing new is published, so polling can stop:
`timeutil.edgar_is_open()` answers the question.

The captures agree with the published hours: read as UTC and converted to Eastern time, 3,185 of
3,189 acceptance stamps fall inside 06:00 to 22:00 and none on a weekend. The four exceptions are
two Form 4s accepted at 22:02 and 22:05 Eastern on 4 October 2022, and two `EFFECT` rows (notices
of effectiveness, which SEC issues itself) stamped 00:15. So an acceptance a few minutes after
22:00 does happen, and a poller should make one more pass after closing time.

### 1.3 The filing date, and the Form 4 deadline

- **Deadline.** A Form 4 is due before the end of the **second business day** after the day of
  the transaction (Securities Exchange Act section 16(a), Rule 16a-3(g)). The transaction date is
  in the ownership XML; the filing date is in every endpoint below. `timeutil.business_days_between`
  measures the distance.
- **Which day counts.** For most forms, a filing submitted after 17:30 Eastern is dated the next
  business day. Forms 3, 4 and 5 are an exception: submitted by 22:00, they keep the same day
  (Regulation S-T, Rule 13(a)). The captures show both halves. All 1,562 Form 3, 4 and 5 rows have
  a filing date equal to the Eastern calendar date of their acceptance, 1,113 of them accepted at
  or after 17:30. Of the other forms, 112 rows carry a later filing date than their acceptance
  date, and every one of those was accepted at or after 17:30; 111 are dated the next business
  day. The last one, dated 24 days after its acceptance, is a notice of application (`APP NTC`),
  a document SEC issues itself, and so are the only nine rows dated *before* their acceptance:
  seven no-action letters (`NO ACT`) and the two notices of effectiveness stamped 00:15.
- **When they arrive.** Of the 1,480 Form 4 and 4/A rows in the five captured lists, 67 were
  accepted before 16:00 Eastern, 1,411 from 16:00 to 22:00, and 2 just after 22:00. Five filers
  are not a sample of the market, but the shape is the expected one: Form 4s are an
  after-the-close and evening flow, which is when polling matters.

The deadline and the cut-off rule are stated from the published rules, not re-read during the
recon. The numbers in 1.2, 1.3 and section 4 are recomputed from `acceptance_times.json` by
`test_the_acceptance_clock_evidence_quoted_in_the_docs`.

## 2. The two verified endpoints

### 2.1 D. EFTS full-text search, used as a dated list of Form 4s

```
GET https://efts.sec.gov/LATEST/search-index?q=&forms=4&dateRange=custom&startdt=2026-12-11&enddt=2026-12-11
GET ...&from=100          (second page; `from` is sent only for later pages)
```

Client: `search_form4(http, start, end, *, offset=0)` and `parse_efts(payload)`, which return
`(entries, total)`.

**Response.** JSON with `took`, `timed_out`, `_shards`, `hits`, `aggregations`, `query`.
`hits.total` is `{"value": 717, "relation": "eq"}`; `hits.hits` holds up to 100 hits. `query`
echoes the search that was run: a filter on `root_forms: ["4"]`, on `sequence: 1` (the primary
document, so one hit per filing) and on the `file_date` range; `"from"`, `"size": 100`; and
`sort: file_date desc, _id desc`. A full page is about 75 KB, 10 KB compressed.

One hit, shortened (the first of the capture; the owner's name is left out here):

```json
{"_id": "0002169554-26-000004:wk-form4_1797023183.xml",
 "_source": {"adsh": "0002169554-26-000004", "form": "4", "file_type": "4", "root_forms": ["4"],
             "file_date": "2026-12-11", "period_ending": "2026-12-02",
             "ciks": ["0002169554", "0001517375"],
             "display_names": ["<owner name>  (CIK 0002169554)", "Sprout Social, Inc.  (SPT)  (CIK 0001517375)"],
             "sics": ["7372"], "schema_version": "X0609", "xsl": "xslF345X06", "sequence": 1}}
```

| Field | Use | Observed in the 217 hits |
|---|---|---|
| `_id` | accession, a colon, the file name of the ownership XML | all |
| `adsh` | accession number | equals the `_id` prefix in all |
| `form`, `file_type` | `4` or `4/A` | 214 and 3 |
| `file_date` | filing date | the day asked for |
| `ciks` | every filer, 10 digits | 216 hits with two, one with nine |
| `display_names` | `<name>  (<TICKER[, TICKER2]>)  (CIK <10 digits>)` | the layout held for all 441 names; the ticker group exists only for listed issuers; one name has a parenthesis of its own |
| `period_ending`, `sics`, `file_num`, `film_num`, `biz_states`, `inc_states`, ... | not used by the client | |

There is **no acceptance time** in a hit: an entry built from EFTS has `accepted_at = None`.

**Which filer is the issuer.** EFTS does not label roles. In the 215 hits whose names show a
ticker, the ticker is on the last name and on no other; the two remaining hits show no ticker.
That the last filer is the issuer is therefore an observation, not a documented rule.

**Order and paging.** Filing date descending, then `_id` descending. Within one day that is the
order of accession strings (filer-agent prefix first), not of time. Pages hold 100 hits and do
not overlap; the last page is short.

**Limits.**

- A query can be paged through its first **10,000** results only. EFTS's own error message gives
  the rule, `from + size must be less than or equal to: [10000]`, so the last usable offset is
  9,900. `search_form4` refuses a larger offset without sending a request. Beyond the window EFTS
  answers HTTP **200** with an object that has `errorType` and `errorMessage` ("Result window is
  too large") instead of results; `parse_efts` turns any body without a result list into
  `EdgarError` carrying that message.
- For a range with more than 10,000 matches `hits.total` says `10000` with `"relation": "gte"`.
  The exact number is in `aggregations.form_filter.buckets` (13,831 for the 30 days to
  2026-12-11) and that is what `parse_efts` returns as the total. To read such a range, split it
  by day: Friday 2026-12-11 held 717 filings, eight pages.
- A day without filings (a weekend day) is a normal 200 with total 0.

**Cadence.** How soon after acceptance a filing becomes searchable is unknown: the recon ran a
day after EDGAR had closed for the weekend and could not measure it. Treat EFTS as the tool for
reconciliation and catch-up by filing date (was anything missed yesterday?), not for speed.

**What the client makes of a hit.** `FeedEntry(accession, form, accepted_at=None, filed_date,
ciks, names, index_url, xml_name)`: `names` are the display names without the ticker and CIK
groups, `xml_name` is the `_id` suffix, and `index_url` is built on the **last** CIK. Only the
submission itself says who the issuer is; for the link it does not matter, since the published
layout serves a filing under every filer's folder (section 3.2; one real recording shows it,
section 0.3).

### 2.2 E. Submissions API: one filer's profile and filing list

```
GET https://data.sec.gov/submissions/CIK0000320193.json      (the CIK padded to 10 digits)
```

Client: `fetch_issuer(http, store, cik)` (always one request; returns `(Issuer, payload)`),
`issuer_profile(http, store, cik, *, max_age_days=30)` (cache first), `parse_issuer(payload)`,
`recent_form4s(payload, since)`.

**Profile fields used:** `cik` (a 10-digit string), `name`, `tickers` and `exchanges` (parallel
lists), `sic` and `sicDescription` (`""` when the filer has no classification: the individual and
the fund in the captures). The desk's sector comes from `insiderdesk.sectors.sector_for_sic`.
Other fields exist and are not used (`entityType`, `ownerOrg`, `category`, `fiscalYearEnd`,
`addresses`, `formerNames`, and the flags `insiderTransactionForOwnerExists` /
`insiderTransactionForIssuerExists`).

**`filings.recent`** is a table stored as parallel columns: `accessionNumber`, `filingDate`,
`reportDate`, `acceptanceDateTime`, `act`, `form`, `fileNumber`, `filmNumber`, `items`,
`core_type`, `size`, `isXBRL`, `isInlineXBRL`, `isXBRLNumeric`, `primaryDocument`,
`primaryDocDescription`. The three large filers captured had 1,002 to 1,018 rows there, with
older filings in the files named by `filings.files`, which the client does not read.

| Column | Example | Note |
|---|---|---|
| `form` | `4`, `4/A` | the client keeps these two |
| `filingDate` | `2026-12-10` | the legal filing date |
| `acceptanceDateTime` | `2026-12-10T23:30:25.000Z` | **real UTC** (section 4): 18:30:25 in Washington |
| `reportDate` | `2026-12-08` | period of report; not used by the client |
| `primaryDocument` | `xslF345X06/form4.xml` | the *rendered* view; the raw XML is the last path segment, `form4.xml`, the same name EFTS gives |
| `act`, `fileNumber`, `filmNumber` | `34`, `000-23985`, `261642867` | filled on a Form 4 row when this entity is the *reporting owner*, empty when it is the issuer (section 3.5) |

**Order.** The rows come newest first by filing date and, within a day, by acceptance time: in
the five complete lists there is no exception among 3,184 pairs of adjacent rows, 1,403 of which
share a filing date. Acceptance time alone would not give that order: in 10 of the pairs the
newer row was accepted before the older one, and each time a row is dated another day than it was
accepted on. Six are forms accepted after the 17:30 cut-off and dated the next business day (a
10-Q, two 8-Ks, three 11-Ks); four involve letters and notices SEC issued itself (no-action
letters, a notice of application), dated before or long after their acceptance (section 1.3).
For Forms 3, 4 and 5 the two keys agree, because their filing date is the day of acceptance. SEC
does not document the order, so `recent_form4s` sorts anyway: by filing date, then acceptance
time, newest first. (`test_filing_lists_come_newest_first_by_filing_date_then_acceptance_time`
recomputes these numbers.)

**Errors.** An unknown CIK answers **404** with an XML body (`<Error><Code>NoSuchKey</Code>...`)
although the header says `application/json`. `fetch_issuer` asks with `ok_statuses=(404,)` and
raises `EdgarError` naming the URL, so a missing filer does not count against the host. A document
that describes a different CIK than the one asked for is refused.

**Cadence and size.** SEC describes this API as updated in real time as filings are disseminated
(published, not measured here). A large filer's document is about 160 KB, 26 to 31 KB compressed;
the individual's is 2 KB.

**What the client stores.** The profile is cached in the key-value table under
`sec:issuer:<10-digit cik>`; when the filer has tickers, one `entities` row per ticker is written
with `ticker, cik, name, sic, sic_description, sector, exchange`.

## 3. The three endpoints written from the published format

Nothing in sections 3.1 to 3.3 has been seen on the wire by this project. For 3.2 there are real
files that others downloaded (section 0.3); for 3.1 and 3.3 there is nothing. The parsers are
deliberately tolerant (element order, spacing, missing optional parts), and they fail loudly
instead of returning an empty result when a body is not what they expect, so that a wrong
assumption shows up as an error on the first live run and not as silence.

### 3.1 A. The "latest filings" Atom feed

```
GET https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4&company=&dateb=&owner=only&start=0&count=100&output=atom
```

Client: `current_feed(http, *, start=0, count=100)` and `parse_current_feed(atom)`.

Published format: an Atom document (`<feed xmlns="http://www.w3.org/2005/Atom">`) with one
`<entry>` **per filing and filer**, so a Form 4 with one reporting owner appears twice:

```xml
<entry>
<title>4 - Vance Eleanor R (0001700001) (Reporting)</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/1700001/000099900126000010/0000999001-26-000010-index.htm"/>
<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; 2026-12-10 &lt;b&gt;AccNo:&lt;/b&gt; 0000999001-26-000010 &lt;b&gt;Size:&lt;/b&gt; 5 KB</summary>
<updated>2026-12-10T16:05:00-05:00</updated>
<category scheme="https://www.sec.gov/" label="form type" term="4"/>
<id>urn:tag:sec.gov,2008:accession-number=0000999001-26-000010</id>
</entry>
```

(The example is synthetic, like every name and number in the fixtures for this format.)

How the parser reads it:

| Value | Taken from | Falls back to |
|---|---|---|
| accession | `<id>` | the link, then the summary (pattern `NNNNNNNNNN-NN-NNNNNN`), then the 18-digit folder in the link |
| form | `<category term>` | the title prefix before ` - ` |
| filer CIK and name | the title, `<name> (<cik>) (<role>)` | the CIK in the link's `/data/<cik>/` |
| `accepted_at` | `<updated>`, which carries its own UTC offset | `None`, also for a time written without a zone |
| `filed_date` | `Filed:` in the summary | `None` |
| `index_url` | the first link of the accession that points into its own archive folder (`checked_link`) | built on the first filer when links were given and none passed; `None` when the entry has no link |

Entries of one accession are **merged** into one `FeedEntry` whose `ciks` and `names` list every
filer seen, in feed order. The result keeps the feed's order, which is expected to be newest
first. Only forms `4` and `4/A` are kept: `type=4` is believed to match by prefix. A Form 4 entry
whose accession cannot be found is skipped and logged; if no entry at all can be read the parser
raises, and a feed without entries is an empty list.

Three rules guard against a feed that is not what it should be. They are judgment, not observation:

- **Links are checked, not copied.** `checked_link(link, accession)` accepts only
  `https://www.sec.gov/Archives/edgar/data/<cik>/<accession without dashes>/` and at most one file
  name below it. Another host, plain `http`, another filing's folder, a query, a fragment or a `..`
  segment is refused, and the address is built with `index_url` instead. The link becomes the
  `official_url` of a signal, the one link the desk shows for a filing, so it must lead to the
  filing.
- **A time without a zone is not guessed.** An `<updated>` value without `Z` or an offset leaves
  `accepted_at` empty (the parser logs how many entries of the page did that); the bot then takes
  the time from the submission header (section 4).
- **Digits are ASCII.** Every pattern the client reads numbers with (accessions, CIKs, dates, times,
  SIC codes) matches `0-9` only, so full-width or Arabic-Indic digits never pass for a CIK or a
  date, here or in any other format of this client.

**Cadence and limits.** None of this is verified (section 9). The listing is expected to cover
recent filings only, so it is a way to *follow* EDGAR, not to look back. The client asks for 100
entries, which is at most 50 filings when each is listed once per filer; `start` pages further.

A sizing estimate, from the one day measured: EFTS counts 717 Form 4s for Friday 2026-12-11. If
half of a day like that arrived within a single hour, that would be about 30 filings, so 60
entries or more, per five minutes. At the default `FORM4_POLL_SECONDS` of 300, one page of 100
would then be enough most of the time but not by a wide margin, so a poller should not assume
it: when the oldest filing on a page has not been seen before, ask for the next page
(`start=100`, ...) until one has. EFTS (2.1) is the way to catch up by filing date on what the
feed did not reach back to, after an outage for instance: FORM 4 WATCH does that (6.1). It runs no
daily reconciliation of the days the feed did cover.

### 3.2 B. The complete submission text file

```
GET https://www.sec.gov/Archives/edgar/data/<cik without leading zeros>/<accession without dashes>/<accession>.txt
```

Client: `fetch_submission(http, cik, accession)` and `parse_submission(text)`; the address is
`submission_url(cik, accession)`, and `index_url(cik, accession)` is the page for a human reader
(`...-index.htm`).

One request returns the SGML-style header and every document of the filing. The published layout
serves the same file under the folder of **any** filer of the submission, issuer or owner, which
is why any CIK from a feed entry will do. One real recording shows a filing served under its
reporting owner's folder (section 0.3); this project has not checked it live.

The example is synthetic, like the fixtures. Real headers add tabs after the block names, a
`FILING VALUES` block in each owner block, address and former-name blocks (section 0.3).

```
<SEC-DOCUMENT>0000999001-26-000010.txt : 20261210
<SEC-HEADER>0000999001-26-000010.hdr.sgml : 20261210
<ACCEPTANCE-DATETIME>20261210160500
ACCESSION NUMBER:		0000999001-26-000010
CONFORMED SUBMISSION TYPE:	4
PUBLIC DOCUMENT COUNT:		1
CONFORMED PERIOD OF REPORT:	20261209
FILED AS OF DATE:		20261210
REPORTING-OWNER:
	OWNER DATA:
		COMPANY CONFORMED NAME:			Vance Eleanor R
		CENTRAL INDEX KEY:			0001700001
ISSUER:
	COMPANY DATA:
		COMPANY CONFORMED NAME:			Example Robotics Inc
		CENTRAL INDEX KEY:			0000999001
		STANDARD INDUSTRIAL CLASSIFICATION:	GENERAL INDUSTRIAL MACHINERY & EQUIPMENT [3569]
</SEC-HEADER>
<DOCUMENT>
<TYPE>4
<SEQUENCE>1
<FILENAME>wk-form4_1765400700.xml
<DESCRIPTION>FORM 4
<TEXT>
<XML>
<?xml version="1.0"?>
<ownershipDocument> ... </ownershipDocument>
</XML>
</TEXT>
</DOCUMENT>
```

`parse_submission` returns a `Submission`: `accession`, `form_type`, `filed_date`, `accepted_at`,
`period`, `issuer_cik`, `issuer_name`, `issuer_sic` (the bracketed code of the issuer block),
`owner_ciks`, `xml` and `documents`.

- Header lines are `KEY:` followed by tabs or spaces and a value. Keys are compared without regard
  to case, hyphens and repeated spaces. Fields may come in any order, and so may the `ISSUER` and
  `REPORTING-OWNER` blocks; address, former-name and filing-value blocks are passed over.
- `<ACCEPTANCE-DATETIME>` is read as **Washington wall-clock time** and converted to UTC with
  `timeutil.eastern_to_utc_iso`, daylight saving included. This is the published meaning of the
  field, one real pair of documents agrees with it (section 0.3), and it is the single most
  important thing the live tests check (section 8), because the same instant is available in
  verified UTC from the submissions API.
- `owner_ciks` follows the order of the header's owner blocks. That is not the order of the
  `reportingOwner` elements in the XML: the two differ in both real multi-owner filings at hand
  (section 0.3), so which owner comes first is for the XML to say.
- `issuer_sic` is `None` when the issuer block has no classification line, as in the real header
  of a trust.
- `xml` is the `<XML>` block of the first document whose `<TYPE>` is `4` or `4/A`, handed on as
  text for `form4_xml.parse_form4`. A file with no header, no accession number or no such block
  raises `EdgarError`; a `Submission` never has an empty `xml`.
- A 404 becomes `EdgarError` carrying the URL and `status == 404`. It is requested with
  `ok_statuses=(404,)`, so one missing file is an answer and not a failure of the host. A file
  whose header names another accession than the one asked for is refused.

### 3.3 C. `company_tickers.json`

```
GET https://www.sec.gov/files/company_tickers.json
```

Client: `load_ticker_map(http, store, *, max_age_hours=24)` and `lookup_ticker(http, store, ticker)`.

Published format: one JSON object whose values are
`{"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}`, keyed `"0"`, `"1"`, ...

- `load_ticker_map` writes one `entities` row per ticker (`ticker`, `cik` as 10 digits, `name`)
  and remembers the time under `sec:tickers:loaded_at`. It sends nothing while the stored copy is
  younger than `max_age_hours` and returns 0 then.
- A ticker that now belongs to a different CIK than the stored one has its classification
  cleared, so facts about the previous holder of a reused symbol cannot survive.
- `lookup_ticker` refreshes the file when the stored copy is older than a day, finds share
  classes under any spelling (`BRK.B`, `BRK-B`, `BRK/B`; SEC's own spelling uses the dash, as the
  submissions API showed), and fills a missing SIC code and sector through `issuer_profile`, which
  costs one request to `data.sec.gov` the first time a ticker is asked for. It returns `None` for
  an unknown ticker.
- When the daily refresh fails and the ticker is already stored, the stored row is served and the
  failure is logged; when nothing is stored, the failure propagates. A missing contact is never
  papered over: `ConfigurationError` always propagates.
- A refresh that gets no answer at all (status 0: nothing complete within the HTTP deadline, or no
  connection), a redirect (never followed) or a server error (5xx) is remembered under
  `sec:tickers:unanswered_at`, and for five minutes the file is not asked for again:
  `load_ticker_map` raises `EdgarError` at once. Otherwise a host that trickles would cost one
  whole deadline, and an error page read for five seconds, for every ticker looked up, as the
  stored row hides the failure from the caller. The next load that succeeds clears the record.

### 3.4 What a `FeedEntry` carries, by endpoint

| Field | Atom feed (A) | EFTS (D) | Submissions list (E) |
|---|---|---|---|
| `accession`, `form`, `filed_date` | yes | yes | yes |
| `accepted_at` (UTC) | yes, from `<updated>` when it carries a zone | **no** | yes, verified UTC |
| `ciks`, `names` | every filer seen, feed order | every filer, issuer last (observed) | only the entity whose list it is |
| `index_url` | the feed's link when it passes `checked_link`, built on the first CIK when it does not, `None` without a link | built on the last CIK | built on the list's CIK |
| `xml_name` | no | yes | yes |

No endpoint says which filer is the issuer. `Submission.issuer_cik` does.

### 3.5 Issuer or owner: a list mixes both roles

A filer's list on `data.sec.gov` holds the Form 4s it is party to in either role. The captures
show how the two can be told apart, and why the client does not try. In the 40 newest rows kept
for each filer:

- The individual (profile flags: owner 1, issuer 0): all four Form 4 and 4/A rows carry
  `act: "34"` and `fileNumber: "000-23985"`. That is NVIDIA's registration, the number on
  NVIDIA's own 10-Q and 8-K rows. So an owner-role row is stamped with the issuer's file number.
- The same filing in NVIDIA's list has `act`, `fileNumber` and `filmNumber` empty, as have all 26
  Form 4 and 4/A rows kept for NVIDIA and all 26 kept for Apple.
- Berkshire Hathaway (both flags 1) has 18 Form 4 rows. Eleven are empty in those columns. Seven
  carry `act: "34"` and a file number that is not Berkshire's own `001-14905`: `001-11749` four
  times, `001-14106` twice, `001-34295` once. Those are Form 4s Berkshire filed as a reporting
  owner under three other registrations.

Counted on the complete captures before trimming, the pattern has no exception in 1,480 Form 4
and 4/A rows: none of Apple's 594 or the fund's 31 is stamped (their owner flag is 0), all four
of the individual's are (issuer flag 0), one of NVIDIA's 557 is, and 144 of Berkshire's 294 are,
under 18 file numbers of which none is its own.

SEC does not document this, so the client does not rely on it: a row from `recent_form4s` means
"this entity is a filer of this Form 4", its `ciks` holds only that entity, and the submission
says in which role.

## 4. The clock: `acceptanceDateTime` is real UTC

The submissions API prints acceptance times as `2026-12-11T22:03:48.000Z`. It matters whether
that `Z` is honest, because EDGAR's other outputs print Washington time, and a wrong reading moves
every alert by four or five hours. The question was settled from data: all rows of
`filings.recent` of the five captured filers, 3,189 acceptance stamps for filing dates from
2015-10-19 to 2026-12-11.

Each stamp was read two ways: its digits taken as a Washington wall clock ("as printed"), and the
stamp taken at its word as UTC and converted to Eastern time.

| Filer (request) | Rows | Outside 06:00-22:00 as printed | Outside, read as UTC | Weekend as printed | Weekend, read as UTC | Form 3/4/5 rows | of which Eastern date = filing date |
|---|---|---|---|---|---|---|---|
| Apple Inc. (3) | 1,002 | 665 | 2 | 0 | 0 | 607 | 607 |
| NVIDIA CORP (4) | 1,002 | 331 | 1 | 63 | 0 | 573 | 573 |
| Berkshire Hathaway (12) | 1,018 | 294 | 0 | 33 | 0 | 326 | 326 |
| A fund without ticker (6) | 162 | 20 | 1 | 2 | 0 | 51 | 51 |
| A reporting owner (5) | 5 | 2 | 0 | 0 | 0 | 5 | 5 |
| **Total** | **3,189** | **1,312** | **4** | **98** | **0** | **1,562** | **1,562** |

Read as printed, 41 percent of all filings would have been accepted while EDGAR is closed and 98
on a Saturday or Sunday. Read as UTC, four fall outside operating hours (explained in 1.2) and
none on a weekend, and every Form 3, 4 and 5 lands on its own filing date. The stamp is UTC.

One filing ties the endpoints together: accession `0002152188-26-000012` is a row of NVIDIA's
list and of its reporting owner's list with the same stamp, `2026-12-11T22:03:48.000Z`. Read as
UTC that is 17:03:48 on Friday in Washington, on the date EFTS gives for the filing.

Consequences in the client:

- `recent_form4s` only reformats the stamp (`2026-12-11T22:03:48Z`); it never shifts it.
- The Atom feed's `<updated>` carries an explicit offset and is converted by that offset.
- The submission header's `<ACCEPTANCE-DATETIME>` has no zone. It is converted from Eastern time,
  on the strength of the published format and of one real pair of documents that another project
  recorded (section 0.3): `20220506183057` in the header of `0000320193-22-000061` is
  `2022-05-06T22:30:57.000Z` in the submissions API, exactly as the Eastern reading predicts. One
  pair from 2022 is not a live check; if the reading were wrong, `accepted_at` from a submission
  would be off by four or five hours, and the live test
  `test_live_submission_header_time_equals_the_utc_time_of_the_submissions_api` would fail.

## 5. Errors the client raises

| Situation | What the caller sees |
|---|---|
| No `SEC_USER_AGENT` | `ConfigurationError` from `Http`, before any request |
| `403` or `429` (neither is retried) | `HostBlocked` from `Http` at once; all `sec.gov` hosts pause for 11 minutes, or for as long as a `429`'s `Retry-After` asks, at most an hour |
| Network failure, `5xx` after retries | `HTTPError` from `Http` |
| Unknown filing (404), unknown CIK (404) | `EdgarError` with `.url` and `.status == 404`; the host is not penalised |
| A body that is not what the endpoint should return (an HTML notice instead of a feed, EFTS's error object, a submission without header or XML, a document about another CIK or accession) | `EdgarError` with `.url` |
| A value that cannot name anything (a CIK that is not a number, a malformed accession, an EFTS offset outside the window, a reversed date range) | `EdgarError`, without a request |
| A redirect (`3xx`) from any endpoint | `EdgarError` with `.status` set to the `3xx` and `.url` the address asked for; the `Location` is never requested |
| One unreadable record among readable ones | skipped, with a warning on the `insiderdesk.sources.edgar` logger |
| A list in which no record can be read | `EdgarError`: the format has probably changed |

`EdgarError` is a `RuntimeError`, not an `HTTPError`; `HostBlocked` is an `HTTPError`.

**Redirects are not followed.** `Http` follows redirects unless told otherwise, and every request
to a `sec.gov` host carries the operator's contact in its `User-Agent`. A `Location` header could
send that contact to any host, so every request of this client is made with
`follow_redirects=False`. None of the five endpoints is expected to redirect; one that does is
reported, not obeyed.

**Server text is cleaned of the contact.** A server may echo the `User-Agent` back in an error
body. `redact_contact(text, contact)` replaces the declared contact, its name part and their
URL-encoded spellings with `[contact]` (without regard to case; pieces shorter than four characters
are left alone), and any other e-mail address, also one written with `%40`, with `[address]`. The
client applies it to EFTS's echoed error message, which it cuts to 300 characters. `HTTPError`'s
own message comes from `Http`, which cleans it only of remembered secrets, so FORM 4 WATCH rebuilds
the text from `.status`, `.url` and `.body` and cleans it before using it (6.1).

## 6. Suggested use by FORM 4 WATCH

The client offers the pieces; the schedule belongs to the bot. A workable arrangement, with the
request cost of each step:

| Step | Call | Requests | When |
|---|---|---|---|
| Follow new filings | `current_feed(http)` | 1, more when a page is not enough (3.1) | every `FORM4_POLL_SECONDS` while `timeutil.edgar_is_open()`, and once more after closing (1.2) |
| Read a new filing | `fetch_submission(http, entry.ciks[0], entry.accession)` | 1 per filing | once per accession |
| Classify the issuer | `issuer_profile(http, store, submission.issuer_cik)` | 1 per issuer per 30 days | when the header has no SIC code, or for the ticker and exchange |
| Reconcile a day | `search_form4(http, day, day, offset=...)` | 1 per 100 filings (8 for the 717 of 2026-12-11) | after an outage (FORM 4 WATCH does, 6.1) or after closing (it does not); fetch the submissions not yet seen |
| An issuer's history | `fetch_issuer` then `recent_form4s(payload, since)` | 1 | cluster evidence; mind section 3.5 |
| Ticker to CIK | `lookup_ticker(http, store, ticker)` | 1 per day for the file, 1 per new ticker | for the other bots |

An entry from EFTS or from a submissions list is identified by its accession exactly like one
from the feed, so the three can be de-duplicated against each other. Only the feed and the
submissions list give the acceptance time; a filing first seen through EFTS gets it from its
submission header.

### 6.1 What FORM 4 WATCH does with it

The bot is `src/insiderdesk/bots/form4.py`; its module docstring gives the full account. The
decisions that rest on this client's behaviour:

- **Reading order.** Filings never tried (listed now, or waiting from an earlier pass) come before
  the ERROR placeholders that are read again, and of those, the ones the host failed least often go
  first. Each group is ordered newest first, with originals before amendments, and the order is
  fixed before the limit of 400 filings a pass cuts. So an amendment never takes its original's
  place in a full pass, and placeholders that keep failing never hold back the other filings.
- **Parsing and judging** run in a worker thread, so a filing that takes long to read does not
  hold up the other bots.
- **Failures of the host.** A network failure, a `5xx` that outlasts the retries or a refused
  redirect is the host's failure, not the filing's. It does not use up one of the filing's five
  attempts, and three in a row end the reading for the pass. A filing accepted more than 7 days ago
  that has failed this way 10 times is stored as unreadable (`f4_unreadable`): by then it could
  only be history.
- **History placeholders.** The placeholder of a filing that is history (accepted before the alert
  age limit) or context is stored with `is_backfill`. So is a live placeholder that ages past the
  limit while it keeps failing. Either way it stays out of the funnel's errors.
- **Issuers without a trading symbol.** When a filing gives no `issuerTradingSymbol` and has a
  purchase row, the bot asks `issuer_profile` (cached for 30 days) for the tickers EDGAR lists for
  the issuer and gives them to the rules. A single ticker becomes the subject. No ticker means no
  market to buy on: the purchase is killed as `f4_not_open_market`, unless the footnotes say it was
  bought in the open market, in which case it is kept and flagged. A 404 counts as no ticker; any
  other failure leaves the filing to be read again.
- **Amendments, both ways.** A 4/A is checked against the issuer's stored purchases, and an original
  against the purchases of the issuer's stored 4/As. Both checks run under the CIK of every
  reporting owner of the stored filing, since one joint filer may amend alone. A repeat is
  `f4_amendment_duplicate` and makes no second signal. A 4/A names its original in
  `details.amends` when exactly one stored Form 4 of the issuer, filed by one of its owners, has
  the filing date the 4/A gives in `dateOfOriginalSubmission`. That date is the Eastern date of
  acceptance (section 1.3). In every other case `amends` stays empty. A 4/A whose original date is
  older than the alert age limit, with a day's slack, is history.
- **News or context in an issuer's list.** After a genuine purchase the bot reads the issuer's list
  (E), once per pass. A filing in it accepted within the alert age limit is news: it is read like a
  listed filing, counted in the funnel, able to alert, and left waiting when the pass ends first.
  Older filings are context (`is_backfill`), at most 60 per issuer and pass, news first.
- **Context is finished later.** An issuer stays due under `form4:context` for
  `FORM4_CLUSTER_DAYS` when its list failed or its filings were not all read (the limit, a refusal,
  three failures of the host). Later passes load it again. A 404 for the issuer ends this.
- **Catching up.** When the feed is down, EFTS lists today's filings and those of the business day
  before. The time of the last listing that worked is kept with the way that worked
  (`form4:discovery`). The filing days a listing leaves out since then are kept under
  `form4:catchup`: when the feed ends short of a page of filings on file (at its 20-page limit, at
  a page it cannot read, or at its own end) and its oldest filing came after that time, and when
  the search starts after it or cannot finish. EFTS lists those days one at a time, newest first, at
  most 20 pages a pass and only while fewer than 400 listed filings wait to be read. Weekends and
  federal holidays cost no request. Days older than `FORM4_CLUSTER_DAYS` plus five are not listed:
  they can join no new cluster. The run note says what was caught up, what was not listed and what
  is left, and `insiderdesk doctor` names the days left. A day is listed once, so a filing that EFTS
  indexes only after its day was listed is still missed (2.1, cadence).
- **Links.** The bot stores a listing's link only when it passes `checked_link`, and the built index
  address otherwise. This also covers listings remembered by an earlier version of the bot.
- **The contact.** Every error text is cleaned with `redact_contact` before it is stored, logged,
  put in the run note or raised. `HostBlocked` is raised again with a cleaned body and no chained
  exception.

## 7. Fixtures

`tests/fixtures/sec/edgar/MANIFEST.md` lists every file with its request, size and hash. Real
captures exist for EFTS and the submissions API; some are trimmed, and the manifest says how. The
feed, the submission text file and the ticker file are represented by files named
`*_synthetic.*`, written by hand from the formats above.

`tests/test_edgar.py` also keeps, inline, minimal copies of three of the real files of section
0.3, cut down line by line with their tabs and spacing: a header with five owners in an order of
its own and no classification line, the recorded header and submissions row that tie the clocks
together, and a file in the dissemination format, which is refused. The originals stay in
`tests/fixtures/sec/real/`, which is not part of this client's fixtures.

## 8. Live tests

Six tests in `tests/test_edgar.py` are marked `live`. They talk to the real endpoints and are
skipped unless `Settings.load().sec_contact_declared` is true. To run them:

```
export SEC_USER_AGENT="Example Desk ops@example.org"    # your own organisation and contact address
.venv/bin/python -m pytest -m live tests/test_edgar.py -v
```

(`-m live` replaces the default `-m 'not live'` of the project's pytest configuration. The
variable can also come from the `.env` file the tool reads.) They send about fifteen requests at
the client's normal pace and take a few seconds.

| Test | What it settles |
|---|---|
| `test_live_latest_filings_feed` | A: the feed parses; entries carry accession, form, filers, acceptance time, filing date and index link; newest first |
| `test_live_feed_entry_is_served_under_every_filer_with_the_same_clock` | A and B: the text file exists under each filer's folder and is the same file; its header names exactly the feed's filers; header stamp read as Eastern time equals the feed's time |
| `test_live_submission_header_time_equals_the_utc_time_of_the_submissions_api` | B against E: the header stamp read as Eastern time equals the verified UTC stamp; header SIC and file name agree with the API |
| `test_live_missing_submission_answers_404_and_the_host_stays_usable` | B: a missing file is a 404 |
| `test_live_efts_pages_through_a_business_day` | D again, against drift: page size, paging, hit content |
| `test_live_ticker_file_and_lookup` | C: the file loads; `AAPL`, `NVDA`, `BRK.B`, `BRK-A` resolve to the CIKs and SIC codes verified on `data.sec.gov` |

On 2026-12-13 the six tests were dry-run offline, with a scratch harness outside the repository
that refused every socket connection and answered through respx: EFTS and `data.sec.gov` with the
raw recon captures, `www.sec.gov` with the synthetic feed (without its last entry, which has no
link), the synthetic submission files, one generated from them for Apple's newest Form 4 in the
capture, and a generated ticker file of 5,204 rows (the four real rows of the synthetic file and
5,200 made-up ones). All six passed, with 15 requests in about 2.4 seconds. Served again with the
header stamps printed as UTC, exactly the two clock tests failed. That shows the tests can pass
and can catch a wrong clock; it says nothing about the real site, where they have **not** run.

If one fails, the parser for that format is wrong about something: capture the body that broke
it (section 7 says where it goes), fix the parser against it, and update this document.

## 9. Still unverified

Everything on `www.sec.gov`:

1. The Atom feed: its exact elements; whether a filing is listed once per filer; whether
   `type=4&owner=only` returns only forms 4 and 4/A; its order; how far back it reaches; the
   largest `count`; how quickly a filing appears in it.
2. The submission text file, live. Real files from public mirrors show the header layout and
   agree with the parser (section 0.3), but the newest of them dates from November 2026 and none
   was fetched by this project. That `<ACCEPTANCE-DATETIME>` is Eastern wall-clock time rests on
   the published format and one real pair of documents from 2022; that the file is served under
   every filer's folder, on the published layout and one real recording. How a missing file
   answers is unknown: a 404 is what the client expects; an HTML page with status 200 would raise
   `EdgarError` ("not a complete submission text file"); a redirect is not followed and raises
   `EdgarError` with its status (section 5), which the bot counts as a failure of the host; a 403
   would be taken by `Http` for a refusal and pause every `sec.gov` host for 11 minutes.
3. `company_tickers.json`: its shape, the spelling of share-class tickers, its size and how often
   SEC regenerates it.
4. Whether `www.sec.gov` sends cache validators to this client (the client sends no conditional
   request; another project's recording shows `ETag` and `Last-Modified` on an archive file), and
   how it answers a client over the rate limit.
5. The texts of the fair-access policy, of the operating hours and of the filing-date and
   deadline rules were stated from the published versions and not re-read.

And beyond that host:

6. How soon after acceptance EFTS and the submissions API show a filing. The recon ran with
   EDGAR closed.
7. The element set of ownership schema `X0609`, the version current filings declare according to
   the EFTS hits. No real `X0609` document was fetched by this project, but twelve from public
   mirrors are at hand (section 0.3): every element path of the synthetic submissions occurs in
   them and no pair of sibling elements is reversed. Unseen is only the order, in the synthetic
   amendment, of `dateOfOriginalSubmission` relative to `notSubjectToSection16` and the
   non-derivative table, because the one real `X0609` amendment has neither.
8. Whether the `act` / file-number pattern of section 3.5 and the "issuer last" order of EFTS
   hits are rules or habits.
9. How `efts.sec.gov` and `data.sec.gov` treat an undeclared client at a higher rate than the
   recon's, and whether they would have answered a declared one differently.
