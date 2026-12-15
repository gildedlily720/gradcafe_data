"""Senate eFD (``efdsearch.senate.gov``): Periodic Transaction Reports behind the access agreement.

How the site works. Everything in this list was observed live on 2026-12-13; the evidence is in
``docs/sources/senate.md`` and ``tests/fixtures/senate/``:

* Every visitor has to accept an agreement that restates the legal limits on obtaining and using
  the reports (``docs/SENATE_AGREEMENT.md``). Accepting is a form POST to ``/search/home/``; the
  site answers 302 to ``/search/`` and sets a ``sessionid`` cookie. Without that session it never
  serves report data: pages redirect to the agreement and the search answers a short 403.
* The search is a POST to ``/search/report/data/`` that returns JSON, at most 100 rows a page.
* An electronic report is one HTML page with one table. A paper filing is a page of scanned
  images with no machine-readable rows.

What this module adds:

* The source stays off until the operator opts in (``SENATE_EFD_ACCEPT_AGREEMENT=true``). The form
  is submitted only when the text the site shows at that moment has the fingerprint the operator
  accepted (``SENATE_EFD_AGREEMENT_SHA256``). When the text differs nothing is submitted and the
  source switches itself off until the operator has read the new text.
* Redirects are never followed, so a lapsed session cannot turn a report into "the agreement
  page, read as a report without transactions". The parsers also refuse any page that is not
  the page they were written for.
* An answer that looks like a refusal by the site's edge pauses the source for a day. Nothing is
  retried in a loop and the client never changes how it identifies itself.

``classify`` and the ``parse_*`` functions do no I/O; the fixture tests exercise them directly.
Still unknown after 2026-12-13: how long a session lasts, the time zone of the search date
filter, how the site reacts to polling sustained over days, and how the site words asset types
and amount brackets that did not occur in the captured reports.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import platform
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from html import unescape
from html.entities import html5 as html5_entities
from html.parser import HTMLParser
from http.cookiejar import Cookie
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, ParserRejectedMarkup
from bs4.element import NavigableString, PreformattedString, Tag

from ..config import Settings, command_for_others
from ..http import Http, Response, remember_secret_text, scrub
from ..models import SRC_SENATE
from ..store import Store
from ..timeutil import eastern_to_utc_iso, from_us_date, iso, parse_date, parse_iso, utcnow
from .ptr import (
    ASSET_OPTION,
    ASSET_OTHER,
    ASSET_STOCK,
    PRECISION_DATE,
    PRECISION_MINUTE,
    TX_EXCHANGE,
    TX_PURCHASE,
    TX_SALE_FULL,
    TX_SALE_PARTIAL,
    PtrReport,
    PtrRow,
    ReportRef,
    clean_ticker,
    normalize_owner,
    parse_amount,
)

log = logging.getLogger("insiderdesk.sources.senate")

# --- the site, as verified on 2026-12-13 ------------------------------------------------------------
HOST = "efdsearch.senate.gov"
BASE_URL = f"https://{HOST}"
HOME_URL = f"{BASE_URL}/search/home/"  # the agreement page; the agreement form posts back to it
SEARCH_URL = f"{BASE_URL}/search/"  # the search form page; the Referer of data and report requests
DATA_URL = f"{BASE_URL}/search/report/data/"

HOME_TITLE = "eFD: Home"
# The fingerprint covers the words of the agreement, not the card's heading or how its list is
# nested, so those two are pinned to what the page showed on 2026-12-13: the heading below, and an
# ordered list of two items whose first item holds one nested ordered list of four sub-items.
AGREEMENT_HEADING = "Get Access"
AGREEMENT_LIST_SHAPE = ((("ol", 4),), ())  # per item: (tag, number of <li>) of each nested list
# The markup of the card on 2026-12-13, the card itself (depth 0) and every element in it in page
# order: (depth below the card, name, attributes). Only the words and the form token may differ. Any
# other element (a script, a style sheet, an image, a template, another control) or attribute (an
# ordered list's start, type or reversed, an item's value, a style, hidden or dir attribute, on the
# card itself too) can change what a browser shows without changing a word, so a card with one is
# not read. An attribute value of None means any value: the token is new on every fetch, and the
# form check reads the form's action and method.
AGREEMENT_MARKUP: tuple[tuple[int, str, dict[str, str | None]], ...] = (
    (0, "div", {"class": "card-body"}),
    (1, "h4", {}),
    (2, "i", {"class": "fa fa-search mr-sm-1", "aria-hidden": "true", "title": "search icon"}),
    (1, "p", {}),
    (2, "em", {}),
    (1, "hr", {}),
    (1, "p", {}),
    (1, "ol", {"class": "card__list"}),
    (2, "li", {}),
    (3, "ol", {}),
    *[(4, "li", {})] * 4,
    (2, "li", {}),
    (1, "hr", {}),
    (1, "form", {"action": None, "method": None, "id": "agreement_form"}),
    (2, "div", {"class": "checkbox"}),
    (3, "label", {}),
    (
        4,
        "input",
        {"type": "checkbox", "id": "agree_statement", "value": "1", "name": "prohibition_agreement"},
    ),
    (2, "input", {"type": "hidden", "name": "csrfmiddlewaretoken", "value": None}),
)
# The elements around the card on 2026-12-13 are div, main, body and html elements with no attribute
# but class, id and lang. Any other element around it (s, font, details, template, ...) or attribute
# on one (style, hidden, dir, inert, ...) can hide the whole card or change how it is shown.
AROUND_CARD = (("div", "main", "body", "html"), ("class", "id", "lang"))
# What _PageReader needs to know about how a browser reads a page: the elements whose content it
# reads as text up to their end tag, the elements that have no end tag, the elements whose content it
# reads by rules html.parser does not follow, and what it trims from both ends of an address.
_TEXT_ONLY = ("script", "style", "xmp", "iframe", "noembed", "noframes", "textarea", "title", "plaintext")
_VOID = frozenset(
    "area base basefont bgsound br col embed frame hr img input keygen link meta param source track wbr".split()
)
_READ_OTHERWISE = {
    "svg": "a browser reads the markup in it by rules html.parser does not follow",
    "math": "a browser reads the markup in it by rules html.parser does not follow",
    "noscript": "a browser that runs scripts reads what it holds as text",
    "template": "a browser does not show what it holds, and it can replace what its parent shows",
    "frameset": "a browser shows its frames in place of the page",
}
_URL_TRIM = "".join(chr(code) for code in range(0x21))
PTR_TITLE = "eFD: Print Periodic Transaction Report"
PAPER_TITLE = "eFD: View Report"
AGREEMENT_REQUIRED_BODY = "Prohibition agreement required to search report data."  # the whole 403 body
PTR_COLUMNS = (
    "#",
    "Transaction Date",
    "Owner",
    "Ticker",
    "Asset Name",
    "Asset Type",
    "Type",
    "Amount",
    "Comment",
)
COURTESY_TITLES = ("The Honorable", "Mr.", "Mrs.", "Ms.")  # every prefix seen in 36 report pages
ASSET_TYPES_SEEN = ("Stock", "Municipal Security", "Other", "Corporate Bond", "Non-Public Stock")  # 193 rows
NO_VALUE = "--"  # the site's placeholder in the ticker and comment columns

PTR_REPORT_TYPE = 11  # "Periodic Transactions" on the search form
PAGE_SIZE = 100  # the endpoint caps ``length`` at 100 (a request for 200 returned 100 rows)
MAX_PAGES = 30  # a 12-month window is 2 pages; more than this means the date filter was ignored
DATE_SLACK_DAYS = 1  # the time zone of the date filter is unknown, so allow one day either way
PAUSE_AFTER_REFUSAL = timedelta(hours=24)

SESSION_COOKIE = "sessionid"
CSRF_COOKIE = "csrftoken"
MIN_SECRET_LENGTH = 8  # a cookie or token value shorter than this is not remembered as a secret

# --- what ``classify`` can say ----------------------------------------------------------------------
OK = "ok"
AGREEMENT_REQUIRED = "agreement_required"
CSRF_FAILED = "csrf_failed"
UNKNOWN_REPORT = "unknown_report"
NOT_FOUND = "not_found"
REFUSED = "refused"

# --- key-value records kept in the store ------------------------------------------------------------
KV_SESSION = "senate_efd_session"  # the host's cookies: {"saved_at", "cookies": [...]}. Never shown.
KV_ACCEPTED = "senate_efd_agreement_accepted"  # the last submission: {"accepted_at", "sha256"}
KV_CHANGED = "senate_efd_agreement_changed"  # set while the site's text differs from the accepted one
KV_PAUSED = "senate_efd_paused"  # set after a refusal: {"at", "until", "reason", "status", "request_id"}

# Every 4xx comes back to this module and goes through ``classify``, so that any refusal pauses the
# source, and the HTTP layer's own cool-down for 403 and 429 is not started by the application's
# 403 answers. A 3xx comes back anyway because redirects are never followed. Only a 5xx or a
# transport failure is left to the HTTP layer, which raises HTTPError for it.
_CLASSIFIED_STATUSES = tuple(range(400, 500))
_REDIRECTS = (301, 302, 303, 307, 308)
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_REPORT_PATH = re.compile(rf"/search/view/(ptr|paper)/({_UUID})/", re.I)
_REPORT_LABEL = re.compile(
    r"Periodic Transaction Report for (\d{1,2}/\d{1,2}/\d{4})(?: \(Amendment (\d+)\))?"
)
_LINK = re.compile(r"<a\b[^>]*?\bhref\s*=\s*([\"'])(?P<href>.*?)\1[^>]*>(?P<text>.*?)</a>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_HTML_END = re.compile(r"</html\s*>", re.I)
_AGREEMENT_FORM = re.compile(r"<form\b[^>]*\bid\s*=\s*[\"']?agreement_form\b", re.I)
_FILER_HEADING = re.compile(r"(.*\S)\s*\(([^()]*)\)")
_FILED_STAMP = re.compile(r"Filed (\d{1,2})/(\d{1,2})/(\d{4}) @ (\d{1,2})(?::(\d{2}))? ?([AaPp])\.?[Mm]\.?")
_FILED_DATE = re.compile(r"Filed (\d{1,2}/\d{1,2}/\d{4})")
_STATED_TOTAL = re.compile(r"\((\d+) transactions? total\)")
_PAGE_OF = re.compile(r"Page \d+ of (\d+)")
_TICKER_IN_NAME = re.compile(r"([A-Z][A-Z0-9.]{0,6}) - \S")
_TX_TYPES = {
    "purchase": TX_PURCHASE,
    "sale (full)": TX_SALE_FULL,
    "sale (partial)": TX_SALE_PARTIAL,
    "exchange": TX_EXCHANGE,
}


# --- errors -----------------------------------------------------------------------------------------
class SenateError(RuntimeError):
    """The eFD site answered with something this module will not read as data.

    The message passes through :func:`insiderdesk.http.scrub`, so a cookie or token value the
    client has remembered never shows in it, whatever the site put in its answer.
    """

    def __init__(self, message: str = "") -> None:
        super().__init__(scrub(message))


class AgreementRequired(SenateError):
    """The agreement is not in effect and may not be, or could not be, accepted for the operator."""


class AgreementChanged(SenateError):
    """The agreement the site shows is not the text the operator accepted. Nothing was submitted.

    ``page_text`` is the visible text of the agreement card when the page was read but its layout is
    not the one verified on 2026-12-13, so that the operator can still read what the site now asks;
    ``None`` otherwise.
    """

    def __init__(self, message: str, *, page_text: str | None = None) -> None:
        super().__init__(message)
        self.page_text = scrub(page_text) if page_text is not None else None


class SenateRefused(SenateError):
    """The site refused the client (an unknown 403, a 429, a challenge page). Polling is paused."""

    def __init__(self, message: str, *, status: int | None = None, request_id: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.request_id = request_id  # the response's X-Request-ID: the reference to quote to the site


class SenateNotFound(SenateError):
    """The report id does not exist on the site (or the path is not a route at all)."""


# --- small text helpers -----------------------------------------------------------------------------
# A NUL or a lone surrogate: a browser and BeautifulSoup 4.13 and later read U+FFFD for a reference to one,
# where BeautifulSoup 4.12 hands it on as it is.
_NO_CHARACTER = re.compile(r"[\x00\ud800-\udfff]")


def _squash(text: str | None) -> str:
    """Collapse every run of whitespace (no-break spaces included) to one space and trim. A NUL or a lone
    surrogate reads as U+FFFD, so the text shown is the text fingerprinted, whatever the BeautifulSoup
    version, and it can always be printed."""
    return " ".join(_NO_CHARACTER.sub("\ufffd", text or "").split())


def _decode(html: str | bytes) -> str:
    """Pages are UTF-8 (``Content-Type: text/html; charset=utf-8`` on every captured response)."""
    return html.decode("utf-8", errors="replace") if isinstance(html, bytes | bytearray) else html


# A numeric reference as html.parser reads one: '&#', then decimal digits or 'x' and hex digits, then no hex
# digit. html.parser can take any other '&#' for a reference cut off by the end of the page (see _soup).
_CHARREF = re.compile(r"&#(?:[0-9]+|[xX][0-9a-fA-F]+)(?![0-9a-fA-F])")


def _soup(html: str | bytes) -> BeautifulSoup:
    """The page as BeautifulSoup reads it with html.parser; :class:`SenateError` if it cannot read it at all.

    BeautifulSoup turns a numeric reference such as ``&#160;`` into a number with int(), which refuses a
    decimal number of more than 4300 digits with ValueError. html.parser of releases without the fixes of
    2025 gives up on some markup (a marked section of a kind it does not know) with an AssertionError,
    which BeautifulSoup passes on as ParserRejectedMarkup. And html.parser can take a '&#' it cannot read
    as a reference for one cut off by the end of the page, and then hands the whole rest of the page on as
    that reference: Python 3.13 does so for '&#', digits and a letter a to f ('&#1a;'), releases without
    that rule (3.10) for such a '&#' with no ';' after it and for every such '&#' after the first. A page
    with any '&#' that is not a reference to html.parser is therefore not read at all, the way a page cut
    off is refused instead of read as a shorter one.
    """
    page = _decode(html)
    for found in re.finditer("&#", page):
        if _CHARREF.match(page, found.start()) is None:
            written = re.compile(r"&#[0-9a-zA-Z]{0,10};?").match(page, found.start())
            line = page.count("\n", 0, found.start()) + 1
            raise SenateError(
                f"line {line} has {written.group()!r}, which html.parser cannot read as a reference and can "
                "take for all the rest of the page: nothing was parsed"
            )
    try:
        return BeautifulSoup(page, "html.parser")
    except (ValueError, OverflowError, ParserRejectedMarkup) as exc:
        raise SenateError(f"the page could not be parsed ({type(exc).__name__})") from None


def _require_whole(page: str, kind: str) -> None:
    """Raise :class:`SenateError` unless the page reaches its closing ``</html>`` tag.

    Every captured page ends with it (38 report pages, both home pages, the search form page). A
    body cut off inside the last cell of a table still parses into complete-looking rows, so a page
    without it is not read at all. The tag is looked for anywhere, not only at the very end, so
    that something the CDN might one day append after it does not make whole pages unreadable.
    """
    if _HTML_END.search(page) is None:
        raise SenateError(
            f"the {kind} page ends before its closing </html> tag: it arrived incomplete, so nothing was parsed"
        )


def _text(tag: Tag | None) -> str:
    return _squash(tag.get_text(" ")) if tag is not None else ""


def _is_text(node: Any) -> bool:
    """True for a plain text node; comments, CDATA and declarations are not page text."""
    return isinstance(node, NavigableString) and not isinstance(node, PreformattedString)


def _elements(tag: Tag, depth: int = 1) -> Iterator[tuple[int, Tag]]:
    """Every element inside ``tag`` in page order, with its depth below ``tag``. The walk keeps its own
    stack, so markup nested deeper than Python's recursion limit is read like any other markup."""
    stack = [(depth, iter(tag.children))]
    while stack:
        level, children = stack[-1]
        for child in children:
            if isinstance(child, Tag):
                yield level, child
                stack.append((level + 1, iter(child.children)))
                break
        else:
            stack.pop()


def _attributes(tag: Tag) -> dict[str, str]:
    """The attributes of ``tag`` as strings (the parser splits ``class`` into a list)."""
    return {
        name: " ".join(value) if isinstance(value, list) else str(value) for name, value in tag.attrs.items()
    }


def _start_tag(tag: Tag) -> str:
    """``tag`` written as a start tag for a message; the values of form fields are left out."""
    parts = [tag.name]
    for name, value in _attributes(tag).items():
        shown = "..." if tag.name == "input" and name == "value" else value
        parts.append(f'{name}="{shown}"' if shown else name)
    shown = "<" + " ".join(parts) + ">"
    return shown if len(shown) <= 100 else shown[:96] + "...>"


def _markup_difference(card: Tag) -> str | None:
    """Where the card's markup first differs from :data:`AGREEMENT_MARKUP`; None when it does not."""
    found = [(0, card), *_elements(card)]
    for (depth, tag), (want_depth, want_name, want) in zip(found, AGREEMENT_MARKUP, strict=False):
        attributes = _attributes(tag)
        if (
            depth != want_depth
            or tag.name != want_name
            or set(attributes) != set(want)
            or any(value is not None and attributes[name] != value for name, value in want.items())
        ):
            return f"at {_start_tag(tag)}"
    if len(found) > len(AGREEMENT_MARKUP):
        return f"at {_start_tag(found[len(AGREEMENT_MARKUP)][1])}"
    if len(found) < len(AGREEMENT_MARKUP):
        return "at its end"
    return None


def _page_style(soup: BeautifulSoup) -> str | None:
    """A style sheet written into the page itself, described; None when there is none.

    The page of 2026-12-13 has none: it only links style sheet files, which are not fetched. A
    style sheet in the page can add text to the card (CSS ``content``), renumber its lists (CSS
    counters, ``list-style``) or hide part of it, and harmless rules cannot be told from those
    without a browser, so any one counts.
    """
    for style in soup.find_all("style"):
        if style.get_text().strip():
            return "a style sheet of its own (a <style> element)"
    for link in soup.find_all("link"):
        rel = [str(value).lower() for value in link.get_attribute_list("rel") if value]
        # A browser drops tabs and line breaks anywhere in an address and trims controls and spaces
        # from both ends before it reads the scheme, so "da&#9;ta:" is a data: address as well.
        href = re.sub(r"[\t\n\r]", "", str(link.get("href") or "")).strip(_URL_TRIM)
        if "stylesheet" in rel and href[:5].lower() == "data:":
            return "a style sheet of its own (a stylesheet link to a data: address)"
    return None


def _surroundings_difference(card: Tag) -> str | None:
    """The first element around the card that :data:`AROUND_CARD` does not allow; None when all are."""
    names, attributes = AROUND_CARD
    for parent in card.parents:
        if isinstance(parent, BeautifulSoup):
            break
        if parent.name not in names or not set(parent.attrs) <= set(attributes):
            return _start_tag(parent)
    return None


# Markup that html.parser reads as a browser does only with the fixes it got in 2025, all of them first
# together in CPython 3.10.20, 3.11.15, 3.12.13, 3.13.10 and 3.14.1: each one, the tokens a browser reads in
# it, and what it is. A parser without them reads attributes and end tags otherwise in a way no check of the
# tokens it hands on can see (docs/sources/senate.md, section 2.1), so such a parser reads no agreement page.
_PARSER_CHECKS: tuple[tuple[str, list[tuple[Any, ...]], str], ...] = (
    (
        '<a b=="c" d\xa0=e f\x0b=g>',
        [("start", "a", [("b", '="c"'), ("d\xa0", "e"), ("f\x0b", "g")])],
        "attributes written with '==' or with a no-break space or vertical tab before '='",
    ),
    ("<a></ a>", [("start", "a", []), ("comment", " a")], "an end tag written with a space after '</'"),
    (
        "<!-- a -- >b--!>c",
        [("comment", " a -- >b"), ("data", "c")],
        "comments holding '-- >' or ending in '--!>'",
    ),
    (
        "<title><b></title>",
        [("start", "title", []), ("data", "<b>"), ("end", "title")],
        "markup in a <title>",
    ),
    ("<xmp><b></xmp>", [("start", "xmp", []), ("data", "<b>"), ("end", "xmp")], "markup in an <xmp>"),
    (
        "<plaintext><b></plaintext>",
        [("start", "plaintext", []), ("data", "<b></plaintext>")],
        "what follows a <plaintext>",
    ),
)
NEEDED_PYTHON = "3.10.20, 3.11.15, 3.12.13, 3.13.10, 3.14.1 or later"


class _TokenLog(HTMLParser):
    """The tokens html.parser reads in a string, run as BeautifulSoup runs it; adjacent text is joined."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.tokens: list[tuple[Any, ...]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tokens.append(("start", tag, attrs))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tokens.append(("startend", tag, attrs))

    def handle_endtag(self, tag: str) -> None:
        self.tokens.append(("end", tag))

    def handle_data(self, data: str) -> None:
        if self.tokens and self.tokens[-1][0] == "data":
            self.tokens[-1] = ("data", self.tokens[-1][1] + data)
        else:
            self.tokens.append(("data", data))

    def handle_comment(self, data: str) -> None:
        self.tokens.append(("comment", data))

    def handle_decl(self, decl: str) -> None:
        self.tokens.append(("decl", decl))

    def unknown_decl(self, data: str) -> None:
        self.tokens.append(("marked section", data))

    def handle_pi(self, data: str) -> None:
        self.tokens.append(("pi", data))

    def handle_entityref(self, name: str) -> None:
        self.tokens.append(("entityref", name))

    def handle_charref(self, name: str) -> None:
        self.tokens.append(("charref", name))


def _html_parser_misreads() -> str | None:
    """What the html.parser in use reads otherwise than a browser among :data:`_PARSER_CHECKS`, or None.

    It is asked again on every call, never remembered: what counts is the parser that reads the page now.
    """
    for markup, browser_reads, what in _PARSER_CHECKS:
        log = _TokenLog()
        log.feed(markup)
        log.close()
        if log.tokens != browser_reads:
            return what
    return None


def html_parser_problem() -> str | None:
    """Why no agreement page can be read with the html.parser in use, in words for the operator, or
    None when that parser reads every piece of :data:`_PARSER_CHECKS` as a browser does."""
    misread = _html_parser_misreads()
    if misread is None:
        return None
    return (
        f"the html.parser of this Python ({platform.python_version()}) reads {misread} otherwise than a "
        "browser does, as html.parser did before its fixes of 2025, so the card read here could differ "
        f"from the card a browser shows. The Senate source needs Python {NEEDED_PYTHON}, or a build "
        "with the same fixes (docs/sources/senate.md, section 2.1)"
    )


_START_TAG_NAME = re.compile(r"<([^\t\n\r\f />]*)")  # the name in a start tag, as html.parser takes it
_END_TAG_NAME = re.compile(r"</([^\t\n\r\f />]*)")


# The characters Python counts as white space that a browser shows as blank space in text: it folds space,
# tab, line feed and carriage return, and draws the others as a space, wider or narrower.
_BLANK = (
    " \t\n\r\xa0\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _odd_space(char: str) -> bool:
    """True for a character in text that Python counts as white space and a browser draws as a visible mark.

    The fingerprint folds every run of Python's white space into one space (:func:`_squash`). A browser
    folds space, tab, line feed and carriage return, and draws the no-break space, U+2000 to U+200A,
    U+2028, U+2029, U+202F, U+205F and U+3000 as blank space, wider or narrower (:data:`_BLANK`): those
    read as the space the fingerprint makes of them. The rest it draws as a visible mark: U+000B,
    U+000C (form feed), U+001C to U+001F and U+0085 as boxes, U+1680 (Ogham space mark) as a stroke in
    most fonts. A mark the reader sees and the fingerprint ignores is not accepted in the card.
    Attributes follow other rules (see :meth:`_PageReader._start`).
    """
    return char.isspace() and char not in _BLANK


def _charref_char(name: str) -> str:
    """The character of the numeric reference ``&#<name>;`` as BeautifulSoup and a browser read it.

    128 to 159 are read through windows-1252, as both do; a number that names no character (0, a
    surrogate, above U+10FFFF) reads as U+FFFD, which is no space either.
    """
    try:
        number = int(name[1:], 16) if name[:1] in ("x", "X") else int(name)
        if number == 0 or 0xD800 <= number <= 0xDFFF or number > 0x10FFFF:
            return "\ufffd"
        if 0x80 <= number <= 0x9F:
            try:
                return bytes([number]).decode("cp1252")
            except UnicodeDecodeError:  # 0x81, 0x8D, 0x8F, 0x90 and 0x9D stay as they are
                return chr(number)
        return chr(number)
    except (ValueError, OverflowError):
        return "\ufffd"


class _PageReader(HTMLParser):
    """The page read token by token, by the tokenizer BeautifulSoup builds its tree from.

    ``html.parser`` reads some markup otherwise than a browser does, and BeautifulSoup repairs
    faulty markup by rules of its own, keeps the last value of an attribute written twice where
    a browser keeps the first, and reads some elements as having no end tag that a browser reads as
    ordinary ones (spacer, menuitem, command, isindex, nextid). :meth:`read` returns the first
    construct of the page where the tree checked here and the page a browser shows can part,
    described for a message, or None. Both captured pages hold none.
    """

    def __init__(self, page: str, card_at: tuple[int | None, int | None]) -> None:
        super().__init__(convert_charrefs=False)  # as BeautifulSoup runs it
        self._page = page
        self._line_starts = [0, *(found.end() for found in re.finditer("\n", page))]
        self._card_at = card_at  # (line, column) of the card's start tag, as BeautifulSoup saw it
        self._card = 0  # the depth of the card while it is open, -1 once it is closed
        self._open: list[tuple[str, int, tuple[str, ...]]] = []  # open elements: name, line, attribute names
        self._seen: dict[str, int] = {}
        self._text: list[str] = []  # the text of an open element that a browser reads as text
        self.problem: str | None = None

    def read(self) -> str | None:
        self.feed(self._page)
        self.close()
        if self._open:
            self._found(f"opens <{self._open[-1][0]}>, which is never closed", self._open[-1][1])
        elif self._card == 0 and self.problem is None:
            self.problem = "the agreement card could not be found token by token"
        return self.problem

    def _found(self, problem: str, line: int | None = None) -> None:
        if self.problem is None:
            self.problem = f"line {line or self.getpos()[0]} {problem}"

    def _odd_name(self, written: re.Match[str] | None, tag: str) -> bool:
        """True, and the page refused, when a tag name is written with a character outside ASCII.

        A browser changes only the letters A to Z to lower case, html.parser all of them with str.lower,
        which also turns the Kelvin sign into k: '</mar\\u212a>' closes <mark> for it, not for a browser.
        """
        if written is None or written.group(1).isascii():
            return False
        self._found(
            f"writes the tag name {ascii(written.group(1)[:40])}, which html.parser reads as {tag[:40]!r} "
            "and a browser does not (it changes only the letters A to Z to lower case)"
        )
        return True

    def _start(self, tag: str, attrs: list[tuple[str, str | None]], in_card: bool) -> None:
        self._odd_name(_START_TAG_NAME.match(self.get_starttag_text() or ""), tag)
        counts = Counter(name for name, _ in attrs)
        repeated = next((name for name, _ in attrs if counts[name] > 1), None)
        if repeated is not None:
            self._found(
                f"repeats the attribute {repeated} in a <{tag}> tag (a browser keeps the first value)"
            )
        if in_card and any(
            char.isspace() and char not in " \t\n\r\f" for _, value in attrs for char in value or ""
        ):
            self._found(
                f"has a space a browser does not read as one in an attribute of a <{tag}> tag in the card"
            )
        if self._open and self._open[-1][0] in _TEXT_ONLY:  # only parsers older than 2025 get here
            self._found(f"has markup inside <{self._open[-1][0]}>, which a browser reads as text")
        if tag in _READ_OTHERWISE:
            self._found(f"opens <{tag}>: {_READ_OTHERWISE[tag]}")
        self._seen[tag] = self._seen.get(tag, 0) + 1
        if tag in ("html", "head", "body") and self._seen[tag] > 1:
            self._found(f"opens a second <{tag}>, whose attributes a browser adds to the first one")

    def _around_card(self) -> None:
        """Check the elements open at the card's start tag as :func:`_surroundings_difference` checks parents.

        An element BeautifulSoup reads as having no end tag is no parent of the card in its tree, but a
        browser shows the card inside it. A card outside the page's <body> or <html> a browser puts into
        that element all the same, with the attributes of the page's own tag, wherever that tag stands.
        """
        names, attributes = AROUND_CARD
        for name, line, attribute_names in self._open:
            if name not in names or not set(attribute_names) <= set(attributes):
                shown = " ".join((name, *attribute_names))
                self._found(
                    f"puts the agreement card inside <{shown[:80]}>, which a browser shows around it", line
                )
                return
        for name in ("html", "body"):
            if all(open_name != name for open_name, _, _ in self._open):
                self._found(
                    f"puts the agreement card outside <{name}>: a browser puts it into the {name} element "
                    f"all the same, with the attributes of the page's <{name}> tag"
                )
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        at_card = self._card == 0 and self.getpos() == self._card_at
        self._start(tag, attrs, at_card or self._card > 0)
        if at_card:
            self._around_card()
        if tag not in _VOID:
            self._open.append((tag, self.getpos()[0], tuple(name for name, _ in attrs)))
            self._text = []
            if at_card:
                self._card = len(self._open)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, self._card > 0)
        if tag not in _VOID:
            self._found(f"writes <{tag}/>, which a browser reads as <{tag}> left open")

    def handle_endtag(self, tag: str) -> None:
        line, column = self.getpos()  # the '</' of this end tag
        if self._odd_name(_END_TAG_NAME.match(self._page, self._line_starts[line - 1] + column), tag):
            return  # a browser ignores it, and the element stays open
        if not self._open or self._open[-1][0] != tag:
            where = f"while <{self._open[-1][0]}> is open" if self._open else "while nothing is open"
            self._found(
                f"closes <{tag}> {where}: a browser repairs that by rules of its own, which can carry "
                "formatting into the card or move a list item to another level"
            )
            return
        name, line, _ = self._open.pop()
        text = "".join(self._text)
        if name in _TEXT_ONLY and re.search(rf"</{name}[\t\n\f\r />]", text, re.I):
            self._found(f"has </{name} inside a <{name}>, where a browser ends the element", line)
        if name == "script" and "<!--" in text and re.search(r"<script[\t\n\f\r />]", text, re.I):
            self._found(
                "has a <script> holding '<!--' and '<script', which a browser reads past its end", line
            )
        if self._card > len(self._open):
            self._card = -1

    def _odd_text(self, text: str) -> None:
        """Refuse the page when text in the card holds a space the fingerprint folds and a browser draws
        as a mark. ``text`` starts where the parser stands, so the mark's line is counted from there."""
        if self._card <= 0:
            return
        at = next((index for index, char in enumerate(text) if _odd_space(char)), None)
        if at is not None:
            self._found(
                f"has U+{ord(text[at]):04X} in the agreement card, a character the fingerprint takes for a "
                "space and a browser draws as a visible mark",
                self.getpos()[0] + text.count("\n", 0, at),
            )

    def handle_data(self, data: str) -> None:
        if self._open and self._open[-1][0] in _TEXT_ONLY:
            self._text.append(data)
        self._odd_text(data)

    def handle_charref(self, name: str) -> None:
        self._odd_text(_charref_char(name))

    def handle_comment(self, data: str) -> None:
        if self._card > 0:
            self._found("has a comment inside the agreement card")
        elif (
            data.startswith((">", "->")) or "--!>" in data or (self._open and self._open[-1][0] in _TEXT_ONLY)
        ):
            self._found("has a comment that a browser ends at another place ('<!-->', '<!--->' or '--!>')")

    def handle_decl(self, decl: str) -> None:
        self._seen["!doctype"] = self._seen.get("!doctype", 0) + 1
        if len(self._seen) > 1 or self._seen["!doctype"] > 1:
            self._found("has a doctype that is not the first thing in the page")

    def unknown_decl(self, data: str) -> None:
        self._found("has a marked section such as <![CDATA[...]]>, which a browser ends at its first '>'")

    def handle_pi(self, data: str) -> None:
        self._found("has a processing instruction (<?...>), which a browser reads as a comment")

    def handle_entityref(self, name: str) -> None:
        line, column = self.getpos()
        after = self._line_starts[line - 1] + column + 1 + len(name)
        if self._card > 0 and not (self._page.startswith(";", after) and f"{name};" in html5_entities):
            self._found(
                f"writes &{name} in the agreement card without a semicolon or with a name HTML does not "
                "know, which a browser shows otherwise than this parser reads it"
            )
        elif self._card > 0:
            self._odd_text(html5_entities[f"{name};"])


def _own_text(tag: Tag, *, without: tuple[str, ...]) -> str:
    """The text of ``tag`` leaving out child elements named in ``without``."""
    parts = []
    for node in tag.children:
        if isinstance(node, Tag):
            if node.name not in without:
                parts.append(node.get_text(" "))
        elif _is_text(node):
            parts.append(str(node))
    return _squash(" ".join(parts))


# Elements a browser's own style sheet starts on a line of their own (blocks, list items, table parts) and
# <br>, which ends a line: words on either side of one never run together.
_BREAKS_LINE = frozenset(
    "address article aside blockquote br center dd details dialog dir div dl dt fieldset figcaption figure "
    "footer form h1 h2 h3 h4 h5 h6 header hgroup hr legend li listing main menu nav ol p plaintext pre "
    "search section summary table tbody td tfoot th thead tr ul xmp".split()
)


def _joined_words(card: Tag) -> str | None:
    """Two words of the card a browser shows run together and the fingerprint reads apart, described, or None.

    The fingerprint reads the text on either side of a tag apart (``get_text(" ")``), so "search</em>
    reports" and "search</em>reports" give it the same words. A browser runs the text on either side of
    an inline element (em, i, label, a checkbox) together, so it shows the second as "searchreports". Text
    on either side of an element in :data:`_BREAKS_LINE` stays apart in a browser as well, so markup
    without white space between its paragraphs, lists and items is no change.
    """
    before = ""  # the text since the last line break, as a browser lays the card out

    def walk(tag: Tag) -> str | None:
        nonlocal before
        for node in tag.children:
            if isinstance(node, Tag):
                before = "" if node.name in _BREAKS_LINE else before
                found = walk(node)
                if found is not None:
                    return found
                before = "" if node.name in _BREAKS_LINE else before
            elif _is_text(node) and str(node):
                text = str(node)
                if before and not before[-1].isspace() and not text[0].isspace():
                    left, right = before.split()[-1][-40:], text.split()[0][:40]
                    return (
                        f"{left!r} and {right!r} have no space between them at the edge of an inline "
                        f"element: a browser shows {left + right!r} where the fingerprint reads two words"
                    )
                before = text
        return None

    return walk(card)


def _header(headers: Mapping[str, str] | None, name: str) -> str:
    """Case-insensitive header lookup that also works for plain dicts."""
    wanted = name.lower()
    for key, value in (headers or {}).items():
        if key.lower() == wanted:
            return value
    return ""


def _redirect_path(headers: Mapping[str, str] | None) -> str | None:
    """The path a redirect points to when it stays on the eFD host, else None (a Location that cannot
    be parsed, such as ``https://[invalid``, included: a redirect anywhere else is a refusal)."""
    try:
        target = urlsplit(urljoin(BASE_URL + "/", _header(headers, "Location").strip()))
        return target.path if target.scheme == "https" and target.hostname == HOST else None
    except ValueError:
        return None


# --- the agreement ----------------------------------------------------------------------------------
@dataclass
class Agreement:
    """The access agreement exactly as the home page showed it when it was fetched."""

    heading: str
    lead: str
    citation: str
    items: list[dict[str, Any]]  # [{"text": str, "subitems": [str, ...]}, ...] in page order
    checkbox_label: str
    sha256: str  # fingerprint of the canonical text (docs/sources/senate.md, section 2.2)
    csrf_token: str = field(repr=False)  # the form's one-time token: never logged, never shown

    def text(self) -> str:
        """The agreement laid out for a person.

        The numbers are not text in the page (the browser draws them from two nested ordered
        lists), but item 2 refers to "paragraph (1)", so they are written out here.
        """
        lines = [self.heading, "", self.lead, "", self.citation, ""]
        for number, item in enumerate(self.items, start=1):
            lines.append(f"{number}. {item['text']}")
            lines.extend(f"   {n}. {sub}" for n, sub in enumerate(item["subitems"], start=1))
        lines += ["", f"[checkbox] {self.checkbox_label}"]
        return "\n".join(lines)


# NUL and lone surrogates name no character. A browser reads the references to them as U+FFFD (a NUL written
# as itself it drops), and so does BeautifulSoup from 4.13 on; 4.12 hands them on.
def agreement_fingerprint(lead: str, citation: str, items: list[dict[str, Any]], checkbox_label: str) -> str:
    """SHA-256 of the canonical agreement text.

    The canonical text is: lead, citation, each item followed by its sub-items, checkbox label,
    every string whitespace-normalised, joined with one newline, encoded as UTF-8. For the text
    of 2026-12-13 the value is ``a28497d13861e886c61c800339d2956bc3cdcab9e3610e973f0c74952ba5a9d8``.
    A NUL or a lone surrogate counts as U+FFFD, which a browser and BeautifulSoup 4.13 and later read for
    a reference to one where BeautifulSoup 4.12 hands it on, so the value does not depend on the version.
    """
    parts = [lead, citation]
    for item in items:
        parts.append(item["text"])
        parts.extend(item["subitems"])
    parts.append(checkbox_label)
    return hashlib.sha256(_NO_CHARACTER.sub("\ufffd", "\n".join(parts)).encode("utf-8")).hexdigest()


# How a browser picks the encoding of a page (HTML standard, "determining the character encoding"). The
# labels of UTF-8 are those of the Encoding standard; names and values are lower-cased only from A to Z.
_UTF8_LABELS = frozenset(
    ("unicode-1-1-utf-8", "unicode11utf8", "unicode20utf8", "utf-8", "utf8", "x-unicode20utf8")
)
_HEADER_UTF8 = re.compile(
    r";[\t ]*charset=(\"?)(?:" + "|".join(map(re.escape, sorted(_UTF8_LABELS))) + r")\1[\t ]*(?=[;,]|$)",
    re.A | re.I,
)
_PRESCAN = re.compile(r"<!--|<meta[\t\n\f\r /]|</?[a-z]|<[!/?]", re.A | re.I)
_SPACES = "\t\n\f\r "
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_HTTP_SPACES = "\t\n\r "
_TOKEN = frozenset("!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")


def _quoted_string(text: str, at: int) -> tuple[str, int]:
    """The value of the quoted string that starts at ``at`` (a '"') and where it ends, as a browser
    reads one in a MIME type (Fetch standard, "collect an HTTP quoted string")."""
    value = []
    at += 1
    while at < len(text):
        char, at = text[at], at + 1
        if char == '"':
            break
        if char == "\\":
            if at >= len(text):
                value.append(char)
                break
            char, at = text[at], at + 1
        value.append(char)
    return "".join(value), at


def _mime_type(header: str) -> tuple[str, dict[str, str]] | None:
    """``header`` read as a browser reads a MIME type (MIME Sniffing standard, "parse a MIME type"): its
    essence and its parameters, names in lower case, or None when a browser takes it for no MIME type."""
    text = header.strip(_HTTP_SPACES)
    slash = text.find("/")
    end = text.find(";", slash + 1) if slash >= 0 else -1
    end = len(text) if end < 0 else end
    kind, subtype = text[: max(slash, 0)], text[slash + 1 : end].rstrip(_HTTP_SPACES)
    if slash < 0 or not kind or not subtype or not set(kind + subtype) <= _TOKEN:
        return None
    parameters: dict[str, str] = {}
    at = end
    while at < len(text):
        at += 1  # past the ";"
        while at < len(text) and text[at] in _HTTP_SPACES:
            at += 1
        start = at
        while at < len(text) and text[at] not in ";=":
            at += 1
        name = text[start:at].translate(_ASCII_LOWER)
        if at < len(text) and text[at] == ";":
            continue
        at += 1  # past the "="
        if at >= len(text):
            break
        if text[at] == '"':
            value, at = _quoted_string(text, at)
            while at < len(text) and text[at] != ";":
                at += 1
        else:
            start = at
            while at < len(text) and text[at] != ";":
                at += 1
            value = text[start:at].rstrip(_HTTP_SPACES)
            if not value:
                continue
        readable = all(char == "\t" or " " <= char <= "~" or "\x80" <= char <= "\xff" for char in value)
        if name and set(name) <= _TOKEN and readable and name not in parameters:
            parameters[name] = value  # the first one counts
    return f"{kind}/{subtype}".translate(_ASCII_LOWER), parameters


def _header_names_utf8(header: str) -> bool:
    """Whether a browser reads ``header``, a Content-Type, as text/html in UTF-8: a MIME type of that
    essence whose charset is a label of UTF-8 (:func:`_mime_type`). Every "charset" in the header must
    also be written as one, which is stricter than a browser: it takes the first charset parameter, and
    none from inside a quoted value."""
    mime = _mime_type(header)
    charset = mime[1].get("charset", "") if mime is not None and mime[0] == "text/html" else ""
    if charset.strip(_SPACES).translate(_ASCII_LOWER) not in _UTF8_LABELS:
        return False
    return len(re.findall("charset", header, re.A | re.I)) == len(_HEADER_UTF8.findall(header))


def _attribute(text: str, at: int) -> tuple[str, str, int] | None:
    """The attribute at ``at`` as the encoding prescan reads it: (name, value, where it ends), or None at
    the end of the tag."""
    end = len(text)
    while at < end and text[at] in _SPACES + "/":
        at += 1
    if at >= end or text[at] == ">":
        return None
    start = at
    while at < end and text[at] not in _SPACES + "/>" and not (text[at] == "=" and at > start):
        at += 1
    name = text[start:at].translate(_ASCII_LOWER)
    while at < end and text[at] in _SPACES:
        at += 1
    if at >= end or text[at] != "=":
        return name, "", at
    at += 1
    while at < end and text[at] in _SPACES:
        at += 1
    if at < end and text[at] in "\"'":
        close = text.find(text[at], at + 1)
        close = end if close < 0 else close
        return name, text[at + 1 : close].translate(_ASCII_LOWER), close + 1
    start = at
    while at < end and text[at] not in _SPACES + ">":
        at += 1
    return name, text[start:at].translate(_ASCII_LOWER), at


def _charset_in_content(value: str) -> str | None:
    """The label after "charset=" in the content attribute of a <meta>, as a browser takes it, or None."""
    at = 0
    while (at := value.find("charset", at)) >= 0:
        at += len("charset")
        while at < len(value) and value[at] in _SPACES:
            at += 1
        if at < len(value) and value[at] == "=":
            break
    else:
        return None
    at += 1
    while at < len(value) and value[at] in _SPACES:
        at += 1
    if at < len(value) and value[at] in "\"'":
        close = value.find(value[at], at + 1)
        return None if close < 0 else value[at + 1 : close]
    end = at
    while end < len(value) and value[end] not in _SPACES + ";":
        end += 1
    return value[at:end] or None


def _meta_label(attributes: list[tuple[str, str]]) -> str | None:
    """The encoding label a <meta> with these attributes names, as the prescan reads it, or None: its
    charset attribute, or the charset in its content attribute when its http-equiv is content-type."""
    seen: dict[str, str] = {}
    for name, value in attributes:
        seen.setdefault(name, value)  # a repeated attribute counts once, with its first value
    if "charset" in seen:  # it wins over a content attribute
        return seen["charset"].strip(_SPACES)
    label = _charset_in_content(seen.get("content", ""))
    return label.strip(_SPACES) if label is not None and seen.get("http-equiv") == "content-type" else None


def _meta_labels(text: str) -> Iterator[tuple[str, int, int]]:
    """Each encoding label a <meta> in ``text`` names, with where its tag starts and where it ends.

    ``text`` holds one character per byte. It is read as the encoding prescan of a browser reads the
    first 1024 bytes of a page, skipping comments and the attributes of other tags, but to its end and
    without stopping at the first label.
    """
    at = 0
    while (found := _PRESCAN.search(text, at)) is not None:
        token = found.group().lower()
        meta = token.startswith("<meta")
        if not meta and (token == "<!--" or not token[-1].isalpha()):  # a comment, or "<!", "</", "<?"
            close = text.find("-->" if token == "<!--" else ">", found.start() + 2)
            at = len(text) if close < 0 else close + (3 if token == "<!--" else 1)
            continue
        at = found.end() - (1 if meta else 0)
        while not meta and at < len(text) and text[at] not in _SPACES + ">":
            at += 1  # the rest of the name of another tag
        attributes = []
        while (attribute := _attribute(text, at)) is not None:
            attributes.append(attribute[:2])
            at = attribute[2]
        label = _meta_label(attributes) if meta else None
        if label is not None:
            yield label, found.start(), at
        at += 1


def _encoding_problem(html: str | bytes, content_type: str | None) -> str | None:
    """Why a browser could read the agreement page in another encoding than UTF-8, described, or None.

    Pages are read as UTF-8 here (:func:`_decode`). A browser takes the encoding from a byte order mark,
    else from the charset in the Content-Type header, else from a <meta> it finds in the page, and
    guesses one when none of them names it. So the page may start with no byte order mark but UTF-8's.
    A page that came with a header (``content_type`` is not None, as for every live answer; a missing
    header is "") must say text/html with a charset of UTF-8 there, as a browser reads a MIME type
    (:func:`_header_names_utf8`): a browser then keeps UTF-8 whatever <meta> the page holds, so the
    places where the prescan read here and a browser's own reading of the markup differ (a comment
    closed by "--!>", a <meta> in a script or a title) cannot matter. Every encoding a <meta> names
    anywhere in the page must be UTF-8 all the same (a browser can switch to one it meets late when no
    header names one), and a page read without a header, as a saved page is, must name UTF-8 itself, in
    a byte order mark or a <meta> in its first 1024 bytes. Every captured answer names UTF-8 in the
    header and in a <meta> alike.
    """
    data = bytes(html) if isinstance(html, bytes | bytearray) else html.encode("utf-8", "surrogatepass")
    if data.startswith((b"\xfe\xff", b"\xff\xfe")):
        return "it starts with a UTF-16 byte order mark"
    if content_type is not None and not _header_names_utf8(content_type):
        return (
            f"its Content-Type header reads {content_type[:120]!r}, not text/html with a charset of UTF-8 "
            "as a browser reads one"
        )
    named = content_type is not None or data.startswith(b"\xef\xbb\xbf")
    text = data.decode("latin-1")
    for label, start, end in _meta_labels(text):
        if label not in _UTF8_LABELS:
            line = text.count("\n", 0, start) + 1
            return f"a <meta> on line {line} names the encoding {label[:40]!r}"
        named = named or end < 1024
    if not named:
        return (
            "it names no encoding where a browser looks for one (a byte order mark, a charset in the "
            "Content-Type header, a <meta> in its first 1024 bytes), and a browser then guesses"
        )
    return None


def parse_agreement(html: str | bytes, *, content_type: str | None = None) -> Agreement:
    """Read the agreement and its form from the home page (``GET /search/home/``).

    Verified on 2026-12-13 against two captures of the page (with and without the notice shown
    after a bounced request): the agreement is the ``div.card-body`` around ``form#agreement_form``
    and consists of the heading ``Get Access``, two paragraphs, an ordered list (item 1 with one
    nested ordered list of four sub-items, item 2 with none) and the checkbox label.

    Raises :class:`SenateError` when the page is not the agreement page or arrived incomplete, or
    when the ``html.parser`` in use lacks fixes of 2025 (:func:`_html_parser_misreads`, asked on
    every call), and :class:`AgreementChanged` when the page is the agreement page but the card or
    its form no longer has that layout: text this function would leave out of the fingerprint must
    never be accepted unseen. That covers the heading (its words are not in the fingerprint) and
    the nesting of the list (the fingerprint holds the items and sub-items as one flat sequence, so
    a sub-item moved up to the outer list, which changes the numbering item 2 refers to, would keep
    the fingerprint). It also covers markup that changes what a browser shows without changing a
    word: the card and everything in it must have exactly the elements and attributes of
    :data:`AGREEMENT_MARKUP`, the elements around the card (its parents in BeautifulSoup's tree and
    the elements open at its start tag) must be ones :data:`AROUND_CARD` allows, with the page's
    own <html> and <body> among them, the page may hold no style sheet of its own, and it may hold
    nothing that ``html.parser`` reads otherwise than a browser (:class:`_PageReader`). Two words a
    browser shows run together are refused as well (:func:`_joined_words`), and so is a page a browser
    could read in another encoding than UTF-8, judged from the page and ``content_type``, the
    Content-Type header it came with ("" when it came with none; None for a page read from a file),
    which must name UTF-8 (:func:`_encoding_problem`). A text change that keeps this layout
    parses, with another fingerprint. What the page's scripts and the style sheet files it links to do
    in a browser, and what the page shows outside the card, cannot be seen here
    (``docs/SENATE_AGREEMENT.md``).
    """
    page = _decode(html)
    soup = _soup(page)
    form = soup.find("form", id="agreement_form")
    if form is None:
        raise SenateError(
            f"this is not the eFD agreement page (title {_text(soup.title)!r}): form#agreement_form is missing"
        )
    _require_whole(page, "agreement")
    problem = html_parser_problem()
    if problem is not None:
        raise SenateError(f"the agreement page was not read and nothing was submitted: {problem}")
    card = form.find_parent("div", class_="card-body")
    heading = card.find(["h1", "h2", "h3", "h4", "h5", "h6"], recursive=False) if card else None
    paragraphs = card.find_all("p", recursive=False) if card else []
    lists = card.find_all("ol", recursive=False) if card else []
    label = form.find("label")
    if card is None or heading is None or len(paragraphs) != 2 or len(lists) != 1 or label is None:
        raise AgreementChanged(
            "the agreement card on the eFD home page no longer has the layout of 2026-12-13",
            page_text=_text(card) if card is not None else None,
        )
    encoding = _encoding_problem(html, content_type)
    if encoding is not None:
        raise AgreementChanged(
            f"the eFD home page no longer has the layout of 2026-12-13: {encoding}, so a browser can show "
            "other characters than the ones read here as UTF-8",
            page_text=_text(card),
        )

    if _text(heading) != AGREEMENT_HEADING:
        raise AgreementChanged(
            "the agreement card on the eFD home page no longer has the layout of 2026-12-13: its heading reads "
            f"{_text(heading)[:120]!r} instead of {AGREEMENT_HEADING!r}",
            page_text=_text(card),
        )

    items: list[dict[str, Any]] = []
    shape: list[tuple[tuple[str, int], ...]] = []
    for entry in lists[0].find_all("li", recursive=False):
        nested = entry.find_all(["ol", "ul"], recursive=False)
        shape.append(tuple((inner.name, len(inner.find_all("li", recursive=False))) for inner in nested))
        subitems = [_text(sub) for inner in nested for sub in inner.find_all("li", recursive=False)]
        items.append({"text": _own_text(entry, without=("ol", "ul")), "subitems": subitems})
    every_li = len(lists[0].find_all("li"))  # more than the items and sub-items: a deeper level
    if tuple(shape) != AGREEMENT_LIST_SHAPE or every_li != sum(1 + len(item["subitems"]) for item in items):
        raise AgreementChanged(
            "the agreement card on the eFD home page no longer has the layout of 2026-12-13: its list is not "
            "two items with four sub-items nested in the first",
            page_text=_text(card),
        )
    lead, citation, checkbox_label = _text(paragraphs[0]), _text(paragraphs[1]), _text(label)

    covered = [_text(heading), lead, citation]
    for item in items:
        covered.append(item["text"])
        covered.extend(item["subitems"])
    covered.append(checkbox_label)
    if _squash(" ".join(covered)) != _text(card):
        raise AgreementChanged(
            "the agreement card on the eFD home page holds text outside the layout of 2026-12-13",
            page_text=_text(card),
        )

    fields = {tag.get("name"): tag for tag in form.find_all(["input", "select", "textarea", "button"])}
    box, token = fields.get("prohibition_agreement"), fields.get("csrfmiddlewaretoken")
    posts_back = (form.get("method") or "").upper() == "POST" and (form.get("action") or "").strip() in (
        "",
        "/search/home/",
    )
    if (
        not posts_back
        or len(fields) != 2
        or box is None
        or box.get("value") != "1"
        or not (token and token.get("value"))
    ):
        raise AgreementChanged(
            "the agreement form on the eFD home page is not the form verified on 2026-12-13",
            page_text=_text(card),
        )

    difference = _markup_difference(card)
    if difference is not None:
        raise AgreementChanged(
            "the agreement card on the eFD home page no longer has the layout of 2026-12-13: its markup "
            f"differs {difference}, and markup alone can change what a browser shows without changing a word",
            page_text=_text(card),
        )
    style = _page_style(soup)
    if style is not None:
        raise AgreementChanged(
            f"the eFD home page no longer has the layout of 2026-12-13: it holds {style}, which can "
            "change what the agreement card shows without changing a word",
            page_text=_text(card),
        )
    around = _surroundings_difference(card)
    if around is not None:
        raise AgreementChanged(
            f"the eFD home page no longer has the layout of 2026-12-13: the agreement card is inside {around}, "
            "and an element or attribute around the card can hide it or change how it is shown",
            page_text=_text(card),
        )
    problem = _PageReader(page, (card.sourceline, card.sourcepos)).read()
    if problem is not None:
        raise AgreementChanged(
            f"the eFD home page no longer has the layout of 2026-12-13: {problem}, so the card a browser "
            "shows can differ from the card read here",
            page_text=_text(card),
        )
    joined = _joined_words(card)
    if joined is not None:
        raise AgreementChanged(
            f"the agreement card on the eFD home page no longer has the layout of 2026-12-13: {joined}",
            page_text=_text(card),
        )
    try:
        sha256 = agreement_fingerprint(lead, citation, items, checkbox_label)
    except UnicodeError as exc:
        raise SenateError(
            f"the agreement text could not be read ({type(exc).__name__}): nothing was submitted"
        ) from None

    return Agreement(
        heading=_text(heading),
        lead=lead,
        citation=citation,
        items=items,
        checkbox_label=checkbox_label,
        sha256=sha256,
        csrf_token=str(token.get("value")),
    )


# --- telling the site's answers apart ---------------------------------------------------------------
def classify(response_status: int, headers: Mapping[str, str] | None, body: str | bytes | None) -> str:
    """Name what an eFD response means before anything tries to parse it.

    Verified on 2026-12-13 (docs/sources/senate.md, section 4.1):

    * 302 to ``/search/home/``: the agreement is not in effect (``agreement_required``).
    * 302 to ``/search/``: answer of a report route for an id that does not exist, seen with an
      agreed session on both the ptr and the paper route (``unknown_report``).
    * 403 whose whole body is the 53-byte sentence in ``AGREEMENT_REQUIRED_BODY``: the data
      endpoint without the agreement (``agreement_required``).
    * 403 with "CSRF verification failed": the framework's CSRF page (``csrf_failed``).
    * 404: the site's "Page Not Found" page (``not_found``).
    * 200 with a JSON content type, or an HTML page titled ``eFD: ...``: ``ok``; but the home page
      (title ``eFD: Home`` or ``form#agreement_form``) where another page was asked for means a
      redirect was followed to the agreement (``agreement_required``).

    Everything else is ``refused``: any other 403, any 429, a 200 that is not an eFD page (a
    challenge page) or whose title cannot be read, a redirect to anywhere else, any other status.
    That is deliberately broad: an answer nobody has seen is not parsed and not retried. The client
    hands every 3xx and 4xx answer to this function; a 5xx never reaches it, because the HTTP layer
    raises for it first.
    """
    status = int(response_status)
    text = _decode(body or "")
    if status in _REDIRECTS:
        return {"/search/home/": AGREEMENT_REQUIRED, "/search/": UNKNOWN_REPORT}.get(
            _redirect_path(headers) or "", REFUSED
        )
    if status == 403:
        if text.strip() == AGREEMENT_REQUIRED_BODY:
            return AGREEMENT_REQUIRED
        return CSRF_FAILED if "CSRF verification failed" in text else REFUSED
    if status == 404:
        return NOT_FOUND
    if status != 200:
        return REFUSED
    if "json" in _header(headers, "Content-Type").lower():
        return OK
    found = _TITLE.search(text)
    try:
        title = _squash(unescape(found.group(1))) if found else ""
    except ValueError:  # a decimal reference of more than 4300 digits: a page that cannot be read
        return REFUSED
    if title == HOME_TITLE or _AGREEMENT_FORM.search(text):
        return AGREEMENT_REQUIRED
    return OK if title.startswith("eFD:") else REFUSED


# --- search results ---------------------------------------------------------------------------------
def parse_search(payload: dict[str, Any]) -> tuple[list[ReportRef], int, list[str]]:
    """Turn one answer of ``POST /search/report/data/`` into ``(refs, recordsTotal, warnings)``.

    Verified on 2026-12-13 on 156 rows (12 months of PTRs): the answer is
    ``{"draw", "recordsTotal", "recordsFiltered", "data", "result": "ok"}`` and each row is five
    strings: first name, last name, office, link HTML, date. The link is
    ``/search/view/ptr/<uuid>/`` for an electronic report and ``/search/view/paper/<uuid>/`` for a
    scanned one; its text is ``Periodic Transaction Report for MM/DD/YYYY`` with ``(Amendment N)``
    appended for amendments.

    Two dates, two clocks: the date column is the filing day in US Eastern time and becomes
    ``filing_date``. The date in the link text is the filing day in UTC, so it can be one day later;
    for an amendment it is the date of the report being amended. It is kept in ``extra`` and, for
    amendments, as ``original_report_date``.

    A row whose link cannot be read is skipped with a warning and never guessed. Raises
    :class:`SenateError` when the answer as a whole does not have the verified shape.
    """
    if (
        not isinstance(payload, dict)
        or payload.get("result") != "ok"
        or not isinstance(payload.get("data"), list)
    ):
        result = payload.get("result") if isinstance(payload, dict) else type(payload).__name__
        raise SenateError(f"the eFD search answer does not have the verified shape (result: {result!r})")
    total = payload.get("recordsTotal")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise SenateError(f"the eFD search answer has no usable recordsTotal ({total!r})")

    refs: list[ReportRef] = []
    warnings: list[str] = []
    for index, row in enumerate(payload["data"]):
        try:
            ref, doubt = _ref_from_row(row)
        except ValueError as exc:
            warnings.append(f"search row {index} skipped: {exc}")
            continue
        refs.append(ref)
        if doubt:
            warnings.append(f"search row {index} ({ref.report_id}): {doubt}")
    return refs, total, warnings


def _ref_from_row(row: Any) -> tuple[ReportRef, str | None]:
    """One search row -> ``(ref, doubt)``; ValueError when the row cannot be tied to a report."""
    if not isinstance(row, list) or len(row) != 5 or not all(isinstance(cell, str) for cell in row):
        raise ValueError("it is not a list of five strings")
    first, last, office, link, filed = row
    anchor = _LINK.search(link)
    if anchor is None:
        raise ValueError(f"no link in its fourth column: {link[:120]!r}")
    target = urlsplit(urljoin(BASE_URL + "/", unescape(anchor.group("href")).strip()))
    route = _REPORT_PATH.fullmatch(target.path)
    if target.scheme != "https" or target.hostname != HOST or route is None:
        raise ValueError(f"its link is not a report page: {anchor.group('href')[:120]!r}")
    link_text = _squash(unescape(_TAG.sub(" ", anchor.group("text"))))
    label = _REPORT_LABEL.fullmatch(link_text)
    link_date = from_us_date(label.group(1)) if label else None
    if label is None or link_date is None:
        raise ValueError(f"its link text is not a PTR label: {link_text[:120]!r}")

    kind, report_id = route.group(1).lower(), route.group(2).lower()
    amendment = int(label.group(2) or 0)
    first_name = _squash(first)
    last_name = _squash(last).rstrip(", ")
    filing_date = from_us_date(filed.strip())
    ref = ReportRef(
        source=SRC_SENATE,
        report_id=report_id,
        url=f"{BASE_URL}/search/view/{kind}/{report_id}/",
        filer_name=" ".join(part for part in (first_name, last_name) if part),
        filing_date=filing_date,
        first_name=first_name or None,
        last_name=last_name or None,
        amendment=amendment,
        original_report_date=link_date if amendment else None,
        paper=kind == "paper",
        extra={
            "office": _squash(office),
            "link_text": link_text,
            "link_date": link_date,
            "raw_first": first,
            "raw_last": last,
        },
    )
    return ref, None if filing_date else f"its date column is not a date: {filed[:40]!r}"


# --- report pages -----------------------------------------------------------------------------------
def parse_ptr_page(html: str | bytes, ref: ReportRef) -> PtrReport:
    """Read an electronic report page (``GET /search/view/ptr/<uuid>/``).

    Verified on 2026-12-13 on 36 pages holding 193 rows:

    * title ``eFD: Print Periodic Transaction Report``; ``h1`` reads
      ``Periodic Transaction Report for MM/DD/YYYY`` plus ``(Amendment N)`` on amendments. That
      date is the filing day in US Eastern time (for an amendment: the day of the amended report).
    * ``h2.filedReport`` reads ``<courtesy title> <name> (<Last, First>)``.
    * ``Filed MM/DD/YYYY @ H:MM AM/PM`` is US Eastern wall-clock time without a zone; a time on
      the full hour is printed without minutes (``@ 3 PM``).
    * one table with the columns in ``PTR_COLUMNS``; ``(N transactions total)`` states the row
      count and matched on every page. Rows are listed in the page's order, usually newest first.
    * ticker cell: ``--`` or a link whose text is the symbol, nothing else; asset cell: the name as
      the cell's own text, then optional ``div.text-muted`` blocks of ``Label: value`` details
      (``Rate/Coupon``, ``Matures`` on bonds; ``Company``, ``Description`` on non-public and other
      assets). A ``<div>`` in the ticker cell, a link without text, or a ``<div>`` in the asset cell
      that is not a detail block was not seen: the cell's text is kept as ``details["ticker_raw"]``
      / ``details["asset_raw"]``, a warning is recorded, and no ticker is taken from such a ticker
      cell. Any other element in these cells is read as part of the cell's text.
    * asset types: ``Stock``, ``Municipal Security``, ``Other``, ``Corporate Bond``,
      ``Non-Public Stock`` (``ASSET_TYPES_SEEN``). Any other label is classed by the documented
      rule (``option`` when it contains that word, else ``other``) and recorded in ``warnings``.
    * an Exchange row prints two lines in both cells (given up, then received); ``asset_name`` joins
      them with " / " and ``details`` keeps ``tickers`` and ``assets`` line by line.
    * some Stock rows print ``--`` as ticker and put the symbol in front of the name
      (``AAPL - Apple Inc. - Common Stock``); one names the asset by its symbol alone (``WBD``).
      ``ticker`` stays None for those, because the ticker column is empty; the symbol is offered
      as ``details["ticker_in_name"]``.

    Not seen in that sample, so untested against real pages: stock options, the amount brackets
    between $5,000,001 and $50,000,000, a report without rows, an exchange with two linked symbols
    (``ticker`` is None then, with a warning).

    Raises :class:`SenateError` when the page is not a PTR page (wrong title or heading, the
    agreement page, a 404 page), arrived incomplete (no closing ``</html>``) or its table does not
    have the verified columns: a lapsed session, a cut-off body or a changed layout must never read
    as "a report with no transactions" or as shortened rows. Things that are merely odd (an
    unknown owner, asset type, transaction type or amount, a row with the wrong number of cells, a
    row count that differs from the stated total, a ticker or asset cell in markup that was not
    seen, an empty asset name) are recorded in ``warnings`` and the rest is still returned.
    """
    page = _decode(html)
    soup = _soup(page)
    title, report_title = _text(soup.title), _text(soup.find("h1"))
    if title != PTR_TITLE or not report_title.startswith("Periodic Transaction Report"):
        raise SenateError(
            f"this is not an electronic PTR page (title {title!r}, heading {report_title!r}); nothing was parsed"
        )
    _require_whole(page, "PTR")
    warnings: list[str] = []
    extra: dict[str, Any] = {"report_title": report_title, "report_date": None, "amendment": ref.amendment}
    label = _REPORT_LABEL.fullmatch(report_title)
    if label is None:
        warnings.append(f"report heading not understood: {report_title!r}")
    else:
        extra["report_date"] = from_us_date(label.group(1))
        extra["amendment"] = int(label.group(2) or 0)
        if extra["amendment"] != ref.amendment:
            warnings.append(
                f"the page says amendment {extra['amendment']}, the search row said {ref.amendment}"
            )

    page_text = _text(soup)
    filer_name = _read_filer(soup, ref, extra, warnings)
    filed_at, precision = _read_filed(soup, page_text, ref, extra, warnings)
    found = _STATED_TOTAL.search(page_text)
    extra["stated_total"] = int(found.group(1)) if found else None
    rows = _read_rows(soup, extra["stated_total"], warnings)
    return PtrReport(
        ref=ref,
        filer_name=filer_name,
        filed_at=filed_at,
        filed_precision=precision,
        rows=rows,
        paper=False,
        warnings=warnings,
        extra=extra,
    )


def _read_filer(soup: BeautifulSoup, ref: ReportRef, extra: dict[str, Any], warnings: list[str]) -> str:
    """The filer's name from ``h2.filedReport`` without courtesy title and ``(Last, First)`` part."""
    heading = _text(soup.find("h2", class_="filedReport"))
    extra.update(filer_heading=heading or None, courtesy_title=None, filer_last_first=None)
    if not heading:
        warnings.append("filer heading not found; the name from the search row is used")
        return ref.filer_name
    name = heading
    listed = _FILER_HEADING.fullmatch(heading)
    if listed is None:
        warnings.append(f"filer heading without its '(Last, First)' part: {heading!r}")
    else:
        name, extra["filer_last_first"] = listed.group(1), _squash(listed.group(2))
    for courtesy in COURTESY_TITLES:
        if name.startswith(courtesy + " "):
            extra["courtesy_title"] = courtesy
            return name[len(courtesy) + 1 :]
    warnings.append(f"filer heading without a known courtesy title: {heading!r}")
    return name


def _read_filed(
    soup: BeautifulSoup, page_text: str, ref: ReportRef, extra: dict[str, Any], warnings: list[str]
) -> tuple[str | None, str]:
    """``(filed_at as UTC ISO, precision)`` from the page's "Filed ..." stamp (US Eastern time)."""
    text = next((t for t in map(_text, soup.find_all("p", class_="muted")) if "Filed" in t), page_text)
    stamp = _FILED_STAMP.search(text)
    if stamp is not None:
        month, day, year, hour, minute = (int(part or 0) for part in stamp.groups()[:5])
        afternoon = stamp.group(6).upper() == "P"
        try:
            if not 1 <= hour <= 12:
                raise ValueError(f"hour {hour}")
            local = datetime(year, month, day, hour % 12 + (12 if afternoon else 0), minute)
        except ValueError:
            warnings.append(f"filed stamp is not a real time: {stamp.group(0)!r}")
        else:
            extra["filed_text"] = stamp.group(0)
            if ref.filing_date and ref.filing_date != local.date().isoformat():
                warnings.append(
                    f"the page was filed on {local.date().isoformat()}, the search row said {ref.filing_date}"
                )
            return eastern_to_utc_iso(local), PRECISION_MINUTE
    day_only = _FILED_DATE.search(text)
    filed_day = from_us_date(day_only.group(1)) if day_only else None
    extra["filed_text"] = day_only.group(0) if day_only else None
    if filed_day is None:
        warnings.append("no 'Filed' stamp on the page; the date of the search row is used")
        filed_day = ref.filing_date
    else:
        warnings.append(f"the 'Filed' stamp has no time of day: {extra['filed_text']!r}")
    return (f"{filed_day}T00:00:00Z" if filed_day else None), PRECISION_DATE


def _read_rows(soup: BeautifulSoup, stated_total: int | None, warnings: list[str]) -> list[PtrRow]:
    """Every transaction row of the one table whose header matches ``PTR_COLUMNS``."""
    tables = soup.find_all("table")
    matching = [t for t in tables if tuple(_text(th) for th in t.find_all("th")) == PTR_COLUMNS]
    if not tables and stated_total == 0:
        return []
    if len(matching) != 1:
        raise SenateError(
            f"the PTR page has {len(tables)} table(s), {len(matching)} with the verified columns; nothing was parsed"
        )
    rows: list[PtrRow] = []
    for line in matching[0].find_all("tr"):
        if line.find("th") is not None:
            continue
        cells = line.find_all("td", recursive=False)
        if len(cells) != len(PTR_COLUMNS):
            warnings.append(
                f"a table row has {len(cells)} cells instead of {len(PTR_COLUMNS)}; it was skipped"
            )
            continue
        rows.append(_read_row(cells, warnings))
    if stated_total is None:
        warnings.append("the '(N transactions total)' summary was not found")
    elif len(rows) != stated_total:
        warnings.append(f"{len(rows)} rows were read but the page states {stated_total} transactions")
    return rows


def _cell_lines(cell: Tag) -> tuple[list[str], list[Tag]]:
    """A cell's own text split at ``<br>``, and its ``<div>`` children, which are left out of it."""
    lines: list[list[str]] = [[]]
    blocks: list[Tag] = []
    for node in cell.children:
        if isinstance(node, Tag):
            if node.name == "br":
                lines.append([])
            elif node.name == "div":
                blocks.append(node)
            else:
                lines[-1].append(node.get_text(" "))
        elif _is_text(node):
            lines[-1].append(str(node))
    texts = [_squash(" ".join(parts)) for parts in lines]
    while len(texts) > 1 and not texts[-1]:
        texts.pop()
    return texts, blocks


def _is_detail_block(block: Tag) -> bool:
    """True for the one detail markup seen in asset cells: ``<div class="text-muted">``."""
    return block.name == "div" and "text-muted" in (block.get("class") or [])


def _all_text(lines: list[str], blocks: list[Tag]) -> str:
    """Every piece of text of a cell, lines first, then blocks, joined with " / "."""
    return " / ".join(part for part in [*lines, *map(_text, blocks)] if part)


def _detail_pairs(block: Tag) -> dict[str, str]:
    """``<em>Label:</em> value`` pairs of one detail block, keyed ``rate_coupon``, ``matures``, ...

    Text in front of the first label, which no captured page has, is kept under ``detail``.
    """
    pairs: list[tuple[str, list[str]]] = [("detail", [])]
    for node in block.children:
        if isinstance(node, Tag) and node.name == "em":
            key = re.sub(r"[^a-z0-9]+", "_", node.get_text(" ").lower()).strip("_")
            pairs.append((key or "detail", []))
        elif isinstance(node, Tag):
            pairs[-1][1].append(node.get_text(" "))
        elif _is_text(node):
            pairs[-1][1].append(str(node))
    found = {key: _squash(" ".join(parts)) for key, parts in pairs}
    return {key: value for key, value in found.items() if value}


def _read_row(cells: list[Tag], warnings: list[str]) -> PtrRow:
    """One table row (nine cells in the order of ``PTR_COLUMNS``) -> :class:`PtrRow`."""
    number = _text(cells[0])
    where = f"row {number or '?'}"
    details: dict[str, Any] = {}

    date_text = _text(cells[1])
    tx_date = from_us_date(date_text)
    if tx_date is None:
        warnings.append(f"{where}: transaction date not understood: {date_text!r}")
    owner_raw = _text(cells[2])
    owner = normalize_owner(owner_raw)
    if owner is None:
        warnings.append(f"{where}: unknown owner {owner_raw!r}")

    # The ticker cell holds "--", a link whose text is the symbol, or both on two lines; nothing else
    # was seen. A <div> in it, or a link without text, may hide a symbol: no ticker is taken then.
    ticker_lines, ticker_blocks = _cell_lines(cells[3])
    symbols = [clean_ticker(entry) for entry in ticker_lines]
    listed = [symbol for symbol in symbols if symbol]
    ticker = listed[0] if len(listed) == 1 else None
    unseen = [f"a <{block.name}> block" for block in ticker_blocks] + [
        f"a link without text to {str(link.get('href') or '')[:120]!r}"
        for link in cells[3].find_all("a")
        if not _text(link)
    ]
    if unseen:
        ticker = None
        found_text = _all_text(ticker_lines, ticker_blocks)
        if found_text:
            details["ticker_raw"] = found_text
        warnings.append(
            f"{where}: the ticker cell holds markup not seen on 2026-12-13 ({'; '.join(unseen)}), so no ticker "
            "was taken from it" + (f"; its text: {found_text!r}" if found_text else "")
        )
    elif len(listed) > 1:
        warnings.append(
            f"{where}: the ticker cell lists {len(listed)} symbols ({', '.join(listed)}); none was chosen"
        )
    if not unseen and any(
        symbol is None and entry not in ("", NO_VALUE)
        for entry, symbol in zip(ticker_lines, symbols, strict=True)
    ):
        details["ticker_raw"] = " / ".join(ticker_lines)
        warnings.append(f"{where}: ticker text not understood: {details['ticker_raw']!r}")

    # The asset cell holds the name as its own text, then optional div.text-muted detail blocks.
    asset_lines, blocks = _cell_lines(cells[4])
    asset_lines = [entry for entry in asset_lines if entry]
    asset_name = " / ".join(asset_lines)
    if len(asset_lines) > 1 or len(ticker_lines) > 1:
        details["tickers"], details["assets"] = symbols, asset_lines
    for block in blocks:
        if _is_detail_block(block):
            details.update(_detail_pairs(block))
    if not all(map(_is_detail_block, blocks)):
        details["asset_raw"] = _all_text(asset_lines, blocks)
        warnings.append(
            f"{where}: the asset cell holds a block that is not a detail block (div.text-muted), which was "
            f"not seen on 2026-12-13; the cell's text: {details['asset_raw']!r}"
        )
    if not asset_name:
        warnings.append(f"{where}: the asset cell has no asset name")

    type_raw = _text(cells[5])
    kind = type_raw.lower()
    asset_type = ASSET_STOCK if kind == "stock" else ASSET_OPTION if "option" in kind else ASSET_OTHER
    if type_raw not in ASSET_TYPES_SEEN:
        warnings.append(
            f"{where}: asset type {type_raw!r} was not seen on 2026-12-13; it was read as {asset_type!r}"
        )
    tx_raw = _text(cells[6])
    tx_type = _TX_TYPES.get(tx_raw.lower())
    if tx_type is None:
        warnings.append(f"{where}: unknown transaction type {tx_raw!r}")
    amount_raw = _text(cells[7])
    amount_min, amount_max = parse_amount(amount_raw)
    if amount_min is None:
        warnings.append(f"{where}: amount not understood: {amount_raw!r}")
    comment = _text(cells[8])

    if ticker is None and asset_type in (ASSET_STOCK, ASSET_OPTION):
        # "AAPL - Apple Inc. - Common Stock", or a name that is nothing but the symbol ("WBD")
        hint = _TICKER_IN_NAME.match(asset_name)
        symbol = hint.group(1) if hint else asset_name
        if symbol and clean_ticker(symbol) == symbol:
            details["ticker_in_name"] = symbol

    return PtrRow(
        row=number,
        tx_date=tx_date,
        owner=owner,
        owner_raw=owner_raw,
        ticker=ticker,
        asset_name=asset_name,
        asset_type=asset_type,
        asset_type_raw=type_raw,
        tx_type=tx_type,
        tx_type_raw=tx_raw,
        amount_min=amount_min,
        amount_max=amount_max,
        amount_raw=amount_raw,
        comment=None if comment in ("", NO_VALUE) else comment,
        details=details,
    )


def parse_paper_page(html: str | bytes, ref: ReportRef) -> PtrReport:
    """Read a scanned filing page (``GET /search/view/paper/<uuid>/``).

    Verified on 2026-12-13 on 2 pages: title ``eFD: View Report``, one ``img.filingImage`` per
    scanned page served from ``efd-media-public.senate.gov``, captions ``Page N of M``. The page
    carries no filer name, no filing time and no machine-readable transaction, so the report has
    ``paper=True``, no rows, the name and date of the search row, and the image URLs in ``extra``.
    The images themselves are not fetched.

    Raises :class:`SenateError` when the page is not a scanned filing page or arrived incomplete.
    """
    page = _decode(html)
    soup = _soup(page)
    title = _text(soup.title)
    if title != PAPER_TITLE:
        raise SenateError(f"this is not a scanned filing page (title {title!r}); nothing was parsed")
    _require_whole(page, "scanned filing")
    images = [
        urljoin(BASE_URL + "/", str(img["src"]))
        for img in soup.find_all("img", class_="filingImage", src=True)
    ]
    stated = {int(count) for count in _PAGE_OF.findall(_text(soup))}
    warnings: list[str] = []
    if not images:
        warnings.append("no page images found on the scanned filing page")
    elif stated and stated != {len(images)}:
        warnings.append(f"{len(images)} page images found but the captions say {sorted(stated)}")
    return PtrReport(
        ref=ref,
        filer_name=ref.filer_name,
        filed_at=f"{ref.filing_date}T00:00:00Z" if ref.filing_date else None,
        filed_precision=PRECISION_DATE,
        rows=[],
        paper=True,
        warnings=warnings,
        extra={"pages": len(images), "images": images},
    )


# --- cookies ----------------------------------------------------------------------------------------
def _cookie_applies(domain: str) -> bool:
    """True when a cookie with this domain is sent to the eFD host."""
    bare = domain.lstrip(".")
    return bool(bare) and (HOST == bare or HOST.endswith("." + bare))


def _cookie_from_record(record: Any) -> Cookie | None:
    """Rebuild a stored cookie; None for anything that is not one of this host's cookies."""
    if not isinstance(record, dict):
        return None
    name, value, domain, expires = (record.get(key) for key in ("name", "value", "domain", "expires"))
    if not (
        isinstance(name, str)
        and isinstance(value, str)
        and isinstance(domain, str)
        and _cookie_applies(domain)
    ):
        return None
    dotted = domain.startswith(".")
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=dotted,
        domain_initial_dot=dotted,
        path=str(record.get("path") or "/"),
        path_specified=True,
        secure=bool(record.get("secure", True)),
        expires=expires if isinstance(expires, int) else None,
        discard=not isinstance(expires, int),
        comment=None,
        comment_url=None,
        rest={},
    )


# --- the client -------------------------------------------------------------------------------------
@dataclass
class _Recovery:
    """What one public call may still do to repair its session: one handshake, one CSRF reload."""

    handshakes: int = 1
    csrf_reloads: int = 1


def _agreement_command(settings: Settings) -> str:
    """The command that shows the agreement, as typed where commands are typed. These words reach the
    web terminal and the brief, so no path outside the project folder is in them. The command reads the
    desk's database and lifts its pause there: it is given this desk's database, by --db when a plain
    run would open another one (see :func:`insiderdesk.config.command_for_others`)."""
    return command_for_others("senate-agreement", settings.db_path)


class SenateEFD:
    """Client for the eFD search and report pages (a :class:`insiderdesk.sources.ptr.PtrSource`).

    Request shapes are the ones that worked on 2026-12-13 and nothing else is sent:

    * ``GET /search/home/`` without a Referer;
    * ``POST /search/home/`` with the two form fields of the agreement form and
      ``Referer: <home page>`` (the token travels as the form field only);
    * ``POST /search/report/data/`` with ``Referer: <search page>``, ``X-Requested-With`` and
      ``X-CSRFToken`` carrying the ``csrftoken`` cookie;
    * ``GET`` of a report page with ``Referer: <search page>``;
    * ``GET /search/`` without a Referer, only to get the ``csrftoken`` cookie set again.

    Redirects are never followed, every 3xx and 4xx answer comes back to this class to be
    classified (so any 4xx that is not one of the site's known answers pauses the source), and no
    request is retried by the HTTP layer: a transport failure or a 5xx surfaces as
    :class:`insiderdesk.http.HTTPError` and the next poll tries again.

    Cookie and token values are never logged. The session lives in the shared cookie jar of
    ``http`` and, between runs, in the store under ``KV_SESSION``.
    """

    source = SRC_SENATE

    def __init__(
        self,
        http: Http,
        settings: Settings,
        store: Store | None = None,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.http = http
        self.settings = settings
        self.store = store
        self._now = now
        self._memory: dict[str, Any] = {}  # stands in for the store's key-value table when there is none
        self._restored = False
        self._handshake_lock = asyncio.Lock()

    # -- switch ----------------------------------------------------------------------------------
    def enabled(self) -> tuple[bool, str]:
        """``(True, "")`` when the feed may be polled, else ``(False, why)`` in words for the operator.

        Off unless ``SENATE_EFD_ACCEPT_AGREEMENT`` is true; off while this Python's html.parser lacks
        the fixes of 2025 (:func:`html_parser_problem`); off while the site's agreement text is not
        the accepted one; off for a day after the site refused a request.
        """
        blocker = self._blocker()
        return (True, "") if blocker is None else (False, str(blocker))

    def _blocker(self) -> SenateError | None:
        """The reason this source may not send polling requests right now, as the error to raise."""
        if not self.settings.senate_accept_agreement:
            return AgreementRequired(
                "Senate feed is off. The eFD site makes every visitor accept an agreement on the legal limits "
                f"for obtaining and using its reports. Read it with {_agreement_command(self.settings)} (or in "
                "docs/SENATE_AGREEMENT.md); if you accept it, set SENATE_EFD_ACCEPT_AGREEMENT=true."
            )
        problem = html_parser_problem()
        if problem is not None:  # nothing to send: no agreement page could be read
            return SenateError(f"Senate feed is off: {problem}.")
        flag = self._changed_flag()
        if flag is not None:
            return AgreementChanged(self._changed_reason(flag))
        pause = self._pause_record()
        if pause is not None:
            return SenateRefused(
                self._pause_reason(pause), status=pause.get("status"), request_id=pause.get("request_id")
            )
        return None

    def _require_enabled(self) -> None:
        blocker = self._blocker()
        if blocker is not None:
            raise blocker

    # -- the agreement ---------------------------------------------------------------------------
    async def agreement(self) -> Agreement:
        """Fetch the home page and return the agreement it shows right now. Never submits anything.

        Usable while the source is off: `insiderdesk senate-agreement` shows the operator this
        text. As a side effect the "text changed" record is updated (set when the fingerprint is
        not the accepted one, cleared when it is), and a pause left by an earlier refusal is lifted,
        because the site has just answered normally.

        What the home page answers to a session that already carries the agreement was not
        observed. If it is anything but the agreement page, the session cookie is dropped from the
        jar (the stored copy is kept) and the page is fetched once more as a new visitor.
        """
        resp = await self._send("GET", HOME_URL)
        verdict = classify(resp.status, resp.headers, resp.content)
        if verdict not in (AGREEMENT_REQUIRED, REFUSED) and self._cookie(SESSION_COOKIE) is not None:
            self._forget_session(stored=False)
            resp = await self._send("GET", HOME_URL)
            verdict = classify(resp.status, resp.headers, resp.content)
        if verdict == REFUSED:
            raise self._refused(resp)
        if verdict != AGREEMENT_REQUIRED or resp.status != 200:
            raise SenateError(f"the eFD home page did not show the agreement (HTTP {resp.status})")
        try:
            agreement = parse_agreement(resp.content, content_type=resp.headers.get("Content-Type") or "")
        except AgreementChanged:
            self._flag_changed(None)
            raise
        if len(agreement.csrf_token.strip()) >= MIN_SECRET_LENGTH:
            remember_secret_text(agreement.csrf_token)  # an error page quoting the form must not show it
        if agreement.sha256 == self._accepted_sha256():
            self._kv_delete(KV_CHANGED)
        else:
            self._flag_changed(agreement.sha256)
        self._kv_delete(KV_PAUSED)
        return agreement

    async def accept_agreement(self) -> None:
        """Submit the agreement form for the operator and keep the session it creates.

        Only when the operator opted in AND the text shown right now has the fingerprint they
        accepted. Otherwise :class:`AgreementRequired` / :class:`AgreementChanged` is raised and
        the POST is not sent; a changed text is also recorded, which switches the source off.

        The POST is the one verified on 2026-12-13: fields ``prohibition_agreement=1`` and
        ``csrfmiddlewaretoken`` (from the page just fetched), ``Referer`` the home page, redirects
        off. It must answer 302 to ``/search/`` and set ``sessionid``; anything else pauses the
        source for a day, so the form is never submitted in a loop.
        """
        self._require_enabled()
        agreement = await self.agreement()
        if agreement.sha256 != self._accepted_sha256():
            raise AgreementChanged(self._changed_reason(self._kv_get(KV_CHANGED) or {}))
        form = {"prohibition_agreement": "1", "csrfmiddlewaretoken": agreement.csrf_token}
        resp = await self._send("POST", HOME_URL, data=form, referer=HOME_URL)
        if classify(resp.status, resp.headers, resp.content) == REFUSED:
            raise self._refused(resp)
        accepted = resp.status == 302 and _redirect_path(resp.headers) == "/search/"
        if not accepted or self._cookie(SESSION_COOKIE) is None:
            pause = self._pause(
                f"the site did not accept the agreement form the way it did on 2026-12-13 (HTTP {resp.status})",
                resp.status,
                resp.headers.get("X-Request-ID"),
            )
            raise SenateError(self._pause_reason(pause))
        self._kv_set(KV_ACCEPTED, {"accepted_at": iso(self._now()), "sha256": agreement.sha256})
        self._save_session()
        log.info("Senate eFD: agreement %s... accepted for a new session", agreement.sha256[:12])

    async def probe(self) -> Response:
        """One plain GET of the home page, for `insiderdesk doctor`: no session restored, nothing
        submitted. An answer :func:`classify` calls a refusal pauses the source, as any refusal does."""
        resp = await self.http.request(
            "GET", HOME_URL, follow_redirects=False, ok_statuses=_CLASSIFIED_STATUSES, retries=0
        )
        if classify(resp.status, resp.headers, resp.content) == REFUSED:
            raise self._refused(resp)
        return resp

    # -- discovery and reports -------------------------------------------------------------------
    async def discover(self, since: date) -> list[ReportRef]:
        """Every PTR the search lists as filed on or after ``since``, newest first, one per report id.

        One POST per page of 100 until ``recordsTotal`` rows are read (verified 2026-12-13: 156
        reports in 12 months came as pages of 100 and 56). The request asks for report type 11
        with ``submitted_start_date`` = ``since`` at 00:00:00, ordered by the date column,
        newest first.

        The site ignores a date it cannot read and then returns every PTR since 2012, so the answer
        is checked: a row filed more than one day before ``since`` raises :class:`SenateError`, as
        does a search that needs more than ``MAX_PAGES`` pages. Rows of the day before ``since``
        are passed on (the filter's time zone is unknown).

        A row whose date column cannot be read is no sign of an ignored filter. It is passed on
        without a filing date (``parse_search`` has logged it; the report page carries its own
        "Filed" stamp). For an original report the date in its link text, the filing day in UTC
        and so never earlier than the Eastern one, still takes part in the check; an amendment's
        link names the amended report's date, which says nothing about when the amendment was filed.
        """
        self._require_enabled()
        if isinstance(since, datetime):
            since = since.date()
        recovery = _Recovery()
        earliest = since - timedelta(days=DATE_SLACK_DAYS)
        found: dict[str, ReportRef] = {}
        start = 0
        for _page in range(MAX_PAGES):
            resp = await self._request(
                "POST",
                DATA_URL,
                data=_search_form(since, start),
                referer=SEARCH_URL,
                ajax=True,
                recovery=recovery,
            )
            payload = _json_body(resp)
            refs, total, warnings = parse_search(payload)
            for warning in warnings:
                log.warning("Senate eFD search: %s", scrub(warning))
            rows = len(payload["data"])
            if rows and not refs:
                raise SenateError(f"none of the {rows} rows of the eFD search answer could be read")
            for ref in refs:
                filed, said = parse_date(ref.filing_date), f"filed on {ref.filing_date}"
                if filed is None and not ref.amendment:
                    filed = parse_date(ref.extra.get("link_date"))
                    said = f"dated {ref.extra.get('link_date')} in its link text (its date column cannot be read)"
                if filed is not None and filed < earliest:
                    raise SenateError(
                        f"the eFD search returned report {ref.report_id} {said} for a search from "
                        f"{since.isoformat()}: the date filter was not applied, so the answer is not used"
                    )
                found.setdefault(ref.report_id, ref)
            start += rows
            if start >= total:
                return list(found.values())
            if rows == 0:
                raise SenateError(f"the eFD search stopped after {start} of {total} rows")
        raise SenateError(
            f"the eFD search from {since.isoformat()} did not end within {MAX_PAGES} pages of {PAGE_SIZE} rows"
        )

    async def fetch(self, ref: ReportRef) -> PtrReport:
        """Download and parse one report: an electronic page or a scanned filing page.

        Raises :class:`SenateNotFound` when the site says the id does not exist (verified
        2026-12-13: a 302 to ``/search/`` with an agreed session) and :class:`SenateError` when
        the answer is not the page that was asked for.
        """
        self._require_enabled()
        target = urlsplit(ref.url)
        route = _REPORT_PATH.fullmatch(target.path)
        if target.scheme != "https" or target.hostname != HOST or route is None:
            raise SenateError(f"not an eFD report page: {ref.url!r}")
        resp = await self._request("GET", BASE_URL + target.path, referer=SEARCH_URL, recovery=_Recovery())
        parser = parse_paper_page if route.group(1).lower() == "paper" else parse_ptr_page
        return parser(resp.content, ref)

    # -- requests --------------------------------------------------------------------------------
    async def _send(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, str] | None = None,
        referer: str | None = None,
        ajax: bool = False,
    ) -> Response:
        """The one place a request leaves this module: redirects off, every 4xx returned, no retries.

        The session and CSRF cookie values are remembered as secrets before the request leaves
        (an error raised for its answer may quote them) and again once the answer has set new ones.
        """
        self._restore_session()
        self._remember_secrets()
        headers: dict[str, str] = {}
        if referer:
            headers["Referer"] = referer
        if ajax:
            headers["X-Requested-With"] = "XMLHttpRequest"
            token = self._cookie(CSRF_COOKIE)
            if token:
                headers["X-CSRFToken"] = token
        try:
            return await self.http.request(
                method,
                url,
                headers=headers or None,
                data=data,
                follow_redirects=False,
                ok_statuses=_CLASSIFIED_STATUSES,
                retries=0,
            )
        finally:
            self._remember_secrets()

    async def _request(
        self,
        method: str,
        url: str,
        *,
        recovery: _Recovery,
        data: dict[str, str] | None = None,
        referer: str | None = None,
        ajax: bool = False,
    ) -> Response:
        """Send a data or report request and act on what the site's gate says (section 4.1).

        Returns only an ``ok`` response. ``agreement_required`` leads to one handshake and one
        retry, ``csrf_failed`` to one reload of the search page and one retry (a second one pauses
        the source), a refusal to :class:`SenateRefused` without any retry, an unknown report or
        route to :class:`SenateNotFound`. Without a session cookie the handshake comes first: the
        site is known to answer nothing else.
        """
        self._restore_session()
        while True:
            session = self._cookie(SESSION_COOKIE)
            if session is None:
                await self._handshake(recovery, None)
            elif ajax and self._cookie(CSRF_COOKIE) is None:
                await self._reload_csrf(recovery, session, None)
            else:
                resp = await self._send(method, url, data=data, referer=referer, ajax=ajax)
                verdict = classify(resp.status, resp.headers, resp.content)
                if verdict == OK:
                    return resp
                if verdict == AGREEMENT_REQUIRED:
                    await self._handshake(recovery, session)
                elif verdict == CSRF_FAILED:
                    await self._reload_csrf(recovery, session, resp)
                elif verdict == REFUSED:
                    raise self._refused(resp)
                else:
                    raise SenateNotFound(
                        f"the eFD site has no such report or page (HTTP {resp.status}): {url}"
                    )

    async def _handshake(self, recovery: _Recovery, rejected: str | None) -> None:
        """Accept the agreement: at most once per public call and never two at the same time.

        ``rejected`` is the session cookie of the request the site answered with "agreement
        required" (None when there was no session). If the jar holds another session by the time
        this call gets its turn, a concurrent call has just opened it and nothing is submitted.
        The rejected cookie is dropped first, so the home page is asked for the way a new visitor
        asks for it, which is the only way its answer was observed.
        """
        async with self._handshake_lock:
            if self._cookie(SESSION_COOKIE) not in (None, rejected):
                return
            if recovery.handshakes == 0:
                pause = self._pause("the site asked for the agreement again right after it had been accepted")
                raise AgreementRequired(self._pause_reason(pause))
            recovery.handshakes -= 1
            self._forget_session(stored=False)
            await self.accept_agreement()

    async def _reload_csrf(self, recovery: _Recovery, session: str, rejected: Response | None) -> None:
        """Load the search page once so the site sets the ``csrftoken`` cookie again.

        ``rejected`` is the ``csrf_failed`` answer that asked for this, or None when the jar holds
        no ``csrftoken`` cookie at all. Verified on 2026-12-13: ``GET /search/`` with an agreed
        session answers 200 and sets the cookie; without the agreement it redirects to the home
        page. In that case the session has lapsed as well, and the handshake (which loads the home
        page) brings both cookies.

        When the reload has been used and the token is still rejected or still missing, the site
        has changed how it checks CSRF. A new handshake would not help, and doing one on every poll
        would submit the agreement every 15 minutes, so the source pauses for a day instead. The
        session is kept: the site never said it was not valid.
        """
        if recovery.csrf_reloads == 0:
            if rejected is not None:
                reason = (
                    f"the site rejected the CSRF token again after the search page was reloaded (HTTP "
                    f"{rejected.status})"
                )
                pause = self._pause(reason, rejected.status, rejected.headers.get("X-Request-ID"))
            else:
                pause = self._pause(
                    f"the site did not set the {CSRF_COOKIE} cookie even after the search page was reloaded"
                )
            raise SenateError(self._pause_reason(pause))
        recovery.csrf_reloads -= 1
        resp = await self._send("GET", SEARCH_URL)
        verdict = classify(resp.status, resp.headers, resp.content)
        if verdict == REFUSED:
            raise self._refused(resp)
        if verdict == AGREEMENT_REQUIRED:
            await self._handshake(recovery, session)
        else:
            self._save_session()

    def _refused(self, resp: Response) -> SenateRefused:
        """Record a refusal (pausing the source) and build the error that reports it."""
        request_id = resp.headers.get("X-Request-ID")
        pause = self._pause(f"the site refused a request (HTTP {resp.status})", resp.status, request_id)
        log.warning(
            "Senate eFD refused a request: HTTP %s, X-Request-ID %s; polling is paused until %s",
            resp.status,
            request_id or "(none)",
            pause["until"],
        )
        return SenateRefused(self._pause_reason(pause), status=resp.status, request_id=request_id)

    # -- records ---------------------------------------------------------------------------------
    def _kv_get(self, key: str) -> Any:
        return self.store.kv_get(key) if self.store is not None else self._memory.get(key)

    def _kv_set(self, key: str, value: Any) -> None:
        if self.store is not None:
            self.store.kv_set(key, value)
        else:
            self._memory[key] = value

    def _kv_delete(self, key: str) -> None:
        if self.store is not None:
            self.store.kv_delete(key)
        else:
            self._memory.pop(key, None)

    def _accepted_sha256(self) -> str:
        return self.settings.senate_agreement_sha256.strip().lower()

    def _changed_flag(self) -> dict[str, Any] | None:
        """The "text changed" record while it still stands in the way.

        It stops counting once the operator has set ``SENATE_EFD_AGREEMENT_SHA256`` to the
        fingerprint it names; the next handshake then verifies the live text again and clears it.
        """
        flag = self._kv_get(KV_CHANGED)
        if not isinstance(flag, dict) or flag.get("sha256") == self._accepted_sha256():
            return None
        return flag

    def _flag_changed(self, sha256: str | None) -> None:
        """Record that the site shows another text (``sha256``) or a page that cannot be read (None)."""
        current = self._kv_get(KV_CHANGED)
        if isinstance(current, dict) and current.get("sha256") == sha256:
            return
        self._kv_set(
            KV_CHANGED,
            {"sha256": sha256, "seen_at": iso(self._now()), "accepted_sha256": self._accepted_sha256()},
        )
        log.warning(
            "Senate eFD: the agreement page is not the accepted one (%s); the feed is off until it is reviewed",
            f"fingerprint {sha256}" if sha256 else "its layout changed",
        )

    def _changed_reason(self, flag: dict[str, Any]) -> str:
        seen = flag.get("seen_at") or "just now"
        if not flag.get("sha256"):
            return (
                f"Senate feed is off: the agreement page on efdsearch.senate.gov changed its layout (seen {seen}) "
                "and this version cannot read it, so nothing is submitted. Check again with "
                f"{_agreement_command(self.settings)}."
            )
        return (
            f"Senate feed is off: the agreement text on efdsearch.senate.gov changed (seen {seen}) and is no longer "
            f"the text you accepted. Read the new text with {_agreement_command(self.settings)}; if you accept it, set "
            f"SENATE_EFD_AGREEMENT_SHA256={flag['sha256']}."
        )

    def _pause(self, reason: str, status: int | None = None, request_id: str | None = None) -> dict[str, Any]:
        now = self._now()
        record = {
            "at": iso(now),
            "until": iso(now + PAUSE_AFTER_REFUSAL),
            "reason": reason,
            "status": status,
            "request_id": request_id,
        }
        self._kv_set(KV_PAUSED, record)
        return record

    def _pause_record(self) -> dict[str, Any] | None:
        """The pause left by a refusal, while it has not run out."""
        record = self._kv_get(KV_PAUSED)
        until = parse_iso(record.get("until")) if isinstance(record, dict) else None
        return record if until is not None and self._now() < until else None

    def _pause_reason(self, pause: dict[str, Any]) -> str:
        reference = f" (X-Request-ID {pause['request_id']})" if pause.get("request_id") else ""
        # The command last: what it needs (a --db, INSIDERDESK_HOME) follows it, and the sentence ends there.
        return (
            f"Senate feed is paused until {pause['until']}: {pause['reason']}{reference}. Nothing is sent to "
            "efdsearch.senate.gov before then. To test access, and lift the pause if the site answers, run "
            f"{_agreement_command(self.settings)}."
        )

    # -- cookies ---------------------------------------------------------------------------------
    def _host_cookies(self) -> list[Cookie]:
        return [c for c in self.http.cookies.jar if _cookie_applies(c.domain) and not c.is_expired()]

    def _cookie(self, name: str) -> str | None:
        return next((c.value for c in self._host_cookies() if c.name == name), None)

    def _remember_secrets(self) -> None:
        """Make the values of the session and CSRF cookies in the jar unprintable: every error text,
        log line and API answer goes through :func:`insiderdesk.http.scrub`, which blanks them."""
        for cookie in self._host_cookies():
            value = (cookie.value or "").strip()
            if cookie.name in (SESSION_COOKIE, CSRF_COOKIE) and len(value) >= MIN_SECRET_LENGTH:
                remember_secret_text(value)

    def _save_session(self) -> None:
        """Store the host's cookies under one key so the next run needs no handshake."""
        cookies = [
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
                "secure": c.secure,
                "expires": c.expires,
            }
            for c in self._host_cookies()
        ]
        self._kv_set(KV_SESSION, {"saved_at": iso(self._now()), "cookies": cookies})

    def _restore_session(self) -> None:
        """On first use, put the stored cookies back into the jar (never over a newer cookie)."""
        if self._restored:
            return
        self._restored = True
        saved = self._kv_get(KV_SESSION)
        records = saved.get("cookies") if isinstance(saved, dict) else None
        jar = self.http.cookies.jar
        present = {(c.domain, c.path, c.name) for c in jar}
        for record in records if isinstance(records, list) else []:
            cookie = _cookie_from_record(record)
            if cookie is None or cookie.is_expired() or (cookie.domain, cookie.path, cookie.name) in present:
                continue
            jar.set_cookie(cookie)
        self._remember_secrets()

    def _forget_session(self, *, stored: bool) -> None:
        """Drop the session cookie from the jar and, when ``stored``, the saved copy as well."""
        jar = self.http.cookies.jar
        for cookie in [c for c in jar if c.name == SESSION_COOKIE and _cookie_applies(c.domain)]:
            jar.clear(cookie.domain, cookie.path, cookie.name)
        if stored:
            self._kv_delete(KV_SESSION)


def _json_body(resp: Response) -> Any:
    """The decoded body of a search answer. A 200 that is not JSON is a failure and is not parsed."""
    if "json" not in resp.headers.get("Content-Type", "").lower():
        raise SenateError("the eFD search answered 200 without JSON; nothing was parsed")
    try:
        return json.loads(resp.content)
    except (ValueError, RecursionError) as exc:  # RecursionError: nested deeper than the parser goes
        raise SenateError(
            "the eFD search answered with JSON that cannot be decoded; nothing was parsed"
        ) from exc


def _search_form(since: date, start: int) -> dict[str, str]:
    """Form fields of one search request, exactly the set that worked on 2026-12-13."""
    return {
        "start": str(start),
        "length": str(PAGE_SIZE),
        "report_types": f"[{PTR_REPORT_TYPE}]",
        "filer_types": "[]",
        "submitted_start_date": f"{since.strftime('%m/%d/%Y')} 00:00:00",
        "submitted_end_date": "",
        "candidate_state": "",
        "senator_state": "",
        "office_id": "",
        "first_name": "",
        "last_name": "",
        "order[0][column]": "4",
        "order[0][dir]": "desc",
    }
