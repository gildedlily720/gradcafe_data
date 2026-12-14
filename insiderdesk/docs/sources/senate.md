# Senate eFD: Periodic Transaction Reports (source key `senate_ptr`)

Host: `https://efdsearch.senate.gov` (U.S. Senate electronic financial disclosure search).

Every observation in this file was made live on 2026-12-13 (server `Date` headers; that is the
evening of 2026-12-12 in Washington), in two sessions:

| Session | Time (UTC) | Requests | Agreement | Record |
|---|---|---|---|---|
| 1 | 04:08 to 04:15 | 19 | not accepted | `tests/fixtures/senate/exchanges.json` |
| 2 | 04:37 to 04:42 | 52 | accepted at its start by the owner of the project, for testing | session-2 table in `tests/fixtures/senate/MANIFEST.md` |

Code: `src/insiderdesk/sources/senate.py`. Tests: `tests/test_senate.py`. Fixtures and golden
files: `tests/fixtures/senate/` (`MANIFEST.md` lists every file). The agreement, written for the
person who decides whether to switch this feed on: `docs/SENATE_AGREEMENT.md`.

Marks used in this file:

| Mark | Meaning |
|---|---|
| **V1** | Observed live on 2026-12-13 in session 1, before the agreement was accepted. |
| **V2** | Observed live on 2026-12-13 in session 2, with the agreement accepted. |
| **OPEN** | Not observed. Where the code has to assume something, the assumption is named. |
| **DESIGN** | What insiderdesk does. A decision of this project, not a fact about the site. |

A heading that carries a mark applies it to everything below it that has no mark of its own.
"The sample" means what session 2 captured: 9 search answers (among them every PTR row of 12
months, 156 rows), 36 electronic report pages holding 193 transaction rows, and 2 paper filing
pages. Counts in this file were taken over the whole sample; the repository holds a subset of it.

## 0. Status: verified on 2026-12-13, with four points still open

| Area | State | Where |
|---|---|---|
| Agreement page, its exact text, the form | **V1** | sections 2, 3.1 |
| CSRF rules of the site | **V1** on the data endpoint; **V2**: the two combinations the client uses were accepted | section 3.3 |
| What a client without the agreement gets back | **V1** | section 4 |
| Submitting the agreement form; the session cookie it creates | **V2** | section 3.2 |
| Search form page, search request, JSON answer, codes, paging, ordering | **V2** | section 5 |
| Electronic report pages, paper filing pages, the answer for an unknown report id | **V2** | section 6 |
| Volume, electronic and paper share, filing lag, filer names | **V2**, measured on 12 months of filings | section 9 |
| Edge infrastructure, bot-defence signals, robots.txt, compression, caching headers | **V1**, extended by **V2** | sections 1, 7 |

Still open after 2026-12-13 (section 12 has the full list and says what the code does meanwhile):

1. **Session lifetime.** How long a `sessionid` lasts, idle or absolute, and whether a lapsed
   session answers exactly like a client that never agreed. The one session that was created was
   used for 4.5 minutes.
2. **Time zone of the search's date filter.** The filter honours the time of day, but both
   filings it was tested on fall on the same calendar day in US Eastern time and in UTC.
3. **Behaviour under sustained polling.** 71 requests in two short sessions were all answered.
   Nothing is known about hours or days of polling, or about any rate limit.
4. **Asset types and amount brackets that did not occur in the sample.** Five asset types and
   eight amount brackets were seen. No row was a stock option or a cryptocurrency, and no row
   used a bracket between $5,000,001 and $50,000,000.

How the two sessions came about. Session 1 stopped at the agreement: the single request that
submits the agreement form was refused by the permission system of the agent session that ran
the recon, because accepting the agreement in the owner's name needs the owner's own approval.
The refusal was not retried or worked around. The owner then approved accepting the agreement
for testing, and session 2 submitted the form after comparing the fingerprint of the text the
site showed with the value in section 2.2. No mirror or third-party copy of the data was used at
any point.

What "verified" means here: the request shapes and the pages were verified live by the capture
sessions. The client class in `senate.py` sends those shapes and is tested against replays of the
captures. It then talked to the site itself on 2026-12-13, between about 15:15 and 15:28 UTC, with
the owner's opt-in for testing: in two passes of the desk (`insiderdesk once`: a handshake with the
fingerprint check, a search of the last 7 days and 2 report pages, 5 requests 2 s apart; the second
pass found nothing new in its search) and in the live test of section 11, step 1, which passed.

### 0.1 Endpoints at a glance

All under `https://efdsearch.senate.gov`. Trailing slashes are part of the paths.

| Endpoint | Method | What was established | Details |
|---|---|---|---|
| `/search/home/` | GET | **V1**: 200, agreement page, sets `csrftoken` | sections 2, 3.1 |
| `/search/home/` | POST | **V2**: accepts the agreement (`prohibition_agreement`, `csrfmiddlewaretoken`): 302 to `/search/`, sets `sessionid` | section 3.2 |
| `/search/` | GET | **V1**: 302 to `/search/home/` without the agreement. **V2**: 200, the search form page, sets `csrftoken` again | sections 4, 5.1 |
| `/search/report/data/` | POST | **V1**: gate and CSRF rules. **V2**: request fields and JSON answer | sections 3.3, 4, 5 |
| `/search/view/ptr/<uuid>/` | GET | **V1**: gate. **V2**: electronic report page; 302 to `/search/` for an unknown id | sections 4, 6 |
| `/search/view/paper/<uuid>/` | GET | **V1**: gate. **V2**: scanned filing page; 302 to `/search/` for an unknown id | sections 4, 6.7 |
| `/robots.txt` | GET | **V1**: 404, no robots.txt | section 1 |
| `/static/css/main.css` | GET | **V1**: 200 without any session, cacheable | section 1 |

Seen in pages but never requested (**OPEN** what they answer): `/search/print/paper/<uuid>/`
(the "Printer-Friendly" link of a paper filing page) and the scanned images on
`https://efd-media-public.senate.gov/media/...` (section 6.7).

## 1. Host and infrastructure (V1; additions from session 2 are marked V2)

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
| **V2**: caching behind the agreement. The 9 search answers carry `Cache-Control: max-age=0, no-cache, no-store, must-revalidate, private`. The electronic report pages carry no `Cache-Control`, `ETag` or `Last-Modified` | notes of session 2 (not in the repository) |
| **V2**: session 2 sent no `Accept-Encoding` header | the request headers listed in `MANIFEST.md` |

Not recorded for session 2: its other response headers. Session 2 has no transcript in the
repository, and its notes record only the caching headers above. So this file states nothing, as
an observation of session 2, about `Server`, the security headers, `X-Request-ID`,
`X-Akamai-Transformed`, `Expires`, `Content-Length` or chunked transfer, nor about any cookie
beyond what section 3.2 states (the `sessionid` cookie and its attributes, and that
`GET /search/` set `csrftoken` again). The session-1 rows above are the reference for all of
these. What the bodies of session 2 do show: the CDN's injected script is on the search form page
and on all 36 electronic report pages, and not on the 2 paper filing pages (section 7).

HTTP timestamps are RFC 7231 GMT strings. The timestamps that belong to filings are in page
content, not in headers: sections 5.5 and 6.5.

## 2. The access agreement (V1, verbatim)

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

The only non-ASCII character is the section sign (U+00A7) in the citation. The page is UTF-8:
each of the three captured answers says so in its `Content-Type` header (`charset=utf-8`), and
both fixtures say so in two `<meta charset>` tags in their first 1024 bytes.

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

**DESIGN**: `parse_agreement` reads the card this way and nothing else. It raises
`AgreementChanged` instead of returning a text when:

- the card holds any text outside these pieces;
- the heading, the two paragraphs, the one list or the label are not all there;
- the heading is not exactly `Get Access`;
- the list does not have the shape above: two items, a nested `<ol>` of four sub-items in the
  first, nothing nested in the second, no deeper level;
- the card's markup is not, element for element, the markup of 2026-12-13
  (`AGREEMENT_MARKUP`), the card's own `<div class="card-body">` included: any other element (a
  script, a style sheet, an image, a template, another control) or attribute (`start`, `type`
  or `reversed` on a list, `value` on an item, `style`, `hidden`, `dir`) counts;
- an element around the card is not a `div`, `main`, `body` or `html` element, or has an
  attribute other than `class`, `id` and `lang` (`AROUND_CARD`): an `<s>` or `<font>` around the
  card, or a `style` or `hidden` attribute on one of its parents, changes how it is shown. This
  is checked on the card's parents in BeautifulSoup's tree and on the elements still open, token
  by token, at the card's start tag: BeautifulSoup takes `spacer`, `menuitem`, `command`,
  `isindex` and `nextid` to have no end tag, a browser does not. The page's own `html` and `body`
  must be open there too, because a browser puts a card placed before `<body>` or after
  `</body>` into the body element all the same, with the attributes of the page's `<body>` tag;
- the page holds a style sheet of its own: a `<style>` element anywhere, or a stylesheet link
  to a `data:` address, read the way a browser reads an address (tabs and line breaks dropped,
  controls and spaces trimmed from both ends). The page of 2026-12-13 has none, and one can add
  text to the card (CSS `content`), renumber its lists or hide part of it;
- the page holds markup that `html.parser` reads otherwise than a browser (`_PageReader`, which
  reads the page token by token with the tokenizer BeautifulSoup uses): an attribute written
  twice in one tag; an element left open, closed out of order, or written self-closed when it
  is not a void element; a second `html`, `head` or `body` start tag; a marked section such as
  `<![CDATA[...]]>`, a processing instruction, a second doctype or one after the first element;
  a comment the parser ends elsewhere than a browser (`<!-->` and `<!--->` on Python 3.10.20,
  `--!>` on older releases), or a comment, markup or an end tag inside an element a browser
  reads as text (on releases without the 2025 fixes, which read no agreement page at all; see
  below); a script holding both `<!--` and `<script`; an `svg`, `math`, `noscript`, `template`
  or `frameset` element; a start or end tag whose name has a character that is not ASCII
  (`html.parser` lowercases names with `str.lower()`, which also turns the Kelvin sign into `k`,
  so `</mar\u212a>` ends a `<mark>` for it and not for a browser, which lowercases A to Z only).
  In the card, also any comment, a named character reference without its semicolon or with a
  name HTML does not have, a character in an attribute value that Python counts as a space
  and HTML does not (a no-break space, for one), and a character in the text, written as itself
  or as a reference, that the fingerprint takes for a space and a browser draws as a visible
  mark: U+000B, U+000C (form feed), U+001C to U+001F and U+0085, which a browser draws as boxes,
  and U+1680, which most fonts draw as a stroke. The fingerprint folds each into one space, so
  a mark the reader sees would not change it. The other characters Python counts as white space
  are read as the space the fingerprint makes of them, because a browser folds them (space, tab,
  line feed, carriage return) or draws them as blank space, wider or narrower (the no-break
  space, U+2000 to U+200A, U+2028, U+2029, U+202F, U+205F and U+3000). A reference to 133
  (`&#133;`, `&#x85;`) is not U+0085: BeautifulSoup reads it through windows-1252, as a browser
  does, as an ellipsis, and the fingerprint changes;
- two words of the card run together at the edge of an inline element (`em`, `i`, `label`, the
  checkbox) with no white space on either side of the tag: the fingerprint reads the text on
  either side of a tag apart, so `search</em>reports` gives it the words "search reports", and a
  browser shows "searchreports". The edge of a block element, a list item or a `<br>` is no such
  place, because a browser starts a new line there: a card written without white space between
  its paragraphs, lists and items reads as before (`_joined_words`);
- a browser could read the page in another encoding than UTF-8, which it is read in here
  (`_encoding_problem`): the page starts with a UTF-16 byte order mark; its `Content-Type`
  header does not say `text/html` with a charset of UTF-8 as a browser reads a MIME type
  (`_mime_type` follows the MIME Sniffing standard: a header with no charset, no header at all,
  `;charset=utf-8` with no type, `text/plain`, a `charset=utf-8` inside the quoted value of
  another parameter and `charset*=` all fail); a charset in the header is not UTF-8 as written
  (`charset = utf-8` with spaces counts, and so does a second charset that is not UTF-8, in the
  same header or in a second one, which the HTTP client joins to the first with a comma); or a
  `<meta>` anywhere in the page names another encoding, as a browser's encoding prescan reads
  one. A browser takes the encoding from the header before any `<meta>`, so a header that
  names UTF-8 settles it even where a browser's parser reads the markup otherwise than that
  prescan (a comment closed by `--!>`, a `<meta>` inside a script or a title). A page read
  without a header (`content_type=None`, as the tests read the fixtures) must name UTF-8
  itself, in a UTF-8 byte order mark or a `<meta>` in its first 1024 bytes. A page shown in
  windows-1252 shows other characters than the ones fingerprinted, starting with the section
  sign.

The fingerprint (section 2.2) covers the nine strings but neither the heading nor the nesting,
so both are checked here. Words the fingerprint would not cover must never be accepted unseen,
and neither may the same words regrouped: with sub-item 4 moved up to an item of its own, the
nine strings and the fingerprint stay the same, but item 2 would be shown as item 3. A change of
wording within this layout parses and gives another fingerprint, which the operator can read and
accept (section 2.3). A page that ends before its closing `</html>` tag raises `SenateError`
instead: it arrived incomplete, which is not a change of the agreement.

Every page the client parses (the home page, report pages, paper filing pages) also raises
`SenateError`, with nothing parsed, when it holds a `&#` that `html.parser` cannot read as a
numeric reference (`_soup`). `html.parser` can take such a `&#` for a reference cut off by the
end of the page and hand the whole rest of the page on as that reference. Python 3.13.18 does so
for `&#`, digits and a letter from a to f (`&#1a;`, `&#9e5;`); releases without that rule
(3.10.20, 3.12.7) for a `&#` they cannot read with no `;` anywhere after it (`&#q`, `&#0F`), and
for the second such `&#` and every one after it (`&#x;&#x;`). The check refuses every `&#` that
is not a numeric reference to `html.parser`, also those that are harmless on the release in use
(`&#;`, `&#a;`), so that a page is read alike on every release. On 3.13.18 without the check,
the report page with 33 rows and `&#1a;` in its first row read as 0 rows, with two warnings.
The error names the line and what is written there. A page BeautifulSoup cannot parse at all
raises `SenateError` too: a decimal reference of more than 4300 digits, which `int()` refuses,
or, on a parser without the 2025 fixes (below), a marked section of a kind it does not know
(`<![x[ ]]>`), on which such a parser gives up with an `AssertionError` that BeautifulSoup
passes on as `ParserRejectedMarkup`.

The markup is checked because it can change what a browser shows without changing a word: the
numbers, hidden or struck-through words, generated text. The page is read with `html.parser`
through BeautifulSoup, not with a browser's parser (html5lib, which follows the browsers' rules,
is not a dependency). BeautifulSoup repairs faulty markup by rules of its own, keeps the last
value of an attribute written twice where a browser keeps the first, and takes five elements a
browser reads as ordinary ones to have no end tag. `html.parser` lowercases tag names by Python's
rules, not a browser's, and does not know a browser's rules for script data, for SVG and MathML,
or, before the 2025 fixes, for `<title>`, `<textarea>` and some comments. Where the two can
disagree the page is refused, not read. This was checked offline, not on the live site: the
made-up pages in `tests/test_senate.py` that are refused for this reason were accepted, with the
fingerprint of section 2.2, before the check existed (under Python 3.10.20, 3.13.18 or an
emulated older parser), and headless Chromium with every request blocked showed the card
otherwise: struck through, hidden, in white or in italics, with a word or a text box added, a
word written otherwise, an item moved, or not at all. A processing instruction and a space in a
class name that a browser does not split at change nothing visible by themselves; they are
refused because the two parsers read them differently.

**Python releases.** `html.parser` reads attributes, end tags, comments and the content of the
elements a browser reads as text (`title`, `textarea`, `xmp`, `plaintext` and others) as a browser
does only with fixes it got in 2025. All of them are first together in CPython 3.10.20, 3.11.15,
3.12.13, 3.13.10 and 3.14.1, so the Senate source needs one of those releases or a later one, or a
build with the same fixes: Ubuntu's 3.12.3-1ubuntu0.17 package has them. 3.10.19, 3.11.14,
3.12.12, 3.13.6 to 3.13.9 and 3.14.0 have all but the fix for `xmp`, `plaintext` and the other
raw-text elements; 3.10.18, 3.11.13, 3.12.11, 3.13.5 and 3.12.7 have none (checked on uv's builds
of each). A parser without them reads `type=="hidden"`, or a no-break space or a vertical tab
before the `=`, as `type="hidden"`, and `</ s>` as the end tag of `<s>`. On CPython 3.12.7 such
pages, whose token field a browser shows as a text box holding an added term or whose card it
strikes through or shows in white, passed every check above with the fingerprint of section 2.2,
and no check of the tokens such a parser hands on can see the difference. So before it reads the
card, `parse_agreement` gives `html.parser` six short pieces of markup, one for each fix
(`_PARSER_CHECKS`), and compares the tokens it reads with the tokens a browser reads. If any
differ, it raises `SenateError` with the difference and the releases above, and reads no
agreement page; nothing is submitted and nothing is recorded (section 2.3). The check is made on
every call and goes by what the parser does, not by a version number: a build with the fixes
backported passes, and a parser that a test patches to read as an older one is refused.

On a parser without the fixes, `tests/conftest.py` skips the tests of `tests/test_senate.py`,
which read pages such a parser misreads, except those marked `any_html_parser` (registered in
`pyproject.toml`). They check that such a parser sends nothing and keeps the source off, that
markup it reads otherwise is refused, and that a page it cannot parse raises `SenateError`. A
test in `tests/test_congress_bot.py` checks that `doctor` then asks the Senate nothing and fails
its "Senate parser" check with the reason. The CI workflow stops before the tests when
`html_parser_problem()` finds the fixes missing, so a passing run has read the Senate pages.

Not covered, because the words and markup outside the card are not compared and nothing is run
or fetched:

- what the page shows outside the card. A second card next to it with other terms, or an
  element placed over the card, is not noticed. This is an accepted risk;
- the style sheet files the page links to, and so what a `class` on an element around the card
  does: a class the site's style sheet hides would hide the card;
- the page's scripts, including a refresh or a script that sends the browser to another page.

### 2.2 Canonical text and its hash

Join these nine normalized strings with one `\n`: lead, citation, item 1, its four sub-items,
item 2, checkbox label. Encode as UTF-8 and take SHA-256.

A NUL or a lone surrogate counts as U+FFFD (`_NO_CHARACTER`). A browser reads `&#0;` and
`&#xD800;` as U+FFFD (a NUL written as itself it drops), and so does BeautifulSoup from 4.13 on,
while 4.12 hands them on, and a lone surrogate cannot be encoded as UTF-8 at all. This way the
value does not depend on the version: the tests of `tests/test_senate.py` pass with
BeautifulSoup 4.12.3, the oldest release `pyproject.toml` allows, and with 4.15.

Value on 2026-12-13: `a28497d13861e886c61c800339d2956bc3cdcab9e3610e973f0c74952ba5a9d8`
(1000 characters, 1001 bytes). The same value was computed from both home page fixtures.
**V2**: session 2 computed it once more from the page it was shown, before it submitted the form.

### 2.3 What insiderdesk does with it (DESIGN)

1. The source is off unless the operator sets `SENATE_EFD_ACCEPT_AGREEMENT=true`. Without it no
   request that submits the form is sent, and `discover` and `fetch` send nothing at all.
2. `insiderdesk senate-agreement` fetches `GET /search/home/` and prints the text taken from that
   live response, laid out as above, with its fingerprint. It submits nothing and works while the
   source is off. `docs/SENATE_AGREEMENT.md` prints the same text for reading beforehand.
3. The operator's acceptance covers one text: the one whose fingerprint is in
   `SENATE_EFD_AGREEMENT_SHA256` (default: the value of section 2.2).
4. Before every submission of the form (each new handshake) the client fetches the page again,
   extracts the text and compares fingerprints. If the fingerprint differs, or the card or the
   form no longer has the layout of sections 2.1 and 3.1, nothing is submitted, the record
   `senate_efd_agreement_changed` is written, and the source reports itself off. It stays off
   until the operator has read the new text and set its fingerprint or, after a change of
   layout, until the page can be read again. If `html.parser` lacks the 2025 fixes (section
   2.1), nothing is submitted and nothing is recorded: the source reports itself off, sends no
   request, and `doctor` fails its "Senate parser" check until Python is updated.
5. Each submission is recorded under `senate_efd_agreement_accepted` (time and fingerprint).
6. The agreement restates legal limits on how the reports may be obtained and used. Whether a
   given use of insiderdesk's output fits within them is the operator's own judgement. Neither
   this recon nor the tool assesses it.

## 3. Handshake

### 3.1 Step 1: load the agreement page (V1)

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

**V2**: the first request of session 2 was this request again. The answer was again 12028 bytes.
The attributes of the cookies it set were not recorded (section 1).

**DESIGN**: `parse_agreement` also checks the form: it must post back to the home page and hold
exactly the two fields above, the checkbox with the value `1`. Any other form raises
`AgreementChanged` and nothing is submitted.

### 3.2 Step 2: submit the agreement (V2)

The request session 2 sent, once:

```http
POST /search/home/ HTTP/1.1
Host: efdsearch.senate.gov
User-Agent: insiderdesk-dev/0.1 (public filings research tool)
Accept: */*
Referer: https://efdsearch.senate.gov/search/home/
Content-Type: application/x-www-form-urlencoded
Cookie: csrftoken=<from step 1>; 33a5c6d97f299a223cb6fc3925909ef7=<from step 1>; bm_s=...; bm_so=...

prohibition_agreement=1&csrfmiddlewaretoken=<64-character value from the form>
```

The answer:

| Part | Value |
|---|---|
| Status | `302` |
| `Location` | `/search/` |
| Body | empty |
| `Set-Cookie` | `sessionid=<85 characters>; HttpOnly; Path=/; SameSite=Strict; Secure`. No `Expires`, no `Max-Age`: a browser would drop it when it closes. The other headers of this answer were not recorded (section 1). |

What followed in session 2:

- `GET /search/` (all cookies, no `Referer`) answered `200` with the search form page of section
  5.1 and set `csrftoken` again (its attributes were not recorded).
- The 49 requests after that (9 searches, 38 report pages, 2 probes with an id that cannot exist)
  were all answered as an agreed session, up to 4.5 minutes after the submission.

So the agreement is carried by the `sessionid` cookie. A client that has it is served; section 4
shows what a client without it gets.

**DESIGN**: `accept_agreement()` sends exactly the request above (with the client's own
User-Agent), with redirects off. It counts the agreement as accepted only when the answer is a
`302` to `/search/` and the jar then holds `sessionid`. Any other answer is not retried: the
source pauses for 24 hours (record `senate_efd_paused`), so the form is never submitted in a
loop.

Still **OPEN** on this step:

- How long the session lasts (section 12, point 1).
- Whether `prohibition_agreement` must be exactly `1`, and what a submission without the field
  or with a wrong token returns. Session 2 made one submission, the valid one.
- What `GET /search/home/` answers to a client that already has an agreed session. It was never
  requested with one. **DESIGN**: before a handshake the client drops the session cookie the site
  has just rejected, so it asks for the home page the way a new visitor does, which is the only
  way the answer was observed.
- The client goes from the `302` straight to its data request. Session 2 loaded `GET /search/`
  in between, so a search sent without that page load was not observed. Nothing seen suggests the
  page load is needed: the CSRF check passed in session 1 with the `csrftoken` cookie of the home
  page alone (section 3.3, exchange 7), and the agreement is carried by `sessionid`. If the site
  did reject the token, the answer to expect is the CSRF page of section 3.3, and the client's
  reaction to that page is to load `GET /search/` once and retry (section 4.1), which is the
  observed sequence.

### 3.3 CSRF rules (V1 on `POST /search/report/data/`, agreement not accepted)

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

**V2**: session 2 used exactly these two combinations and both were accepted with the session in
place: the agreement form once (section 3.2), the data endpoint 9 times with `Referer`,
`X-CSRFToken` and `X-Requested-With` (section 5.2). The page's own script sends the token the
same way (section 5.1). The list of untested variants above is unchanged (**OPEN**). **DESIGN**:
the client sends these two combinations and no other.

## 4. Detecting "agreement not accepted" (V1)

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

**V2**: with the agreement accepted, the same two report URLs with the all-zero id answered `302`
with `Location: /search/` instead (section 6.6). The target of the redirect therefore tells
"agreement not in effect" (`/search/home/`) from "no such report" (`/search/`).

**OPEN**: whether a session that has **lapsed** produces exactly the answers of this table. A
session was created in session 2, but none was ever seen to lapse. **DESIGN**: the client reads
any of these answers as "the agreement is not in effect", whatever cookies it holds, and the
tests replay a lapse with the bodies captured here.

### 4.1 Decision table for the client

**DESIGN**: the client never follows redirects on this host, and every answer goes through
`classify()` before anything is parsed. With automatic redirects, a lapsed session would turn
every report page into a `200` agreement page, which a parser would read as "a report with no
transactions".

| Observation | Seen | `classify` says | What the client does |
|---|---|---|---|
| 302 with `Location: /search/home/` | **V1** | `agreement_required` | one handshake under the rules of 2.3, then the request once more. If the site asks for the agreement again right after that: stop and pause for 24 hours |
| 200 HTML whose `<title>` is `eFD: Home` or which contains `form#agreement_form`, when another page was requested | the page: **V1**. It can only arrive this way if a redirect is followed, which the client never does | `agreement_required` | same |
| 403 whose whole body is `Prohibition agreement required to search report data.` | **V1** | `agreement_required` | same |
| 302 with `Location: /search/` from a report route | **V2** | `unknown_report` | raise `SenateNotFound`; no retry |
| 403 with `CSRF verification failed` in the body | **V1** | `csrf_failed` | load `GET /search/` once (**V2**: it sets `csrftoken` again), then the request once more. A second failure, or no `csrftoken` cookie even after that load, pauses the source for 24 hours and raises `SenateError`; the session is kept. A new handshake would not change how the site checks the token, and one on every poll would submit the agreement every 15 minutes |
| 404 (the page titled `eFD: Page Not Found`) | **V1** | `not_found` | raise `SenateNotFound`; no retry |
| 200 with a JSON content type; 200 HTML titled `eFD: ...` other than the home page | **V2** | `ok` | parse. The parsers check again that the page is the kind that was asked for (sections 5.6, 6.8) |
| any other 403, any 429, any other 4xx (400, 401, 405, 410, 451, ...), a 200 that is not an eFD page (a challenge page) or whose `<title>` cannot be read (a decimal reference of more than 4300 digits, which `int()` refuses), a redirect to any other place, any other status below 500 | never seen. **OPEN**: what this site's edge sends when it refuses | `refused` | raise `SenateRefused`, write the pause record, send nothing for 24 hours, log the `X-Request-ID`. No retry, no change of identity |

Notes:

- Two of the 403 bodies are ordinary application answers, not refusals. Tell them apart by body
  before applying any "back off on 403" rule. **DESIGN**: the client asks the shared HTTP layer to
  hand back every 4xx untouched (a 3xx comes back anyway, because redirects are not followed).
  Each 4xx comes back with only the start of its page: the first 64 KiB, read for 20 s at most.
  `classify` needs no more, and a page that trickles or breaks off cannot hide the status (a 429
  whose page trickled past the deadline used to end as `DeadlineExceeded`, with no pause recorded).
  The 20 s are for the two gate pages, which only their words tell apart from a refusal: with the
  5 s the HTTP layer gives an error page whose status decides, the CSRF page (its words 829 bytes
  in) became a refusal and a day's pause on a line slower than about 170 bytes a second. A CSRF
  page slower than about 43 bytes a second is still taken for a refusal. A 3xx is decided by its
  status and `Location` alone: its body is read for 5 s at most, so a redirect to another place
  whose body trickles is a refusal too; it used to end as `DeadlineExceeded` and pause nothing.
  So every answer below 500 reaches `classify`, any 4xx that is not one of the known answers
  pauses the source like a 403, and the HTTP layer's own cool-down for 403 and 429 is not
  triggered by an application answer. Tests check that `http.blocked_for(url)` stays 0, that
  400, 401, 405, 408, 410 and 451 pause the source, and that a 4xx does so on every kind of
  request (home page, agreement form, search page, search, report page).
- A `200` from the data endpoint that is an eFD page instead of JSON is `ok` for `classify` and is
  then rejected by the search code (`SenateError`, nothing parsed). Not seen.
- A 5xx or a transport failure does not reach this table: the HTTP layer raises `HTTPError`,
  nothing is retried inside the call, the source is not paused, and the next poll tries again.
- The 24-hour pause (record `senate_efd_paused`) ends by itself, or earlier when
  `insiderdesk senate-agreement`, run on the desk's own database, gets a normal answer from the home
  page. Given a path where there is no database, the command makes none and says that no desk's
  pause was checked.

## 5. Search (V2)

### 5.1 The search form page

`GET /search/` with an agreed session: `200`, an HTML page of 57,719 bytes titled
`eFD: Find Reports`; it sets `csrftoken` again. Fixture: `search_form_page.html`.

The form is `form#searchForm` (`method="POST"`, `action=""`). Its inputs:

| Input | Name | Values |
|---|---|---|
| text | `first_name`, `last_name` | placeholders `First name (starts with)`, `Last name (starts with)` |
| checkboxes | `filer_type` | `1` Senator, `4` Candidate, `5` Former Senator |
| selects | `senator_state`, `candidate_state` | `""` (All States) and 50 two-letter state codes, `AL` to `WY` |
| checkboxes | `report_type` | `7` Annual, `11` Periodic Transactions, `10` Due Date Extension, `14` Blind Trusts, `15` Other Documents |
| text with a date picker | `submitted_start_date`, `submitted_end_date` | the date picker is set to `minDate: "1/1/2012"`; the help text reads "Only reports filed from January 1, 2012 to today are available in this system." |
| hidden | `csrfmiddlewaretoken` | 64 characters (replaced with `x` in the fixture) |

The page's inline script (fixture lines 143 to 190) configures the result table:

- DataTables with `"serverSide": true`; the data request is `POST /search/report/data/`,
  `dataType: 'json'`.
- `"pageLength": 25`, `"lengthMenu": [[25, 50, 75, 100], [25, 50, 75, 100]]`.
- `"order": [[1,'asc'],[0,'asc']]`: the browser asks for last name, then first name, ascending.
- Five columns.
- Extra request fields set by the script: `report_types`, `filer_types`,
  `submitted_start_date`, `submitted_end_date`, `candidate_state`, `senator_state`, `office_id`,
  `first_name`, `last_name`. In the captured page they hold `"[]"`, `"[]"` and empty strings,
  because the page was loaded without a submitted form.
- `$.ajaxSetup` adds the header `X-CSRFToken` with the value of the `csrftoken` cookie to every
  request whose method is not GET, HEAD, OPTIONS or TRACE.

**OPEN**: what the browser's own submission of the form (`POST /search/`) returns. It was never
sent and the client does not need it. The form has no input named `office_id`; what that field
filters is unknown.

### 5.2 Request

All 9 searches of session 2 had this shape and all were answered with data. The body is shown
unencoded:

```http
POST /search/report/data/ HTTP/1.1
Host: efdsearch.senate.gov
Accept: */*
Referer: https://efdsearch.senate.gov/search/
X-CSRFToken: <value of the csrftoken cookie>
X-Requested-With: XMLHttpRequest
Content-Type: application/x-www-form-urlencoded
Cookie: csrftoken=...; 33a5c6d97f299a223cb6fc3925909ef7=...; sessionid=...; bm_s=...; bm_so=...

start=0&length=100&report_types=[11]&filer_types=[]&submitted_start_date=12/13/2025 00:00:00&submitted_end_date=&candidate_state=&senator_state=&office_id=&first_name=&last_name=&order[0][column]=4&order[0][dir]=desc
```

| Field | Values sent | What was established |
|---|---|---|
| `start` | `0`, `100` | Row offset. `start=100` returned rows 101 to 156 of 156. |
| `length` | `25`, `100`, `200` | Page size, capped at 100: `length=200` returned the same 100 rows as `length=100`, byte for byte. |
| `report_types` | `[11]` | A bracketed list in a string. `[11]` returns Periodic Transaction Reports only: every one of the 156 link texts is a PTR label. The other codes of the form were never sent (**OPEN**). |
| `filer_types` | `[]` | No filter on filer type. A non-empty list was never sent (**OPEN**). |
| `submitted_start_date` | `MM/DD/YYYY HH:MM:SS` | Lower bound on the filing time. See the list below. |
| `submitted_end_date` | empty, or `MM/DD/YYYY HH:MM:SS` | Upper bound. Empty means no upper bound: the searches that sent it empty returned filings up to the newest one on the site (12/09/2026). |
| `candidate_state`, `senator_state`, `office_id`, `first_name`, `last_name` | empty | Sent empty in all 9 searches. No value was ever tried (**OPEN**); the name filters were not probed. |
| `order[0][column]`, `order[0][dir]` | `4`, `desc`, or left out | Optional. With `4` and `desc`: newest filing first. Left out: the same rows in the same order, byte for byte (two searches for the same 30 days, sent one after the other). Other columns or `asc` were not tried (**OPEN**). |

The fields a DataTables page would add (`draw`, `columns[i][...]`, `search[value]`) were never
sent and are not needed.

The date filter:

- The time of day counts. `submitted_start_date=12/09/2026 00:00:00` with
  `submitted_end_date=12/09/2026 23:59:59` returned the one report filed on 12/09/2026 at
  6:39 PM. `submitted_start_date=12/07/2026 00:00:00` with
  `submitted_end_date=12/09/2026 00:00:00` returned only a report filed on 12/07/2026 and left
  that one out.
- `submitted_start_date=12/12/2026 00:00:00`, later than the newest filing, returned nothing.
- **A date in another format is ignored without any error.** `submitted_start_date=2026-12-01`
  returned `recordsTotal` 2442: every PTR the site listed, newest first. A filtered count cannot
  be trusted without looking at the dates that came back.
- An empty `submitted_start_date` was never sent. That it means "no lower bound" is likely from
  the previous point and from the page's own script, which sends an empty string, but it was not
  observed (**OPEN**).
- **OPEN: the time zone the bounds are read in.** The two filings used for the test were made at
  6:39 PM and 12:28 PM Washington time. Each falls on the same calendar day in US Eastern time
  and in UTC, so the test cannot tell the two apart. Section 11 names the search that can.

### 5.3 Answer

`200`, `Content-Type: application/json`,
`Cache-Control: max-age=0, no-cache, no-store, must-revalidate, private`. The body, here for the
30-day search (fixture `search_30d_newest_first.json`):

```json
{"draw": 0, "recordsTotal": 11, "recordsFiltered": 11, "data": [["Rick", "Scott", "Scott, Rick (Senator)", "<a href=\"/search/view/ptr/5bd12135-e879-4644-b658-8b2732c1ea80/\" target=\"_blank\">Periodic Transaction Report for 12/09/2026</a>", "12/09/2026"], ...], "result": "ok"}
```

- The five keys were the same in all 9 answers. `draw` was `0` (none was sent).
  `recordsFiltered` equalled `recordsTotal` every time. `result` was `"ok"` every time.
- `recordsTotal` is the number of matching reports, not the number of rows in the answer.
- No match: `{"draw": 0, "recordsTotal": 0, "recordsFiltered": 0, "data": [], "result": "ok"}`
  (fixture `search_empty_result.json`).
- Each row is a list of five strings:

| Index | Content | Example |
|---|---|---|
| 0 | first name as filed | `Rick`, `Thomas H`, `A. Mitchell` |
| 1 | last name as filed, with any suffix | `Scott`, `King, Jr.`, `Justice, II` |
| 2 | display name and office | `Scott, Rick (Senator)` |
| 3 | HTML of a link to the report | see below |
| 4 | the day the report was filed, `MM/DD/YYYY` | `12/09/2026` |

The link in column 3 (all 156 rows of the 12-month search):

| Kind | Rows | Link |
|---|---|---|
| electronic report | 146 | `<a href="/search/view/ptr/<uuid>/" target="_blank">Periodic Transaction Report for MM/DD/YYYY</a>` |
| paper filing | 10 | `<a href="/search/view/paper/<uuid>/" target="_blank">Periodic Transaction Report for MM/DD/YYYY</a>` |
| amendment | 17, all electronic | the link text ends with ` (Amendment N)`; N was 1 (16 rows) or 2 (1 row) |

The uuid is lower case and was unique across the 156 rows. It is the report id.

### 5.4 Order and paging

- Rows come newest first by column 4, with or without the `order` fields. Across both pages of
  the 12-month search the dates never increase.
- Many rows share a date: the 156 reports fall on 108 days, 31 of those days have more than one
  report, and up to 9 reports share one day. Two searches for the same 100 rows (`length=100`
  and `length=200`), sent 23 s apart, returned the same bytes, so the order among equal dates was
  the same both times. Whether it stays the same over hours, or while a new filing arrives, was
  not tested (**OPEN**). **DESIGN**: the client never relies on position. It identifies a report
  by its id and drops repeats.
- Paging: `start` and `length`, at most 100 rows a page. The 12-month search took two requests
  (100 and 56 rows).

### 5.5 The dates in a row

A row carries two dates, on two clocks:

- **Column 4** is the day the report was filed, in US Eastern time. On all 33 original reports
  whose pages were captured it equals the date of the page's "Filed" stamp.
- **The date in the link text** of an original report is the same moment's date in UTC. A report
  filed in the evening, Washington time, carries the next day there: `Filed 12/02/2026 @ 11:32
  PM` has `12/02/2026` in column 4 and `12/03/2026` in the link text; `Filed 08/08/2026 @ 8:05
  PM` has `08/08/2026` and `08/09/2026`. In the 12-month search 11 of the 139 original reports
  have a link date one day after column 4, and none differs in any other way. Section 6.5 has the
  evidence that the two clocks are Eastern time and UTC.
- **For an amendment**, the date in the link text is the date of the report being amended, and
  column 4 is the day the amendment itself was filed. 14 of the 17 amendments name a report
  dated before the 12 months of the search; the other 3 name a report of the same filer that is
  in the list under that date. Amendments were filed between 0 and 842 days after the report they
  amend (median 447 days). Which clock the amended report's date is on is **OPEN**: in the 3
  cases where the original is in the list, its two dates are equal.

**DESIGN**: `filing_date` of a `ReportRef` is column 4. The link date is kept in
`extra["link_date"]` and, for amendments, as `original_report_date`.

### 5.6 What the client sends and checks (DESIGN)

`discover(since)` sends the request of section 5.2 with `length=100`, `report_types=[11]`,
`submitted_start_date=<since> 00:00:00`, an empty end date, `order[0][column]=4`,
`order[0][dir]=desc`, and `start` increased by the number of rows received until `recordsTotal`
rows are read. It returns one `ReportRef` per report id, newest first.

It refuses to use an answer (`SenateError`) when:

- the content type is not JSON, or the body is not `{"result": "ok", "data": [...]}` with an
  integer `recordsTotal`;
- a page has rows but none of them can be read;
- a row was filed more than one day before `since`. That is the sign of the ignored date filter.
  One day of slack is allowed because the filter's time zone is unknown. When the date column of
  an original report cannot be read, the date in its link text is checked instead: it is the UTC
  day of filing, never earlier than the Eastern day of column 4 (section 5.5). The link date of
  an amendment names the amended report and is not checked;
- the search does not end within 30 pages (a 12-month search needs 2), or a page comes back
  empty before `recordsTotal` is reached.

A single row that is not five strings, whose link does not point at a report route of this host,
or whose link text is not a PTR label, is skipped and logged as a warning. It is never guessed.
A row whose date column cannot be read is passed on with a warning and without `filing_date`;
its link date stays in `extra["link_date"]`, and an electronic report's page carries its own
"Filed" stamp. One unreadable cell does not stop the feed.

Names are cleaned only of surrounding whitespace and of a trailing comma (`Moran,  ` becomes
`Moran`). The raw strings are kept in `extra["raw_first"]` and `extra["raw_last"]`, the office
string in `extra["office"]`.

### 5.7 Not established (OPEN)

- Answers for the other report types (7, 10, 14, 15) and for any filer type, state, name or
  `office_id` filter.
- What a request with a missing field returns. Every request sent all eleven fields.
- A `start` beyond `recordsTotal`, a `length` of 0, a negative value.
- How rows of former senators and of candidates look. None occurred in 12 months of PTRs.
- Whether a report appears in the search at the moment its "Filed" stamp names, or later.

## 6. Report pages (V2)

### 6.1 Request and response

```http
GET /search/view/ptr/5bd12135-e879-4644-b658-8b2732c1ea80/ HTTP/1.1
Host: efdsearch.senate.gov
Accept: */*
Referer: https://efdsearch.senate.gov/search/
Cookie: csrftoken=...; 33a5c6d97f299a223cb6fc3925909ef7=...; sessionid=...; bm_s=...; bm_so=...
```

`200`, `text/html; charset=utf-8`, 12,690 to 73,708 bytes (36 pages). No `Cache-Control`, `ETag`
or `Last-Modified` on any of them, so there is nothing to send a conditional request against.
All 38 report requests sent the `Referer` above; whether it is needed is **OPEN**.

### 6.2 Structure of an electronic report page

The same on all 36 pages (fixtures `ptr_*.html`):

| Part | Markup | Content |
|---|---|---|
| Title | `<title>` | `eFD: Print Periodic Transaction Report` |
| Report heading | `<h1 class="mb-2">` | `Periodic Transaction Report for MM/DD/YYYY`, on amendments followed by ` (Amendment N)`. The words are spread over several lines of source |
| Filer | `<h2 class="filedReport">` | courtesy title, name, then `(Last, First)`: `The Honorable Rick Scott (Scott, Rick)` |
| Filing time | `<p class="muted"><strong class="noWrap">` | an icon, then `Filed MM/DD/YYYY @ H:MM AM` or `PM` |
| Certifications | two disabled, ticked checkboxes named `filing_certified` and `filing_cannot_be_edited` | fixed sentences; the second says that a filed report cannot be edited and that corrections are made by an electronic amendment |
| Summary | an `<h3>` with an icon and the word `Transactions`, then a `ul.unstyled.list-inline` | `(7 transactions total)`, `4 Self`, `0 Joint`, `3 Spouse`, `0 Dependent Child`; with one row: `(1 transaction total)` |
| Table | one `<table class="table table-striped">` in `div.table-responsive`, caption `List of transactions added to this report` | header cells `#`, `Transaction Date`, `Owner`, `Ticker`, `Asset Name`, `Asset Type`, `Type`, `Amount`, `Comment`; nine `<td>` per row |

Counts over the 36 pages:

- Courtesy title: `The Honorable` on 25 pages, `Mr.` on 9, `Mrs.` on 1, `Ms.` on 1.
- The filing time is printed without minutes when it is on the full hour: `Filed 07/24/2026 @ 3
  PM` (1 page).
- The stated total equals the number of table rows on every page.
- The `#` column counts down: the first row of a page with N rows is numbered N, the last 1.
  Transaction dates are in descending order on 30 pages and not on 6, so "newest first" is usual
  but not a rule.
- The filer heading holds both name forms of the search row, the name as filed and, in
  brackets, the display name: `Mr. Thomas H Tuberville (Tuberville, Tommy)`, `Mr. James Conley
  Justice II (Justice II, James Conley)`, `The Honorable A. Mitchell McConnell Jr. (McConnell,
  A. Mitchell Jr.)`. A suffix follows the last name without the comma the search row has.

### 6.3 Cells and the values seen

193 rows on 36 pages:

| Column | Form | Values and counts |
|---|---|---|
| `#` | integer | 1 to N within a report |
| Transaction Date | `MM/DD/YYYY` | |
| Owner | text | `Joint` 91, `Spouse` 73, `Self` 27, `Child` 2. The summary line calls the last one `Dependent Child`; the cell says `Child` |
| Ticker | `--`, or a link | `--` alone 119; a link alone 73; `--`, a line break and a link 1 (the exchange row, section 6.4). The link is `<a href="https://finance.yahoo.com/quote/MSFT" target="_blank">MSFT</a>`, with the tag broken over two lines after `href` |
| Asset Name | text, then optional detail blocks | see below |
| Asset Type | text | `Stock` 85, `Municipal Security` 38, `Other` 37, `Corporate Bond` 27, `Non-Public Stock` 6 |
| Type | text | `Purchase` 93, `Sale (Full)` 63, `Sale (Partial)` 36, `Exchange` 1 |
| Amount | text | `$1,001 - $15,000` 90, `$15,001 - $50,000` 35, `$50,001 - $100,000` 10, `$100,001 - $250,000` 28, `$250,001 - $500,000` 19, `$500,001 - $1,000,000` 9, `$1,000,001 - $5,000,000` 1, `Over $50,000,000` 1 |
| Comment | `--`, or free text | `--` 149; text 44, for example `Dividend reinvestment`, `IRA`, `Underlying asset of Fidelity Brokerage Account` |

The asset cell holds the asset's name as its own text. Below the name there can be
`<div class="text-muted">` blocks of `<em>Label:</em> value` pairs:

| Labels | Rows | On |
|---|---|---|
| `Rate/Coupon:` and `Matures:` in one block, separated by `<br>`: `Rate/Coupon: 5.0%`, `Matures: 2043-01-01` | 65 | every `Municipal Security` and `Corporate Bond` row |
| `Company:` in one block and `Description:` in the next: `Company: Bank of America Corporation (Charlotte, NC)`, `Description: Equity Index-Linked Note` | 41 | the 6 `Non-Public Stock` rows and 35 of the 37 `Other` rows. The 2 `Other` rows without any block are Treasury bills |

Tickers and asset types:

- All 74 linked symbols are on rows typed `Stock`. 60 different symbols occur. Exchange-traded
  funds (`IVV`, `HYG`) and a mutual fund (`RNWGX`) are typed `Stock` as well.
- Symbols are what the filer entered. `BRK.B` is the only one with a dot; `FWONK` and `COLPAL`
  also occur. Nothing on the page says whether a symbol is a valid exchange symbol.
- 11 of the 85 `Stock` rows have nothing but `--` in the ticker cell. 4 of them carry the symbol
  in front of the asset name instead (`AAPL - Apple Inc. - Common Stock`, `EA - Electronic Arts
  Inc`). 1 is named by its symbol alone: its asset name is `WBD` (a capture that is not in the
  repository). The other 6 have no symbol anywhere: 4 rows of one structured note, `Nestle ADR`
  and `Otis Worldwide Corporation Common Stock`.

### 6.4 The exchange row

One row in the sample has the type `Exchange` (fixture `ptr_exchange_row.html`). Both the ticker
cell and the asset cell hold two lines, separated by `<br/>`: first what was given up, then what
was received.

| Cell | First line | Second line |
|---|---|---|
| Ticker | `--` | a link with the text `AMCR` |
| Asset Name | `BERY - Berry Global Group, Inc. (Exchanged)` | `Amcor plc Ordinary Shares (Received)` |

**DESIGN**: `asset_name` joins the lines with ` / `; `details["tickers"]` and
`details["assets"]` keep them line by line (`[None, "AMCR"]`). `ticker` is the one linked symbol
when exactly one line has a symbol, as here, and `None` with a warning when two lines do. A row
with two linked symbols was not seen (**OPEN**).

### 6.5 Dates and clocks on the page

- The stamp `Filed MM/DD/YYYY @ H:MM AM/PM` carries no time zone. It is **US Eastern time**. The
  evidence: on the 33 original reports whose pages were captured, the stamp's date always equals
  column 4 of the search row, and the link-text date of the search row is either the same day (31
  pages) or the next day (2 pages, stamps `08/08/2026 @ 8:05 PM` and `12/02/2026 @ 11:32 PM`).
  The latest stamps that stayed on the same day are `10/07/2026 @ 6:13 PM` and `12/09/2026 @
  6:39 PM`. So the clock of the link text runs ahead of the clock of the stamp by at least 3 h
  55 min and less than 5 h 47 min in summer, and by less than 5 h 21 min in winter. Eastern time
  against UTC (4 h in summer, 5 h in winter) fits; Central time against UTC (6 h in winter) does
  not.
- The date in the `<h1>` of an original report is the Eastern filing day: it equals column 4 on
  all 33 original pages, including the 2 whose link text names the next day.
- On the 3 amendment pages the `<h1>` date equals the link-text date: the date of the report
  being amended (section 5.5).
- Transaction dates are plain dates.

**DESIGN**: `filed_at` is the stamp converted from US Eastern time to UTC with the time zone
database (`America/New_York`), precision `minute`: `Filed 12/02/2026 @ 11:32 PM` becomes
`2026-12-03T04:32:00Z`, `Filed 08/08/2026 @ 8:05 PM` becomes `2026-08-09T00:05:00Z`, `Filed
07/24/2026 @ 3 PM` becomes `2026-07-24T19:00:00Z`.

### 6.6 A report id that does not exist

With the agreed session, `GET /search/view/ptr/00000000-0000-0000-0000-000000000000/` and the
same id on the paper route both answered `302` with `Location: /search/` and an empty body.
Without the agreement the same URLs redirect to `/search/home/` (section 4), and so does an id
that is not a uuid at all (`/search/view/ptr/not-a-uuid/`, **V1**): the gate answers before the
id is looked at.

**DESIGN**: `fetch` raises `SenateNotFound` for the `302` to `/search/` and does not retry. It
only ever requests `https://efdsearch.senate.gov/search/view/ptr/<uuid>/` or the same under
`paper`; a `ReportRef` with any other URL is refused before a request is made.

**OPEN**: whether a real id on the wrong route (an electronic report's id under
`/search/view/paper/`) and a report the site has removed (section 2 quotes its retention rules)
answer the same way.

### 6.7 Paper filing page

`GET /search/view/paper/<uuid>/`, 2 pages captured (fixture `paper_scanned_4_pages.html`):

- `200`, title `eFD: View Report`, `<h1>` `Filing Document - Print View`, 19,831 and 31,066
  bytes.
- One `<img class="filingImage" alt="filing document">` per scanned page, 4 and 9 images. The
  `src` is on another host:
  `https://efd-media-public.senate.gov/media/2026/2/000/000/000000513.gif`. Every image path has
  the shape `/media/NNNN/N/NNN/NNN/NNNNNNNNN.gif`.
- Captions `Page N of M`, rotation controls, and a "Printer-Friendly" link to
  `/search/print/paper/<uuid>/`.
- No filer name, no "Filed" stamp, no table: nothing on the page can be read as a transaction.
  The filer and the filing day are known only from the search row.
- Neither page carries the injected script tag.

The search rows of paper filings look different too: `["RICHARD ", "BLUMENTHAL", "Senator",
...]`, an upper-case name with a trailing space and an office string without a name. All 10 paper
rows of the 12 months belong to that one filer, who also files electronically.

**DESIGN**: a paper filing becomes a report with `paper=True`, no rows, the name and day of the
search row (`filed_precision` `date`), and the image URLs in `extra["images"]`. The images are
not downloaded and not read. **OPEN**: what the media host and the print route answer, and to
whom. Neither was requested.

### 6.8 What the parser makes of a page (DESIGN)

`parse_ptr_page` returns a `PtrReport`; its rows are `PtrRow` (`src/insiderdesk/sources/ptr.py`).

| Field | Taken from | Notes |
|---|---|---|
| `filer_name` | the `<h2>` | without the courtesy title and without the `(Last, First)` part, which go to `extra["courtesy_title"]` and `extra["filer_last_first"]` |
| `filed_at`, `filed_precision` | the stamp | section 6.5 |
| `extra["report_date"]`, `extra["amendment"]` | the `<h1>` | |
| `extra["stated_total"]` | the summary line | |
| `row` | `#` | kept as text |
| `tx_date` | Transaction Date | `YYYY-MM-DD` |
| `owner`, `owner_raw` | Owner | `self`, `spouse`, `joint`, `child` |
| `ticker` | Ticker | the linked symbol, upper case, as printed. `None` for `--`, and for a cell in markup that was not seen (with a warning) |
| `asset_name` | Asset Name | the cell's own text |
| `details` | detail blocks | keys `rate_coupon`, `matures`, `company`, `description`; `ticker_in_name` when a stock row has no linked symbol but its name starts with one (`AAPL - ...`) or is one (`WBD`); `ticker_raw` and `asset_raw` with the text of a cell that was not understood |
| `asset_type`, `asset_type_raw` | Asset Type | `Stock` is `stock`; a type that contains "option" would be `option` (not seen); every other type is `other`. The site's own word is kept in `asset_type_raw`. A type other than the five of section 6.3 also gives a warning |
| `tx_type`, `tx_type_raw` | Type | `purchase`, `sale_full`, `sale_partial`, `exchange` |
| `amount_min`, `amount_max`, `amount_raw` | Amount | `$15,001 - $50,000` is 15001 and 50000; `Over $50,000,000` is 50000001 and no maximum |
| `comment` | Comment | `None` for `--` |

`ticker` is only ever the symbol from the ticker column. The symbol found in a name is offered
separately, because the filer did not put it in the column and nothing confirms it.

What the parser refuses, and what it only notes:

- It raises `SenateError`, and returns nothing, when the page is not an electronic report page
  (another title or heading, the agreement page, the 404 page, the search page), when there is
  not exactly one table with the nine header cells above, when the page ends before its
  closing `</html>` tag, or when it holds a `&#` that `html.parser` cannot read as a reference
  or cannot be parsed at all (section 2.1). A lapsed session or a changed layout must never read
  as "a report with no transactions", and a body cut off inside the last cell, which still has
  nine cells and the stated number of rows, must never read as a shorter value. The paper filing
  page and the agreement page are checked for their closing tag and their references in the same
  way.
- It records a warning and still returns the rest for: an owner, transaction type or amount it
  does not know, an asset type other than the five of section 6.3, a date it cannot read, a row
  with another number of cells (skipped), a row count that differs from the stated total, a
  heading or stamp it cannot read, a ticker cell with text that is neither `--` nor a symbol,
  and an asset cell without a name.
- Markup the sample did not have in the ticker and asset cells is never dropped silently. A
  ticker cell that holds a `<div>` or a link without text gives no ticker, because a symbol may
  be hidden in it; the warning names what was found, and the cell's text is kept in
  `details["ticker_raw"]`. An asset cell that holds a `<div>` other than `div.text-muted` keeps
  its whole text in `details["asset_raw"]`, with a warning; only `div.text-muted` blocks are
  read as details. Any other element in either cell is read as part of the cell's text.
- An asset type it has not seen still gets a type by the rule of the table above, so a label
  that only resembles a known one (`Common Stock`) becomes `other`, not `stock`; the warning
  says so. An amount bracket it has not seen parses like the others, without a warning, if it
  has the form `$A - $B` or `Over $A`.

Over the whole sample (36 electronic pages, 2 paper pages, 9 search answers) the parsers
produced no warning.

### 6.9 Not seen (OPEN)

- Asset types other than the five of section 6.3: no stock option, no cryptocurrency, no fund
  type of its own. For an option, nothing is known about how strike, expiry or the underlying
  symbol are printed. The parser records a warning for each such row (section 6.8).
- The amount brackets between `$1,000,001 - $5,000,000` and `Over $50,000,000`. From the form's
  other brackets they would be `$5,000,001 - $25,000,000` and `$25,000,001 - $50,000,000`; that
  wording was not seen.
- A report without any transaction row, and how its summary and table look. The parser accepts a
  page that states 0 transactions and has no table, or an empty table.
- An exchange with a linked symbol on both lines.
- Whether an amendment repeats every row of the report it amends or lists only the corrected
  rows. No report was captured together with its amendment.
- Whether a report page can change after filing. The page itself says a filed report cannot be
  edited; the same page was never fetched twice.

## 7. Bot defences, rate limits, manners

Verified (V1):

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

Verified (V2):

- Session 2 sent 52 requests in 4.5 minutes with the same User-Agent, one cookie jar for the
  whole session (so the `bm_*` cookies were returned every time) and no JavaScript. Within a run
  of requests they were 1 to 2 s apart; the 38 report pages took 59 s. All 52 were answered by
  the application: 49 x 200 and 3 x 302 (the agreement submission and the two probes with an id
  that cannot exist). No challenge page, no CAPTCHA, no 429, no edge refusal.
- The injected script is on the search form page and on all 36 electronic report pages as well.
  Its path there is `/Xt2zhCNdY4wM9si-UQ/rhLuQr3f/TVwBGXI5AQ/Di/0WOVdWbBV6AQ?v=<uuid>`: the last
  two segments differ from session 1.
- The edge made no visible difference between a client with the agreed session and one without.

**OPEN**: behaviour over hours or days of polling, any limit on search requests, whether
returning the `bm_*` cookies matters (session 1 mostly did not return them, session 2 always
did; both were served).

Manners (**DESIGN**):

- An honest User-Agent that names the tool: `insiderdesk/<version> (public filings monitor)`, or
  the operator's `INSIDERDESK_USER_AGENT`. Never a browser's.
- One request at a time, at least 2 s apart (`HOST_MIN_INTERVAL` in `src/insiderdesk/http.py`).
- The session's cookies are kept and stored. The HTTP layer has one cookie jar for all hosts.
  `bm_*` cookies are scoped to `.senate.gov`, so they would also be sent to any other
  `senate.gov` host the tool contacted. Today it contacts no other.
- If the edge ever refuses (section 4.1, last row), stop for a day. Never disguise the client.

## 8. Polling strategy (DESIGN, built on the V1 and V2 facts above)

What the source does on its own (`SenateEFD` in `src/insiderdesk/sources/senate.py`):

1. Nothing is sent while the feed is off. `enabled()` answers `(False, reason)`, and `discover`
   and `fetch` raise before any request. The feed is off without the opt-in, while the site's
   agreement text is not the accepted one, and for 24 hours after a refusal.
2. The session is kept. The host's cookies are written to the store (`senate_efd_session`) after
   every handshake, so a restart begins with the data request and not with a handshake. The
   agreement is submitted again only when the site says it is not in effect (the answers of
   section 4), and at most once per `discover` or `fetch` call.
3. Redirects are never followed, and every answer is classified before it is parsed.
4. Nothing is retried inside a call except the one retry that follows a handshake or a reload of
   the CSRF cookie. A transport error or a 5xx ends the call; the next poll is the retry.
5. A `discover` call is one request for up to 100 matching reports. A `fetch` call is one
   request.

What the caller (CONGRESS RADAR) is expected to do:

1. Call `discover(since)` with a date a few days before the newest filing it has stored, not
   with today's date. Three reasons, all from section 5: the filter's time zone is unknown; an
   evening filing carries two different dates; and it is unknown whether a report shows up in
   the search at once. The extra rows cost nothing, because the answer is one small request
   either way.
2. Identify reports by `report_id` and fetch only the ones it has not stored. Never rely on a
   row's position or on the order among rows of one day.
3. Fetch each new electronic report once and keep the result. Report pages have no validators
   to re-check against.
4. Treat an amendment as a report of its own: it has its own id, its own filing day, and
   `amendment` and `original_report_date` say what it amends. Its transactions can be years old
   (section 5.5), so the day an amendment is filed says nothing about when the trades happened.
   Whether its rows repeat the amended report is unknown (section 6.9), so rows of an amendment
   must not be counted as new trades without comparing them with the original.
5. Keep paper filings as "filed, not readable". They have no rows.
6. Show the operator the reason from `enabled()` when the feed is off.

Cadence: `SENATE_POLL_SECONDS`, default 900 s, never below 120 s. The same cadence around the
clock and on all seven days: in the sample, filings were stamped between 6:53 AM and 11:32 PM
Washington time (30 of 36 between 8 AM and 6 PM), and 10 of the 156 filings of the year were
made on a Saturday or a Sunday.

What a day costs at the default cadence: 96 searches, plus one page per new report (156 in the
12 months measured, 146 of them electronic, so fewer than one a day on average and at most 9 on
one day), plus two requests for each new handshake. That is about 100 requests a day. Session 2
sent half that many in under five minutes without any refusal, but that says nothing about what
the edge makes of a client that returns every 15 minutes for weeks: point 3 of the open list.

A first run that wants the past year: `discover` with a date 12 months back is 2 requests, and
fetching the 156 report pages at 2 s each takes a little over five minutes.

What production sends that no capture sent (the site accepted all of it when the client itself
ran on 2026-12-13: section 11, step 1):

- the User-Agent of section 7 instead of `insiderdesk-dev/0.1 (public filings research tool)`;
- `Accept-Encoding: gzip, deflate` on every request. Session 2 sent none; session 1 sent
  `gzip, deflate, br` once and got gzip back;
- a first search directly after the agreement, without loading `GET /search/` (section 3.2).

## 9. Volume, lag, filer identity (V2)

Measured by the searches of 2026-12-13, about 04:38 UTC.

Volume:

| Measure | Value |
|---|---|
| PTRs the site listed in total (the search with the ignored date filter) | 2,442 |
| PTRs filed from 12/13/2025 to the capture | 156 |
| of those, electronic | 146 (93.6 %) |
| of those, paper | 10 (6.4 %), all by one filer |
| of those, amendments | 17 (10.9 %): 16 first amendments, 1 second amendment; none on paper |
| PTRs filed from 11/13/2026 to the capture | 11 |
| Days with at least one filing | 108; 31 of them with more than one; at most 9 on one day |
| By weekday, Monday to Sunday | 30, 28, 34, 22, 32, 3, 7 |

By month of filing: December 2025 (from the 13th) 3; 2026: January 19, February 10, March 16,
April 10, May 17, June 12, July 12, August 27, September 10, October 7, November 9, December (to
the 13th) 4.

The site's own coverage statement (section 2) explains the total: reports filed from 2012, a
senator's reports for six years after leaving Congress, a candidate's for one year after the
candidacy ends. Reports therefore leave the site over time, and 2,442 is what was listed on that
day, not everything ever filed.

Filers:

- The 156 rows belong to 32 people under 33 spellings: the one paper filer appears in upper case
  on paper rows and in normal case on electronic rows.
- Every electronic row has an office string that ends in `(Senator)`; paper rows say `Senator`.
  No former senator and no candidate filed a PTR in the 12 months, although the search did not
  filter on filer type. How such rows look is **OPEN**.
- Reports per filer: median 3, maximum 28.
- A row has no filer id. The same person is matched by name, and the names need care:

| First (column 0) | Last (column 1) | Display (column 2) | What it shows |
|---|---|---|---|
| `Thomas H` | `Tuberville` | `Tuberville, Tommy (Senator)` | legal first name with an initial in column 0, the name in use in column 2 |
| `Rafael E` | `Cruz` | `Cruz, Ted (Senator)` | the same |
| `Bernie` | `Moreno` | `Moreno, Bernardo (Senator)` | the other way round: the short form in column 0 |
| `M. Michael` | `Rounds` | `Rounds, Mike (Senator)` | a leading initial |
| `A. Mitchell` | `McConnell, Jr.` | `McConnell, A. Mitchell Jr. (Senator)` | suffix after a comma in column 1 |
| `Angus S` | `King, Jr.` | `King, Angus (Senator)` | suffix in column 1, none in column 2 |
| `William F` | `Hagerty, IV` | `Hagerty, Bill (Senator)` | the same, with a numeral |
| `James Conley` | `Justice, II` | `Justice II,  James Conley (Senator)` | two spaces in column 2 |
| `Jerry` | `Moran,  ` | `Moran, Jerry (Senator)` | a trailing comma and spaces in column 1 |
| `RICHARD ` | `BLUMENTHAL` | `Senator` | a paper row: upper case, trailing space, no name in column 2 |

12 of the 156 rows needed their names cleaned of trailing spaces or a trailing comma.
**DESIGN**: the source passes the names on cleaned and keeps the raw strings; matching a filer to
the roster of members (last name, first name or the name in use, state) is the caller's job.

Filing lag: the day the report was filed (column 4) minus the transaction date, for the 158 rows
of the 33 original reports among the 36 captured pages. Amendments are left out, because they
are filed long after the trades (section 5.5).

| Measure | Days |
|---|---|
| minimum | 1 |
| 10th percentile | 13 |
| median | 28 |
| mean | 31.8 |
| 90th percentile | 43 |
| maximum | 465 |

Percentiles are by nearest rank; with linear interpolation the 10th percentile would be 13.7 and
the 90th still 43. 113 of the 158 rows were filed within 30 days of the trade and 155 within 45
days. The 3 rows filed later took 157, 208 and 465 days. The 36 pages are not a random sample:
they are the most recent filings plus pages picked for their variety, so these figures describe
the sample and are an estimate for the feed.

What the 193 rows hold for a tool that follows stock trades: 74 rows are typed `Stock` and have a
linked symbol (38 %). 20 of those are purchases. 30 of the 74 are in a bracket of $15,001 or
more, and 4 of those are purchases. Bonds, non-public stock and other assets make up 108 rows.

## 10. Edge cases found, with fixtures

Found in session 1 (**V1**):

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

Found in session 2 (**V2**):

| Case | Where to see it |
|---|---|
| A date the search cannot read is ignored: the answer is every PTR on the site | `search_bad_date_filter_ignored.json` |
| Page size capped at 100; a 12-month search needs two pages | `search_12mo_page1.json`, `search_12mo_page2.json` |
| No match: an ordinary answer with an empty list | `search_empty_result.json` |
| The date in a row's link text is the UTC day, one day after the date column for an evening filing | `ptr_filed_late_evening_utc_next_day.html`, `ptr_exchange_row.html` and their rows in `search_12mo_page1.json` |
| An amendment's link text and heading carry the date of the amended report, not its own | `ptr_amendment_1.html`, `ptr_amendment_2.html` |
| Names with suffixes, initials, trailing commas and spaces; an upper-case paper row | `search_12mo_page1.json`; `ptr_non_public_stock_over_50m.html`, `ptr_one_row_stock_sale.html` |
| A filing time without minutes (`@ 3 PM`) | `ptr_filed_stamp_without_minutes.html` |
| Courtesy titles other than `The Honorable` | `ptr_courtesy_title_mrs.html`, `ptr_courtesy_title_ms.html`, `ptr_filed_stamp_without_minutes.html` |
| An exchange: two lines in the ticker cell and in the asset cell | `ptr_exchange_row.html` |
| A stock row whose ticker cell is `--` while the name starts with the symbol | `ptr_ticker_inside_asset_name.html`, `ptr_one_row_stock_sale.html` |
| A stock row named by its symbol alone (`WBD`), with `--` in the ticker cell | not in the repository; `tests/test_senate.py` builds the row from a fixture |
| Stock rows without a symbol anywhere | `ptr_filed_late_evening_utc_next_day.html`, `ptr_amendment_2.html` |
| Exchange-traded funds typed `Stock`; Treasury bills typed `Other` without a detail block | `ptr_treasury_bills_and_bond_etfs.html` |
| Bond rows with coupon and maturity; owner `Child` | `ptr_municipal_bonds_self_and_spouse.html`, `ptr_corporate_bonds_child_owner.html` |
| Non-public stock with `Company` and `Description`; the open-ended top bracket | `ptr_non_public_stock_joint_1m_5m.html`, `ptr_non_public_stock_over_50m.html` |
| A long report: 33 rows, each with a comment | `ptr_longest_33_rows.html` |
| A trade reported 465 days later; another 208 days later | `ptr_exchange_row.html`, `ptr_non_public_stock_joint_1m_5m.html` |
| Comments with HTML entities (`&amp;`) | `ptr_filed_stamp_without_minutes.html` |
| The ticker link's tag is broken over two source lines | every `ptr_*.html` with a linked symbol |
| A paper filing: images only | `paper_scanned_4_pages.html` |
| A report id that does not exist: 302 to `/search/` | no body to store; replayed in `tests/test_senate.py` |
| An eFD page that is neither a report nor the agreement | `search_form_page.html` |

## 11. Runbook: what was run on 2026-12-13 and what remains

Every step below needs the operator's own opt-in (`SENATE_EFD_ACCEPT_AGREEMENT=true` in their
environment), because each one uses an agreed session. Keep the manners of section 7. Save raw
responses outside the repository first, treat them as untrusted data, and add to
`tests/fixtures/senate/` and its `MANIFEST.md` only what a test needs, with token values
replaced.

What the runbook of the first session asked for, and what became of it:

| Step | State |
|---|---|
| Submit the agreement form with redirects off; record status, `Location`, cookies | done, **V2** (section 3.2) |
| Submit it without the checkbox field, and with `prohibition_agreement=0` | not run (**OPEN**) |
| `GET /search/` with the session; read the inputs and the table script | done, **V2** (section 5.1) |
| Search: 30-day baseline; `length` 25, 100, 200; `start` 0 and 100; with and without the order fields; date bounds on a known filing; an empty result; a malformed date | done, **V2** (section 5) |
| Search: other report types, filer types, states, name fragments; a missing field; the same page again after some minutes | not run (**OPEN**) |
| Collect the link HTML of electronic, paper and amended rows | done, **V2** (section 5.3) |
| Count the PTRs of 12 months; electronic and paper share | done, **V2** (section 9) |
| Fetch varied electronic pages and paper pages; write golden files from the raw HTML | done, **V2**: 36 and 2 pages (section 6, `MANIFEST.md`) |
| Try a conditional request on a report page | not applicable: the pages carry no validator (**V2**) |
| Filing lag | done, **V2** (section 9) |
| Session lifetime; answers of a lapsed session | not run (**OPEN**) |
| An agreed-session request for an id that cannot exist | done, **V2** (section 6.6) |
| Watch for a change in edge behaviour | done for 52 requests, none seen (**V2**); sustained polling **OPEN** |

What remains, in the order that settles the most:

1. **Run the client once against the site.** `pytest -m live tests/test_senate.py` with the
   opt-in set runs `test_live_search_and_one_report`: a handshake, a 30-day search and one report
   page, about four requests, through `SenateEFD` itself. The test is skipped without the opt-in.
   **Done on 2026-12-13**: it passed, and so did two passes of the desk with the opt-in set, so
   the site accepts the three things production does differently from the captures (end of
   section 8).
2. **Time zone of the date filter.** Two searches on a filing made late in the evening,
   Washington time. Report `2c6aa6e3-1d8d-4ac5-a68a-f9b181eec9f1` was filed on 12/02/2026 at
   11:32 PM Eastern, which is 04:32 on 12/03/2026 in UTC. Search with
   `submitted_start_date=12/02/2026 00:00:00` and `submitted_end_date=12/02/2026 23:59:59`, then
   with both dates on `12/03/2026`. The search that returns the report names the clock: the first
   means Eastern time, the second UTC. If neither does, test other offsets on the same report.
   Afterwards `DATE_SLACK_DAYS` in `senate.py` can be set to what the answer requires.
3. **Session lifetime.** Create a session, note the time, and send one `GET /search/` after an
   idle period; repeat with fresh sessions for 30 minutes, 2 hours and 24 hours, because each
   request may itself keep a session alive. When a session has lapsed, send all three kinds of
   request with it (search page, data request, report page), compare the answers with section 4,
   and send `GET /search/home/` with it once to learn what an agreed and a lapsed session get
   there. In production the same figure collects by itself: `senate_efd_agreement_accepted` is
   rewritten at every handshake, and the log line "agreement ... accepted for a new session"
   marks each one.
4. **Sustained polling.** Run the feed at the default cadence for at least a week. Record the
   number of requests per day and every `senate_efd_paused` record with its `X-Request-ID`. The
   client stops by itself at the first refusal; do not restart it to see what happens next.
5. **Asset types and amount brackets not seen.** They show up in stored rows before they show up
   anywhere else: list the distinct `asset_type_raw` and `amount_raw` values of stored Senate rows
   and compare with section 6.3. An unseen asset type also leaves a warning on its report. For
   each new value, save the page as a fixture, write its golden file from the raw HTML and extend
   the test that lists the value sets (`ASSET_TYPES_SEEN` in `senate.py` as well, for a new asset
   type). An option row needs a decision on how its terms go into `details`.
6. **Smaller points**, when a session is open anyway: the two invalid agreement submissions; one
   search per other report type and filer type; one report together with its amendment (to see
   whether the amendment repeats the rows); the same first page twice some minutes apart.

## 12. Open points

The four that matter for running the feed:

| Point | What is not known | What the code does meanwhile |
|---|---|---|
| 1. Session lifetime | How long `sessionid` lasts, idle and absolute. Whether a lapsed session answers exactly as in section 4. What the home page answers to a session, agreed or lapsed | Does not predict expiry. Keeps the session until the site answers as in section 4, then makes one handshake and one retry. If the site asks for the agreement again right after one, it pauses for 24 hours instead of submitting again |
| 2. Time zone of the date filter | Whether `submitted_start_date` is read in US Eastern time, in UTC or otherwise | `discover` accepts rows filed up to one day before `since` and refuses older ones. Callers ask from a few days back and identify reports by id |
| 3. Sustained polling | Any rate limit; what the edge does with a client that returns for days; what a refusal looks like | 2 s between requests, 900 s between polls by default. Any answer below 500 that is not one of the known ones, any 4xx included, counts as a refusal: one day of silence, no retry, no disguise. A 5xx or a transport failure only ends the call |
| 4. Asset types and amount brackets not in the sample | The labels of other asset types (options, cryptocurrency and whatever else the form offers); how an option's terms are printed; the wording of the brackets between $5,000,001 and $50,000,000 | An unseen asset type becomes `other`, or `option` if its label contains that word, with the site's label kept and a warning on the report. An unseen bracket of the usual form parses by the same rule; anything else gives no amount and a warning. No test covers these against a real page |

Smaller open points:

- Agreement form: whether `prohibition_agreement` must be `1`; the answer to an invalid
  submission (section 3.2).
- CSRF: the untested variants of section 3.3.
- Search: other report types and filer types; state, name and `office_id` filters; a missing
  field; an empty start date; order among rows of one day over time; whether a report is listed
  at the moment it is filed (sections 5.2, 5.4, 5.7).
- Rows of former senators and of candidates (section 9).
- Amendments: on which clock the amended report's date is; whether an amendment repeats all rows
  (sections 5.5, 6.9).
- Report pages: whether the `Referer` is needed; an id on the wrong route; a removed report; a
  report without rows; an exchange with two linked symbols (sections 6.1, 6.6, 6.9).
- Paper filings: the media host and the print route (section 6.7).

What became of the unverified points U1 to U20 of the first session:

| Point | State after session 2 |
|---|---|
| U1 response to the agreement POST | resolved, **V2** (3.2) |
| U2 session cookie: name, attributes, lifetime | name and attributes resolved, **V2** (3.2); lifetime **OPEN** |
| U3 lapsed session answers like a never-agreed client | **OPEN** |
| U4 whether the agreement must be accepted again after some time | **OPEN**, part of the lifetime question |
| U5 CSRF variants | **OPEN**; the two combinations in use are **V2** |
| U6 request parameters of the search | resolved for the PTR search, **V2** (5.2); filters other than report type and dates not exercised |
| U7 report type and filer type codes | resolved, **V2** (5.1); only `[11]` and `[]` were sent |
| U8 date filter: format, bounds, time zone | format and time of day resolved, **V2** (5.2); time zone **OPEN** |
| U9 page size cap, paging, ordering, stability among equal dates | resolved, **V2** (5.2, 5.4); stability over time **OPEN** |
| U10 JSON shape, columns, the date column | resolved, **V2** (5.3, 5.5) |
| U11 link HTML of electronic, paper and amended rows | resolved, **V2** (5.3) |
| U12 error shapes for bad input | a malformed date is ignored, **V2** (5.2); a missing field **OPEN** |
| U13 structure of electronic report pages | resolved for everything that occurred, **V2** (6.2 to 6.5); options and the other unseen values **OPEN** |
| U14 paper filing pages and their images | page resolved, **V2** (6.7); the images were deliberately not requested |
| U15 answer for an unknown report id | resolved, **V2** (6.6) |
| U16 caching headers on report pages and search answers | resolved, **V2** (section 1) |
| U17 PTR count of 12 months; electronic and paper share | resolved, **V2** (section 9) |
| U18 filing lag | resolved on the sample, **V2** (section 9) |
| U19 filer identity and name forms | resolved for sitting senators, **V2** (section 9); former senators and candidates **OPEN** |
| U20 rate limit, sustained polling, treatment of agreed sessions | no difference seen for an agreed session in 52 requests, **V2**; the rest **OPEN** |

## Appendix A. The hypotheses of the first session, checked on 2026-12-13

Before session 2 these were assumptions from older knowledge of the site and from the project
brief. Each is now confirmed or corrected by what session 2 observed (**V2**).

| Hypothesis | Result |
|---|---|
| H1. A successful agreement POST answers 302 to `/search/` and sets a session cookie named `sessionid` | **Confirmed.** The cookie has no expiry attribute (3.2) |
| H2. The search page sends a DataTables 1.10 server-side request with the listed fields plus `draw`, `columns[i][...]`, `order[0][column]`, `order[0][dir]`, `search[value]` | **Confirmed** for what the page is set up to send (5.1). **Corrected** for what the endpoint needs: `draw`, `columns[...]` and `search[value]` are not needed, and the `order` fields are optional (5.2) |
| H3. `report_types` and `filer_types` are bracketed lists in a string; 11 is the PTR code; other report codes 7, 10, 14, 15; filer codes 1, 4, 5 | **Confirmed.** The codes were read from the form (5.1); only `[11]` and `[]` were sent |
| H4. Dates are `MM/DD/YYYY HH:MM:SS`; an empty string means no bound | **Confirmed** for the format and for an empty end date. An empty start date was not sent. **Added**: a date in another format is ignored without an error (5.2) |
| H5. The answer is JSON `{"draw", "recordsTotal", "recordsFiltered", "data", "result"}`; each row is five strings: first name, last name, a combined filer and office string, an HTML link, a date `MM/DD/YYYY`. Page sizes up to 100 work | **Confirmed.** 100 is a hard cap: 200 returns 100 rows (5.2, 5.3) |
| H6. The link is `/search/view/ptr/<uuid>/` for electronic reports and `/search/view/paper/<uuid>/` for scanned ones, with the text `Periodic Transaction Report for MM/DD/YYYY`; amendments carry `(Amendment N)` | **Confirmed**, with a **correction** about the date in the text: it is the UTC day of filing, which can be one day after the date column, and for an amendment it is the date of the amended report (5.5) |
| H7. An electronic PTR page has a title heading, a filer heading "The Honorable ... (Last, First)", a line "Filed MM/DD/YYYY @ H:MM AM/PM" without a time zone, and one table with the nine columns, `--` where a ticker or comment is absent, ranges such as `$1,001 - $15,000` | **Confirmed**, with **corrections**: the courtesy title is `Mr.`, `Mrs.` or `Ms.` on 11 of 36 pages; a time on the full hour has no minutes; the stamp is US Eastern time; a ticker is a link, not plain text; an exchange has two lines in two cells; the asset cell can hold detail blocks; the top bracket reads `Over $50,000,000` (6.2 to 6.5) |
| H8. Paper filing pages show page images served from a separate media host | **Confirmed**: `efd-media-public.senate.gov`, GIF images, one per page (6.7) |
