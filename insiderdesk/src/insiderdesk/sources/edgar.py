"""SEC EDGAR client for FORM 4 WATCH: it fetches and parses, and it decides nothing.

Five endpoints on three hosts. ``docs/sources/sec.md`` is the full account; this is the short one.

**Verified live on 2026-12-13** (12 requests to ``efts.sec.gov`` and ``data.sec.gov``; the captures are
in ``tests/fixtures/sec/edgar/`` and the tests run against them):

* ``efts.sec.gov/LATEST/search-index`` (EDGAR full-text search, used as a dated list of Form 4s):
  100 hits a page, ``from`` pages through them, ``forms=4`` returns ``4/A`` as well, a hit id is
  ``<accession>:<name of the ownership XML>``, a hit carries no acceptance time, the total is capped
  at 10,000 for wide date ranges, and a request beyond that window answers HTTP 200 with an error
  body.
* ``data.sec.gov/submissions/CIK<10 digits>.json`` (one filer's profile and filing list): an issuer's
  list does include the Form 4s its insiders file; ``acceptanceDateTime`` is **real UTC** (the ``Z``
  is honest); an unknown CIK answers 404.

**Written from the published format, not verified live.** ``www.sec.gov`` refuses automated clients
that do not declare a contact address, and none was configured when this module was written, so no
request was sent there. That covers the "latest filings" Atom feed, the complete submission text file
and ``company_tickers.json``. Their parsers are tolerant on purpose (element order, spacing, missing
optional parts), their fixtures are synthetic and labelled as such, and ``tests/test_edgar.py`` holds
live tests that check them against the real site once ``SEC_USER_AGENT`` is set. The submission text
file is checked a little further: :func:`parse_submission` was run over fourteen real files taken from
public mirrors of EDGAR documents (never fetched from ``sec.gov`` by this project), and one of them,
recorded together with its submissions document, confirms that the header's acceptance stamp is
Eastern time.

Every request goes through :class:`insiderdesk.http.Http`, which sets the User-Agent, paces sec.gov
hosts at 4 requests a second, retries, and raises ``ConfigurationError`` when no contact is declared;
that error is left to propagate. Functions here raise :class:`EdgarError` for an unknown filing or
CIK, for a body they cannot read and for a redirect; transport and refusal errors stay ``HTTPError`` /
``HostBlocked``.

Three rules keep what EDGAR sends from steering the desk; they follow from the format, not from a
live observation. Redirects are never followed: the request carries the operator's contact address,
and a 3xx is refused as :class:`EdgarError` instead of being sent on to wherever ``Location`` points.
A link the feed gives is kept only when it is an ``https://www.sec.gov`` address inside the archive
folder of the same accession (:func:`checked_link`); any other link is replaced by the published
layout. Identifiers are read from ASCII digits only, and a feed time without a zone or offset leaves
the acceptance time unknown rather than being read as UTC. :func:`redact_contact` takes the contact
address and any other e-mail address out of text a server echoed back.
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import quote, quote_plus
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeET

from ..http import HostBlocked, Http, HTTPError, Response
from ..sectors import sector_for_sic
from ..store import Store
from ..timeutil import eastern_to_utc_iso, iso, parse_date, parse_iso, utcnow

__all__ = [
    "EdgarError",
    "FeedEntry",
    "Issuer",
    "Submission",
    "accession_nodash",
    "checked_link",
    "cik10",
    "current_feed",
    "fetch_issuer",
    "fetch_submission",
    "index_url",
    "issuer_profile",
    "load_ticker_map",
    "lookup_ticker",
    "parse_current_feed",
    "parse_efts",
    "parse_issuer",
    "parse_submission",
    "recent_form4s",
    "redact_contact",
    "search_form4",
    "submission_url",
]

log = logging.getLogger("insiderdesk.sources.edgar")

ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data"
CURRENT_FEED_URL = "https://www.sec.gov/cgi-bin/browse-edgar"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
EFTS_URL = "https://efts.sec.gov/LATEST/search-index"

FORMS = ("4", "4/A")
EFTS_PAGE_SIZE = 100  # verified: the query EFTS echoes back says "size": 100, and pages hold 100 hits
EFTS_MAX_WINDOW = 10_000  # verified: offset + page size above this answers an error body

ISSUER_KEY = "sec:issuer:{cik}"
TICKERS_LOADED_KEY = "sec:tickers:loaded_at"
# When a request of the ticker file last went unanswered (status 0: no complete answer within the
# deadline, or no connection), was answered by a redirect (never followed) or by a server error;
# cleared by the next load. For TICKERS_RETRY_AFTER after that it is not asked for again, so a host
# that trickles costs one HTTP deadline (or one error page) rather than one per ticker looked up.
TICKERS_UNANSWERED_KEY = "sec:tickers:unanswered_at"
TICKERS_RETRY_AFTER = timedelta(minutes=5)

# Identifiers are ASCII digits: ``\d`` would also take Arabic-Indic or full-width digits, which
# ``int()`` accepts and EDGAR never uses.
_ACCESSION = re.compile(r"(?<![0-9])[0-9]{10}-[0-9]{2}-[0-9]{6}(?![0-9])")
_ARCHIVE_LINK = re.compile(
    r"https://www\.sec\.gov/Archives/edgar/data/[0-9]{1,10}/(?P<folder>[0-9]{18})"
    r"(?:/(?:[A-Za-z0-9_-][A-Za-z0-9._-]*)?)?"
)
_ADDRESS = re.compile(r"[\w.+-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+", re.I)
# A zone or offset written right after a clock time; a bare date such as 2026-12-10 has neither.
_ZONE = re.compile(r"[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]+)?)?(?:Z|[+-][0-9]{2}(?::?[0-9]{2})?)$", re.I)
_MIN_CONTACT_PIECE = 4  # a shorter name part would blank ordinary words of an error message


class EdgarError(RuntimeError):
    """EDGAR has no such filing or filer, answered with a body this client cannot read, or was asked
    for something that cannot be named. ``url`` and ``status`` are set when one request is to blame."""

    def __init__(self, message: str, *, url: str | None = None, status: int | None = None):
        super().__init__(message)
        self.url = url
        self.status = status


def _at(exc: EdgarError, url: str) -> EdgarError:
    """The same error, naming the request whose body could not be read."""
    return EdgarError(f"{exc} [{url}]", url=url, status=exc.status)


# --- identifiers and URLs -----------------------------------------------------------------------------
def cik10(value: str | int) -> str:
    """A CIK as EDGAR pads it: ``"320193"`` or ``320193`` -> ``"0000320193"``.

    Raises :class:`EdgarError` when the value is not a whole number of at most ten digits.
    """
    text = "" if isinstance(value, bool) else str(value).strip()
    if not (text.isascii() and text.isdigit() and len(text) <= 10):
        raise EdgarError(f"not a CIK: {value!r}")
    return text.zfill(10)


def _accession(accession: str) -> str:
    text = str(accession).strip()
    if not _ACCESSION.fullmatch(text):
        raise EdgarError(f"not an accession number (NNNNNNNNNN-NN-NNNNNN): {accession!r}")
    return text


def accession_nodash(accession: str) -> str:
    """``0000999001-26-000010`` -> ``000099900126000010`` (the folder name under ``/Archives``).

    Raises :class:`EdgarError` unless the value has the shape ``NNNNNNNNNN-NN-NNNNNN``.
    """
    return _accession(accession).replace("-", "")


def _folder(cik: str | int, accession: str) -> str:
    return f"{ARCHIVES_URL}/{int(cik10(cik))}/{accession_nodash(accession)}"


def index_url(cik: str | int, accession: str) -> str:
    """The filing index page, the address a reader should be sent to.

    The layout is the published one and matches the links the feed is documented to carry; it was not
    fetched (``www.sec.gov``). ``cik`` may be any filer of the submission, issuer or reporting owner.
    """
    return f"{_folder(cik, accession)}/{_accession(accession)}-index.htm"


def submission_url(cik: str | int, accession: str) -> str:
    """The complete submission text file (header plus every document). Published layout, not fetched."""
    return f"{_folder(cik, accession)}/{_accession(accession)}.txt"


def checked_link(link: str | None, accession: str) -> str | None:
    """``link`` without surrounding spaces when it points into the archive folder of ``accession``.

    Only ``https://www.sec.gov/Archives/edgar/data/<cik>/<accession without dashes>/`` and one file
    name below it pass, which is the shape the feed is documented to carry; another host, plain http,
    another filing's folder, a query, a fragment or a ``..`` segment gives None, and the caller builds
    the address with :func:`index_url` instead. Raises :class:`EdgarError` for an accession that
    cannot be named.
    """
    text = (link or "").strip()
    found = _ARCHIVE_LINK.fullmatch(text)
    if found is None or found["folder"] != accession_nodash(accession):
        return None
    return text


def redact_contact(text: str, contact: str = "") -> str:
    """``text`` with the declared contact and every e-mail address taken out.

    A server may echo the User-Agent back in an error body, and that header carries the operator's
    name and address. The whole ``contact``, its name part (what is left once the address is
    removed) and their URL-encoded spellings become ``[contact]``, matched without regard to case;
    pieces shorter than four characters are left alone. Any remaining e-mail address, also with its
    ``@`` written ``%40``, becomes ``[address]``.
    """
    contact = contact.strip()
    pieces: set[str] = set()
    for piece in (contact, " ".join(_ADDRESS.sub(" ", contact).split())):
        if len(piece) >= _MIN_CONTACT_PIECE:
            pieces.update((piece, quote(piece), quote_plus(piece)))
    for piece in sorted(pieces, key=len, reverse=True):
        text = re.sub(re.escape(piece), "[contact]", text, flags=re.I)
    return _ADDRESS.sub("[address]", text)


async def _get(http: Http, url: str, **kw: Any) -> Response:
    """One GET to EDGAR that does not follow redirects; a 3xx answer is :class:`EdgarError`.

    The request carries the operator's contact address in its User-Agent, so it is never sent on to
    the address a ``Location`` header names. The target is left out of the error, since the server
    chose it.
    """
    resp = await http.get(url, follow_redirects=False, **kw)
    if 300 <= resp.status < 400:
        raise EdgarError(
            f"HTTP {resp.status} redirect for {resp.url}; redirects are not followed",
            url=resp.url,
            status=resp.status,
        )
    return resp


# --- what the list endpoints announce -----------------------------------------------------------------
@dataclass(frozen=True)
class FeedEntry:
    """One Form 4 or 4/A as a list endpoint announces it.

    ``accepted_at`` is the EDGAR acceptance time in UTC when the endpoint gives one (the feed and the
    submissions list do, EFTS does not). ``ciks`` holds every filer the endpoint names for the
    submission, reporting owners and issuer alike, with no role attached: only the submission itself
    says which one is the issuer. ``names[i]`` belongs to ``ciks[i]`` whenever the two have the same
    length. ``index_url`` is the link the feed gave when :func:`checked_link` accepts it (the built
    address when it does not), or one built with :func:`index_url` for EFTS and submissions rows. ``xml_name`` is the file name of the ownership XML when the endpoint knows it.
    """

    accession: str
    form: str
    accepted_at: str | None
    filed_date: str | None
    ciks: tuple[str, ...]
    names: tuple[str, ...]
    index_url: str | None
    xml_name: str | None


def _has_zone(value: str) -> bool:
    return bool(_ZONE.search(value.strip()))


def _utc_stamp(value: object) -> str | None:
    """An ISO-8601 timestamp with a zone or offset -> ``YYYY-MM-DDTHH:MM:SSZ``; None when unreadable.

    A timestamp without a zone is None as well: reading it as UTC, as a plain ISO parser does, would
    put an Eastern clock time five hours off.
    """
    if not isinstance(value, str) or not _has_zone(value):
        return None
    parsed = parse_iso(value)
    return iso(parsed) if parsed is not None else None


def _day(value: object) -> str | None:
    parsed = parse_date(value) if isinstance(value, str) else None
    return parsed.isoformat() if parsed is not None else None


def _calendar_day(value: date) -> date:
    """A ``datetime`` (which is also a ``date``) stands for its calendar day, so the two compare."""
    return value.date() if isinstance(value, datetime) else value


def _warn_or_raise(what: str, seen: int, unreadable: int) -> None:
    """One odd record is skipped and logged; a list in which nothing can be read is a changed format."""
    if seen and unreadable == seen:
        raise EdgarError(f"{what}: none of its {seen} records could be read; the format may have changed")
    if unreadable:
        log.warning("%s: %d of %d records could not be read and were skipped", what, unreadable, seen)


# --- A. the "latest filings" Atom feed (www.sec.gov; published format, not verified) ----------------------
_TAG = re.compile(r"<[^>]+>")
_FILED = re.compile(r"Filed:\s*([0-9]{4}-[0-9]{2}-[0-9]{2})")
_TITLE_FILER = re.compile(r"^(?P<name>.*)\((?P<cik>[0-9]{1,10})\)\s*(?:\([^()]*\))?\s*$", re.S)
_LINK_CIK = re.compile(r"/Archives/edgar/data/([0-9]{1,10})/")
_LINK_FOLDER = re.compile(r"/([0-9]{10})([0-9]{2})([0-9]{6})(?:/|$)")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(node: Element, name: str) -> str:
    for child in node:
        if _local(child.tag) == name:
            return "".join(child.itertext()).strip()
    return ""


def _child_attr(node: Element, name: str, attribute: str) -> str:
    for child in node:
        if _local(child.tag) == name and (child.get(attribute) or "").strip():
            return child.get(attribute, "").strip()
    return ""


def _feed_accession(entry_id: str, link: str, summary: str) -> str | None:
    """The accession of a feed entry: from ``<id>``, else the link, else the summary."""
    for text in (entry_id, link, summary):
        found = _ACCESSION.search(text)
        if found:
            return found.group(0)
    folder = _LINK_FOLDER.search(link)
    return "-".join(folder.groups()) if folder else None


def _feed_filer(title: str, link: str) -> tuple[str, str] | None:
    """``(cik, name)`` from ``<form> - <name> (<cik>) (<role>)``; the CIK falls back to the link."""
    rest = title.partition(" - ")[2] or title
    found = _TITLE_FILER.match(rest)
    if found:
        return cik10(found["cik"]), found["name"].strip()
    folder = _LINK_CIK.search(link)
    return (cik10(folder.group(1)), rest.strip()) if folder else None


def _built_link(refused: bool, filers: dict[str, str], accession: str) -> str | None:
    """The published-layout address that stands in for a feed link :func:`checked_link` refused."""
    return index_url(next(iter(filers)), accession) if refused and filers else None


def parse_current_feed(atom: bytes | str) -> list[FeedEntry]:
    """Read the "latest filings" Atom feed into one :class:`FeedEntry` per Form 4 or 4/A.

    Written from the published format; the fixtures are synthetic. The feed lists a submission once
    per filer (reporting owners and issuer), so entries are merged by accession; the result keeps the
    order of first appearance, which is the feed's own order, newest first. The form is taken from
    ``<category term>`` and falls back to the title prefix; the accession from ``<id>``, then the
    link, then the summary; ``accepted_at`` from ``<updated>``, which carries its own UTC offset. An
    ``<updated>`` time without a zone leaves ``accepted_at`` None and is logged once per page.
    ``index_url`` is the first link that :func:`checked_link` accepts. A link that fails the check is
    replaced by the address :func:`index_url` builds on the first filer named; an entry that gives no
    link at all keeps None. Element names are matched without their namespace.

    Forms other than 4 and 4/A are dropped. A Form 4 entry without a readable accession is skipped
    and logged. Raises :class:`EdgarError` when the document is not an Atom feed, or when it has
    entries and not one of them can be read. A feed without entries is ``[]``.
    """
    try:
        root = SafeET.fromstring(atom.lstrip())  # a body that starts with a blank line is still a feed
    except (ParseError, ValueError, LookupError) as exc:  # ValueError covers defusedxml's refusals
        raise EdgarError(f"not an Atom feed: the document is not well-formed XML ({exc})") from exc
    if _local(root.tag) != "feed":
        raise EdgarError(f"not an Atom feed: the root element is <{_local(root.tag)}>")

    merged: dict[str, dict[str, Any]] = {}
    seen = unreadable = zoneless = 0
    for node in root:
        if _local(node.tag) != "entry":
            continue
        seen += 1
        title = _child_text(node, "title")
        prefix, separator, _ = title.partition(" - ")
        form = (_child_attr(node, "category", "term") or (prefix if separator else "")).strip().upper()
        if not form:
            unreadable += 1
            continue
        if form not in FORMS:
            continue
        link = _child_attr(node, "link", "href")
        summary = _TAG.sub(" ", _child_text(node, "summary"))
        accession = _feed_accession(_child_text(node, "id"), link, summary)
        if accession is None:
            unreadable += 1
            continue
        filed = _FILED.search(summary)
        updated = _child_text(node, "updated")
        if updated and not _has_zone(updated):
            zoneless += 1
        entry = merged.setdefault(
            accession,
            {
                "form": form,
                "accepted_at": None,
                "filed_date": None,
                "filers": {},
                "index_url": None,
                "refused": False,
            },
        )
        entry["accepted_at"] = entry["accepted_at"] or _utc_stamp(updated)
        entry["filed_date"] = entry["filed_date"] or (_day(filed.group(1)) if filed else None)
        entry["index_url"] = entry["index_url"] or checked_link(link, accession)
        entry["refused"] = entry["refused"] or bool(link and checked_link(link, accession) is None)
        filer = _feed_filer(title, link)
        if filer is not None:
            entry["filers"].setdefault(filer[0], filer[1])
    _warn_or_raise("EDGAR latest-filings feed", seen, unreadable)
    if zoneless:
        log.warning(
            "EDGAR latest-filings feed: %d entries give an <updated> time without a zone; "
            "their acceptance time is left unknown",
            zoneless,
        )
    return [
        FeedEntry(
            accession=accession,
            form=entry["form"],
            accepted_at=entry["accepted_at"],
            filed_date=entry["filed_date"],
            ciks=tuple(entry["filers"]),
            names=tuple(entry["filers"].values()),
            index_url=entry["index_url"] or _built_link(entry["refused"], entry["filers"], accession),
            xml_name=None,
        )
        for accession, entry in merged.items()
    ]


async def current_feed(http: Http, *, start: int = 0, count: int = 100) -> list[FeedEntry]:
    """Fetch one page of the "latest filings" feed for ownership forms of type 4, newest first.

    ``type=4`` is documented as a prefix match, which is why :func:`parse_current_feed` keeps only 4
    and 4/A. The request shape is the published one; nothing about this endpoint was verified.
    """
    if start < 0 or count < 1:
        raise EdgarError(f"the feed cannot be asked for start={start}, count={count}")
    params = {
        "action": "getcurrent",
        "type": "4",
        "company": "",
        "dateb": "",
        "owner": "only",
        "start": str(start),
        "count": str(count),
        "output": "atom",
    }
    resp = await _get(http, CURRENT_FEED_URL, params=params)
    try:
        return parse_current_feed(resp.content)
    except EdgarError as exc:
        raise _at(exc, resp.url) from exc


# --- EFTS full-text search as a dated list (efts.sec.gov; verified live) ---------------------------------
_EFTS_NAME = re.compile(
    r"^(?P<name>.*?)(?:\s{2,}\([A-Z0-9][A-Z0-9.\-]*(?:,\s*[A-Z0-9][A-Z0-9.\-]*)*\))?\s+\(CIK [0-9]{1,10}\)\s*$"
)


def _efts_name(display_name: str) -> str:
    """``Sprout Social, Inc.  (SPT)  (CIK 0001517375)`` -> ``Sprout Social, Inc.``.

    The layout (two spaces, an optional ticker group, the CIK group) held for all 441 names captured.
    A name that does not fit it is returned unchanged.
    """
    found = _EFTS_NAME.match(display_name)
    return (found["name"] if found else display_name).strip()


def _efts_entry(hit: Any) -> FeedEntry | None:
    """One search hit as a :class:`FeedEntry`; None for a form other than 4 and 4/A."""
    source = hit["_source"]
    form = str(source.get("form") or source.get("file_type") or "").strip().upper()
    if form not in FORMS:
        return None
    id_accession, _, xml_name = str(hit.get("_id") or "").partition(":")
    accession = _accession(source.get("adsh") or id_accession)
    ciks = tuple(cik10(cik) for cik in source.get("ciks") or ())
    return FeedEntry(
        accession=accession,
        form=form,
        accepted_at=None,
        filed_date=_day(source.get("file_date")),
        ciks=ciks,
        names=tuple(_efts_name(str(name)) for name in source.get("display_names") or ()),
        index_url=index_url(ciks[-1], accession) if ciks else None,
        xml_name=xml_name or None,
    )


def parse_efts(payload: dict[str, Any]) -> tuple[list[FeedEntry], int]:
    """Read one EFTS result page: ``(entries in the order given, total number of matching filings)``.

    Verified against live captures of 2026-12-13. The order is filing date descending, then hit id
    descending, so within one day it follows the accession string, not the clock. A hit has no
    acceptance time (``accepted_at`` is None). ``ciks`` are in the order EFTS lists them; in every
    hit captured the reporting owners came first and the issuer last, which is why ``index_url`` is
    built on the last one, but that order is an observation, not a documented rule.

    For a wide date range EFTS caps ``hits.total`` at 10,000 and marks it ``"relation": "gte"``; the
    exact count then comes from the ``form_filter`` aggregation of the same response (13,831 against
    a capped 10,000 in the capture). Without that aggregation the capped value is returned.

    Raises :class:`EdgarError` when the body has no result list. EFTS answers HTTP 200 with
    ``errorType`` / ``errorMessage`` instead of results when asked to page past its 10,000 window;
    that message is quoted in the error with any e-mail address taken out (:func:`redact_contact`).
    """
    hits = payload.get("hits") if isinstance(payload, dict) else None
    rows = hits.get("hits") if isinstance(hits, dict) else None
    total = hits.get("total") if isinstance(hits, dict) else None
    if not isinstance(rows, list) or not isinstance(total, dict) or not isinstance(total.get("value"), int):
        reason = (
            payload.get("errorMessage") or payload.get("errorType") if isinstance(payload, dict) else None
        )
        echoed = redact_contact(str(reason or "no hits object"))[:300]
        raise EdgarError(f"EFTS did not return search results: {echoed}")

    entries: dict[str, FeedEntry] = {}
    unreadable = 0
    for hit in rows:
        try:
            entry = _efts_entry(hit)
        except (EdgarError, KeyError, TypeError, AttributeError):
            unreadable += 1
            continue
        if entry is not None:
            entries.setdefault(entry.accession, entry)
    _warn_or_raise("EFTS result page", len(rows), unreadable)

    count = total["value"]
    if total.get("relation") != "eq":
        buckets = ((payload.get("aggregations") or {}).get("form_filter") or {}).get("buckets") or []
        counted = [
            b["doc_count"] for b in buckets if isinstance(b, dict) and isinstance(b.get("doc_count"), int)
        ]
        count = max(count, sum(counted))
    return list(entries.values()), count


async def search_form4(http: Http, start: date, end: date, *, offset: int = 0) -> tuple[list[FeedEntry], int]:
    """Form 4 and 4/A filings with a filing date from ``start`` to ``end`` inclusive, 100 a page.

    Verified live: the request shape (``from`` is sent only for later pages, exactly as captured), the
    page size, and that pages do not overlap. A weekend day answers an empty page with total 0.
    EFTS serves only the first 10,000 results of a query, so the last usable ``offset`` is 9,900; a
    range that holds more filings has to be split by date. A ``datetime`` stands for its calendar
    day, so dates and datetimes may be mixed. Raises :class:`EdgarError` for a range or offset that
    cannot be asked for (no request is sent) and for a body without results.
    """
    start, end = _calendar_day(start), _calendar_day(end)
    if end < start:
        raise EdgarError(f"the date range ends before it starts: {start} to {end}")
    if offset < 0 or offset + EFTS_PAGE_SIZE > EFTS_MAX_WINDOW:
        raise EdgarError(
            f"EFTS serves only the first {EFTS_MAX_WINDOW} results of a query; offset {offset} is outside "
            "that window: split the date range"
        )
    params = {
        "q": "",
        "forms": "4",
        "dateRange": "custom",
        "startdt": f"{start:%Y-%m-%d}",
        "enddt": f"{end:%Y-%m-%d}",
    }
    if offset:
        params["from"] = str(offset)
    resp = await _get(http, EFTS_URL, params=params)
    try:
        return parse_efts(_json(resp))
    except EdgarError as exc:
        raise _at(exc, resp.url) from exc


def _json(resp: Response) -> Any:
    """The decoded JSON body; :class:`EdgarError` when the body is something else (an HTML notice)."""
    try:
        return resp.json()
    except HTTPError as exc:
        raise EdgarError(f"HTTP {resp.status} with a body that is not JSON", status=resp.status) from exc


# --- B. the complete submission text file (www.sec.gov; published format, not verified) -------------------
_SEC_DOCUMENT = re.compile(r"<SEC-DOCUMENT>\s*([0-9]{10}-[0-9]{2}-[0-9]{6})")
_HEADER_STAMP = re.compile(r"<ACCEPTANCE-DATETIME>\s*([0-9]{14})")
_DOCUMENT = re.compile(r"<DOCUMENT>(.*?)(?=</DOCUMENT>|<DOCUMENT>|\Z)", re.S)
_XML_BLOCK = re.compile(r"<XML>(.*?)</XML>", re.S)
_SIC = re.compile(r"\[([0-9]{3,4})\]")
_TOP_KEYS = (
    "ACCESSION NUMBER",
    "CONFORMED SUBMISSION TYPE",
    "CONFORMED PERIOD OF REPORT",
    "FILED AS OF DATE",
)
_ISSUER_KEYS = ("COMPANY CONFORMED NAME", "CENTRAL INDEX KEY", "STANDARD INDUSTRIAL CLASSIFICATION")


@dataclass
class Submission:
    """One Form 4 or 4/A submission: what its header says, and the ownership XML it carries.

    ``accepted_at`` is the header's ``<ACCEPTANCE-DATETIME>``, an Eastern wall-clock stamp, converted to
    UTC: the published meaning, which one real file confirms against the submissions API.
    ``filed_date`` and ``period`` are ``YYYY-MM-DD``. The issuer fields and ``issuer_sic`` (the
    bracketed code of the issuer block) are None when the header does not give them; the header of a
    real trust has no classification line at all. ``owner_ciks`` follows the order of the header's
    owner blocks, which is not the order of the ``reportingOwner`` elements in the XML: the two differ
    in both real multi-owner filings checked, so which owner comes first is for the XML to say.
    ``documents`` lists every document in the file as ``{"type", "filename"}``. ``xml`` is never empty.
    """

    accession: str
    form_type: str
    filed_date: str | None
    accepted_at: str | None
    period: str | None
    issuer_cik: str | None
    issuer_name: str | None
    issuer_sic: str | None
    owner_ciks: list[str]
    xml: str
    documents: list[dict[str, str | None]]


def _compact_date(value: str | None) -> str | None:
    """``20261209`` -> ``2026-12-09``; None when the value is not a calendar date in that form."""
    if not value or not re.fullmatch(r"[0-9]{8}", value.strip()):
        return None
    text = value.strip()
    return _day(f"{text[:4]}-{text[4:6]}-{text[6:]}")


def _eastern_stamp(value: str) -> str | None:
    """``YYYYMMDDHHMMSS`` on the Washington clock -> UTC ISO stamp; None when it is not a real time."""
    try:
        return eastern_to_utc_iso(datetime.strptime(value, "%Y%m%d%H%M%S"))
    except ValueError:
        return None


def _numeric_cik(value: str | None) -> str | None:
    try:
        return cik10(value) if value else None
    except EdgarError:
        return None


def _read_header(header: str) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """``(top-level fields, issuer fields, reporting-owner CIKs in order)`` from the header text.

    Lines are ``KEY:<spaces or tabs>VALUE``; a line without a value opens a block (real headers put
    tabs after the colon of a block name, ``ISSUER:\\t\\t``). Only two block names change whose fields
    are being read: ``ISSUER`` and ``REPORTING-OWNER`` (also written with a space). Every other
    valueless line (``OWNER DATA``, ``COMPANY DATA``, ``FILING VALUES``, address and former-company
    blocks, fields left empty such as ``ORGANIZATION NAME``) is passed over, so indentation and block
    order do not matter. The first value of a key wins within its block, and each owner block
    contributes its first CIK.
    """
    top: dict[str, str] = {}
    issuer: dict[str, str] = {}
    owners: list[str] = []
    section = ""
    owner_has_cik = False
    for raw in header.splitlines():
        key, colon, value = raw.strip().partition(":")
        if not colon or key.startswith("<"):
            continue
        key = " ".join(key.replace("-", " ").upper().split())
        value = value.strip()
        if not value:
            if key in ("ISSUER", "REPORTING OWNER"):
                section, owner_has_cik = key, False
        elif key in _TOP_KEYS:
            top.setdefault(key, value)
        elif section == "ISSUER" and key in _ISSUER_KEYS:
            issuer.setdefault(key, value)
        elif section == "REPORTING OWNER" and key == "CENTRAL INDEX KEY" and not owner_has_cik:
            owner_has_cik = True
            cik = _numeric_cik(value)
            if cik is not None and cik not in owners:
                owners.append(cik)
    return top, issuer, owners


def _document_field(block: str, name: str) -> str | None:
    found = re.search(rf"<{name}>[ \t]*([^\r\n]*)", block)
    return (found.group(1).strip() or None) if found else None


def parse_submission(text: bytes | str) -> Submission:
    """Read a complete submission text file: the SGML-style header and the ownership XML.

    Written from the published format, then run over fourteen real files from public mirrors of EDGAR
    documents (``docs/sources/sec.md``, section 0.3); the test suite uses synthetic files and minimal
    copies of the real cases. Header fields may come in any order and with any spacing (see
    :func:`_read_header`). The XML is the ``<XML>`` block of the first document whose ``<TYPE>`` is 4
    or 4/A; it is returned as text and not interpreted here. Bytes are read as UTF-8 and, failing
    that, as Latin-1.

    ``<ACCEPTANCE-DATETIME>`` is treated as Eastern wall-clock time. That is what the format says, one
    real pair of documents agrees (``20220506183057`` in the header of ``0000320193-22-000061`` is
    ``2022-05-06T22:30:57.000Z`` in the submissions API), and a live test compares the two again. A
    stamp in the hour that repeats when daylight saving ends is read as the first of the two; EDGAR
    is closed then.

    Raises :class:`EdgarError` when there is no ``<SEC-HEADER>``, no accession number, or no ``<XML>``
    block in a document of type 4 or 4/A. It never returns a submission with empty ``xml``. The
    dissemination format of EDGAR's daily feed archives (``<SUBMISSION>`` and tags such as
    ``<ACCESSION-NUMBER>``, without a ``<SEC-HEADER>``) is another format and is refused.
    """
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError:
            text = text.decode("latin-1")
    start = text.find("<SEC-HEADER>")
    if start < 0:
        raise EdgarError("not a complete submission text file: there is no <SEC-HEADER>")
    ends = (text.find("</SEC-HEADER>", start), text.find("<DOCUMENT>", start), len(text))
    header = text[start : min(position for position in ends if position >= 0)]
    top, issuer, owners = _read_header(header)

    in_header = _ACCESSION.fullmatch(top.get("ACCESSION NUMBER", ""))
    first_line = _SEC_DOCUMENT.search(text)
    if in_header is None and first_line is None:
        raise EdgarError("the submission carries no accession number")
    accession = in_header.group(0) if in_header else first_line.group(1)

    documents: list[dict[str, str | None]] = []
    xml = xml_type = ""
    for block in _DOCUMENT.findall(text):
        doc_type = _document_field(block, "TYPE")
        documents.append({"type": doc_type, "filename": _document_field(block, "FILENAME")})
        if not xml and doc_type is not None and doc_type.upper() in FORMS:
            found = _XML_BLOCK.search(block)
            if found and found.group(1).strip():
                xml, xml_type = found.group(1).strip(), doc_type.upper()
    if not xml:
        raise EdgarError(f"submission {accession} has no <XML> block in a document of type 4 or 4/A")

    stamp = _HEADER_STAMP.search(header)
    sic = _SIC.search(issuer.get("STANDARD INDUSTRIAL CLASSIFICATION", ""))
    return Submission(
        accession=accession,
        form_type=top.get("CONFORMED SUBMISSION TYPE", xml_type).upper(),
        filed_date=_compact_date(top.get("FILED AS OF DATE")),
        accepted_at=_eastern_stamp(stamp.group(1)) if stamp else None,
        period=_compact_date(top.get("CONFORMED PERIOD OF REPORT")),
        issuer_cik=_numeric_cik(issuer.get("CENTRAL INDEX KEY")),
        issuer_name=issuer.get("COMPANY CONFORMED NAME"),
        issuer_sic=sic.group(1) if sic else None,
        owner_ciks=owners,
        xml=xml,
        documents=documents,
    )


async def fetch_submission(http: Http, cik: str | int, accession: str) -> Submission:
    """Fetch and read the complete submission text file of one filing.

    ``cik`` may be any filer of the submission: the published layout serves the same file under the
    issuer's and each reporting owner's folder (seen in one real recording, a file served under its
    reporting owner's folder; not verified live). A 404 becomes :class:`EdgarError`
    carrying the URL; it is requested with ``ok_statuses=(404,)`` so that one missing file is an
    answer, not a failure of the host. A file that answers for another accession is refused.
    """
    wanted = _accession(accession)
    url = submission_url(cik, wanted)
    resp = await _get(http, url, ok_statuses=(404,))
    if resp.status == 404:
        raise EdgarError(f"EDGAR has no such submission: HTTP 404 for {url}", url=url, status=404)
    try:
        submission = parse_submission(resp.content)
    except EdgarError as exc:
        raise _at(exc, url) from exc
    if submission.accession != wanted:
        raise EdgarError(
            f"asked for {wanted}, the file is submission {submission.accession} [{url}]", url=url
        )
    return submission


# --- one filer's profile and filing list (data.sec.gov; verified live) -----------------------------------
@dataclass
class Issuer:
    """What EDGAR's submissions API says about one registrant, plus the desk's sector for its SIC.

    ``tickers`` and ``exchanges`` run in parallel, as in the source. ``sic`` and ``sic_description``
    are None for filers without a classification (individuals, many funds). ``fetched_at`` is the UTC
    time the profile was read.
    """

    cik: str
    name: str
    tickers: list[str]
    exchanges: list[str | None]
    sic: str | None
    sic_description: str | None
    sector: str | None
    fetched_at: str


_RECENT_COLUMNS = ("accessionNumber", "form", "filingDate", "acceptanceDateTime", "primaryDocument")


def _text(value: object) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def parse_issuer(payload: dict[str, Any]) -> Issuer:
    """Read the profile part of a submissions document. ``fetched_at`` is set to the current time.

    Verified against live captures: ``cik`` is a 10-digit string, ``sic`` is ``""`` for filers without
    a classification, and ``tickers`` / ``exchanges`` are parallel lists (Berkshire Hathaway:
    ``["BRK-B", "BRK-A"]`` on ``["NYSE", "NYSE"]``, share classes written with a dash).
    Raises :class:`EdgarError` when the document has no usable ``cik``.
    """
    if not isinstance(payload, dict) or payload.get("cik") in (None, ""):
        raise EdgarError("not a submissions document: it has no cik")
    exchanges = payload.get("exchanges") or []
    listed = [
        (ticker.strip().upper(), _text(exchanges[i]) if i < len(exchanges) else None)
        for i, ticker in enumerate(payload.get("tickers") or [])
        if isinstance(ticker, str) and ticker.strip()
    ]
    sic = _text(payload.get("sic"))
    return Issuer(
        cik=cik10(payload["cik"]),
        name=_text(payload.get("name")) or "",
        tickers=[ticker for ticker, _ in listed],
        exchanges=[exchange for _, exchange in listed],
        sic=sic,
        sic_description=_text(payload.get("sicDescription")),
        sector=sector_for_sic(sic),
        fetched_at=iso(utcnow()),
    )


def recent_form4s(payload: dict[str, Any], since: date) -> list[FeedEntry]:
    """Form 4 and 4/A rows of ``filings.recent`` filed on or after ``since``, newest first.

    Verified against live captures: the list of an issuer does include the Form 4s its insiders file,
    and ``acceptanceDateTime`` is real UTC, so it is only reformatted, never shifted. ``xml_name`` is
    the last segment of ``primaryDocument``, whose ``xslF345X0N/`` prefix names the rendered view, not
    the raw file. Rows are sorted here by filing date, then acceptance time. The captured lists were
    already in that order (no exception among 3,184 adjacent rows of five complete lists), but SEC
    does not document it, and acceptance time alone would not do: a filing accepted after the 17:30
    cut-off can carry the next day's filing date (Forms 4 cannot; theirs is the day of acceptance).

    A filer's list mixes two roles. A company that also files as a reporting owner (Berkshire
    Hathaway does) has Form 4s about *other* issuers in its list, so a row here is not proof that the
    payload's entity is the issuer; the submission is. ``ciks`` therefore holds only the entity the
    list belongs to. Raises :class:`EdgarError` when the document does not have the verified shape.
    """
    if not isinstance(payload, dict) or payload.get("cik") in (None, ""):
        raise EdgarError("not a submissions document: it has no cik")
    cik = cik10(payload["cik"])
    recent = (payload.get("filings") or {}).get("recent")
    if not isinstance(recent, dict):
        raise EdgarError(f"the submissions document of CIK {cik} has no filings.recent")
    columns = [recent.get(column) for column in _RECENT_COLUMNS]
    if (
        not all(isinstance(column, list) for column in columns)
        or len({len(column) for column in columns}) != 1
    ):
        raise EdgarError(
            f"filings.recent of CIK {cik} does not carry the parallel columns {', '.join(_RECENT_COLUMNS)}"
        )
    accessions, forms, filed, accepted, documents = columns

    floor = _calendar_day(since)
    name = _text(payload.get("name")) or ""
    entries: list[FeedEntry] = []
    for i, raw_form in enumerate(forms):
        form = str(raw_form).strip().upper()
        if form not in FORMS:
            continue
        filed_on = parse_date(filed[i]) if isinstance(filed[i], str) else None
        if filed_on is None:
            raise EdgarError(f"row {i} of filings.recent of CIK {cik} has no filing date")
        if filed_on < floor:
            continue
        accession = _accession(accessions[i])
        document = documents[i] if isinstance(documents[i], str) else ""
        entries.append(
            FeedEntry(
                accession=accession,
                form=form,
                accepted_at=_utc_stamp(accepted[i]),
                filed_date=filed_on.isoformat(),
                ciks=(cik,),
                names=(name,),
                index_url=index_url(cik, accession),
                xml_name=document.rsplit("/", 1)[-1] or None,
            )
        )
    entries.sort(key=lambda entry: (entry.filed_date or "", entry.accepted_at or ""), reverse=True)
    return entries


async def fetch_issuer(http: Http, store: Store, cik: str | int) -> tuple[Issuer, dict[str, Any]]:
    """Fetch one filer's submissions document: always exactly one request to ``data.sec.gov``.

    Returns the :class:`Issuer` and the raw payload (for :func:`recent_form4s`). The profile is cached
    in the store's key-value table under ``sec:issuer:<10-digit cik>`` and, when the filer has trading
    symbols, written to the entities table, one row per ticker.

    Verified live: an unknown CIK answers 404 (with an XML error body under a JSON content type), which
    becomes :class:`EdgarError`; the host sends no cache validators, so the request is not conditional.
    """
    padded = cik10(cik)
    url = SUBMISSIONS_URL.format(cik=padded)
    resp = await _get(http, url, ok_statuses=(404,))
    if resp.status == 404:
        raise EdgarError(f"EDGAR has no filer with CIK {padded}: HTTP 404 for {url}", url=url, status=404)
    try:
        payload = _json(resp)
        issuer = parse_issuer(payload)
    except EdgarError as exc:
        raise _at(exc, url) from exc
    if issuer.cik != padded:
        raise EdgarError(f"asked for CIK {padded}, the document describes CIK {issuer.cik} [{url}]", url=url)
    store.kv_set(ISSUER_KEY.format(cik=padded), asdict(issuer))
    if issuer.tickers:
        store.put_entities(
            [
                {
                    "ticker": ticker,
                    "cik": issuer.cik,
                    "name": issuer.name or None,
                    "sic": issuer.sic,
                    "sic_description": issuer.sic_description,
                    "sector": issuer.sector,
                    "exchange": exchange,
                }
                for ticker, exchange in zip(issuer.tickers, issuer.exchanges, strict=True)
            ]
        )
    return issuer, payload


def _cached_issuer(store: Store, padded: str, max_age: timedelta) -> Issuer | None:
    raw = store.kv_get(ISSUER_KEY.format(cik=padded))
    if not isinstance(raw, dict):
        return None
    try:
        issuer = Issuer(**raw)
    except TypeError:  # written by a version of this module with other fields
        return None
    fetched = parse_iso(issuer.fetched_at) if isinstance(issuer.fetched_at, str) else None
    if issuer.cik != padded or fetched is None or utcnow() - fetched >= max_age:
        return None
    return issuer


async def issuer_profile(http: Http, store: Store, cik: str | int, *, max_age_days: int = 30) -> Issuer:
    """A filer's profile, from the cache when it is younger than ``max_age_days``, else fetched.

    A registrant's SIC code and name change rarely, which is why a month-old copy is good enough for
    sector matching. Raises what :func:`fetch_issuer` raises when a fetch is needed.
    """
    padded = cik10(cik)
    cached = _cached_issuer(store, padded, timedelta(days=max_age_days))
    if cached is not None:
        return cached
    issuer, _ = await fetch_issuer(http, store, padded)
    return issuer


# --- C. ticker to CIK (www.sec.gov/files/company_tickers.json; published format, not verified) -----------
def _ticker_rows(payload: Any) -> list[dict[str, Any]]:
    """Entity rows from ``{"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}, ...}``.

    A bare list of the same objects is read too. Objects without a ticker or a numeric CIK are
    counted and passed over; a file without a single usable object is an error.
    """
    items = list(payload.values()) if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise EdgarError("the ticker file is neither an object nor a list")
    rows: dict[str, dict[str, Any]] = {}
    unreadable = 0
    for item in items:
        try:
            ticker = item["ticker"].strip().upper()
            cik = cik10(item["cik_str"])
        except (EdgarError, KeyError, TypeError, AttributeError):
            unreadable += 1
            continue
        if not ticker:
            unreadable += 1
            continue
        rows[ticker] = {"ticker": ticker, "cik": cik, "name": _text(item.get("title"))}
    _warn_or_raise("SEC ticker file", len(items), unreadable)
    if not rows:
        raise EdgarError("the ticker file carries no ticker")
    return list(rows.values())


def _not_served(exc: HTTPError | EdgarError) -> bool:
    """True when a request of the ticker file failed in a way that asking again at once would repeat.

    That is no answer at all (status 0), a redirect, which is never followed, and a server error. Each
    can cost a deadline or an error page read for seconds. A cool-down is not counted: the host is not
    asked while it lasts anyway.
    """
    if isinstance(exc, HostBlocked):
        return False
    status = exc.status or 0
    return status == 0 or 300 <= status < 400 or status >= 500


async def load_ticker_map(http: Http, store: Store, *, max_age_hours: float = 24) -> int:
    """Load SEC's ticker-to-CIK file into the entities table, at most once per ``max_age_hours``.

    Returns the number of tickers stored, or 0 when the stored copy is still fresh (no request is
    sent then). The time of the last load is kept under ``sec:tickers:loaded_at`` and is only set
    after a successful load. The file's format is the published one; it was not fetched.

    A symbol that now belongs to another registrant than the one stored has its classification
    blanked (``sic``, ``sic_description``, ``sector`` and ``exchange`` become empty strings, the only
    reset the store's upsert allows), so facts about the previous holder of a reused ticker cannot
    survive; :func:`lookup_ticker` refills them from the new registrant.

    A request that got no answer at all (status 0, a cool-down aside), a redirect or a server error
    is remembered under ``sec:tickers:unanswered_at``: for :data:`TICKERS_RETRY_AFTER` the file is not
    asked for again and :class:`EdgarError` is raised at once instead.
    """
    loaded = store.kv_get(TICKERS_LOADED_KEY)
    loaded_at = parse_iso(loaded) if isinstance(loaded, str) else None
    if loaded_at is not None and utcnow() - loaded_at < timedelta(hours=max_age_hours):
        return 0
    unanswered = store.kv_get(TICKERS_UNANSWERED_KEY)
    unanswered_at = parse_iso(unanswered) if isinstance(unanswered, str) else None
    if unanswered_at is not None and timedelta(0) <= utcnow() - unanswered_at < TICKERS_RETRY_AFTER:
        raise EdgarError(
            f"SEC's ticker file was not served at {unanswered} (no answer, a redirect or a server error); "
            f"it is not asked for again until {iso(unanswered_at + TICKERS_RETRY_AFTER)}",
            url=TICKERS_URL,
        )
    try:
        resp = await _get(http, TICKERS_URL)
    except (HTTPError, EdgarError) as exc:  # _get raises EdgarError for a redirect
        if _not_served(exc):
            store.kv_set(TICKERS_UNANSWERED_KEY, iso(utcnow()))
        raise
    try:
        rows = _ticker_rows(_json(resp))
    except EdgarError as exc:
        raise _at(exc, resp.url) from exc
    for row in rows:
        known = store.get_entity(row["ticker"])
        if known is not None and known.get("cik") and _numeric_cik(str(known["cik"])) != row["cik"]:
            row.update(sic="", sic_description="", sector="", exchange="")
    store.put_entities(rows)
    store.kv_set(TICKERS_LOADED_KEY, iso(utcnow()))
    store.kv_delete(TICKERS_UNANSWERED_KEY)
    return len(rows)


def _spellings(ticker: str) -> list[str]:
    """A ticker as given, then its dash and dot spellings: ``BRK.B`` -> ``["BRK.B", "BRK-B"]``."""
    symbol = str(ticker).strip().upper()
    dashed = re.sub(r"[./\s]+", "-", symbol)
    return list(dict.fromkeys(s for s in (symbol, dashed, dashed.replace("-", ".")) if s))


def _find_entity(store: Store, spellings: list[str]) -> dict[str, Any] | None:
    for symbol in spellings:
        row = store.get_entity(symbol)
        if row is not None:
            return row
    return None


async def lookup_ticker(http: Http, store: Store, ticker: str) -> dict[str, Any] | None:
    """The entities row for a ticker (``ticker``, ``cik``, ``name``, ``sic``, ``sic_description``,
    ``sector``, ``exchange``, ``updated_at``), or None when SEC's ticker file does not know it.

    The ticker file is loaded first whenever the stored copy is older than a day. Share classes are
    found under any of the usual spellings (``BRK.B``, ``BRK-B``, ``BRK/B``, ``BRK B``); SEC's own
    spelling uses a dash. A row without a SIC code is completed through :func:`issuer_profile`, which
    costs one request to ``data.sec.gov`` the first time; a row with a SIC but no sector gets the
    sector computed locally. A row that already has both costs no request.

    When the daily refresh fails (an HTTP error, a refusal, or a file that cannot be read) and the
    store already holds the ticker, the stored row is served and the failure is logged; when the store
    has nothing for it, the failure propagates. An issuer EDGAR has no profile for is returned without
    a classification.
    """
    spellings = _spellings(ticker)
    if not spellings:
        return None
    try:
        await load_ticker_map(http, store)
    except (HTTPError, EdgarError) as exc:
        if _find_entity(store, spellings) is None:
            raise
        log.warning("SEC ticker file could not be refreshed (%s); serving the stored row", type(exc).__name__)
    row = _find_entity(store, spellings)
    if row is None:
        return None

    if row.get("sic"):
        sector = None if row.get("sector") else sector_for_sic(row["sic"])
        if sector is None:
            return row
        store.put_entities([{"ticker": row["ticker"], "sector": sector}])
        return store.get_entity(row["ticker"])
    if not row.get("cik"):
        return row
    try:
        issuer = await issuer_profile(http, store, row["cik"])
    except EdgarError as exc:
        log.warning("no EDGAR profile for the issuer of %s: %s", row["ticker"], exc)
        return row
    if issuer.sic is None:
        return row
    store.put_entities(
        [
            {
                "ticker": row["ticker"],
                "sic": issuer.sic,
                "sic_description": issuer.sic_description,
                "sector": issuer.sector,
            }
        ]
    )
    return store.get_entity(row["ticker"])
