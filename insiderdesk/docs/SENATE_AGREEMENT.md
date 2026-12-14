# The Senate eFD access agreement

The Senate's financial disclosure site, `efdsearch.senate.gov`, serves no report until the visitor
has accepted an agreement. For that reason insiderdesk's Senate feed is **off by default**. It
stays off until you, the person running insiderdesk, have read the agreement and switched the
feed on yourself.

This page shows the agreement, explains its fingerprint, and says exactly what switching the feed
on makes insiderdesk do in your name.

## The text

This is the agreement as the site showed it on 2026-12-13 (`https://efdsearch.senate.gov/search/home/`,
the card headed "Get Access"). The words are exact. The numbers are drawn by the browser from two
nested numbered lists; they are written out here because item 2 refers to "paragraph (1)".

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

`[checkbox]` stands for the tick box in front of the last sentence. A visitor accepts the
agreement by ticking it: the page then submits a form to the site.

The site can change this text at any time. `insiderdesk senate-agreement` fetches the page and
prints the text the site shows at that moment, with its fingerprint. The command only reads; it
submits nothing and works while the feed is off. Read the live text, not only this copy.

## What the text is, and what this tool cannot tell you

The text restates legal limits on obtaining and using the reports. It names the statute it takes
them from and the penalty. The limits include the commercial-purpose limit: a report may not be
obtained or used for any commercial purpose, other than by news and communications media for
dissemination to the general public. The others are: no unlawful purpose, no use for determining
or establishing a credit rating, and no use in soliciting money.

The limits are about obtaining a report and about using it. insiderdesk obtains reports from this
site for you and turns them into alerts, briefs and paper-ledger entries.

- Whether a particular use of the reports, or of what insiderdesk derives from them, is allowed
  is your own judgement.
- insiderdesk gives no legal advice. Nothing in this repository says that any use is permitted,
  and the software cannot know what you do with its output.
- If you are not sure, leave the feed off or ask a lawyer.

## The fingerprint

```text
a28497d13861e886c61c800339d2956bc3cdcab9e3610e973f0c74952ba5a9d8
```

This is the SHA-256 of the canonical form of the text above. The canonical form is nine strings:
the lead sentence, the citation sentence, item 1, its four sub-items, item 2 and the checkbox
sentence. Each has every run of whitespace collapsed to one space and is trimmed; they are
joined with a single line feed and encoded as UTF-8 (1,000 characters, 1,001 bytes: the section
sign is the only character outside ASCII). The heading "Get Access", the list numbers and the
`[checkbox]` marker are not part of it. insiderdesk checks the heading and the card's markup
separately: it accepts only a card headed exactly "Get Access" whose list has the shape shown,
two items with the four sub-items nested in the first, and whose markup is element for element
the markup of 2026-12-13, the card's own `<div class="card-body">` included. The numbers come
from that markup, not from the nesting alone. Any other heading or list shape counts as a change
(point 4 below), even when the nine strings, and so the fingerprint, are the same. So does any
other element or attribute in the card or on the card itself: a numbering attribute (a list's
`start`, `type` or `reversed`, an item's `value`), a `style`, `hidden` or `dir` attribute, a
script, a style sheet, an image, a comment, a hidden or struck-through passage.

Outside the card, insiderdesk checks what can change how the card itself is shown:

- The elements around the card must be `div`, `main`, `body` and `html` elements with no
  attribute other than `class`, `id` and `lang`, as on 2026-12-13. An `<s>` or `<font>` element
  around the card, or a `style`, `hidden` or `dir` attribute on one of the elements around it,
  counts as a change. This is checked on the tree the parser builds and on the tags still open
  where the card starts, because the parser takes `<spacer>`, `<menuitem>`, `<command>`,
  `<isindex>` and `<nextid>` to have no end tag and a browser does not. The page's own `<html>`
  and `<body>` must be among them: a browser puts a card placed before `<body>` or after
  `</body>` into the body element all the same, with the attributes of the page's `<body>` tag.
- The page may hold no style sheet of its own: no `<style>` element with anything in it, and no
  stylesheet link to a `data:` address (read the way a browser reads an address, so a tab or a
  line break inside `data:` does not hide one). The page of 2026-12-13 has none, and one could
  add text to the card, renumber it or hide part of it.
- A browser must read the page as UTF-8, as insiderdesk does. The page may not start with a
  UTF-16 byte order mark, and its `Content-Type` header must say `text/html` with a charset of
  UTF-8, read the way a browser reads a MIME type (a `charset=utf-8` inside a quoted value of
  another parameter, a header with no charset, or no header at all does not count); every
  charset the header names must be UTF-8, and so must every encoding a `<meta>` names anywhere
  in the page. A browser takes the encoding from the header before any `<meta>`, so the places
  where a browser's parser reads the markup otherwise than the encoding prescan insiderdesk
  runs (a comment closed by `--!>`, a `<meta>` in a script or a title) cannot change it. A page
  shown in windows-1252 or another encoding shows other characters than the ones fingerprinted.
  On 2026-12-13 every answer of the agreement page named UTF-8 in its header, and both pages
  captured name it in a `<meta>` as well.
- insiderdesk reads the page with Python's `html.parser`, which reads some markup otherwise than
  a browser does. Where the two could disagree, the card read here and the card a browser shows
  could differ, so a page with such markup anywhere counts as a change: an attribute written
  twice in one tag (a browser keeps the first value, the parser the last); an element left open,
  closed out of order, or written as `<em/>` when it is not an empty element like `<br>`; a
  second `<html>`, `<head>` or `<body>` tag; a marked section such as `<![CDATA[...]]>`; a
  processing instruction (`<?...?>`); a second doctype, or one after the first element; a comment
  that a browser ends at another place (`<!-->`, `<!--->`, `--!>`); a script that holds both
  `<!--` and `<script`; an `<svg>`, `<math>`, `<noscript>`, `<template>` or `<frameset>` element;
  a tag name with a character that is not ASCII (the parser lowercases it by Python's rules,
  which turn the Kelvin sign into a `k`, so such a tag can close an element a browser keeps
  open). In the card, so does any comment, a character reference without its semicolon or with
  a name HTML does not know (a browser shows `&semi` as written, not as ";"), a character in
  an attribute that Python counts as a space and a browser does not (a no-break space, for one),
  a character in the text, written as itself or as a reference, that the fingerprint takes for a
  space and a browser draws as a visible mark, and two words that a browser shows as one. The
  marks are the controls U+000B, U+000C (form feed), U+001C to U+001F and U+0085, which a browser
  draws as boxes, and U+1680, which most fonts draw as a stroke: the fingerprint folds each into
  a space, so a mark you would see does not change it. The other characters Python counts as
  spaces (U+2000 to U+200A, U+2028, U+2029, U+202F, U+205F and U+3000) a browser draws as blank
  space, wider or narrower, as it does the no-break space, so they are read as spaces. Two words
  run together where a tag inside a line, such as `</em>`, has no space on either side
  (`search</em>reports`): the fingerprint reads the text on either side of a tag apart, a
  browser shows "searchreports". The end of a paragraph or a list item is no such place.
  Both pages captured on 2026-12-13 hold none of these. The differences were checked with
  `html.parser` as Python 3.10.20 and 3.13.18 ship it and in headless Chromium, with every
  request blocked.
- `html.parser` reads attributes, end tags, comments and the content of elements such as
  `<title>` and `<xmp>` as a browser does only with fixes it got in 2025. All of them are in
  Python 3.10.20, 3.11.15, 3.12.13, 3.13.10, 3.14.1 and later releases, so the Senate feed needs
  one of those, or a build with the same fixes (a Linux distribution can add them to an older
  release number; Ubuntu's 3.12.3 package has them). An older parser reads `type=="hidden"` as
  `type="hidden"` and `</ s>` as the end of `<s>`, so a page whose token field a browser shows as
  a text box with an added term, or whose card it strikes through, would pass the checks above.
  Before it reads the card, insiderdesk therefore gives `html.parser` six short pieces of markup
  and compares what it reads with what a browser reads. If they differ, no agreement page is
  read and nothing is submitted: the Senate feed stays off and sends nothing, `insiderdesk
  doctor` fails with an error that names the problem and the releases above, and `insiderdesk
  senate-agreement` prints it. The check looks at what the parser does, not at its version
  number, and runs every time the feed is asked whether it is on and every time a page is read.
- A page that `html.parser` cannot read to its end is not read at all: the command or the poll
  fails with the reason, nothing is submitted or recorded, and the next poll tries again. Such a
  page has a `&#` that `html.parser` cannot read as a character reference (`&#1a;`, `&#;`),
  which it can take for a reference cut off by the end of the page, reading all the rest of the
  page as part of it, or a reference it cannot read at all (one of more than 4300 digits).

What insiderdesk cannot see:

- Anything the page shows outside the card. A second card next to it with other terms, or an
  element placed over the card, is not noticed: the words and markup outside the card are not
  compared. This is an accepted risk.
- What the style sheet files the page links to do, and so what a `class` on the elements around
  the card does: a class that the site's style sheet hides would hide the card.
- What the page's scripts do once the page runs in a browser, including a refresh or a script
  that sends the browser to another page.

Text or numbering added or changed in these ways is not in the card as it was served, so neither
the fingerprint nor these checks cover it.

The code that computes the fingerprint is `agreement_fingerprint` in
`src/insiderdesk/sources/senate.py`. You can check the value without insiderdesk: save the text
block above, from "You must agree" to its last line, as `agreement.txt` and run

```python
import hashlib
import re

lines = [line.strip() for line in open("agreement.txt", encoding="utf-8") if line.strip()]
parts = [re.sub(r"^(\d+\. |\[checkbox\] )", "", line) for line in lines]
print(hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest())
```

The fingerprint exists so that insiderdesk can tell, each time it is about to accept the agreement
for you, whether the site still shows the text you read.

## What `SENATE_EFD_ACCEPT_AGREEMENT=true` does

Setting it is your statement that you have read the agreement and accept it for your use of this
feed. `SENATE_EFD_AGREEMENT_SHA256` says which text that statement covers; its default is the
fingerprint above. From then on insiderdesk acts for you:

1. When it needs a session with the site, it loads the agreement page and computes the fingerprint
   of the text shown at that moment.
2. If that fingerprint equals `SENATE_EFD_AGREEMENT_SHA256`, it submits the site's own form: the
   request a browser sends when the box is ticked (the field `prohibition_agreement=1` and the
   page's form token). The site answers with a session cookie, and insiderdesk can then query the
   search and read report pages. The time of the submission and the fingerprint are written to
   the local database (key `senate_efd_agreement_accepted`).
3. Sessions end; how long one lasts is not known. When the site asks for the agreement again,
   insiderdesk repeats steps 1 and 2 without asking you, so the same text is accepted for you
   again each time. It does this at most once for one search or one report request; if the site
   asks yet again straight afterwards, the feed pauses for a day instead of submitting the form
   in a loop. The same goes for the site's check of the search's form token: when it keeps
   failing after one reload of the search page, the feed pauses for a day; the agreement is not
   submitted again to get a new token.
4. If the text is not the one you accepted, it **stops**: nothing is submitted, the change is
   recorded, and the Senate feed switches itself off. This covers a text with another fingerprint
   and also an agreement card whose layout is not the one above, which this version does not
   read (for example a paragraph added outside the parts the fingerprint covers, another
   heading, list items added, removed or moved to another level, markup that changes what the
   card shows without changing its words, or markup that the parser insiderdesk uses reads
   otherwise than a browser, as listed under "The fingerprint"). For a new text,
   `insiderdesk senate-agreement` shows it with its fingerprint, and the feed stays off until you
   have read it and set `SENATE_EFD_AGREEMENT_SHA256` to that fingerprint. For a new layout, the
   command says what no longer matches and prints the card's text as plain text (without the
   page's numbering, so it is for reading, not a text you can accept), and the feed stays off
   until the command can read the page again: after the site has gone back to the layout above,
   or with a version of insiderdesk that reads the new layout. With a Python whose `html.parser`
   lacks the 2025 fixes (see "The fingerprint") it stops before it reads the text: nothing is
   submitted or recorded, and the feed stays off until Python is updated.

What it does not do:

- While the setting is absent or false, no form is submitted, the search is not queried and no
  report is requested. The only contact with the site is the read-only command
  `insiderdesk senate-agreement`, when you run it.
- It never accepts a text other than the one whose fingerprint you set.
- If the site refuses a request, or gives any answer below status 500 that it was not seen to
  give on 2026-12-13, insiderdesk does not retry in a loop, does not disguise itself and does not
  look for the data elsewhere. It pauses the feed for a day and reports the refusal. A server
  error (status 500 or above) or a lost connection only ends that poll; the next poll tries
  again.

Requests go out from the machine insiderdesk runs on, with the User-Agent configured in
`INSIDERDESK_USER_AGENT`. The session cookie is kept in the local database (key
`senate_efd_session`) so that a restart does not need a new acceptance; it is sent to
`efdsearch.senate.gov` only and is never shown in logs, briefs or the dashboard.

To switch the feed off again, remove the setting or set it to `false`. insiderdesk then sends
nothing more to the site. Reports already stored stay in your database.

## The House feed

The House Clerk's disclosure site carries its own notice on the use of its reports. insiderdesk
has no separate switch for that notice, but it is there to be read before you use the House
feed: it is quoted in [docs/sources/house.md](sources/house.md), section 1.1 ("Statutory use
notice shown on the search page").

## Where the details are

- How the site's gate works, what was verified and what is still open:
  [docs/sources/senate.md](sources/senate.md).
- The captured agreement pages the tests run against: `tests/fixtures/senate/home_agreement.html`
  and `home_agreement_gate_notice.html`.
