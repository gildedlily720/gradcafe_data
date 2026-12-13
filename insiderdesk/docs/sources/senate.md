# Senate eFD: Periodic Transaction Reports (source key `senate`)

Host: `https://efdsearch.senate.gov` (U.S. Senate electronic financial disclosure search).
Live recon: 2026-12-13, 04:08 to 04:15 UTC, 19 requests, all recorded in
`tests/fixtures/senate/exchanges.json`. Fixtures: `tests/fixtures/senate/` (see `MANIFEST.md`).

## 0. Status: recon is INCOMPLETE. Do not write the search or PTR parser from this file yet

| Area | State |
|---|---|
| Agreement page, its exact text, the form | **Verified live** (sections 2, 3.1) |
| CSRF rules of the site | **Verified live** on the data endpoint (section 3.3) |
| What a client that has not accepted the agreement gets back | **Verified live** (section 4); that a lapsed session answers the same way is assumed, not observed |
| Edge infrastructure, bot-defence signals, robots.txt, compression, caching headers | **Verified live** (sections 1, 7) |
| Submitting the agreement form, the session it creates, session lifetime | **Not executed** (section 3.2) |
| Search form page, search JSON contract, codes, paging, ordering | **Not observed** (section 5) |
| Electronic PTR pages, paper filing pages | **Not observed** beyond route existence (section 6) |
| Volume, electronic vs paper share, filing lag, filer identity | **Not measured** (section 9) |

Why: the single request that submits the agreement form was refused by the permission system of
the agent session that ran this recon. That system requires the owner's own approval for
accepting the agreement on their behalf, and an approval relayed by the workflow did not count.
The refusal was not retried or worked around. No mirror or third-party copy of the data was
used. Everything behind the agreement is therefore still unknown as of 2026-12-13.

To finish: the owner approves that one action directly, then section 11 (runbook) is run. Until
then, sections 5, 6, 8 and Appendix A hold hypotheses only, each marked as such.

### 0.1 Endpoints at a glance

All under `https://efdsearch.senate.gov`. Trailing slashes are part of the paths.

| Endpoint | Method | What was established | Details |
|---|---|---|---|
| `/search/home/` | GET | **verified**: 200, agreement page, sets `csrftoken` | sections 2, 3.1 |
| `/search/home/` | POST | **not executed**: agreement submission (`prohibition_agreement`, `csrfmiddlewaretoken`) | section 3.2 |
| `/search/` | GET | gate **verified** (302 to `/search/home/`); page content not observed | sections 4, 5 |
| `/search/report/data/` | POST | gate and CSRF rules **verified**; parameters and JSON not observed | sections 3.3, 4, 5 |
| `/search/view/ptr/<id>/` | GET | route and gate **verified**; page content not observed | sections 4, 6 |
| `/search/view/paper/<id>/` | GET | route and gate **verified**; page content not observed | sections 4, 6 |
| `/robots.txt` | GET | **verified**: 404, no robots.txt | section 1 |
| `/static/css/main.css` | GET | **verified**: 200 without any session, cacheable | section 1 |

## 1. Host and infrastructure (verified)

| Fact | Evidence |
|---|---|
| Origin application answers with `Server: gunicorn`; the CSRF failure page is the stock Django one | every response; `data_403_csrf_failed.html` |
| Fronted by Akamai: `X-Akamai-Transformed: 0 - 0 -` on the 200 HTML home page, cookies `bm_s` and `bm_so`, a sensor script injected before `</body>` | `home_agreement.html`, `exchanges.json` |
| Every response carries `X-Request-ID: 0.<8 hex>.<unix seconds>.<8 hex>` (example `0.c751c317.1797134916.cbb15350`). Log it; it is the reference to quote if access is ever refused | all 19 exchanges |
| On all 19 responses: `Strict-Transport-Security: max-age=31536000`, `x-content-type-options: nosniff`, `referrer-policy: same-origin`. On all 18 dynamic ones also `x-frame-options: DENY` (absent on the static file) | all exchanges |
| `robots.txt` does not exist: `GET /robots.txt` returns 404 with the site's HTML 404 page. HTML pages carry `<meta name="robots" content="noindex">` | `not_found_404.html` |
| Compression: with `Accept-Encoding: gzip, deflate, br` the home page came back `Content-Encoding: gzip`, `Vary: Accept-Encoding`. Without the header: identity, with `Content-Length` | exchanges 11 and 2 |
| Dynamic responses (200 home, 302, 403, 404) carry **no** `Cache-Control`, `ETag`, `Last-Modified` or `Expires`. There is nothing to send a conditional request against | all dynamic exchanges |
| Static files do have validators: `/static/css/main.css` returned `ETag: "6afb6184-61d7f"`, `Last-Modified: Mon, 16 Nov 2026 15:03:16 GMT`, `Cache-Control: max-age=60, public, private`. A conditional request against it was not tried | exchange 19 |
| The base page template loads DataTables 1.10.15 from `cdn.datatables.net` and jQuery 3.7.1 | `home_agreement.html` lines 27 to 32 |
| Response time from the recon machine: 0.10 to 0.66 s per request | request log |
| `/` redirects (302) to `/search/home/` and sets a `messages` cookie, like `/search/` | exchange 14 |

HTTP timestamps are RFC 7231 GMT strings. No timestamp belonging to a filing was observed.

## 2. The access agreement (verified, verbatim)

`GET /search/home/` returns the page titled `eFD: Home`. Its right-hand card, headed
**Get Access**, holds the agreement. The words below are exact (fixture `home_agreement.html`,
lines 207 to 252; golden `expected/home_agreement.json`). The numbers in front of the list items
are not text in the page: they come from the HTML ordered lists (`<ol class="card__list">` with a
nested `<ol>`), so a browser draws them. Item 2 refers to "paragraph (1)", so keep the outer
items numbered 1 and 2 when showing this to the user.

```text
Get Access

You must agree to the following to be able to search reports.

Title 1 of the Ethics in Government Act of 1978, as amended, 5 U.S.C. app. § 105(c), states that:

1. It shall be unlawful for any person to obtain or use a report:
   1. for any unlawful purpose;
   2. for any commercial purpose, other than by news and communications media for dissemination to the general public;
   3. for determining or establishing the credit rating of any individual; or
   4. for use, directly or indirectly, in the solicitation of money for any political, charitable, or other purpose.
2. The Attorney General may bring a civil action against any person who obtains or uses a report for any purpose prohibited in paragraph (1) of this subsection. The court in which such action is brought may assess against such person a penalty in any amount not to exceed $10,000. Such remedy shall be in addition to any other remedy available under statutory or common law.

[checkbox] I understand the prohibitions on obtaining and use of financial disclosure reports.
```

The only non-ASCII character is the section sign (U+00A7) in the citation. The page is UTF-8.

The left-hand column of the same page states the coverage of the site, also verbatim:

> This site includes financial disclosure reports for Senators, former Senators and Senate
> candidates filed from 2012 to present. Senator reports are available for six years from the
> date a Senator ceases to be a Member of Congress. Candidate reports are available for one year
> after the individual is no longer a candidate.

### 2.1 Extracting the text

- Card: the `div.card-body` that contains `form#agreement_form`.
- Lead: first `<p>` of the card (text inside `<em>`). Citation: second `<p>`.
- Items: direct `<li>` children of `ol.card__list`; sub-items: the `<li>` of the nested `<ol>`.
  The first item's own text is the text node before its nested list.
- Checkbox label: text of the `<label>` inside the form.
- Collapse runs of whitespace to one space and trim. The source wraps item 2 over four lines.

### 2.2 Canonical text and its hash

Join these nine normalized strings with one `\n`: lead, citation, item 1, its four sub-items,
item 2, checkbox label. Encode as UTF-8 and take SHA-256.

Value on 2026-12-13: `a28497d13861e886c61c800339d2956bc3cdcab9e3610e973f0c74952ba5a9d8`
(1000 characters, 1001 bytes). The same value was computed from both home page fixtures.

### 2.3 What insiderdesk must do with it

1. The source stays off until the user opts in. No request that submits the form may be sent
   before that.
2. At opt-in, fetch `GET /search/home/` and show the user the agreement text taken from that live
   response, laid out as above. Do not show a copy stored in the code.
3. Record the opt-in: timestamp and the canonical hash of the text that was shown.
4. Before every later submission of the form (each new handshake), extract the text again and
   compare hashes. If the hash differs from the recorded one, do not submit: switch the source
   off and ask the user again with the new text.
5. The agreement restates legal limits on how the reports may be obtained and used. Whether a
   given use of insiderdesk's output fits within them is the owner's decision at opt-in. This
   recon did not assess it.

## 3. Handshake

### 3.1 Step 1: load the agreement page (verified)

```http
GET /search/home/ HTTP/1.1
Host: efdsearch.senate.gov
User-Agent: insiderdesk-dev/0.1 (public filings research tool)
Accept: */*
```

Response: `200`, `Content-Type: text/html; charset=utf-8`, 12028 bytes uncompressed, no
redirect. The form (fixture lines 245 to 252):

```html
<form action="" method="POST" id="agreement_form">
  <input type="checkbox" id="agree_statement" value="1" name="prohibition_agreement" />
  <input type="hidden" name="csrfmiddlewaretoken" value="(64 characters, A-Z a-z 0-9)">
</form>
```

- `action=""`, so the form posts back to `https://efdsearch.senate.gov/search/home/`.
- There is no submit button. Page script submits the form when the box is ticked.
- It is the only form on the page.
- The token value is different on every fetch. The rest of the page is stable except for the
  `?v=` value of the injected script (two cookieless fetches differed in exactly those two
  places).

Cookies set by this response:

| Cookie | Value shape | Attributes as sent | Meaning |
|---|---|---|---|
| `csrftoken` | 32 characters, alphanumeric | `expires=<now + 364 days>; Max-Age=31449600; Path=/; SameSite=Lax; Secure` | CSRF secret. The 64-character form token is a masked form of it and is not equal to it. |
| `33a5c6d97f299a223cb6fc3925909ef7` | 32 hex characters | `path=/; HttpOnly; Secure; SameSite=None` (session cookie) | Load-balancer affinity. The name was the same in all 19 exchanges; the value was the same in the two exchanges where it was compared. |
| `bm_s` | long opaque string | `Domain=.senate.gov; Path=/; Max-Age=2678400; Secure; HttpOnly` | Akamai bot manager. Re-set on most responses. |
| `bm_so` | long opaque string | `Domain=.senate.gov; Path=/; Max-Age=86400; Secure` | Akamai bot manager. Set when the client sent no `bm_*` cookies (not on every such response). |

### 3.2 Step 2: submit the agreement (NOT EXECUTED: every line below is a hypothesis)

Derived from the form in 3.1 and from the CSRF rules in 3.3, the submission should be:

```http
POST /search/home/ HTTP/1.1
Host: efdsearch.senate.gov
User-Agent: insiderdesk-dev/0.1 (public filings research tool)
Referer: https://efdsearch.senate.gov/search/home/
Content-Type: application/x-www-form-urlencoded
Cookie: csrftoken=<from step 1>; 33a5c6d97f299a223cb6fc3925909ef7=<from step 1>; bm_s=...; bm_so=...

prohibition_agreement=1&csrfmiddlewaretoken=<64-character value from the form>
```

Unknown until it is run: the status code and redirect target of the answer, the name and
attributes of the session cookie it sets, whether `prohibition_agreement` must be exactly `1`,
what an invalid submission returns, and how long the resulting session lasts (idle and absolute).

How to tell that it worked, using only verified facts: afterwards `GET /search/` must stop
answering `302` with `Location: /search/home/`, and `POST /search/report/data/` must stop
answering the 53-byte 403 of section 4.

### 3.3 CSRF rules (verified on `POST /search/report/data/`, agreement not accepted)

The two failure bodies differ, which makes the CSRF layer testable without a session: the stock
CSRF page means the CSRF check failed; the 53-byte agreement message means it passed and the
request reached the application.

| Exchange | Cookies sent | Headers sent | Token sent | Outcome |
|---|---|---|---|---|
| 9 | none | no `Referer`, no `Origin` | none | **CSRF failed**: 403, stock page, whose stated reason is: this HTTPS site requires a “Referer header” to be sent by your web browser, but none was sent |
| 7 | `csrftoken` | `Referer: https://efdsearch.senate.gov/search/`, `X-Requested-With: XMLHttpRequest` | header `X-CSRFToken` = the `csrftoken` cookie value (32 chars) | CSRF passed |
| 12 | `csrftoken` | `Referer: https://efdsearch.senate.gov/search/` only | form field `csrfmiddlewaretoken` = the 64-char value from the home page form | CSRF passed |
| 13 | `csrftoken` | `Origin: https://efdsearch.senate.gov` only (no `Referer`) | header `X-CSRFToken` = cookie value | CSRF passed |

Conclusions for the client:

- A same-site `Referer` **or** `Origin` header is mandatory on every POST.
- The token may travel either as the `X-CSRFToken` header (cookie value) or as the
  `csrfmiddlewaretoken` form field (masked value from the page). One is enough.
- `X-Requested-With` is not needed for the CSRF check.
- Not tested: a POST with `Referer` and cookie but no token; the 32-character cookie value sent
  as the form field; a `Referer` pointing at another path of the host; whether the same rules
  hold for `POST /search/home/` (expected, since the failure page is the framework-wide one).

Recommended for production, using only combinations that were actually accepted: for the data
endpoint, `Referer` plus the `X-CSRFToken` header carrying the `csrftoken` cookie value (exchange
7); for the agreement form, `Referer` plus the `csrfmiddlewaretoken` field from the page
(the pattern of exchange 12). Header and field together in one request were not tested.

## 4. Detecting "agreement not accepted" (verified)

All of these were sent without an accepted agreement.

| Request | Status | Headers of note | Body | Exchange |
|---|---|---|---|---|
| `GET /search/` (no cookies, or `csrftoken` only) | 302 | `Location: /search/home/`; sets `messages` | empty | 3, 8, 10 |
| `GET /` | 302 | same | empty | 14 |
| `GET /search/view/ptr/00000000-0000-0000-0000-000000000000/` | 302 | same | empty | 4 |
| `GET /search/view/paper/00000000-0000-0000-0000-000000000000/` | 302 | same | empty | 5 |
| `GET /search/view/ptr/not-a-uuid/` | 302 | same | empty | 17 |
| `POST /search/report/data/`, CSRF satisfied | **403** | `Content-Type: text/html; charset=utf-8`, `Content-Length: 53`, `Connection: close` | `Prohibition agreement required to search report data.` (no trailing newline) | 7, 12, 13 |
| `GET /search/report/data/` (no cookies) | **403** | same content type and length | same 53 bytes | 15 |
| `POST /search/report/data/`, no `Referer`/token | 403 | `Content-Length: 1852`, `Connection: close` | stock page, `<title>403 Forbidden</title>`, text `CSRF verification failed. Request aborted.` | 9 |
| `GET /search/view/bogus/00000000-0000-0000-0000-000000000000/` | 404 | | `eFD: Page Not Found` page | 16 |
| `GET /search/nonexistent-path/` | 404 | | same page | 18 |

The redirect carries a one-shot notice. The `messages` cookie (`HttpOnly; Path=/;
SameSite=Strict; Secure`, 190 characters, signed) of exchange 10 was decoded locally and reads
`[["__json_message",0,40,"You must agree to the prohibitions on obtaining and use of financial disclosure reports.",""]]`.
The next `GET /search/home/` that sends it renders
`<div class="alert alert-error" id="errorMessage" ...>` with that sentence and deletes the cookie
(`Max-Age=0`). Fixture: `home_agreement_gate_notice.html`, lines 172 to 173.

Whether an **expired** session produces exactly the same answers as a never-agreed client was
not observed (no session was ever created). It is the expected behaviour; confirm in the runbook.

### 4.1 Decision table for the client

Never follow redirects automatically on this host (`allow_redirects=False`). With automatic
redirects, a lapsed session turns every report page into a `200` agreement page, which a parser
would read as "a report with no transactions".

| Observation | Meaning | Action |
|---|---|---|
| 302 with `Location: /search/home/` | agreement not in effect | redo the handshake (rules of 2.3), then retry once |
| 200 HTML whose `<title>` is `eFD: Home` or which contains `form#agreement_form`, when another page was requested | same (a redirect was followed) | same |
| 403 with body exactly `Prohibition agreement required to search report data.` | same, on the data endpoint | same |
| 403 with `CSRF verification failed` in the body | client bug or lost `csrftoken` cookie | reload `/search/home/` for a fresh cookie and token, retry once, then stop and report |
| 404 with title `eFD: Page Not Found` | unknown route (and, presumably, unknown report id: not verified) | do not retry |
| any other 403, any 429, any challenge page | refused by the edge | stop polling this source, log `X-Request-ID`, tell the user. No retries in a loop, no change of identity |
| 200 from the data endpoint that is not JSON | unknown | treat as a failure, do not parse |

Note that two of the 403 bodies are ordinary application answers, not refusals. Tell them apart by
body before applying any "back off on 403" rule.

## 5. Search endpoint (route and gate verified; contract NOT observed)

Verified: `https://efdsearch.senate.gov/search/report/data/` exists, takes POST, is subject to the
CSRF rules of 3.3, and refuses with the 53-byte 403 until the agreement is in effect. A `GET`
gets the same 403.

Sent but **not validated** (the gate answered before the application looked at them): the form
fields `start`, `length`, `report_types`, `filer_types`, `submitted_start_date`,
`submitted_end_date`, `candidate_state`, `senator_state`, `office_id`, `first_name`, `last_name`.
Their names, value formats and the response shape remain hypotheses (Appendix A).

Not established: the code for PTR and for the other report types, filer type codes, date format
and time zone of the date filter, inclusive or exclusive bounds, maximum `length`, ordering
parameters and default order, stability of the order among rows with the same date, the JSON
shape, how first name, last name, office and title appear, how the link HTML tells electronic
from paper, how amendments appear, the meaning and format of the date column, error shapes for
bad parameters.

## 6. Report pages (routes verified; content NOT observed)

Verified by the gate's behaviour:

- `/search/view/ptr/<id>/` and `/search/view/paper/<id>/` are real routes: both redirect an
  un-agreed client to the agreement page, while the made-up `/search/view/bogus/<id>/` is a 404.
- The route accepts an id that is not a UUID (`/search/view/ptr/not-a-uuid/` also redirects
  instead of returning 404), so id syntax is not enforced by routing before the gate.

Not established: page structure, header fields, the transaction table and its value sets, how a
missing report id answers once agreed, paper page structure and where the page images live,
caching headers and conditional requests on report pages. No report id was ever obtained, so no
report page was requested.

## 7. Bot defences, rate limits, manners

Verified:

- Akamai bot management is present: cookies `bm_s` and `bm_so`, and on the 200 HTML page a
  deferred `<script>` injected just before `</body>` whose `src` is
  `/Xt2zhCNdY4wM9si-UQ/rhLuQr3f/TVwBGXI5AQ/Tj/BgSilhMBZ6AQ?v=<uuid>` (same path in all three home
  fetches, different `v`). A plain HTTP client never runs that script. Do not fetch or execute it.
- With the honest User-Agent above, no cookies carried between most requests, and no JavaScript,
  all 19 requests were answered by the application: 4 x 200, 7 x 302, 3 x 404, and 5 x 403 that
  were all application answers (section 4). No challenge page, no CAPTCHA, no 429, no
  `Retry-After`, no edge refusal.
- Pace used: at least 1.6 s between requests, 19 requests in 7 minutes. That is far too small a
  sample to state a rate limit. None was hit.
- No robots.txt (404).

Not established: behaviour over hours or days of polling, any limit on search requests, whether
the edge treats an agreed session differently, whether returning the `bm_*` cookies matters.

Manners for production (recommendation):

- Keep the same honest User-Agent. One connection, one request at a time, at least 2 s apart.
- Keep cookies in a jar used for this host only. `bm_*` cookies are scoped to `.senate.gov`; a
  jar shared with other Senate hosts would leak them across sources.
- Send `Accept-Encoding: gzip`.
- If the edge ever refuses (section 4.1, last rows), stop. Never disguise the client.

## 8. Polling strategy (PROVISIONAL: depends on section 5 facts that are not yet observed)

The parts built on verified behaviour:

1. Persist the cookie jar between runs. Start each poll with the data request itself, not with a
   handshake. Use the answers of section 4.1 to learn that the agreement lapsed, and only then
   redo the handshake, at most once per poll.
2. Never auto-follow redirects. Never parse a response before checking status and content type.
3. Back off exponentially on any failure that is not one of the two known application 403s.
   After three consecutive failures, pause the source until the next day or a user action.

The parts that are hypotheses:

4. One request per poll: PTR filter, a `submitted_start_date` a few days before the newest
   filing already stored, first page, largest page size the endpoint allows. Deduplicate on the
   report id found in each row's link, never on position or date, so the result does not depend
   on the sort order being stable.
5. If a poll returns a full page, keep paging until a page is not full.
6. Fetch each new electronic report page once and store it. Treat an amendment as a new report.
7. Cadence: every 10 minutes on weekdays between 08:00 and 20:00 Washington time, hourly
   otherwise. Each poll is one small request, so this stays far below the pace of section 7.
   Tighten only after the lag figures of section 9 exist.

## 9. Volume, lag, filer identity (NOT MEASURED)

None of the following could be measured without search results: number of PTRs filed in the
last 12 months, electronic versus paper share, distribution of filing lag in days, what
identifies a filer, how former senators and candidates appear, name quirks.

The only related fact observed is the site's own coverage statement quoted in section 2:
reports of Senators, former Senators and candidates, filed from 2012; a senator's reports stay
six years after leaving Congress; a candidate's one year after the candidacy ends. Consequence
for roster matching (inference, not observation): rows for people who are not current senators
must be expected, and reports can disappear from the site over time.

## 10. Edge cases found, with fixtures

| Case | Where to see it |
|---|---|
| First visit: agreement page, token, cookies | `home_agreement.html`; exchange 2 |
| Gate bounce and its one-shot notice | `home_agreement_gate_notice.html`; exchanges 10, 11 |
| Data endpoint without agreement: 403 with a 53-byte plain sentence served as `text/html`, not JSON | `data_403_agreement_required.txt`; exchanges 7, 12, 13, 15 |
| CSRF failure: 403 stock page | `data_403_csrf_failed.html`; exchange 9 |
| Two different 403 bodies that are not edge refusals | the two files above |
| POSTs answered 403 close the connection (`Connection: close`); the client must reconnect | exchanges 7, 9, 12, 13 |
| 404 page is HTML with status 404; same bytes for any unknown path | `not_found_404.html`; exchanges 1, 16, 18 |
| Report routes redirect to the agreement page even for ids that cannot exist | exchanges 4, 5, 17 |
| Home page bytes differ on every fetch (token, injected script query) | manifest notes |
| gzip only when asked for | exchange 11 versus 2 |
| No `bm_*` cookie issued on some cookieless requests, both issued on others | none on exchanges 1, 5, 15, 16, 18, 19; both on 2, 3, 4, 6, 9, 10, 14, 17 |

## 11. Runbook to finish this recon (needs the owner's direct approval of step 1)

Keep the manners of section 7. Save raw responses under `tests/fixtures/senate/` and extend
`MANIFEST.md`.

1. Submit the form as in 3.2 with redirects off. Record status, `Location`, every `Set-Cookie`
   (name, attributes, lifetime). Then, with fresh visits: omit the checkbox field; send
   `prohibition_agreement=0`; record the answers.
2. `GET /search/` with the session. Save it. Read the report type and filer type inputs (values
   and labels), the state lists, the date inputs, and the inline script that configures the
   table (request URL, columns, default order, page sizes).
3. Search contract: a baseline PTR query for the last 30 days; then vary one thing at a time:
   `length` (10, 100, then larger until refused or capped), `start`, ordering parameters, date
   bounds on a known filing date (inclusive or not, time of day honoured or not), each report
   type code, each filer type code, an empty result, a malformed date, a missing field. Probe
   the name filters with short fragments only. Run the same first page twice a few minutes apart
   and compare row order, in particular among rows sharing a date.
4. Rows: collect the link HTML of electronic and paper rows and of amended reports.
5. Count PTRs for the last 12 months by paging; compute electronic versus paper share from links.
6. Fetch about 10 varied electronic PTR pages and 2 paper pages (purchase, full sale, partial
   sale, exchange, option or other non-stock asset, spouse, joint and child owner, rows without
   ticker, a long report, an amended report). Record headers, try a conditional request if a
   validator is present. Write golden JSON by reading the raw HTML.
7. Lag: from the parsed transactions, filed date minus transaction date in days: min, median,
   mean, p90, max, sample size.
8. Session lifetime: keep one jar idle and test it after 30 minutes, 2 hours and 24 hours with
   `GET /search/`; compare with the cookie lifetime from step 1. Confirm that a lapsed session
   gives exactly the answers of section 4.
9. Request an agreed-session page for an id that cannot exist to learn the "unknown report"
   answer.
10. Watch for any change in edge behaviour as the request count grows; stop at the first refusal.

## 12. Unverified points (explicit list)

Handshake and session:

- U1. Response to `POST /search/home/` (status, redirect target).
- U2. Name, attributes and lifetime of the session cookie; idle and absolute expiry.
- U3. Whether a lapsed session answers exactly like a never-agreed client.
- U4. Whether the agreement must be re-accepted per session only, or also after some time.
- U5. CSRF variants listed as not tested in 3.3.

Search:

- U6. Every request parameter name and value format of `POST /search/report/data/`.
- U7. Report type codes (PTR and others) and filer type codes.
- U8. Date filter format, bounds, time zone.
- U9. Page size cap, paging, ordering parameters, default order, stability among equal dates.
- U10. JSON shape and every column; meaning and format of the date column.
- U11. Link HTML for electronic versus paper rows; how amendments appear.
- U12. Error shapes for bad input.

Report pages:

- U13. Entire structure of electronic PTR pages: header fields, filed timestamp format and time
  zone, amendment markers, table columns, value sets for owner, asset type, transaction type,
  amount ranges, ticker and comment placeholders, option details.
- U14. Paper filing pages and the location and format of their images.
- U15. Answer for an unknown report id with an agreed session.
- U16. Caching headers and conditional requests on report pages and search results.

Measurements:

- U17. PTR count for the last 12 months; electronic versus paper share.
- U18. Filing lag distribution.
- U19. Filer identity: any stable id, name forms, former senators, candidates, name quirks.

Defences:

- U20. Any rate limit; behaviour under sustained polling; treatment of agreed sessions by the
  edge.

## Appendix A. Hypotheses from older knowledge (NOT observed on 2026-12-13)

These come from knowledge of the site dated mid-2026 or earlier and from the project brief. They
are known to be stale in places. They are listed so the runbook can confirm or refute each one
quickly. **Do not code against them.**

- H1. A successful agreement POST answers 302 to `/search/` and sets a session cookie named
  `sessionid`.
- H2. The search page sends a DataTables 1.10 server-side request (the base template does load
  DataTables 1.10.15: verified; that the search uses it: not verified) with the fields listed in
  section 5 plus the usual `draw`, `columns[i][...]`, `order[0][column]`, `order[0][dir]`,
  `search[value]`.
- H3. `report_types` and `filer_types` are bracketed lists in a string, such as `[11]`; `11` is
  the PTR code; other report codes 7, 10, 14, 15; filer codes 1 (senator), 4 (candidate),
  5 (former senator).
- H4. Dates are `MM/DD/YYYY HH:MM:SS`; an empty string means no bound.
- H5. The answer is JSON `{"draw", "recordsTotal", "recordsFiltered", "data", "result"}` where
  each row is a list of five strings: first name, last name, a combined filer and office
  string, an HTML link, a date as `MM/DD/YYYY`. Page sizes up to 100 work.
- H6. The link is `<a href="/search/view/ptr/<uuid>/" ...>Periodic Transaction Report for
  MM/DD/YYYY</a>` for electronic reports and `/search/view/paper/<uuid>/` for scanned ones;
  amendments carry "(Amendment N)" in the link text.
- H7. An electronic PTR page has a title heading, a filer heading of the form "The Honorable
  ... (Last, First)", a line "Filed MM/DD/YYYY @ H:MM AM/PM" without a time zone, and one table
  with the columns `#`, Transaction Date, Owner, Ticker, Asset Name, Asset Type, Type, Amount,
  Comment, using `--` where a ticker or comment is absent and ranges such as
  `$1,001 - $15,000`.
- H8. Paper filing pages show page images served from a separate media host.
