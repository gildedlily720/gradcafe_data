# Roster of Congress and the committee map (`insiderdesk.sources.legislators`)

Ground truth for the roster that CONGRESS RADAR uses to answer three questions about the filer of a
periodic transaction report: is this a sitting member and which one (`Roster.match`), what is
their title (`Member.role`), and does one of their committees oversee the industry of the company
they traded (`Roster.committee_match`). Everything in sections 1 and 6 was observed or read on
**2026-12-13** unless a sentence says otherwise; section 9 lists what could not be verified.

* Code: `src/insiderdesk/sources/legislators.py`; committee map: `src/insiderdesk/data/committee_sectors.yaml`.
* Tests: `tests/test_legislators.py` (offline except one test marked `live`).
* Fixtures and golden files: `tests/fixtures/legislators/` (`MANIFEST.md` there lists every file
  with its URL, fetch time, original size, trimming and sha256).

Legislators' names appear below because they appear in the public roster and in the public
disclosure indexes; documents are referred to by number only.

## 0. Status

| Part | State |
|---|---|
| Data source layout, caching and conditional requests | verified on 2026-12-13 (section 1) |
| Matching of every House PTR index row and every Senate search reference in the fixtures | 1,027 House rows and 156 Senate references, no unknown, no ambiguous, every non-exact match checked by hand (section 5) |
| Committee map | 62 entries (53 specific, 9 broad) and 26 codes left unmapped with a reason (25 committees and one subcommittee); every line cites the official text it rests on, and a sector is limited to SIC codes wherever the text covers only part of it (section 6) |
| `load_roster` | conditional GETs whose validators must be the ones stored with the snapshot, one stored snapshot, fallback with one warning, no mixed snapshot even after a refresh cut short by an error, a shutdown or a kill; a few unreadable legislator records are left out and named instead of failing the refresh (section 3) |
| The 120th Congress (2027-01-03) | handled from the data and the date; tested at 2027-01-02, 2027-01-04 and 2027-02-15 (section 4) |

44 requests were made for this work, all on 2026-12-13 between 06:01 and 06:27 UTC, no faster than
about one per second per host, with `User-Agent: insiderdesk-dev/0.1 (public filings research tool)`: the four data
files, five conditional-request experiments, two requests to the fallback host and 33 requests for
official jurisdiction texts (House and Senate rules, committee and subcommittee pages). Every answer
was the expected 200, 301, 302, 304 or 404; there was no refusal. No request went to any sec.gov
host, to `disclosures-clerk.house.gov` or to `efdsearch.senate.gov`: the House and Senate references
used for the matching proofs are the committed fixtures of those sources. The one `live` test
(`test_live_the_four_files_have_the_shapes_this_module_reads`, four requests) was not run in this
session to save the request budget; its shape checks were run offline against the unslimmed
downloads of 2026-12-13 and pass, and its code path was run against a local replay of them.

## 1. The data set

The roster is the public `unitedstates/congress-legislators` data set, read from its GitHub Pages
site `https://unitedstates.github.io/congress-legislators/` (`BASE_URL`). No key, cookie or
registration is needed.

### 1.1 The four files (fetched 2026-12-13, 06:01:37 to 06:01:41 UTC)

| File | Records | Bytes (uncompressed) | On the wire (gzip) | Last-Modified | ETag |
|---|---|---|---|---|---|
| `legislators-current.json` | 539 legislators: 439 House (433 Representatives and the 6 non-voting members for AS, DC, GU, MP, PR, VI), 100 Senate | 1,470,654 | 132,803 | Wed, 02 Dec 2026 19:24:00 GMT | `W/"6b107050-1670be"` |
| `legislators-historical.json` | 12,232 legislators | 13,484,000 | 1,263,508 | Wed, 02 Dec 2026 19:24:00 GMT | `W/"6b107050-cdbfe0"` |
| `committees-current.json` | 49 committees (23 House, 21 Senate, 5 joint) with 181 subcommittees | 74,732 | 14,124 | Wed, 02 Dec 2026 19:24:02 GMT | `W/"6b107052-123ec"` |
| `committee-membership-current.json` | 230 committee and subcommittee codes, 3,915 seats | 482,605 | 46,141 | Wed, 02 Dec 2026 19:24:02 GMT | `W/"6b107052-75d2d"` |

Every answer carried `Content-Type: application/json; charset=utf-8`, `Cache-Control: max-age=600`,
`Access-Control-Allow-Origin: *` and `Server: GitHub.com`, and came through a Varnish cache.

### 1.2 Fields the module reads

* Legislator: `id.bioguide`; `name.first`, `middle`, `last`, `suffix`, `nickname`,
  `official_full`; `other_names[].first/middle/last` (former names); `terms[]` with `type`
  (`rep` or `sen`), `start`, `end`, `state`, `district` (House; 0 for at-large seats and the
  non-voting members), `party`; `leadership_roles[]` with `title`, `chamber`, `start`, `end`.
  Everything else (addresses, social media, ids at other services) is dropped by `slim_legislator`.
* Committee: `type` (`house`, `senate`, `joint`), `name`, `thomas_id`, `subcommittees[].name` and
  `.thomas_id`. A subcommittee's code is its parent's `thomas_id` followed by its own two-digit
  `thomas_id` (`HSAS` + `25` = `HSAS25`); the membership file uses the same codes.
* Membership: an object from committee or subcommittee code to seats, each with `name`, `party`
  (`majority` 2,173 seats, `minority` 1,742), `rank`, `bioguide` and, for 615 seats, `title`. The
  titles published on 2026-12-13 were `Ranking Member` (219), `Chairman` (145), `Ex Officio` (118),
  `Chair` (79), `Vice Chair` (36), `Vice Chairman` (12), `Chairwoman` (4), `Cochairman` (1) and
  `Vice Chairwoman` (1). They are copied as published; chair or ranking member is read from them
  (`Chair*`, `Cochair*`, `Ranking*`; `Vice ...` and `Ex Officio` are not).

### 1.3 Dates

Term dates are calendar days. Consecutive terms touch: a House term ends on 2027-01-03 and the next
one starts on 2027-01-03. `Roster.in_office` counts the first and the last day of a term, so on a
hand-over day both the outgoing and the incoming legislator are in office. The data set itself shows
this: Kevin Hern's House term (OK-1) ends on 2026-11-30 and Hern's Senate term starts on 2026-11-30, the
day Alan Armstrong's Senate term ends. Days are compared in Washington time (`to_eastern`).

### 1.4 How current the data was on 2026-12-13

* The site was last rebuilt on 2026-12-02 (all four `Last-Modified` values are within two seconds).
* 439 House seats (of 441, counting the non-voting members) and 100 Senate seats were held on
  2026-12-13 according to the terms; every legislator in the current file was in office that day.
* Last term ends in the current file: 472 on 2027-01-03, 33 on 2029-01-03, 33 on 2031-01-03, and
  one on 2026-12-15 (Jon Husted, OH). Nine legislators left in 2026 and are in the historical file,
  the latest on 2026-11-30.
* Committee seats: 432 people sit on House committees, one of whom (Kevin Hern) no longer sits in
  the House; 99 people sit on Senate committees, all of them senators (Hern has no Senate seat
  yet). This is the "share of seated people who left" that section 4 uses: 1 of 432 and 0 of 99.

### 1.5 Caching and conditional requests (5 experiments on `committees-current.json`)

| Request | Answer |
|---|---|
| `If-None-Match: W/"6b107052-123ec"` (the ETag just received) | 304, no body |
| `If-Modified-Since: Wed, 02 Dec 2026 19:24:02 GMT` | 304 |
| both headers | 304 |
| `If-None-Match: W/"6b107050-123ec"` (a different ETag) | 200, full body |
| a different ETag together with the matching `If-Modified-Since` | 200, full body |

The ETag is weak and is the file's modification time and uncompressed size in hexadecimal
(`0x6b107052` is 2026-12-02 19:24:02 UTC, `0x123ec` is 74,732 bytes). Since a site build gave all four
files the same modification time, the ETags will change whenever the site is rebuilt, even for a file
whose content did not change (an inference from the four `Last-Modified` values, not observed across
a rebuild). The module therefore decides whether the content changed from a digest of the content,
not from the ETag (section 3). `insiderdesk.http.Http` sends both validators it stored for a URL;
as the table shows, a stale ETag makes the server answer 200, never a wrong 304.

### 1.6 The fallback host

`https://raw.githubusercontent.com/unitedstates/congress-legislators/main/committees-current.json`
answered 404 and `.../main/committees-current.yaml` answered 200: the `main` branch holds the YAML
sources only, the JSON files exist only on the Pages site. The module therefore has no fallback URL;
it follows a redirect from the Pages site to `raw.githubusercontent.com` (or within the Pages site)
and to no other host (section 3).

## 2. What the module keeps

`load_roster` slims the files before storing them; a slimmed file is still a valid input, which is
how the test fixtures were made.

* `current`: every legislator of `legislators-current.json`, slimmed (`slim_legislator`).
* `departed`: the legislators of `legislators-historical.json` whose last term ended on or after
  `departed_cutoff(today)`, the start of the Congress before the one in session (2023-01-03 until
  2027-01-02, 2025-01-03 from 2027-01-03). Former members file reports for months after leaving;
  keeping two to four years of departures is a judgement with a wide margin. On 2026-12-13 that is
  175 of the 12,232 historical records. A legislator who disappears from both files between two
  refreshes is kept as departed with the stored record (nobody vanishes from the roster because
  the two files were published at different moments).
* `committees` and `membership`: the fields of section 1.2 only.

Store layout (all JSON):

| Key or table | Content |
|---|---|
| kv `legislators:snapshot` (`KV_SNAPSHOT`) | `v` (format version 1), `id` (sha256 of the content below), `fetched_at` (when this content was first downloaded), `membership_seen` (when the committee file's content was first seen), `files` (per file: sha256, bytes, ETag, Last-Modified), `current`, `departed`, `committees`, `membership` |
| kv `legislators:meta` (`KV_META`) | `snapshot` and `published` (the snapshot id), `fetched_at`, `checked_at` (the last download or 304), `source`, `congress`, `has_committees`, `files`, `counts` (members, house, senate, departed, with_committees), `skipped` (one message per legislator record left out because it cannot be read, as in `describe()["skipped"]`; empty on 2026-12-13) |
| table `members` | one row per legislator of the current file, for the terminal: bioguide, name, chamber, state, district, party, committee codes, and `details` (first, last, role, leadership, seats with code, name, title, side, rank). The roster is always rebuilt from the kv snapshot, never from this table. |

`Roster.as_of` is `checked_at`, the last time the source confirmed the content, so an old `as_of`
means that refreshes are failing; `describe()["fetched_at"]` is when the content last changed.

## 3. `load_roster(http, store, *, now=utcnow, max_age_hours=24.0)`

1. A stored snapshot whose `checked_at` is less than `max_age_hours` old is used as it is: no request.
2. Otherwise the four files are asked for in order with conditional GETs (`Http.get(...,
   conditional=True, follow_redirects=False)`); `Http` sends the ETag and Last-Modified it stored
   for the URL and records the new ones as soon as a file comes back in full, before the module
   has stored anything.
   * Before each request the validators `Http` keeps for the URL are compared with the ETag and
     Last-Modified the stored snapshot recorded with that file's content (`_same_validators`).
     When they differ, or no snapshot is stored, or the file was sent with neither, the URL's
     validators are forgotten and the file is asked for without them. Validators recorded by a
     refresh that stopped before writing its snapshot (an error, a task cancelled at shutdown, a
     killed process) therefore never earn a 304 for content that was not stored; the file is
     downloaded again. A 304 to a request sent without validators is refused (`LegislatorsError`).
   * A 304 reuses the stored part of the snapshot for that file.
   * Redirects are followed by hand: at most `MAX_REDIRECTS` (2) hops, `https` only, and only to
     `unitedstates.github.io` and `raw.githubusercontent.com` (`ALLOWED_HOSTS`). Any other
     Location is refused with the host named in the error.
3. The new snapshot is built and the roster it describes is constructed before anything is
   written. A file that is not JSON or not of the expected type is refused whole, and so are the
   committee files whenever one of their records cannot be read. A legislator record that cannot
   be read (no bioguide, no name, no terms, a term with no usable type, state, district or date, a
   field of the wrong type) is left out of the roster instead and named: `Roster.skipped` (per
   file), `describe()["skipped"]` and a note in `describe()["notes"]`, the meta's `skipped`, one
   warning in the log ("N legislator records of <BASE_URL> cannot be read and are left out of the
   roster: ..."), and a sentence appended to the `how` of every `unknown` match, since the filer
   may be one of the records left out. The two legislator lists are refused whole
   (`_check_readable`) when fewer than `MIN_PLAUSIBLE_LEGISLATORS` (400) legislators in office can
   be read (Congress has 541 seats and the file of 2026-12-13 listed 539, so this only catches a
   truncated or wrong file), or when more than `MAX_UNREADABLE_SHARE` (2 percent, a judgement:
   about ten records of the current file) of the records of either list cannot be read, which
   points at a change of format rather than a few bad records. The files of 2026-12-13 had no
   unreadable record.
4. Only then are the snapshot (if its content digest changed, or if the validators of a file
   changed while its content slimmed to the same records, so that the next refresh can trust a 304
   for it), the `members` table (if the content changed or was never written there) and the meta
   written. `fetched_at` moves only when the content changed; `checked_at` moves on every
   successful refresh, including one where all four files answered 304.

Failures. Any `HTTPError` (including `HostBlocked`, the client's cool-down after a refusal, which is
never retried around) or `LegislatorsError` during a refresh leaves the store as it was:

* the validators `Http` recorded for files that came back in full during the failed refresh stay
  in its cache, but they are not the ones stored with the snapshot, so the next refresh sends those
  requests without validators and downloads the files again instead of trusting a 304 for content
  that was never stored (step 2). The same holds when the refresh does not fail but is cut short:
  a task cancelled at shutdown (`asyncio.CancelledError`) or a killed process, where no `except`
  clause runs. A partial refresh therefore never produces a mixed snapshot, now or later;
* with a snapshot stored, `load_roster` logs one warning (`roster refresh from <BASE_URL> failed
  (<reason>); using the snapshot of <checked_at>`) and returns the stored roster, whose `as_of` is
  the old `checked_at`;
* with nothing stored, it raises `LegislatorsError` ("The roster of Congress could not be loaded
  from <BASE_URL> and no earlier copy is stored: <reason>").

A `ConfigurationError` from the client is not caught: it means the request could not be identified
correctly, which no fallback can fix.

## 4. The Congress in session, committee assignments and 2027-01-03

The 120th Congress convenes on **2027-01-03** (20th Amendment: January 3 of every odd year;
`congress_start(120)`). `congress_for(day)` is the Congress whose two years contain the day; the
119th runs from 2025-01-03 to 2027-01-02. The roster judges the following on the day it is read
(Washington time), so a roster kept in memory across January 3 notices the new Congress.

* `calendar`: `congress_for(today)`.
* `Roster.congress`: the latest Congress in which a term of a legislator in the current file began,
  taken from the data; only a roster with no terms at all falls back to the calendar.
* `stale` (`describe()`): the data's Congress is behind the calendar, i.e. no published term of a
  sitting legislator began in the Congress in session.
* `Roster.has_committees`: False while the committee file cannot be used for a chamber that has
  members. For each chamber the reasons are checked in this order, and the first one found is the
  `why` that `committee_match` returns (with `level` None) for every member of that chamber:
  1. the committee file seats nobody of that chamber ("... the roster's committee file seats nobody
     in the House.");
  2. the data is stale ("... the roster still describes the 119th Congress.");
  3. the committee file's content has not changed since a day before the Congress in session
     convened (`membership_seen`, kept in the snapshot: "... the roster's committee file has not
     changed since 2026-12-13, before the 120th Congress convened on 2027-01-03.");
  4. more than `STALE_SEAT_SHARE` (5 percent) of the people it seats in that chamber no longer sit
     there ("... 31 of the 432 people the committee file seats in the House no longer sit there, so
     it still describes the previous Congress.", from a test that moves 30 of them out). On 2026-12-13 the share was 1 of 432 and 0 of 99;
     5 percent is a judgement between that and the change an election brings.

  Every sentence starts with "Committee assignments for the 120th Congress are not published
  yet". Checks 3 and 4 both look for a committee file left over from the previous Congress: the
  first works when the snapshot saw the file before January 3, the second when it did not (a first
  load in January).

What happens, step by step (each line is a test in `tests/test_legislators.py`):

| When | What the data set shows | What the roster says |
|---|---|---|
| until 2027-01-02 | the 119th Congress | `congress` 119, `has_committees` True; matching and committee matches as on 2026-12-13 |
| 2027-01-03 | terms that end on 2027-01-03 still cover the day | the calendar says 120 while the data says 119: `stale`, `has_committees` False. Members whose term ends that day are still `sitting` |
| from 2027-01-04, files not yet updated | the old terms ended on 2027-01-03 | `congress` 119, `stale`. A report filed after January 3 by a legislator who is still in the current file but has no published term covering the day matches **former, `provisional=True`**, with a `how` that says the data set has not published a term for the day and the report should be looked at again; a House seat with no holder that day resolves to its last holder in the same way. `committee_match` returns `level` None with the stale reason |
| new terms published, committee file not yet | returning members have a term from 2027-01-03; departed members moved to the historical file | `congress` 120, not stale. Returning and new members are `sitting`; departed members are `former` (not provisional). `has_committees` stays False: the committee file seats nobody (if emptied), has not changed since before January 3 (`membership_seen`), or seats too many people who left |
| committee file republished (content first seen after January 3) | the 120th Congress's assignments | `has_committees` True; committee matches resume, newcomers included |

The bot (`bots/congress.py`, `CongressRadar._undecided` and `_hold`) does not judge the rows of a
report while the roster leaves the filer open: an `unknown` or `ambiguous` answer, a `provisional`
one, or a snapshot last confirmed more than `ROSTER_LAG_DAYS` (3) days before the filing date. The
report waits as a placeholder that says why and is asked again each time `Roster.as_of` changes,
with no time limit, for as long as the source lists it. No report is dismissed as filed by a
former member, or as not filed by a member, just because the data set is a few days behind.

`Roster.in_office(bioguide, day)` counts both ends of a term: Jon Husted (OH, term ending
2026-12-15) is in office on 2026-12-15 and not on 2026-12-16; Kevin Hern is in the House on
2026-11-30 (the last day there) and in the Senate from the same day.

## 5. Matching a report to a legislator (`Roster.match(ref, report=None)`)

The guiding rule: a wrong match is far worse than `unknown`. When the records cannot decide, the
answer is `unknown` or `ambiguous`, never the likeliest candidate. Every rule beyond plain equality
is named in `MemberMatch.rules` and explained in `MemberMatch.how`, which is stored with the filing.

### 5.1 Names

Names are folded before comparison: lower case, accents removed (`Sánchez` = `Sanchez`), apostrophes
removed (`D'Esposito` = `DEsposito` = `Desposito`), every other non-alphanumeric character a space
(`Hyde-Smith` = `Hyde Smith`), suffixes (`Jr`, `Sr`, `II`, `III`, ...) and courtesy titles (`Hon`,
`Dr`, ...) dropped, wherever they are printed. Surnames are also equal when written together
(`De La Cruz` = `DeLaCruz`).

A legislator's surnames are the published `last`, then the last word of `official_full` when the
official full name ends differently (`Darline Graham`, published surname `Graham Nordone`), then the
surnames of `other_names` (former names). Their given names are `first`, `middle`, `nickname`, the
other words of `official_full` and the first names of `other_names`.

| Surname fit | Meaning | Rule |
|---|---|---|
| exact | equal to the published surname | none |
| alternate | equal to the surname of the official full name or a former name | `alternate_surname` |
| split | a double surname split across the fields: Last `Delaney`, First `April McClain` for `McClain Delaney` | `double_surname` |
| partial | one part of a double surname, the rest not printed | `partial_surname` |

| First-name fit (best first) | Meaning | Rule |
|---|---|---|
| equal | one printed given name is a published one | none |
| prefix | one of three letters or more starts the other (`Mitch` / `Mitchell`) | `given_prefix` |
| nickname | a pair of the diminutive table (`Jim` / `James`, `Lizzie` / `Elizabeth`) | `given_nickname` |
| alias | the alias table, one entry, with its record: Jake Ellzey printed as `John Kevin` (House index 2025, documents 10075218 and 30026875) | `alias` |
| similar | a two-letter short form (`Ro` / `Rohit`) or the same first three letters | `given_similar` |
| none | nothing fits: the first name **contradicts**, unless it is an initial that agrees (`J.` / `James`) | |

### 5.2 House references

The House index prints the filer's Last and First names and the state and district (`StateDst`,
`CA11`; district `00` for at-large seats and the non-voting members, `AK00`, `DC00`). In order:

1. **The seat.** The legislator holding the printed seat on the filing date is the filer when the
   surname fits and the first name does not contradict (a short form, diminutive or similar first
   name is enough here and adds no rule, an alias still adds `alias`). If another legislator who
   held that seat at any time fits at least as well (a parent and child, a spouse succeeding a
   late spouse), the answer is `ambiguous`. Two holders on a hand-over day who both fit: `ambiguous`.
2. **The seat's last holder.** If nobody holds the seat on the filing date and its last holder is
   still in the current file and fits, that holder is the filer, as `former` and provisional
   (section 4).
3. **Names printed differently on the seat.** The holder of the printed seat on the filing date is
   also accepted when the First field ends with their surname and starts with their first name,
   with another name in the Last field (`surname_in_first`: `Arenholz, Ashley Hinson` on IA02 for
   Ashley Hinson), or when every printed word, at least two, is one of their published names in another
   order (`name_words`: `Amata, Aumua` for Aumua Amata Coleman Radewagen, AS-AL).
4. **The printed state.** Otherwise (`seat_mismatch`, or `no_seat` when no seat is printed) the
   House members of the printed state in office that day are searched by surname and first name.
   The first name must fit as equal, prefix, nickname or alias; a merely similar first name only
   when that member is the only one with the surname. One candidate: matched; several: `ambiguous`.
5. **Everybody who ever sat in the House** (former members, members now in the Senate): accepted
   when the person held the printed seat at some time and the first name does not contradict, or
   when the first name fits as equal, prefix, nickname or alias and the person sat for the printed
   state. One candidate: matched (`former`, or `sitting` with `other_chamber` when they now sit in
   the Senate); several: `ambiguous`; none: `unknown`.

### 5.3 Senate references

The Senate search shows the first and last name and an office column (`Tuberville, Tommy
(Senator)`), never a state, so a surname alone is never accepted: a reference with no first name is
`ambiguous` when several senators in office that day have the surname and `unknown` otherwise. The
first names from the search row, the office column and, when given, the report itself are pooled.
The senators in office on the filing date are searched first (the first name must fit as for the
House state search); then every senator in the roster, serving or departed. House members are never
searched: without a state, a namesake in the House could not be told apart. Two serving senators
with the same surname (Rick Scott and Tim Scott) are told apart only by the first name. A reference
for Tina Smith also fits Cindy Hyde-Smith in part (`Smith` is one part of `Hyde Smith`); the exact
surname fit is preferred and the first name must fit too, so each is matched with no rule.

`sitting` and `former` are decided by the published terms on the filing date (today in Washington
when the reference has no date).

### 5.4 Proofs: every House PTR row and every Senate reference in the fixtures

`tests/fixtures/legislators/expected/house_index_matches.json` holds the expected answer for every
PTR row (FilingType P) of `tests/fixtures/house/index/2025FD.zip` and `2026FD.zip`, matched as of
its filing date; `senate_search_matches.json` the same for every reference of the Senate search
fixtures. The test runs the matcher on all of them and compares each row.

| | exact | by rule | by alias | former | unknown | ambiguous | total |
|---|---|---|---|---|---|---|---|
| House PTR rows | 997 | 27 | 0 | 3 | 0 | 0 | 1,027 |
| Senate references | 149 | 7 | 0 | 0 | 0 | 0 | 156 |

"Exact" means `sitting` with no rule. 24 of the 997 House rows print a first name that differs
from the published one without contradicting it, on the right seat; they are listed below as well.
Every row that is not a plain exact match was checked by hand against the roster records:

| Who (bioguide) | Rows | Answer | Printed | Why it is right |
|---|---|---|---|---|
| April McClain Delaney (M001232) | 19 | sitting, `double_surname` | `Delaney, April McClain`, MD06 | MD-6 is held by April McClain Delaney, published surname `McClain Delaney`; the Clerk splits it across Last and First |
| Rich McCormick (M001218) | 8 | sitting, `seat_mismatch` | `McCormick, Richard Dean Dr`, GA06 | McCormick held GA-6 until 2025-01-03 and holds GA-7 since; the Clerk still prints GA06. `Richard Dean` are the published first (official full name) and middle names, and McCormick is the only Georgia member with the surname |
| Kathy Manning (M001135) | 2 | former, `seat_mismatch` | `Manning, Kathy`, NC06 | the last term (NC-6) ended on 2025-01-03; the reports were filed on 2025-01-27 and 2025-04-21 |
| Michael Waltz (W000823) | 1 | former, `seat_mismatch` | `Waltz, Michael`, FL06 | the last term (FL-6) ended on 2025-01-20 (resigned); filed on 2025-01-23 |
| Ro Khanna (K000389) | 23 (counted as exact) | sitting | `Khanna, Rohit`, CA17 | seat and surname exact; `Rohit` does not contradict the published `Ro` |
| Lizzie Fletcher (F000468) | 1 (counted as exact) | sitting | `Fletcher, Elizabeth`, TX07 | seat and surname exact; `Elizabeth` / `Lizzie` is a pair of the diminutive table |
| Mitch McConnell (M000355) | 5 | sitting, `given_prefix` | `A. Mitchell`, `Jr.` in the last-name field | `Mitch` is a short form of `Mitchell`; the suffix is dropped |
| Jim Banks (B001299) | 2 | sitting, `given_nickname` | `James`, office column `Banks, James E. (Senator)` | `James` / `Jim` is a pair of the diminutive table |

Without the `similar` fit the 23 Khanna rows came out `unknown`, and without `lizzie` in the
diminutive table so did the Fletcher row. The limits on `similar` (never enough on its own in a
search: only on the printed seat, or for the only candidate with the surname) keep it from deciding
between two people.

Further cases in the tests, beyond the fixture rows: accents, apostrophes (Anthony D'Esposito,
sitting in 2024 and former in 2025, in four spellings), hyphens, suffixes in either field,
two-word and joined surnames; a contradicting first name is never overruled by the seat (`William
Khanna` on CA17 is `unknown`); same-surname seat holders (the Grijalva seat with a blank first name
is `ambiguous`); the hand-over day; Kevin Hern's House report after the move to the Senate; the
Rick Scott / Tim Scott pair; Lindsey Graham and the Graham who sits since 2026-07-14; a reference
from another source (`unknown`).

### 5.5 Cross-check with the separate recon

The separate recon agent's golden tables in `tests/fixtures/congress/expected/` were compared with
this matcher (cross-check only; nothing was copied from them): `house_index_2026_to_bioguide.json`
153 of 153 rows agree, `house_index_2025_hard_cases_to_bioguide.json` 89 of 89 agree, and
`senate_names_to_bioguide.json` 33 of 33 agree. The recon's starter alias table has one entry,
`amata|aumua||AS00` -> R000600; this module reaches the same answer without an alias, through
`name_words` on the printed seat, and keeps its own alias table for the one case no rule covers
(Ellzey).

## 6. The committee map (`src/insiderdesk/data/committee_sectors.yaml`)

### 6.1 How it was made

Every committee and subcommittee code of `committees-current.json` was considered against the
official text of its jurisdiction, read on 2026-12-13 (the `documents` section of the file names
each one with its URL):

* House Rule X clause 1, paragraphs (a) to (t), read in full from the PDF of the Rules of the House
  for the 119th Congress (`houserules119thupdated.pdf`).
* Senate Rule XXV paragraph 1 from rules.senate.gov. The page renders the paragraph letters as an
  ordered list, so the letters (a) to (p) cited in the file follow the list order.
* Subcommittee jurisdictions where the committee publishes them: the House Appropriations
  subcommittee jurisdiction PDF (119th Congress, approved January 23, 2025), House Armed Services
  Rule 4, the Senate Armed Services subcommittees page (headed "118th Congress subcommittees" but
  listing the current members; read as published), the pages of five Energy and Commerce
  subcommittees, four Transportation and Infrastructure subcommittees, the Natural Resources
  Subcommittee on Energy and Mineral Resources, and the subcommittee pages of Ways and Means, HELP
  and Senate Commerce.
* The Senate Appropriations jurisdiction page and the Senate Finance subcommittees page name their
  subcommittees without describing what each covers; the entries resting on them read the
  industry from the subcommittee's name alone (section 9).

Rules applied (each a judgement, written into the file's header as well):

* **Conservative.** A sector is listed only when the text names that industry, its products or its
  regulator. Nothing is stretched: Judiciary is not "technology", Veterans' Affairs is not
  "healthcare", Homeland Security is not "transportation".
* **Sector keys are exactly the keys of `insiderdesk.sectors.SECTORS`.** Where the text covers only
  part of a sector, the link is limited to SIC ranges (`sic:`): "commodity exchanges" makes House
  Agriculture count for SIC 6231 (security and commodity exchanges), not for all of finance;
  "housing" makes Financial Services and Senate Banking count for operators of dwellings
  (6513-6515), not for all of real estate. A trade in an issuer outside those ranges, or with no
  SIC, is not covered by that link.
* **A SIC code that joins a named industry with others is left out.** SIC 3760-3769 joins space
  vehicle makers with guided missile makers, 6798 holds every real estate investment trust whatever
  it owns, 6221 holds commodity trusts and pools (gold and bitcoin trusts) as well as commodity
  brokers, and 6200 holds exchanges together with brokers and dealers (CME Group files under 6200).
  A text that names only one of the joined industries does not count for the code; each sentence
  that leaves one out says so.
* **Broad.** Committees whose power reaches every sector (spending, budget, tax, the House floor,
  oversight of all of government) are `level: broad`, with no sector list and one sentence: House
  and Senate Appropriations and Budget, Ways and Means, Finance, Rules, Oversight and Government
  Reform, and Homeland Security and Governmental Affairs.
* **Unmapped.** A committee with no industry named in its text is not an entry; it is listed under
  `unmapped` with the reason. Every full committee of the committee file is either an entry or
  unmapped (a test checks this, and that every code exists in the committee file).
* **Subcommittees** are entries only where the text read gives them a narrower industry
  jurisdiction than the full committee. In the committee file of 2026-12-13 all 2,572 subcommittee
  seats belonged to members of the full committee, so a member of an unlisted subcommittee keeps
  the full committee's link. What an unlisted subcommittee loses is its leadership: its chair or
  ranking member is not counted as chair or ranking member, because the map does not say what the
  subcommittee covers; the committee match names that title in its `why` instead (section 6.3).
  282 chair and ranking seats were on unlisted subcommittees on 2026-12-13 (for example Andy Barr,
  Chairman of the Financial Services Subcommittee on Financial Institutions, `HSBA20`).
* Each sector sentence quotes or closely paraphrases the text; it is shown to the user as the "why"
  of a committee match.

The loader (`parse_committee_map`) refuses invalid YAML, duplicate keys, unknown keys at any level,
an unsupported version, sector keys outside `SECTORS`, duplicate codes, a code both mapped and
unmapped, a `source` that is not among the documents, an unknown level, an entry with neither
sectors nor a `why` or with both, an empty sentence, malformed or backwards SIC ranges, and a
`read` value that is not a date; each case has a test.

### 6.2 What it contains

62 entries: **53 specific** (15 full committees and 38 subcommittees) and **9 broad**; **26 codes
unmapped**, each with its reason: 25 committees and one subcommittee, `HSAP19` (Commerce, Justice,
Science appropriations), whose only link (NASA, read as space vehicle makers) was dropped because SIC
3760-3769 joins them with guided missile makers. Together the 62 entries and the 25 unmapped
committees cover all 49 full committees.

| Code | Committee | Level | Sectors | Source |
|---|---|---|---|---|
| `HSAG` | House Committee on Agriculture | specific | agriculture_food; financials (SIC 6231); materials (SIC 2870-2879) | house_rule_x, Rule X, clause 1(a) |
| `HSAP` | House Committee on Appropriations | broad | every sector, as broad | house_rule_x, Rule X, clause 1(b) |
| `HSAS` | House Committee on Armed Services | specific | defense | house_rule_x, Rule X, clause 1(c) |
| `HSBU` | House Committee on the Budget | broad | every sector, as broad | house_rule_x, Rule X, clause 1(d) |
| `HSED` | House Committee on Education and Workforce | specific | services (SIC 8200-8299) | house_rule_x, Rule X, clause 1(e) |
| `HSIF` | House Committee on Energy and Commerce | specific | healthcare; energy; utilities (SIC 4910-4939, 4991); telecom_media (SIC 4800-4899) | house_rule_x, Rule X, clause 1(f) |
| `HSBA` | House Committee on Financial Services | specific | financials; real_estate (SIC 6513-6515) | house_rule_x, Rule X, clause 1(h) |
| `HSGO` | House Committee on Oversight and Government Reform | broad | every sector, as broad | house_rule_x, Rule X, clause 1(n) |
| `HSII` | House Committee on Natural Resources | specific | energy (SIC 1200-1399); materials (SIC 1000-1099, 1400-1499) | house_rule_x, Rule X, clause 1(m) |
| `HSRU` | House Committee on Rules | broad | every sector, as broad | house_rule_x, Rule X, clause 1(o) |
| `HSSY` | House Committee on Science, Space, and Technology | specific | defense (SIC 3720-3729) | house_rule_x, Rule X, clause 1(p) |
| `HSPW` | House Committee on Transportation and Infrastructure | specific | transportation (SIC 4000-4599); industrials (SIC 1600-1699) | house_rule_x, Rule X, clause 1(r) |
| `HSWM` | House Committee on Ways and Means | broad | every sector, as broad | house_rule_x, Rule X, clause 1(t) |
| `HSAP01` | House Committee on Appropriations, Subcommittee on Agriculture, Rural Development, Food and Drug Administration, and Related Agencies | specific | agriculture_food; healthcare; financials (SIC 6231) | house_appropriations_subcommittees, Subcommittee on Agriculture, Rural Development, Food and Drug Administration, and Related Agencies |
| `HSAP02` | House Committee on Appropriations, Subcommittee on Defense | specific | defense | house_appropriations_subcommittees, Subcommittee on Defense |
| `HSAP10` | House Committee on Appropriations, Subcommittee on Energy and Water Development and Related Agencies | specific | energy; utilities (SIC 4910-4919, 4930-4939, 4991) | house_appropriations_subcommittees, Subcommittee on Energy and Water Development and Related Agencies |
| `HSAP23` | House Committee on Appropriations, Subcommittee on Financial Services and General Government | specific | financials; telecom_media (SIC 4800-4899) | house_appropriations_subcommittees, Subcommittee on Financial Services and General Government |
| `HSAP07` | House Committee on Appropriations, Subcommittee on Labor, Health and Human Services, Education, and Related Agencies | specific | healthcare; services (SIC 8200-8299) | house_appropriations_subcommittees, Subcommittee on Labor, Health and Human Services, Education, and Related Agencies |
| `HSAP20` | House Committee on Appropriations, Subcommittee on Transportation, Housing and Urban Development, and Related Agencies | specific | transportation (SIC 4000-4599); real_estate (SIC 6513-6515) | house_appropriations_subcommittees, Subcommittee on Transportation, and Housing and Urban Development, and Related Agencies |
| `HSAS25` | House Committee on Armed Services, Subcommittee on Tactical Air and Land Forces | specific | defense | house_armed_services_rules, Rule 4, Subcommittee on Tactical Air and Land Forces |
| `HSAS28` | House Committee on Armed Services, Subcommittee on Seapower and Projection Forces | specific | defense | house_armed_services_rules, Rule 4, Subcommittee on Seapower and Projection Forces |
| `HSAS29` | House Committee on Armed Services, Subcommittee on Strategic Forces | specific | defense | house_armed_services_rules, Rule 4, Subcommittee on Strategic Forces |
| `HSAS35` | House Committee on Armed Services, Subcommittee on Cyber, Information Technologies, and Innovation | specific | defense | house_armed_services_rules, Rule 4, Subcommittee on Cyber, Information Technologies, and Innovation |
| `HSIF14` | House Committee on Energy and Commerce, Subcommittee on Health | specific | healthcare; agriculture_food (SIC 2000-2099) | energy_commerce_health, Subcommittee jurisdiction as published on the committee page |
| `HSIF03` | House Committee on Energy and Commerce, Subcommittee on Energy | specific | energy; utilities (SIC 4910-4939, 4991) | energy_commerce_energy, Subcommittee jurisdiction as published on the committee page |
| `HSIF16` | House Committee on Energy and Commerce, Subcommittee on Communications and Technology | specific | telecom_media (SIC 4800-4899); technology | energy_commerce_communications, Subcommittee jurisdiction as published on the committee page |
| `HSIF17` | House Committee on Energy and Commerce, Subcommittee on Commerce, Manufacturing, and Trade | specific | autos | energy_commerce_commerce, Subcommittee jurisdiction as published on the committee page |
| `HSIF18` | House Committee on Energy and Commerce, Subcommittee on Environment | specific | materials (SIC 2800-2899) | energy_commerce_environment, Subcommittee jurisdiction as published on the committee page |
| `HSII06` | House Committee on Natural Resources, Subcommittee on Energy and Mineral Resources | specific | energy (SIC 1200-1399, 4600-4619, 4922-4923); materials (SIC 1000-1099, 1400-1499) | natural_resources_energy, Subcommittee jurisdiction as published on the committee page |
| `HSPW05` | House Committee on Transportation and Infrastructure, Subcommittee on Aviation | specific | transportation (SIC 4500-4599); defense (SIC 3720-3729) | transportation_aviation, Subcommittee jurisdiction as published on the committee page |
| `HSPW07` | House Committee on Transportation and Infrastructure, Subcommittee on Coast Guard and Maritime Transportation | specific | transportation (SIC 4400-4499) | transportation_coast_guard, Subcommittee jurisdiction as published on the committee page |
| `HSPW12` | House Committee on Transportation and Infrastructure, Subcommittee on Highways and Transit | specific | transportation (SIC 4100-4299); industrials (SIC 1600-1699) | transportation_highways, Subcommittee jurisdiction as published on the committee page |
| `HSPW14` | House Committee on Transportation and Infrastructure, Subcommittee on Railroads, Pipelines, and Hazardous Materials | specific | transportation (SIC 4000-4099); energy (SIC 4600-4619, 4922-4923) | transportation_railroads, Subcommittee jurisdiction as published on the committee page |
| `HSWM02` | House Committee on Ways and Means, Subcommittee on Health | specific | healthcare | ways_and_means_subcommittees, Subcommittee on Health, as published on the committee page |
| `SSAF` | Senate Committee on Agriculture, Nutrition, and Forestry | specific | agriculture_food; materials (SIC 2870-2879) | senate_rule_xxv, Rule XXV, paragraph 1(a) |
| `SSAP` | Senate Committee on Appropriations | broad | every sector, as broad | senate_rule_xxv, Rule XXV, paragraph 1(b) |
| `SSAS` | Senate Committee on Armed Services | specific | defense | senate_rule_xxv, Rule XXV, paragraph 1(c) |
| `SSBK` | Senate Committee on Banking, Housing, and Urban Affairs | specific | financials; real_estate (SIC 6513-6515); transportation (SIC 4111) | senate_rule_xxv, Rule XXV, paragraph 1(d) |
| `SSBU` | Senate Committee on the Budget | broad | every sector, as broad | senate_rule_xxv, Rule XXV, paragraph 1(e) |
| `SSCM` | Senate Committee on Commerce, Science, and Transportation | specific | telecom_media (SIC 4800-4899); transportation (SIC 4000-4599); energy (SIC 4600-4619, 4922-4923) | senate_rule_xxv, Rule XXV, paragraph 1(f) |
| `SSEG` | Senate Committee on Energy and Natural Resources | specific | energy; utilities (SIC 4910-4939, 4991); materials (SIC 1000-1099, 1400-1499) | senate_rule_xxv, Rule XXV, paragraph 1(g) |
| `SSEV` | Senate Committee on Environment and Public Works | specific | utilities (SIC 4940-4959); materials (SIC 2800-2899); industrials (SIC 1600-1699) | senate_rule_xxv, Rule XXV, paragraph 1(h) |
| `SSFI` | Senate Committee on Finance | broad | every sector, as broad | senate_rule_xxv, Rule XXV, paragraph 1(i) |
| `SSGA` | Senate Committee on Homeland Security and Governmental Affairs | broad | every sector, as broad | senate_rule_xxv, Rule XXV, paragraph 1(k) |
| `SSHR` | Senate Committee on Health, Education, Labor, and Pensions | specific | healthcare; services (SIC 8200-8299) | senate_rule_xxv, Rule XXV, paragraph 1(l) |
| `SSAP01` | Senate Committee on Appropriations, Subcommittee on Agriculture, Rural Development, Food and Drug Administration, and Related Agencies | specific | agriculture_food; healthcare | senate_appropriations, Subcommittee name as listed by the committee |
| `SSAP02` | Senate Committee on Appropriations, Subcommittee on Department of Defense | specific | defense | senate_appropriations, Subcommittee name as listed by the committee |
| `SSAP22` | Senate Committee on Appropriations, Subcommittee on Energy and Water Development | specific | energy; utilities (SIC 4910-4919, 4930-4939, 4991) | senate_appropriations, Subcommittee name as listed by the committee |
| `SSAP23` | Senate Committee on Appropriations, Subcommittee on Financial Services and General Government | specific | financials | senate_appropriations, Subcommittee name as listed by the committee |
| `SSAP18` | Senate Committee on Appropriations, Subcommittee on Departments of Labor, Health and Human Services, and Education, and Related Agencies | specific | healthcare; services (SIC 8200-8299) | senate_appropriations, Subcommittee name as listed by the committee |
| `SSAP24` | Senate Committee on Appropriations, Subcommittee on Transportation, Housing and Urban Development, and Related Agencies | specific | transportation (SIC 4000-4599); real_estate (SIC 6513-6515) | senate_appropriations, Subcommittee name as listed by the committee |
| `SSAS14` | Senate Committee on Armed Services, Subcommittee on Airland | specific | defense | senate_armed_services_subcommittees, Subcommittee on Airland, responsibilities as published |
| `SSAS13` | Senate Committee on Armed Services, Subcommittee on Seapower | specific | defense | senate_armed_services_subcommittees, Subcommittee on Seapower, responsibilities as published |
| `SSAS16` | Senate Committee on Armed Services, Subcommittee on Strategic Forces | specific | defense | senate_armed_services_subcommittees, Subcommittee on Strategic Forces, responsibilities as published |
| `SSAS15` | Senate Committee on Armed Services, Subcommittee on Readiness and Management Support | specific | defense | senate_armed_services_subcommittees, Subcommittee on Readiness and Management Support, responsibilities as published |
| `SSAS21` | Senate Committee on Armed Services, Subcommittee on Cybersecurity | specific | defense | senate_armed_services_subcommittees, Subcommittee on Cybersecurity, responsibilities as published |
| `SSCM33` | Senate Committee on Commerce, Science, and Transportation, Subcommittee on Aviation, Space, and Innovation | specific | transportation (SIC 4500-4599); defense (SIC 3720-3729) | commerce_subcommittees, Subcommittee jurisdiction as published on the committee page |
| `SSCM34` | Senate Committee on Commerce, Science, and Transportation, Subcommittee on Telecommunications and Media | specific | telecom_media (SIC 4800-4899) | commerce_subcommittees, Subcommittee jurisdiction as published on the committee page |
| `SSCM35` | Senate Committee on Commerce, Science, and Transportation, Subcommittee on Consumer Protection, Technology, and Data Privacy | specific | technology; financials (SIC 6330-6331) | commerce_subcommittees, Subcommittee jurisdiction as published on the committee page |
| `SSCM38` | Senate Committee on Commerce, Science, and Transportation, Subcommittee on Surface Transportation, Freight, Pipelines, and Safety | specific | transportation (SIC 4000-4299); energy (SIC 4600-4619, 4922-4923) | commerce_subcommittees, Subcommittee jurisdiction as published on the committee page, and its name |
| `SSFI10` | Senate Committee on Finance, Subcommittee on Health Care | specific | healthcare | finance_subcommittees, Subcommittee name as listed by the committee; Rule XXV paragraph 1(i) for the committee's health jurisdiction |
| `SSHR12` | Senate Committee on Health, Education, Labor, and Pensions, Subcommittee on Primary Health and Retirement Security | specific | healthcare | help_subcommittees, Subcommittee jurisdiction as published on the committee page |

Unmapped: `HSFA`, `HSHA`, `HSHM`, `HLIG`, `HSJU`, `HSSM`, `HSSO`, `HSVR`, `HSZS`, `HSQJ`, `HSAP19`, `SSFR`, `SSJU`, `SSRA`, `SSSB`, `SSVA`, `SLIA`, `SLIN`, `SLET`, `SPAG`, `SCNC`, `JCSE`, `JSEC`, `JSLC`, `JSPR`, `JSTX`

### 6.3 `Roster.committee_match(member, *, sector, sic=None)`

Returns `{"level", "committee", "committee_name", "sector", "why", "chair_or_ranking", "title"}`.
`level` is `specific`, `broad` or None; with None, `why` says why in plain words: the sector is not
known, the sector is not a key of `SECTORS`, the chamber's assignments are not usable (section 4),
the roster lists no seats for the member, or none of the member's seats covers the sector. Among the
member's seats that cover the sector, the one returned is chosen in this order:

1. specific before broad;
2. chair or ranking member before any other seat (vice chairs and ex-officio seats are other seats);
3. a subcommittee before its own full committee;
4. the order of the roster (the committee file's order of the member's seats).

`why` is the map's sentence for that committee and sector; `title` is the published title of the
seat. Seats are attached to a member only while they serve in the chamber of the committee (joint
committees count for both), so a House member who moved to the Senate carries no House seats.

`chair_or_ranking` and `title` are those of the seat returned. A member who chairs, or is ranking
member of, a subcommittee the map does not list matches through the full committee as an ordinary
member: the map does not say what that subcommittee covers, so its title is not counted (and the
scorer's chair or ranking bonus is not given). When the seat returned is not itself a chair or
ranking seat, `why` then adds one sentence naming the title that was not counted, for example
"Andy Barr is also Chairman of House Committee on Financial Services, Subcommittee on Financial
Institutions, which this map does not list, so that title is not counted."

### 6.4 Judgement calls worth knowing

* Partial sectors limited by SIC, each said in its sentence:
  * House and Senate Agriculture count for agricultural chemicals only (SIC 2870-2879) within
    materials. House Agriculture and the House agriculture spending subcommittee (`HSAP01`, which
    funds the Commodity Futures Trading Commission) count for security and commodity exchanges only
    (6231) within financials; gold and bitcoin trusts (6221) and exchanges filed under 6200 (CME
    Group) are not counted (section 6.1).
  * Science, Space, and Technology counts for aircraft makers only (3720-3729) within defense,
    from "civil aviation research and development" (Rule X clause 1(p)(3)); its space and NASA
    jurisdiction is not counted, because SIC 3760-3769 joins space vehicle makers with guided
    missile makers. The Commerce, Justice, Science spending subcommittee (`HSAP19`), whose only link
    was NASA, is unmapped for the same reason. The Aviation subcommittees (`HSPW05`, `SSCM33`)
    count for aircraft makers (3720-3729) within defense; `SSCM33`'s space policy is not counted.
  * Natural Resources counts for coal, oil and gas producers (1200-1399) and for mining (metals,
    other minerals) only: the one pipeline its clause names, the Trans-Alaska Oil Pipeline, is not
    read as the pipeline industry. Its Energy and Mineral Resources subcommittee (`HSII06`), whose
    page names rights-of-way for oil and natural gas pipelines, also counts for pipelines.
  * Utilities: Energy and Commerce, its Energy subcommittee and Senate Energy count for electric,
    gas and combined utilities and power producers (4910-4939, 4991), not for water, sewerage or
    refuse services; the two energy and water spending subcommittees for electric and combined
    utilities and power producers (4910-4919, 4930-4939, 4991); Environment and Public Works for
    water supply, sewerage, refuse and other sanitary services only (4940-4959), from solid waste
    disposal, water pollution and water resources. Its environmental regulation of nuclear energy
    is not counted, because SIC puts every electric utility in one code, whether it runs a nuclear
    plant or not.
  * Telecom and media: Energy and Commerce, its Communications and Technology subcommittee, the
    House financial services spending subcommittee (which funds the FCC), Senate Commerce and its
    Telecommunications and Media subcommittee count for communications services only (4800-4899),
    not for publishers, film studios or equipment makers.
  * Real estate: Financial Services, Senate Banking and the two transportation and housing
    spending subcommittees count for operators of apartment buildings, other dwellings and mobile
    home sites only (6513-6515), from "housing"; real estate investment trusts (6798) are not.
  * Transportation: Transportation and Infrastructure, Senate Commerce and the two transportation
    and housing spending subcommittees count for carriers by rail, road, water and air only
    (4000-4599), not for travel agencies and other transportation services (4700-4799); Senate
    Banking counts for local and suburban transit only (4111), from "urban mass transit".
  * Education and Workforce, HELP and the two education spending subcommittees count for
    education services only (8200-8299).
* Senate Commerce counts for no autos and no technology as a full committee: "highway safety" is
  not the making of motor vehicles, and "science, engineering, and technology research and
  development and policy" is research policy, not the technology industry. Its Consumer Protection,
  Technology, and Data Privacy subcommittee (`SSCM35`) counts for technology from its own page
  (cybersecurity, consumer privacy, data security).
* The cyber subcommittees of House and Senate Armed Services (`HSAS35`, `SSAS21`) count for defense
  only: their texts name Department of Defense science, technology and cyber programs, not the
  software industry.
* Ways and Means and Finance are broad; their health subcommittees (`HSWM02`, `SSFI10`) are
  specific for healthcare, so a health trade by a member of those subcommittees is a specific match.
* Judiciary, Small Business, Foreign Affairs and Foreign Relations, Veterans' Affairs, Homeland
  Security (House), the two intelligence committees, House Administration, the two ethics
  committees, Senate Rules and Administration, Indian Affairs, the Special Committee on Aging, the
  Caucus on International Narcotics Control, the two House select committees and the five joint
  committees are unmapped: their texts name no industry, and they neither spend nor tax (the reason
  for each is in the file).

### 6.5 Disagreements with the separate recon draft (`docs/sources/committee_sectors.draft.yaml`)

The draft was used to cross-check only; nothing was copied from it. Where the two differ, this map
follows the texts and the conservative rule:

| Topic | Draft | This map, and why |
|---|---|---|
| Sector keys | 29 fine-grained keys (`pharma_biotech`, `oil_gas`, `airlines`, `semiconductors`, ...) | the 15 keys of `SECTORS`, as the scorer requires; partial coverage is expressed with SIC ranges instead |
| Judiciary (`HSJU`, `SSJU`), Small Business (`HSSM`, `SSSB`), Joint Economic (`JSEC`), Joint Taxation (`JSTX`) | broad | unmapped: antitrust and patents reach every industry but name none, and none of these committees spends or taxes; the Joint Economic Committee and the Joint Committee on Taxation have no legislative jurisdiction |
| Veterans' Affairs (`HSVR`, `SSVA`) | secondary health care sectors | unmapped: veterans' hospitals and medical care run by the Government are not jurisdiction over the health care industry |
| Foreign Affairs, Foreign Relations, intelligence committees (`HSFA`, `SSFR`, `HLIG`, `SLIN`) | secondary defense (and semiconductors for `HSFA`) | unmapped: arms sales and export controls are not in the clause text as an industry; the intelligence committees' link to contractors rests on classified budgets |
| Agriculture (`HSAG`, `SSAF`) | secondary capital markets and crypto assets | House: financials only for SIC 6231 (security and commodity exchanges), resting on "commodity exchanges" in Rule X 1(a)(9); 6221 (commodity trusts and pools, such as gold and bitcoin trusts, with the brokers) and 6200 are left out; Senate: none, because Rule XXV paragraph 1(a) does not name commodity exchanges |
| Banking (`SSBK`) | secondary semiconductors (export controls) | none: export administration is not an industry |
| Environment and Public Works (`SSEV`) | secondary oil and gas, coal, autos | water, sewerage and refuse services (SIC 4940-4959), chemical makers and heavy construction only, as the paragraph names solid waste, water pollution, water resources, toxic substances and public works; its environmental regulation of nuclear energy is not read as the electric utilities |
| Education and Workforce (`HSED`) | secondary health insurance | education services only |
| Energy and Commerce (`HSIF`) | autos, chemicals and waste as secondary sectors of the full committee | autos only through the Commerce, Manufacturing, and Trade subcommittee (`HSIF17`, motor vehicle safety on its page) and chemicals only through the Environment subcommittee (`HSIF18`) |

The draft's classification of issuers into sectors (keywords, overrides) is outside this module: the
sector of an issuer comes from `insiderdesk.sectors`.

## 7. Titles, leadership and the member record

`Member.role` is computed from the seat: `Rep. CA-11 (D)`, `Rep. AK-AL (R)` (at-large),
`Del. DC-AL (D)` for the Delegates of AS, DC, GU, MP and VI, `Res. Comm. PR-AL (D)` for the Resident
Commissioner of Puerto Rico, and `Sen. GA (D)`. Party letters are D, R and I; any other party name
is shown as published. `Member.leadership` is the leadership role held on the day in question (the
filing date for a match, the roster's day for `members()` and `get()`), copied from `leadership_roles`,
or None. Only the chamber's own leadership posts count: `Speaker of the House` and the House or
Senate `Majority` or `Minority` `Leader` or `Whip`, held in the chamber of the seat. Party posts the
data set also lists, such as `House Republican Policy Committee Chair` (Kevin Hern), are left out.
`Member.to_detail()` is the JSON-ready record the bot stores with a signal.

## 8. Tests and fixtures

`tests/test_legislators.py` (142 tests offline, plus one `live` test, deselected by default) runs
from `tests/fixtures/legislators/`:

* the four files of 2026-12-13: the two committee files byte for byte, the legislator files slimmed
  with `slim_legislator` (a slimmed file is a valid input; the historical file keeps the 175
  legislators whose last term ended on or after 2023-01-03). `MANIFEST.md` gives, for each, the URL,
  fetch time, original size and sha256, the committed size and sha256, and the trimming; a test
  checks the committed sizes and digests and that slimming is idempotent;
* `expected/house_index_matches.json` and `expected/senate_search_matches.json` (section 5.4).

The tests cover the matching proofs and the cases of section 5, the roles of a representative, an
at-large member, a Delegate, the Resident Commissioner and a senator, `in_office` on the first day,
the last day and the day after, leadership, the shipped map (coverage, conservativeness,
validation, and 31 cases where a link stops where its text stops: a gold trust, CME Group, a REIT,
a publisher, a travel agency, a water utility, a missile maker, a software maker, ...),
`committee_match` ordering and the chair of an unlisted subcommittee named but not counted, the
transition of section 4 at 2027-01-02, 2027-01-04 and 2027-02-15 (January inputs are built in the
tests by editing copies of the fixtures: new terms, departing members moved to the historical
file, a fictional newcomer `X000001`, an emptied or a republished committee file), unreadable
legislator records (ten shapes of a broken record of a fictional `X000010`, left out and named;
a few left out of a refresh and reported; too many refused whole), and `load_roster`: first load,
a fresh snapshot used without a request, the 304 path, a changed file, a file sent again with new
validators but the same records, a failed refresh with one warning, a partial failure and the
recovery after it, a refresh cut short by a cancelled task or a killed process and the recovery
after it, no snapshot, a 304 with nothing stored, redirects (followed to
`raw.githubusercontent.com`, refused elsewhere, a loop cut short) and files that cannot be used. The
`live` test fetches the four files (one request per second) and checks their shapes only.

`tests/test_congress_e2e.py` loads the same four files through `load_roster` (a replay at the data
set's address) inside the whole CONGRESS RADAR chain, and checks the member, role, committee seats,
leadership and `committee_match` of every kept row against a roster built straight from the files.

No fixture, test or document contains a cookie, a token or an e-mail address (a test checks the
fixtures).

## 9. Not verified, and open issues

* The Senate Appropriations jurisdiction page and the Senate Finance subcommittees page name the
  subcommittees but do not describe their jurisdictions; the entries `SSAP01`, `SSAP02`, `SSAP18`,
  `SSAP22`, `SSAP23`, `SSAP24` and `SSFI10` read the industry from the subcommittee's name.
* No jurisdiction text was read for the Education and Workforce subcommittees; none of them is an
  entry, so their members count through the full committee only.
* How the data set behaves around 2027-01-03 was not observed (it cannot be before that day): when
  the new terms appear, whether the committee file is emptied or left as it is, and how quickly the
  committee assignments of the 120th Congress are published. The module does not depend on any of
  it (section 4).
* That a site rebuild changes all four ETags is inferred from the shared modification times
  (section 1.5), not observed.
* The alias table has one entry. A new form printed by the Clerk that no rule covers comes out
  `unknown` with a `how` that names what was compared; adding an alias needs the record that shows
  the form (document number) next to it.
* Only legislator records are left out one by one when they cannot be read. A committee or
  membership record that cannot be read still refuses the whole refresh (the stored snapshot is
  used, with one warning), because a seat cannot be dropped without changing what the map says
  about a member.
* A record of the historical file whose term ends cannot be read at all is dropped by the
  departure cut-off (section 2) before it is read, so it is neither in the roster nor in
  `skipped`.
* The 282 chair and ranking seats on subcommittees the map does not list are named in the `why`
  but not counted (section 6.3). Counting them needs the jurisdiction texts of those
  subcommittees (for example the subcommittees of Financial Services and of Senate Banking), which
  were not read in this round.
* The links were narrowed where a review showed that the text names only part of a sector
  (section 6.4). Links that still cover a whole sector rest on texts that name the industry
  broadly, for example Agriculture for all of food, beverages and tobacco, Financial Services and
  Senate Banking for all of finance, and the two energy and water spending subcommittees for all of
  energy (read from the Department of Energy for the House one and from its name for the Senate
  one); each could still hold a part the text does not name.
