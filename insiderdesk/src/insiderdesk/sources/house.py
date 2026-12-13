"""House Clerk financial disclosure (``disclosures-clerk.house.gov``): Periodic Transaction Reports.

How the site works. Everything in this list was observed live on 2026-12-13; the evidence is in
``docs/sources/house.md`` and ``tests/fixtures/house/``:

* No session, cookie or token is needed, and there is no robots policy (``/robots.txt`` is a 404).
* The member search is a form POST with ``FilingYear`` alone. It answers one HTML table with every
  filing of that year (521 rows for 2026, 512 of them ``PTR Original``), is never cached and returns
  the same bytes while nothing changes, so a hash of the body is the "nothing new" test. A year
  without filings answers the same table with no rows. Rows carry a link, an office and a label, but
  no filing date.
* The yearly index is a ZIP with one tab-separated TXT (and an XML twin that is not read). It is
  the authoritative list and the only place that has the filing date. It sits behind a 12 hour
  edge cache, ignores ``If-None-Match`` and answers 304 to ``If-Modified-Since``; the index of a
  year that has not started is a 404.
* A PTR is one PDF under ``/public_disc/ptr-pdfs/{index year}/{DocID}.pdf``. An e-filed one has an
  eight-digit DocID starting with 20 and a text layer; a paper one has seven digits and is a scan.
* The search listed one PTR less than the index for 2025, and five paper PTRs filed in January 2026
  were listed under 2025: both lists are needed, and the previous year stays interesting.

What this module adds:

* ``discover`` asks the search once per watched year and the index at most every 12 hours, keeps
  what both said in the store and returns their union, so a failure of one does not hide what the
  other knows; the next call asks the failed one again. When each list was asked, how it answered
  and how often it failed in a row are kept in the store too, so a process started every 15
  minutes asks no more often than one that runs for days.
* A DocID keeps the filing date of the last index that listed it. A document only the search
  lists has no date and is returned whatever ``since`` says, but only when its year's index has
  been read once (or does not exist yet): before that, the search alone cannot tell an old
  document from a new one.
* ``fetch`` downloads only a URL that is exactly a PTR PDF of this host for the DocID of the
  reference, never follows a redirect and hands the bytes to :mod:`insiderdesk.sources.house_pdf`.
* A refusal (HTTP 403, 407 or 429) stops the feed: 15 minutes at first, then twice the last pause
  up to a day, or longer when ``Retry-After`` asks for more (at most a day). The record is cleared
  only when the site gives its own answer to the kind of request it refused, or after a day without
  a refusal. A second answer in a row that is not the site's own (a redirect, a search answer that
  is not the result table, a document that is not a PDF) is handled as a refusal. Nothing is
  retried, and the client never changes how it identifies itself.
* No request carries a person's name: the only form field ever sent is ``FilingYear``.

Not verified on 2026-12-13, so handled defensively: how soon after filing a document shows up in
the search and in the index, whether the search can list a document before the index does (the
code copes with either order), what the site sends when it refuses a client (no refusal, challenge
page or redirect was ever seen, so the rules above are inferred), whether it sends ``Retry-After``,
and how the turn of the year looks from the inside.

``parse_index``, ``read_index_zip``, ``parse_search`` and the URL helpers do no I/O; the fixture
tests exercise them directly.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import io
import logging
import math
import re
import zipfile
import zlib
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from bs4 import BeautifulSoup

from ..config import Settings
from ..http import HostBlocked, Http, HTTPError, Response
from ..models import SRC_HOUSE
from ..store import Store
from ..timeutil import iso, parse_iso, to_eastern, utcnow
from . import house_pdf
from .house_pdf import HouseError, HouseParseError, is_efiled, us_date
from .ptr import PtrReport, ReportRef

__all__ = [
    "BASE_URL",
    "HOST",
    "POLITE_INTERVAL",
    "SEARCH_URL",
    "USE_NOTICE",
    "HouseClerk",
    "HouseError",
    "HouseNotFound",
    "HouseParseError",
    "Rows",
    "index_url",
    "is_efiled",
    "parse_index",
    "parse_ptr_url",
    "parse_search",
    "ptr_url",
    "read_index_zip",
    "split_search_name",
    "years_to_watch",
]

log = logging.getLogger("insiderdesk.sources.house")

# --- the site, as verified on 2026-12-13 ------------------------------------------------------------
HOST = "disclosures-clerk.house.gov"
BASE_URL = f"https://{HOST}"
SEARCH_URL = f"{BASE_URL}/FinancialDisclosure/ViewMemberSearchResult"
SEARCH_FIELD = "FilingYear"  # the only form field this module ever sends

# The notice the site shows above its search form (tests/fixtures/house/search/ViewSearch.html),
# word for word. It is addressed to the people who use the data; the product shows it to them.
USE_NOTICE = (
    "It is unlawful to use the information contained in these Financial Disclosure Statements for "
    "(A) any unlawful purpose, (B) any commercial purpose, other than by news and communications media "
    "for dissemination to the general public, (C) determining or establishing the credit rating of any "
    "individual, or (D) use, directly or indirectly, in the solicitation of money for any political, "
    "charitable, or other purpose. See 5 U.S.C. app. § 105(c)(1),(2). In conformity with 2 U.S.C. § "
    "104e(b)(3), certain personally identifiable information in these reports, not required to be "
    "disclosed, has been redacted."
)

# About 680 requests in 73 minutes, with bursts of one a second, drew no throttling signal on
# 2026-12-13; the real limits are unknown. The HTTP layer spaces requests to this host by at least
# this many seconds.
POLITE_INTERVAL = 1.0

INDEX_COLUMNS = ("Prefix", "Last", "First", "Suffix", "FilingType", "StateDst", "Year", "FilingDate", "DocID")
SEARCH_COLUMNS = ("Name", "Office", "Filing Year", "Filing")
PTR_FILING_TYPE = "P"  # index: every PTR, original or amended, and nothing else
PTR_SEARCH_LABEL = "PTR Original"  # search: the same documents
PTR_DIRECTORY = "ptr-pdfs"
NAME_SUFFIXES = frozenset({"II", "III", "IV", "Jr", "Jr.", "Sr", "Sr."})  # every suffix in two indexes

INDEX_REFRESH = timedelta(hours=12)  # the lifetime of the edge cache in front of the ZIP
INDEX_RETRY_FIRST = timedelta(minutes=15)  # an index that fails twice in a row: then 30 minutes, an hour ...
PREVIOUS_YEAR_REFRESH = timedelta(days=1)  # February to December: the old year is looked at once a day
PAUSE_FIRST = timedelta(minutes=15)
PAUSE_LONGEST = timedelta(days=1)
# A refusal more than this long after the end of the last pause starts again at PAUSE_FIRST. Chosen,
# not observed: the site was never seen to refuse.
PAUSE_MEMORY = timedelta(days=1)
STRANGE_IN_A_ROW = 2  # answers in a row that are not the site's own before they count as a refusal
REFUSALS = (403, 407, 429)

MAX_INDEX_ZIP_BYTES = 20 * 1024 * 1024  # the 2025 ZIP, the largest seen, has 107,686 bytes
MAX_INDEX_MEMBERS = 4  # the ZIP holds two files
MAX_INDEX_MEMBER_BYTES = 50 * 1024 * 1024  # the 2025 TXT has 155,215 bytes
MAX_SEARCH_BYTES = 20 * 1024 * 1024  # the 2026 answer has 247,777 bytes

# The three kinds of request, in the words the log and the status panel use.
SEARCH = "the member search"
INDEX = "the yearly index"
DOCUMENT = "a PTR document"

KV_PAUSE = (
    "house:pause"  # after a refusal: {"at", "until", "minutes", "refusals", "status", "request"[, "strange"]}
)
KV_STRANGE = (
    "house:strange"  # answers not the site's own: {request: {"count", "at", "status", "why"[, "years"]}}
)
KV_SEARCH = "house:search:{year}"  # {"sha256", "changed_at", "listed", "rows": [[DocID, year, name, office]]}
# {"last_modified", "refreshed_at", "listed", "rows": [[DocID, ...]], "dropped": rows a newer index left out}
KV_INDEX = "house:index:{year}"
# {"ok_at", "search_at", "search_failed_at", "search_error", "search_failures", "index_at",
#  "index_status", "index_failed_at", "index_error", "index_failures"}: small, written every poll
KV_CHECKS = "house:checks:{year}"

_REDIRECTS = (301, 302, 303, 307, 308)
_INDEX_CURRENT, _INDEX_ABSENT, _INDEX_FAILED = "current", "absent", "failed"
_DOC_ID = re.compile(r"[0-9]{1,12}")
_PTR_URL = re.compile(re.escape(BASE_URL) + r"/public_disc/ptr-pdfs/([0-9]{4})/([0-9]{1,12})\.pdf")
_SEARCH_HREF = re.compile(r"public_disc/(ptr-pdfs|financial-pdfs)/([0-9]{4})/([0-9]{1,12})\.pdf")
_INDEX_MEMBER = re.compile(r"([0-9]{4})FD\.(txt|xml)")
_STATE_DISTRICT = re.compile(r"[A-Z]{2}[0-9]{2}")
_TABLE_END = re.compile(r"</tbody\s*>\s*</table\s*>", re.I)
_NAME_PREFIX = re.compile(r"(\S*\.)\. ")


class HouseNotFound(HouseError):
    """The site has no document at the address of the reference (HTTP 404)."""


class Rows(list[dict[str, Any]]):
    """Parsed rows, plus what the parser had to say about the input they came from.

    ``warnings`` holds one sentence per oddity; ``skipped`` counts the rows that were left out
    because they could not be read (each of them also has a warning).
    """

    def __init__(self, rows: Iterable[dict[str, Any]] = ()) -> None:
        super().__init__(rows)
        self.warnings: list[str] = []
        self.skipped = 0

    def skip(self, why: str) -> None:
        self.skipped += 1
        self.warnings.append(why)


# --- addresses ---------------------------------------------------------------------------------------
def index_url(year: int) -> str:
    """The yearly index ZIP. Verified 2026-12-13: 2008 to 2026 exist, 2027 answers 404."""
    if not 1000 <= int(year) <= 9999:
        raise HouseError(f"not an index year: {year!r}")
    return f"{BASE_URL}/public_disc/financial-pdfs/{int(year)}FD.zip"


def ptr_url(year: int, doc_id: str) -> str:
    """The PDF of a PTR: ``year`` is the index year, not the year of the filing date.

    Verified 2026-12-13: all 512 ``P`` rows of the 2026 index answered at this address, and the
    search links to the same one. Build it only for a DocID that the index or the search listed.
    """
    if not 1000 <= int(year) <= 9999 or _DOC_ID.fullmatch(str(doc_id)) is None:
        raise HouseError(f"not an index year and a DocID: {year!r}, {doc_id!r}")
    return f"{BASE_URL}/public_disc/ptr-pdfs/{int(year)}/{doc_id}.pdf"


def parse_ptr_url(url: str) -> tuple[int, str]:
    """The reverse of :func:`ptr_url`: ``(index year, DocID)``. Raises for any other address."""
    m = _PTR_URL.fullmatch(url or "")
    if m is None:
        raise HouseError(f"not the address of a PTR document on {HOST}: {url!r}")
    return int(m.group(1)), m.group(2)


def years_to_watch(now: datetime) -> tuple[int, ...]:
    """The index years every poll looks at: the current U.S. Eastern year, and through January the
    one before it.

    Verified 2026-12-13: paper PTRs filed up to 16 January 2026 were listed under 2025. From
    February on :class:`HouseClerk` still looks at the previous year, but once a day.
    """
    local = to_eastern(now)
    return (local.year, local.year - 1) if local.month == 1 else (local.year,)


# --- the yearly index --------------------------------------------------------------------------------
def read_index_zip(data: bytes, year: int | None = None) -> bytes:
    """The bytes of the ``{YYYY}FD.txt`` member of an index ZIP, read in memory.

    Refuses anything that is not the archive verified on 2026-12-13 (two members,
    ``{YYYY}FD.txt`` and ``{YYYY}FD.xml``): more than ``MAX_INDEX_MEMBERS`` members, any other
    member name, a member name twice, members of two years or of another year than ``year``, and a
    declared size over ``MAX_INDEX_MEMBER_BYTES``. Nothing is ever written to disk.
    """
    if len(data) > MAX_INDEX_ZIP_BYTES:
        raise HouseParseError(
            f"the index ZIP has {len(data):,} bytes, more than the {MAX_INDEX_ZIP_BYTES:,} accepted"
        )
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > MAX_INDEX_MEMBERS:
                raise HouseParseError(f"the index ZIP has {len(members)} members instead of two")
            years: set[int] = set()
            for member in members:
                m = _INDEX_MEMBER.fullmatch(member.filename)
                if m is None or (year is not None and int(m.group(1)) != year):
                    raise HouseParseError(f"unexpected member in the index ZIP: {member.filename!r}")
                if member.file_size > MAX_INDEX_MEMBER_BYTES:
                    raise HouseParseError(
                        f"member {member.filename} of the index ZIP declares {member.file_size:,} bytes, "
                        f"more than the {MAX_INDEX_MEMBER_BYTES:,} accepted"
                    )
                years.add(int(m.group(1)))
            names = [member.filename for member in members]
            texts = [member for member in members if member.filename.endswith(".txt")]
            if len(set(names)) != len(names) or len(years) != 1 or len(texts) != 1:
                raise HouseParseError(f"the index ZIP does not hold one TXT of one year: {names!r}")
            with archive.open(texts[0]) as member_file:
                content = member_file.read(MAX_INDEX_MEMBER_BYTES + 1)
    except HouseParseError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        EOFError,
        OSError,
        RuntimeError,
        ValueError,
    ) as exc:
        raise HouseParseError(f"the index ZIP could not be read ({type(exc).__name__}: {exc})") from exc
    if len(content) > MAX_INDEX_MEMBER_BYTES:
        raise HouseParseError(f"the index TXT is larger than the {MAX_INDEX_MEMBER_BYTES:,} bytes accepted")
    return content


def parse_index(data: bytes, year: int) -> Rows:
    """Every row of a yearly index, from the TXT bytes or from the whole ZIP.

    Each row is a dict with the nine columns under the names the file gives them, all as printed,
    plus ``filing_date_iso`` (``YYYY-MM-DD``, or ``None`` when the file has no date for the row).
    Rows come in file order and repeated DocIDs are all returned (2025 has four); the caller
    upserts by ``DocID``.

    Verified 2026-12-13 on the 2025 and 2026 files: UTF-8 without BOM, CRLF, tabs, nine fields in
    every line and double quotes inside names, so the line is split on tabs and nothing else. A
    line that does not have the nine fields, a DocID that is not digits or a ``Year`` that is not
    ``year`` is left out and counted in ``Rows.skipped`` with a warning. A file whose first line is
    not the nine column names raises :class:`HouseParseError`, as does one where no line can be read.
    """
    if data[:2] == b"PK":
        data = read_index_zip(data, year)
    lines = data.split(b"\r\n")
    if lines[0] != "\t".join(INDEX_COLUMNS).encode():
        raise HouseParseError(
            f"the {year} index does not start with the nine column names seen on 2026-12-13"
        )
    if lines[-1] == b"":
        lines.pop()  # the file ends with a line end
    rows = Rows()
    for number, raw in enumerate(lines[1:], start=2):
        try:
            fields = raw.decode("utf-8").split("\t")
        except UnicodeDecodeError:
            rows.skip(f"line {number} of the {year} index is not UTF-8 and was left out")
            continue
        if len(fields) != len(INDEX_COLUMNS):
            rows.skip(
                f"line {number} of the {year} index has {len(fields)} fields instead of nine and was left out"
            )
            continue
        row: dict[str, Any] = dict(zip(INDEX_COLUMNS, fields, strict=True))
        if _DOC_ID.fullmatch(row["DocID"]) is None:
            rows.skip(f"line {number} of the {year} index has no numeric DocID and was left out")
            continue
        if row["Year"] != str(year):
            rows.skip(
                f"line {number} of the {year} index (DocID {row['DocID']}) says Year {row['Year']!r} "
                "and was left out"
            )
            continue
        row["filing_date_iso"] = us_date(row["FilingDate"])
        if row["FilingDate"] and row["filing_date_iso"] is None:
            rows.warnings.append(
                f"DocID {row['DocID']} of the {year} index has a FilingDate that is not a date: {row['FilingDate']!r}"
            )
        rows.append(row)
    if not rows and len(lines) > 1:
        raise HouseParseError(f"none of the {len(lines) - 1} lines of the {year} index could be read")
    return rows


# --- the member search -------------------------------------------------------------------------------
def parse_search(html: str | bytes, year: int) -> Rows:
    """Every row of a member search answer, in the order the site lists them.

    Each row is a dict: ``href`` (as printed, relative), ``pdf_url`` (the link resolved against the
    site root), ``pdf_dir``, ``url_year`` (int), ``doc_id``, ``office`` (the ``AA99`` code inside
    the office text, or ``None``), ``filing_year`` and ``filing`` (as printed), ``name`` (the link
    text exactly as printed, trailing space included) and ``office_text`` (the office cell as
    printed). There is no filing date in a search answer.

    Verified 2026-12-13 on five answers (521, 3, 2, 2 and 0 rows). An answer that is not that
    table (another page, another set of columns, a table that is cut off) raises
    :class:`HouseError`: it must never be read as "no filings". A single row that cannot be read is
    left out and counted in ``Rows.skipped``; when no row can be read the answer is refused.
    """
    if isinstance(html, bytes):
        try:
            html = html.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HouseError(f"the search answer for {year} is not UTF-8 text") from exc
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table")
    if len(tables) != 1:
        raise HouseError(f"the search answer for {year} is not the result table ({len(tables)} tables in it)")
    head = tables[0].find("thead")
    columns = tuple(" ".join(th.get_text().split()) for th in head.find_all("th")) if head else ()
    body = tables[0].find("tbody")
    if columns != SEARCH_COLUMNS or body is None:
        raise HouseError(
            f"the search answer for {year} does not have the columns seen on 2026-12-13: {columns!r}"
        )
    if _TABLE_END.search(html) is None:
        raise HouseError(f"the search answer for {year} is cut off before the end of its table")
    rows = Rows()
    lines = body.find_all("tr")
    for number, line in enumerate(lines, start=1):
        cells = line.find_all("td")
        link = cells[0].find("a") if cells else None
        href = link.get("href") if link is not None else None
        m = _SEARCH_HREF.fullmatch(href) if isinstance(href, str) else None
        if len(cells) != len(SEARCH_COLUMNS) or link is None or m is None:
            rows.skip(
                f"row {number} of the search answer for {year} is not in the verified shape and was left out"
            )
            continue
        office_text = cells[1].get_text().strip()
        office = _STATE_DISTRICT.search(office_text)
        row = {
            "href": href,
            "pdf_url": f"{BASE_URL}/{href}",
            "pdf_dir": m.group(1),
            "url_year": int(m.group(2)),
            "doc_id": m.group(3),
            "office": office.group(0) if office else None,
            "filing_year": cells[2].get_text().strip(),
            "filing": cells[3].get_text().strip(),
            "name": link.get_text(),
            "office_text": office_text,
        }
        if str(year) not in row["filing_year"]:
            rows.warnings.append(
                f"row {number} of the search answer for {year} (DocID {row['doc_id']}) is labelled "
                f"{row['filing_year']!r}"
            )
        rows.append(row)
    if lines and not rows:
        raise HouseError(f"none of the {len(lines)} rows of the search answer for {year} could be read")
    return rows


def split_search_name(text: str) -> tuple[str, str, str, str] | None:
    """The link text of a search row -> ``(prefix, last, first, suffix)`` as the index spells them.

    The site prints ``Last, Prefix. First Suffix.``: it adds a dot to the prefix and to the suffix
    (``Hon.`` shows as ``Hon..``), and without a suffix the text ends with a space. Verified
    2026-12-13: this reading gives back the four index columns for all 521 rows of the 2026 answer,
    and the rule holds for all 4,903 rows of the 2025 and 2026 indexes. ``None`` when the text
    has no ``", "``. A suffix outside ``NAME_SUFFIXES`` stays part of the first name: nothing is cut
    off a name on a guess.
    """
    last, comma, rest = text.partition(", ")
    if not comma or not last.strip():
        return None
    prefix = suffix = ""
    m = _NAME_PREFIX.match(rest)
    if m:
        prefix, rest = m.group(1), rest[m.end() :]
    if not rest.endswith(" "):
        head, _, tail = rest.rpartition(" ")
        if head and tail.endswith(".") and tail[:-1] in NAME_SUFFIXES:
            rest, suffix = head, tail[:-1]
    return prefix, last, rest.strip(), suffix


# --- the client --------------------------------------------------------------------------------------
class HouseClerk:
    """Client for the House Clerk search, index and PTR documents (a ``sources.ptr.PtrSource``).

    Request shapes are the ones that worked on 2026-12-13 and nothing else is sent:

    * ``POST /FinancialDisclosure/ViewMemberSearchResult`` with the form field ``FilingYear``;
    * ``GET /public_disc/financial-pdfs/{YYYY}FD.zip``, with ``If-Modified-Since`` once a copy is held;
    * ``GET /public_disc/ptr-pdfs/{YYYY}/{DocID}.pdf`` for a DocID that one of the two listed.

    Redirects are never followed and the HTTP layer retries nothing for this class: a transport
    failure or a 5xx is a failed poll, and the next poll asks again. What the client knows lives in
    the store's key-value table under ``house:`` keys (in a dict of this object when there is no
    store): the rows each list gave, when each list was asked, how it answered and how often it
    failed in a row, and the record of a refusal. A restart changes none of it, so no document is
    listed twice and a new process asks for an index no sooner than the old one would have.
    """

    source = SRC_HOUSE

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
        self._poll_lock = asyncio.Lock()
        self._parse_lock = asyncio.Lock()  # one PDF at a time in the worker thread

    # -- switch ----------------------------------------------------------------------------------
    def enabled(self) -> tuple[bool, str]:
        """``(True, "")`` when the feed may be polled, else ``(False, why)`` in words for the operator.

        Off only while a pause after a refusal by the site is running. This client reads the
        refusals of its host itself (the HTTP layer would drop ``Retry-After``), so the layer's
        two-minute cool-down does not start; this pause is longer, and it survives a restart.
        """
        pause = self._active_pause()
        return (True, "") if pause is None else (False, self._pause_reason(pause))

    # -- discovery -------------------------------------------------------------------------------
    async def discover(self, since: date) -> list[ReportRef]:
        """Every PTR filed on or after ``since`` that the search or the index lists, newest first.

        One reference per DocID. References without a known filing date come first (a document the
        search lists before the index does has none, and is always returned), then filing date
        descending, then DocID descending. A DocID keeps the filing date of the last index row it
        had, also when a newer index leaves it out.

        Per watched year: one search POST; when its body has the hash of the last one, nothing is
        parsed. The index is asked for when its last answer is 12 hours old (a 404 is trusted for as
        long), with ``If-Modified-Since``; one that keeps failing is asked for after 15 minutes,
        30 minutes and so on up to the regular 12 hours. Those times are kept in the store, so a
        new process asks no sooner than the old one would have. Two calls in a row with nothing new
        therefore cost one small POST per watched year.

        A failure of one of the two is logged and recorded for :meth:`state`, and the other one's
        rows are returned together with what is already stored. :class:`HouseError` is raised,
        after the other years have been looked at, when a year watched at every poll could not be
        read: neither list answered, or the search answered but that year's index has never been
        read and is not known to be missing (the search has no filing dates, so on its own it
        cannot tell an old document from a new one). The daily look at the previous year never
        raises: its failure is logged and shown in :meth:`state`, and its documents that only the
        search lists are held back until its index has been read. A refusal
        (``http.HostBlocked``) stops the call at once and starts or lengthens the pause.

        ``since`` is a U.S. Eastern day, as filing dates are; an aware ``datetime`` is read as the
        Eastern day it falls on.
        """
        if isinstance(since, datetime):  # filing dates are U.S. Eastern days
            since = (to_eastern(since) if since.tzinfo is not None else since).date()
        async with self._poll_lock:
            now = self._now()
            every_poll = years_to_watch(now)
            failures: list[str] = []
            for year in self._years_due(now):
                failure = await self._refresh_year(year, now)
                if failure is None:
                    continue
                if year in every_poll:
                    failures.append(failure)
                else:
                    log.warning("House: the daily look at %s did not go through: %s", year, failure)
            if failures:
                raise HouseError("; ".join(failures))
            refs = self._refs(self._years_known(now))
        earliest = since.isoformat()
        return [ref for ref in refs if ref.filing_date is None or ref.filing_date >= earliest]

    def _years_known(self, now: datetime) -> tuple[int, int]:
        year = to_eastern(now).year
        return year, year - 1

    def _years_due(self, now: datetime) -> list[int]:
        """The years this poll has to ask about: see :func:`years_to_watch`, plus the daily look back."""
        years = list(years_to_watch(now))
        previous = to_eastern(now).year - 1
        if previous not in years:
            looked = parse_iso(self._checks(previous).get("ok_at"))
            if looked is None or not timedelta(0) <= now - looked < PREVIOUS_YEAR_REFRESH:
                years.append(previous)
        return years

    async def _refresh_year(self, year: int, now: datetime) -> str | None:
        """Ask the search and, when it is due, the index about ``year``. Returns why the year could not
        be read, or None.

        The look is noted as done (which is what spaces the daily look at the previous year) as
        soon as the search answered: the index has its own times and back-off. A year whose search
        failed is asked about again at the next poll.
        """
        search_failure = await self._refresh_search(year, now)
        index_state, index_detail = await self._refresh_index(year, now)
        if search_failure is None:
            self._note(year, ok_at=iso(now))
            if index_state == _INDEX_FAILED and self._index_record(year) is None:
                return (
                    f"the search for {year} answered, but the index of {year} has never been read "
                    f"({index_detail}), and without it the search cannot tell an old document from a new one"
                )
            return None
        if index_state == _INDEX_CURRENT:
            return None
        return (
            f"nothing could be read about {year}: the search failed ({search_failure}) "
            f"and the index is of no help ({index_detail})"
        )

    async def _refresh_search(self, year: int, now: datetime) -> str | None:
        """One search POST for ``year``; the stored rows change only when the body does. None on success.

        A body that is not the result table is not the site's own answer (see :meth:`_strange`);
        a body seen before, or one that reads, is, and clears the record of a refusal of the search.
        What is odd about a new body is logged once, when it is stored.
        """
        try:
            resp = await self._send(
                "POST", SEARCH_URL, what=SEARCH, data={SEARCH_FIELD: str(year)}, year=year
            )
            if resp.status != 200:
                raise HouseError(f"the member search for {year} answered HTTP {resp.status}")
            if len(resp.content) > MAX_SEARCH_BYTES:
                self._strange(
                    SEARCH,
                    SEARCH_URL,
                    resp.status,
                    f"an answer of {len(resp.content):,} bytes, more than the {MAX_SEARCH_BYTES:,} accepted",
                    year,
                )
                raise HouseError(
                    f"the search answer for {year} has {len(resp.content):,} bytes; it is not read"
                )
            digest = hashlib.sha256(resp.content).hexdigest()
            stored = self._kv_get(KV_SEARCH.format(year=year))
            unchanged = (
                isinstance(stored, dict)
                and stored.get("sha256") == digest
                and isinstance(stored.get("rows"), list)
            )
            if not unchanged:
                try:
                    rows = parse_search(resp.content, year)
                except HouseError as exc:
                    self._strange(
                        SEARCH, SEARCH_URL, resp.status, f"a page that is not its result table ({exc})", year
                    )
                    raise
                self._store_search(year, now, digest, rows)
            self._answered(SEARCH, year)
        except HostBlocked as exc:
            if exc.status:  # a request was refused: shown in state(); a pause already running is not
                self._failed(year, "search", now, str(exc))
            raise
        except (HTTPError, HouseError) as exc:
            log.warning("House search for %s failed: %s", year, exc)
            self._failed(year, "search", now, str(exc))
            return str(exc)
        self._note(year, search_at=iso(now), search_failures=0)
        return None

    def _store_search(self, year: int, now: datetime, digest: str, rows: Rows) -> None:
        """Keep the PTR rows of a new search answer, and log once what is odd about it."""
        for warning in rows.warnings:
            log.warning("House search: %s", warning)
        listed: dict[str, list[Any]] = {}
        other_labels: collections.Counter[str] = collections.Counter()
        for row in rows:
            if row["filing"] != PTR_SEARCH_LABEL:
                if row["pdf_dir"] == PTR_DIRECTORY:
                    other_labels[row["filing"]] += 1
                continue
            if row["pdf_dir"] != PTR_DIRECTORY:
                log.warning(
                    "House search %s: DocID %s is labelled a PTR but links to %s; it is left out",
                    year,
                    row["doc_id"],
                    row["pdf_dir"],
                )
                continue
            listed[row["doc_id"]] = [row["doc_id"], row["url_year"], row["name"], row["office_text"]]
        if other_labels:
            log.warning(
                "House search %s: %s rows link to a PTR document under another label than %r (%s); they "
                "are left out, as that label is the only one verified on 2026-12-13",
                year,
                sum(other_labels.values()),
                PTR_SEARCH_LABEL,
                ", ".join(f"{label!r} {count}" for label, count in sorted(other_labels.items())),
            )
        before = len(self._stored_rows(KV_SEARCH, year, 4))
        if rows and not listed and before:
            log.warning(
                "House search %s: the answer lists %s filings and no PTR, where the last answer listed %s PTRs",
                year,
                len(rows),
                before,
            )
        self._kv_set(
            KV_SEARCH.format(year=year),
            {"sha256": digest, "changed_at": iso(now), "listed": len(rows), "rows": list(listed.values())},
        )
        indexed = self._indexed_under(now)
        for doc_id, url_year, name, _office in listed.values():
            index_year = indexed.get(doc_id)
            if index_year is None and split_search_name(name) is None:
                log.warning(
                    "House search: the name of DocID %s is not in the verified shape; it is shown as printed",
                    doc_id,
                )
            elif index_year is not None and index_year != url_year:
                log.warning(
                    "House search links DocID %s under %s but the index lists it under %s; the index is used",
                    doc_id,
                    url_year,
                    index_year,
                )

    async def _refresh_index(self, year: int, now: datetime) -> tuple[str, str | None]:
        """Ask for the index of ``year`` when that is due. Returns ``(state, why)``.

        ``current``: rows of it are held, and it answered (rows, a 304, or a 404 that leaves the
        held rows standing) now or less than 12 hours ago. ``absent``: the site has no index for
        the year (404), asked now or less than 12 hours ago. ``failed``: the request or the reading
        failed just now, or it failed at least twice in a row and is being left alone for a while
        (see :meth:`_index_retry_wait`). When it was asked, how it answered and how often it
        failed in a row are kept in ``house:checks:{year}``, so they hold across a restart.
        """
        stored = self._index_record(year)
        checks = self._checks(year)
        asked = parse_iso(checks.get("index_at"))
        status = checks.get("index_status")
        if asked is not None and timedelta(0) <= now - asked < INDEX_REFRESH:
            if status in (200, 304, 404) and stored is not None:
                return _INDEX_CURRENT, None
            if status == 404:
                return _INDEX_ABSENT, f"it did not exist at {iso(asked)} and is asked for every 12 hours"
        failures = _count(checks.get("index_failures"))
        failed_at = parse_iso(checks.get("index_failed_at"))
        wait = self._index_retry_wait(failures)
        if (
            status in ("failed", "refused")
            and failed_at is not None
            and timedelta(0) <= now - failed_at < wait
        ):
            return (
                _INDEX_FAILED,
                f"{checks.get('index_error')}, at {iso(failed_at)}; after {failures} failures in a row it is "
                f"asked for again {int(wait.total_seconds() // 60)} minutes after that",
            )
        validator = stored.get("last_modified") if stored else None
        try:
            resp = await self._send(
                "GET",
                index_url(year),
                what=INDEX,
                headers={"If-Modified-Since": validator} if validator else None,
                ok_statuses=(404,),
            )
            if resp.status == 404:
                self._answered(INDEX)
                self._note(year, index_at=iso(now), index_status=404, index_failures=0)
                if stored is not None:
                    log.warning("House index %s answered 404 although it was read before", year)
                    return _INDEX_CURRENT, None
                return _INDEX_ABSENT, "it does not exist yet (HTTP 404)"
            if resp.status == 304 and stored is not None:
                self._answered(INDEX)
                self._note(year, index_at=iso(now), index_status=304, index_failures=0)
                return _INDEX_CURRENT, None
            if resp.status != 200:
                raise HouseError(f"the index of {year} answered HTTP {resp.status}")
            rows = parse_index(resp.content, year)
            self._answered(INDEX)
            self._store_index(year, now, resp, rows, stored)
        except HostBlocked as exc:
            if exc.status:  # a request was refused: shown in state(); a pause already running is not
                self._index_failed(year, now, f"refused with HTTP {exc.status}", "refused")
            raise
        except (HTTPError, HouseError) as exc:
            log.warning("House index %s could not be refreshed: %s", year, exc)
            self._index_failed(year, now, str(exc), _INDEX_FAILED)
            return _INDEX_FAILED, str(exc)
        self._note(year, index_at=iso(now), index_status=200, index_failures=0)
        return _INDEX_CURRENT, None

    def _store_index(
        self, year: int, now: datetime, resp: Response, rows: Rows, stored: dict[str, Any] | None
    ) -> None:
        """Keep the PTR rows of a new index, carry forward the rows it no longer has, log once what is odd."""
        for warning in rows.warnings:
            log.warning("House index: %s", warning)
        listed: dict[str, list[Any]] = {}
        for row in rows:
            if row["FilingType"] != PTR_FILING_TYPE:
                continue
            compact = [
                row["DocID"],
                row["Prefix"],
                row["Last"],
                row["First"],
                row["Suffix"],
                row["StateDst"],
                row["filing_date_iso"],
            ]
            if listed.get(row["DocID"], compact) != compact:
                log.warning("House index %s lists DocID %s twice with different values", year, row["DocID"])
            listed[row["DocID"]] = compact
        previous = {row[0]: row for row in self._stored_rows(KV_INDEX, year, 7)} if stored else {}
        earlier = {row[0]: row for row in self._stored_rows(KV_INDEX, year, 7, field="dropped")}
        earlier.update(previous)
        dropped = [row for doc_id, row in earlier.items() if doc_id not in listed]
        gone = sorted(doc_id for doc_id in previous if doc_id not in listed)
        if gone:
            log.warning(
                "House index %s no longer lists %s PTRs that it listed before (DocID %s); each keeps the "
                "filing date it had",
                year,
                len(gone),
                ", ".join(gone[:10]) + (" ..." if len(gone) > 10 else ""),
            )
        record: dict[str, Any] = {
            "last_modified": resp.headers.get("Last-Modified"),
            "refreshed_at": iso(now),
            "listed": len(rows),
            "rows": list(listed.values()),
        }
        if dropped:
            record["dropped"] = dropped
        self._kv_set(KV_INDEX.format(year=year), record)
        for other in self._years_known(now):
            if other == year:
                continue
            also = sorted(set(listed) & {row[0] for row in self._stored_rows(KV_INDEX, other, 7)})
            if also:
                log.warning(
                    "House index %s lists %s DocIDs that the index of %s lists too (%s); the row of %s is used",
                    year,
                    len(also),
                    other,
                    ", ".join(also[:10]) + (" ..." if len(also) > 10 else ""),
                    max(year, other),
                )
        indexed = self._indexed_under(now)
        for search_year in self._years_known(now):
            for doc_id, url_year, _name, _office in self._stored_rows(KV_SEARCH, search_year, 4):
                if doc_id in listed and indexed.get(doc_id) == year and url_year != year:
                    log.warning(
                        "House search links DocID %s under %s but the index lists it under %s; the index is used",
                        doc_id,
                        url_year,
                        year,
                    )

    def _index_failed(self, year: int, now: datetime, error: str, status: str) -> None:
        checks = self._checks(year)
        self._note(
            year,
            index_at=iso(now),
            index_status=status,
            index_failed_at=iso(now),
            index_error=error,
            index_failures=_count(checks.get("index_failures")) + 1,
        )

    def _failed(self, year: int, which: str, now: datetime, error: str) -> None:
        checks = self._checks(year)
        self._note(
            year,
            **{
                f"{which}_failed_at": iso(now),
                f"{which}_error": error,
                f"{which}_failures": _count(checks.get(f"{which}_failures")) + 1,
            },
        )

    @staticmethod
    def _index_retry_wait(failures: int) -> timedelta:
        """How long a failing index is left alone: not at all after one failure (the next call asks
        again), then 15 minutes, doubling up to the regular 12 hours."""
        if failures < 2:
            return timedelta(0)
        return min(INDEX_REFRESH, INDEX_RETRY_FIRST * 2 ** min(failures - 2, 8))

    def _refs(self, years: Iterable[int], held: list[str] | None = None) -> list[ReportRef]:
        """One reference per PTR in the stored rows of ``years``: the index first, then the search.

        A DocID that only the search lists takes the names and filing date of the last index row it
        had, when an index listed it before. One that no index ever listed has no date and is
        returned as it is, unless its year's index has never been read and is not known to be
        missing: then it cannot be told from an old document, and its DocID goes to ``held``
        instead. Nothing is logged here: oddities are logged once, when the rows are stored.
        """
        years = tuple(years)
        refs: dict[str, ReportRef] = {}
        for year in years:
            for row in self._stored_rows(KV_INDEX, year, 7):
                if row[0] not in refs:
                    refs[row[0]] = self._index_ref(year, row, in_index=True)
        earlier: dict[str, list[Any]] = {}
        for year in years:
            for row in self._stored_rows(KV_INDEX, year, 7, field="dropped"):
                earlier.setdefault(row[0], row)
        for year in years:
            undatable = self._index_record(year) is None and self._checks(year).get("index_status") != 404
            for doc_id, url_year, name, office in self._stored_rows(KV_SEARCH, year, 4):
                ref = refs.get(doc_id)
                if ref is None and doc_id in earlier:
                    ref = refs[doc_id] = self._index_ref(url_year, earlier[doc_id], in_index=False)
                elif ref is None and undatable:
                    if held is not None:
                        held.append(doc_id)
                    continue
                elif ref is None:
                    refs[doc_id] = self._search_ref(doc_id, url_year, name, office)
                    continue
                ref.extra["in_search"] = True
                ref.extra["office"] = office
        return sorted(
            refs.values(),
            key=lambda ref: (ref.filing_date is None, ref.filing_date or "", int(ref.report_id)),
            reverse=True,
        )

    @staticmethod
    def _index_ref(year: int, row: list[Any], *, in_index: bool) -> ReportRef:
        """The reference for a compact index row; ``year`` is the index year its address uses."""
        doc_id, prefix, last, first, suffix, state_district, filed = row
        return ReportRef(
            source=SRC_HOUSE,
            report_id=doc_id,
            url=ptr_url(year, doc_id),
            filer_name=f"{first} {last}".strip(),
            filing_date=filed,
            first_name=first,
            last_name=last,
            state_district=state_district or None,
            amendment=0,
            paper=not is_efiled(doc_id),
            extra={
                "year": year,
                "prefix": prefix,
                "suffix": suffix,
                "in_index": in_index,
                "in_search": False,
                "office": None,
            },
        )

    @staticmethod
    def _search_ref(doc_id: str, url_year: int, name: str, office: str) -> ReportRef:
        """A document that only the search lists so far: no filing date, the name read off the link text."""
        names = split_search_name(name)
        if names is None:
            prefix = suffix = ""
            first = last = None
            filer_name = " ".join(name.split())
        else:
            prefix, last, first, suffix = names
            filer_name = f"{first} {last}".strip()
        district = _STATE_DISTRICT.search(office)
        return ReportRef(
            source=SRC_HOUSE,
            report_id=doc_id,
            url=ptr_url(url_year, doc_id),
            filer_name=filer_name,
            filing_date=None,
            first_name=first,
            last_name=last,
            state_district=district.group(0) if district else None,
            amendment=0,
            paper=not is_efiled(doc_id),
            extra={
                "year": url_year,
                "prefix": prefix,
                "suffix": suffix,
                "in_index": False,
                "in_search": True,
                "office": office,
            },
        )

    def _stored_rows(self, key: str, year: int, width: int, field: str = "rows") -> list[list[Any]]:
        """The compact rows kept for ``year``; a row that is not what this class wrote is ignored."""
        stored = self._kv_get(key.format(year=year))
        rows = stored.get(field) if isinstance(stored, dict) else None
        if not isinstance(rows, list):
            return []
        return [
            row
            for row in rows
            if isinstance(row, list)
            and len(row) == width
            and isinstance(row[0], str)
            and _DOC_ID.fullmatch(row[0]) is not None
        ]

    def _index_record(self, year: int) -> dict[str, Any] | None:
        """The stored index of ``year``, or None when no index of that year has been read."""
        stored = self._kv_get(KV_INDEX.format(year=year))
        return stored if isinstance(stored, dict) and isinstance(stored.get("rows"), list) else None

    def _indexed_under(self, now: datetime) -> dict[str, int]:
        """DocID -> the index year whose row :meth:`_refs` uses for it (the later year first)."""
        indexed: dict[str, int] = {}
        for year in self._years_known(now):
            for row in self._stored_rows(KV_INDEX, year, 7):
                indexed.setdefault(row[0], year)
        return indexed

    # -- documents -------------------------------------------------------------------------------
    async def fetch(self, ref: ReportRef) -> PtrReport:
        """Download and parse one PTR. One GET, no redirect followed, nothing marked as known.

        The address must be exactly the PTR document of this host for the DocID of ``ref`` and
        the index year in ``ref.extra["year"]`` (every reference from :meth:`discover` carries
        it); anything else raises :class:`HouseError` before a request is sent.
        A 404 raises :class:`HouseNotFound`, a document over ``house_pdf.MAX_PDF_BYTES`` or an
        incomplete download raises :class:`HouseError`, and a document that cannot be read raises
        :class:`HouseParseError`. An answer that is not a PDF is not the site's own (see
        :meth:`_strange`). The response's ``ETag``, ``Last-Modified`` and ``Content-Length`` are
        kept in ``report.extra``.
        """
        if ref.source != SRC_HOUSE:
            raise HouseError(f"not a House reference: source {ref.source!r}")
        year, doc_id = parse_ptr_url(ref.url)
        own_year = ref.extra.get("year") if isinstance(ref.extra, dict) else None
        if doc_id != ref.report_id or own_year != year:
            raise HouseError(
                f"the address of DocID {ref.report_id} is not the PTR document of that DocID under the "
                f"index year of the reference ({own_year!r}): {ref.url!r}"
            )
        url = ptr_url(year, doc_id)
        resp = await self._send("GET", url, what=DOCUMENT, ok_statuses=(404,))
        if resp.status == 404:
            self._answered(DOCUMENT)
            raise HouseNotFound(f"the site has no PTR document for DocID {doc_id} under {year} (HTTP 404)")
        if resp.status != 200:
            raise HouseError(f"the PTR document of DocID {doc_id} answered HTTP {resp.status}")
        size = len(resp.content)
        declared_text = resp.headers.get("Content-Length", "")
        declared = int(declared_text) if declared_text.isascii() and declared_text.isdigit() else None
        if max(size, declared or 0) > house_pdf.MAX_PDF_BYTES:
            raise HouseError(
                f"the PTR document of DocID {doc_id} has {max(size, declared or 0):,} bytes, more than the "
                f"{house_pdf.MAX_PDF_BYTES:,} accepted"
            )
        if declared is not None and declared != size and not resp.headers.get("Content-Encoding"):
            raise HouseError(
                f"the PTR document of DocID {doc_id} arrived incomplete: {size:,} of {declared:,} bytes"
            )
        if b"%PDF-" not in resp.content[:1024]:
            self._strange(DOCUMENT, url, resp.status, "a body that is not a PDF")
            raise HouseParseError(f"the answer for DocID {doc_id} is not a PDF (no %PDF- header)")
        self._answered(DOCUMENT)
        last_modified = resp.headers.get("Last-Modified")
        async with self._parse_lock:
            report = await asyncio.to_thread(
                house_pdf.parse_ptr_pdf, resp.content, ref, last_modified=last_modified
            )
        report.extra["etag"] = resp.headers.get("ETag")
        report.extra["last_modified"] = last_modified
        report.extra["content_length"] = declared if declared is not None else size
        return report

    async def probe(self) -> Response:
        """One plain GET of this year's index, for `insiderdesk doctor`, sent like every request of
        this module (:meth:`_send`): a refusal starts the pause the desk keeps, and a redirect counts
        as an answer that is not the site's own, as one the desk meets does. A 404 is returned.
        Nothing else is read or stored."""
        year = to_eastern(self._now()).year
        return await self._send("GET", index_url(year), what=INDEX, ok_statuses=(404,), year=year)

    # -- status ----------------------------------------------------------------------------------
    def state(self) -> dict[str, Any]:
        """What the status panel shows: the years watched, the last checks and failures, the counts,
        what is wrong in words (``problems``, empty when nothing is) and the pause."""
        now = self._now()
        years = self._years_known(now)
        per_year: dict[str, dict[str, Any]] = {}
        problems: list[str] = []
        for year in years:
            search = self._kv_get(KV_SEARCH.format(year=year))
            index = self._kv_get(KV_INDEX.format(year=year))
            search = search if isinstance(search, dict) else {}
            index = index if isinstance(index, dict) else {}
            checks = self._checks(year)
            per_year[str(year)] = {
                "every_poll": year in years_to_watch(now),
                "search_checked_at": checks.get("search_at"),
                "search_changed_at": search.get("changed_at"),
                "search_ptrs": len(self._stored_rows(KV_SEARCH, year, 4)),
                "search_failures": _count(checks.get("search_failures")),
                "search_failed_at": checks.get("search_failed_at"),
                "search_error": checks.get("search_error"),
                "index_checked_at": checks.get("index_at"),
                "index_status": checks.get("index_status"),
                "index_refreshed_at": index.get("refreshed_at"),
                "index_last_modified": index.get("last_modified"),
                "index_ptrs": len(self._stored_rows(KV_INDEX, year, 7)),
                "index_failures": _count(checks.get("index_failures")),
                "index_failed_at": checks.get("index_failed_at"),
                "index_error": checks.get("index_error"),
            }
            for which, name in (("search", SEARCH), ("index", INDEX)):
                count = per_year[str(year)][f"{which}_failures"]
                if count:
                    problems.append(
                        f"{name} for {year} failed {count} time{'s' * (count > 1)} in a row, last at "
                        f"{checks.get(f'{which}_failed_at')}: {checks.get(f'{which}_error')}"
                    )
        held: list[str] = []
        refs = self._refs(years, held)
        if held:
            problems.append(
                f"{len(held)} PTRs that only the search lists are held back: the index of their year has "
                "never been read, so their filing dates are unknown"
            )
        ok, reason = self.enabled()
        return {
            "source": SRC_HOUSE,
            "enabled": ok,
            "reason": reason,
            "years_watched": list(years),
            "years": per_year,
            "last_search_check": max((y["search_checked_at"] or "" for y in per_year.values()), default="")
            or None,
            "last_index_refresh": max((y["index_refreshed_at"] or "" for y in per_year.values()), default="")
            or None,
            "index_last_modified": {year: y["index_last_modified"] for year, y in per_year.items()},
            "counts": {
                "ptrs": len(refs),
                "electronic": sum(not ref.paper for ref in refs),
                "paper": sum(ref.paper for ref in refs),
                "in_index": sum(ref.extra["in_index"] for ref in refs),
                "in_search": sum(ref.extra["in_search"] for ref in refs),
                "search_only": sum(not ref.extra["in_index"] for ref in refs),
                "index_only": sum(not ref.extra["in_search"] for ref in refs),
                "without_filing_date": sum(ref.filing_date is None for ref in refs),
                "held_back": len(held),
            },
            "problems": problems,
            "pause": self._active_pause(),
        }

    # -- requests --------------------------------------------------------------------------------
    async def _send(
        self,
        method: str,
        url: str,
        *,
        what: str,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        ok_statuses: tuple[int, ...] = (),
        year: int | None = None,
    ) -> Response:
        """The one place a request leaves this module: redirects off, no retries, refusals remembered.

        A refusal (HTTP 403, 407 or 429) starts or lengthens the pause (see :meth:`_refused`) and
        raises ``HostBlocked``. A redirect is not followed and is not the site's own answer (see
        :meth:`_strange`). Any other answer is returned; it clears nothing, because only the caller
        can tell whether it is the site's own (see :meth:`_answered`).
        """
        pause = self._active_pause()
        if pause is not None:
            until = parse_iso(pause["until"])
            remaining = (until - self._now()).total_seconds() if until else 0.0
            raise HostBlocked(0, url, max(0.0, remaining), self._pause_reason(pause))
        resp = await self.http.request(
            method,
            url,
            data=data,
            headers=headers,
            follow_redirects=False,
            ok_statuses=(*ok_statuses, *REFUSALS),
            retries=0,
        )
        if resp.status in REFUSALS:
            pause = self._refused(
                resp.status, what, _retry_after(resp.headers.get("Retry-After"), self._now())
            )
            raise HostBlocked(resp.status, url, pause["minutes"] * 60.0, resp.text[:500])
        if resp.status in _REDIRECTS:
            self._strange(what, url, resp.status, f"a redirect (HTTP {resp.status})", year)
            raise HouseError(
                f"{what} answered HTTP {resp.status}, a redirect; it is not followed ({method} {url})"
            )
        return resp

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

    def _checks(self, year: int) -> dict[str, Any]:
        record = self._kv_get(KV_CHECKS.format(year=year))
        return record if isinstance(record, dict) else {}

    def _note(self, year: int, **changes: Any) -> None:
        """Update the small per-year record of when things were last checked and how they went."""
        record = dict(self._checks(year))
        record.update(changes)
        self._kv_set(KV_CHECKS.format(year=year), record)

    def _refused(
        self, status: int, what: str, retry_after: float | None, strange: str | None = None
    ) -> dict[str, Any]:
        """Remember a refusal and start the pause.

        15 minutes the first time; twice the last pause after that, up to a day, while the record
        of the last refusal stands: it is cleared when the site gives its own answer to the kind of
        request it refused (:meth:`_answered`), and forgotten a day after its pause ended. An answer
        to another kind of request clears nothing. A ``Retry-After`` that asks for longer than that
        is followed, up to a day.
        """
        now = self._now()
        previous = self._kv_get(KV_PAUSE)
        minutes = PAUSE_FIRST.total_seconds() / 60
        refusals = 1
        last_until = parse_iso(previous.get("until")) if isinstance(previous, dict) else None
        last_minutes = previous.get("minutes") if isinstance(previous, dict) else None
        if (
            last_until is not None
            and isinstance(last_minutes, (int, float))
            and not isinstance(last_minutes, bool)
            and now < last_until + PAUSE_MEMORY
        ):
            minutes = min(max(last_minutes, minutes) * 2, PAUSE_LONGEST.total_seconds() / 60)
            refusals = _count(previous.get("refusals")) + 1
        if retry_after is not None:
            asked = min(math.ceil(retry_after / 60), PAUSE_LONGEST.total_seconds() / 60)
            minutes = max(minutes, asked)
        record: dict[str, Any] = {
            "at": iso(now),
            "until": iso(now + timedelta(minutes=minutes)),
            "minutes": int(minutes),
            "refusals": refusals,
            "status": status,
            "request": what,
        }
        if strange is not None:
            record["strange"] = strange
        self._kv_set(KV_PAUSE, record)
        log.warning(
            "House Clerk %s %s with HTTP %s%s; nothing is sent to %s until %s (%s minutes)",
            "answered" if strange is not None else "refused",
            what,
            status,
            f", the second answer in a row that is not its own ({strange})" if strange is not None else "",
            HOST,
            record["until"],
            record["minutes"],
        )
        return record

    def _strange(self, what: str, url: str, status: int, why: str, year: int | None = None) -> None:
        """Count an answer to ``what`` that is not the site's own: a redirect, or a body of another kind.

        The second such answer in a row to the same kind of request, within a day, is handled as a
        refusal: the pause starts or lengthens and ``HostBlocked`` is raised. A challenge page
        served with HTTP 200 looks like this; none was seen on 2026-12-13, so the rule is inferred.
        The site's own answer to that kind of request starts the count again (:meth:`_answered`).
        For the search it has to be an answer for the year (``year``) that had the odd one, while the
        next poll asks about that year again: in January both years are asked at every poll, and
        before, the table of one year started the count again between two odd answers for the other,
        so they never counted as a refusal. A year holds the count for a day at most after its own last
        odd answer (``year_at``): a year whose search kept failing afterwards held it for days, renewed
        by every odd answer for the other year.
        """
        now = self._now()
        record = self._kv_get(KV_STRANGE)
        record = dict(record) if isinstance(record, dict) else {}
        entry = record.get(what)
        last = parse_iso(entry.get("at")) if isinstance(entry, dict) else None
        count = 1
        held: dict[int, str] = {}
        if last is not None and timedelta(0) <= now - last < PAUSE_MEMORY:
            count = _count(entry.get("count")) + 1
            held = self._odd_years(entry, now)
        if year is not None:
            held[year] = iso(now)
        record[what] = {"count": count, "at": iso(now), "status": status, "why": why}
        if held:
            record[what]["years"] = sorted(held)
            record[what]["year_at"] = {str(odd): at for odd, at in sorted(held.items())}
        self._kv_set(KV_STRANGE, record)
        log.warning("House Clerk answered %s with %s (%s in a row)", what, why, count)
        if count >= STRANGE_IN_A_ROW:
            pause = self._refused(status, what, None, strange=why)
            raise HostBlocked(status, url, pause["minutes"] * 60.0, why)

    def _answered(self, what: str, year: int | None = None) -> None:
        """The site gave its own answer to ``what``: the count of answers that were not its own starts
        again, and the record of a refusal of that kind of request is cleared. A search answer for
        ``year`` does neither while the count, less than a day old, holds odd answers for another
        year that the next poll asks about again (see :meth:`_strange`). A year it does not ask about
        holds nothing: before, an odd answer for the old year in the last poll of January, which is
        not asked about again for a day, held the count while the new year's table came in at every
        poll, and one odd answer for the new year then paused the feed (R3X-02). Nor does a year
        whose own last odd answer is a day old."""
        strange = self._kv_get(KV_STRANGE)
        if isinstance(strange, dict) and what in strange:
            entry = strange[what]
            now = self._now()
            last = parse_iso(entry.get("at")) if isinstance(entry, dict) else None
            if year is not None and last is not None and timedelta(0) <= now - last < PAUSE_MEMORY:
                due = self._years_due(now)
                others = {
                    odd: at for odd, at in self._odd_years(entry, now).items() if odd != year and odd in due
                }
                if others:
                    kept = {
                        "years": sorted(others),
                        "year_at": {str(odd): at for odd, at in sorted(others.items())},
                    }
                    self._kv_set(KV_STRANGE, {**strange, what: {**entry, **kept}})
                    return
            rest = {key: value for key, value in strange.items() if key != what}
            if rest:
                self._kv_set(KV_STRANGE, rest)
            else:
                self._kv_delete(KV_STRANGE)
        pause = self._kv_get(KV_PAUSE)
        if isinstance(pause, dict) and pause.get("request") == what:
            self._kv_delete(KV_PAUSE)
            log.info("House Clerk answered %s again; the record of its refusal is cleared", what)

    @staticmethod
    def _odd_years(entry: dict[str, Any], now: datetime) -> dict[int, str]:
        """The years whose search answers are in a count of answers that were not the site's own, with
        the time of each one's last odd answer; a year whose last odd answer is a day old is left out."""
        years = entry.get("years")
        stamps = entry.get("year_at") if isinstance(entry.get("year_at"), dict) else {}
        out: dict[int, str] = {}
        for year in years if isinstance(years, list) else []:
            if not isinstance(year, int) or isinstance(year, bool):
                continue
            at = stamps.get(str(year)) or entry.get("at")
            seen = parse_iso(at) if isinstance(at, str) else None
            if seen is not None and timedelta(0) <= now - seen < PAUSE_MEMORY:
                out[year] = at
        return out

    def _active_pause(self) -> dict[str, Any] | None:
        """The pause left by a refusal, while it has not run out."""
        record = self._kv_get(KV_PAUSE)
        until = parse_iso(record.get("until")) if isinstance(record, dict) else None
        return record if until is not None and self._now() < until else None

    @staticmethod
    def _pause_reason(pause: dict[str, Any]) -> str:
        count = pause.get("refusals") or 1
        again = (
            "" if count == 1 else f" (refusal {count} in a row: the pause doubles each time, up to one day)"
        )
        request = pause.get("request", "a request")
        if pause.get("strange"):
            what = (
                f"{HOST} answered {request} with HTTP {pause.get('status')} at {pause.get('at')}, the second "
                f"answer in a row that is not its own ({pause['strange']}), which is handled as a refusal"
            )
        else:
            what = f"{HOST} refused {request} with HTTP {pause.get('status')} at {pause.get('at')}"
        return (
            f"House feed is paused until {pause['until']}: {what}{again}. Nothing is sent to the site before "
            f"then. Another refusal doubles the pause, up to one day, until the site answers {request} "
            "again or a day passes without a refusal."
        )


def _count(value: Any) -> int:
    """A count kept in the store, or 0 when what is kept is not one."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _retry_after(value: str | None, now: datetime) -> float | None:
    """The seconds a ``Retry-After`` header asks for (delta-seconds or an HTTP date), or None.

    The site never sent one on 2026-12-13 (no refusal was seen); both forms of RFC 9110 are read.
    """
    text = (value or "").strip()
    if text.isascii() and text.isdigit():
        return min(float(text), PAUSE_LONGEST.total_seconds())  # very many digits are inf; a day at most
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None or when.tzinfo is None:
        return None
    return max(0.0, (when - now).total_seconds())
