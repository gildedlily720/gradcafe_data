"""Builders for the FORM 4 WATCH tests: SEC documents made from synthetic ownership XML.

Nothing here is a capture. The layouts are the published ones, as ``insiderdesk.sources.edgar``
reads them (``docs/sources/sec.md``): the "latest filings" Atom feed with one entry per filer, the
complete submission text file (SGML header and ``<XML>`` block), the submissions-API document of
``data.sec.gov`` and an EFTS result page. The ownership XML comes from the synthetic fixtures in
``fixtures/sec/form4`` and ``fixtures/sec/bot``.

The facts a test compares against (issuer, owners, form) are read out of the XML with regular
expressions, not with insiderdesk's parser, so the tests do not grade the code with itself. Every
name, CIK and accession number is invented, and no e-mail address appears anywhere.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import httpx
import respx

from helpers import FIXTURES

EASTERN = ZoneInfo("America/New_York")
XML_FOLDERS = (FIXTURES / "sec" / "form4", FIXTURES / "sec" / "bot")

FEED_URL = "https://www.sec.gov/cgi-bin/browse-edgar"
ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data"
EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"

_FILE_PATH = re.compile(r"^/Archives/edgar/data/(\d+)/(\d{18})/(\d{10}-\d{2}-\d{6})\.txt$")
_SUBMISSIONS_PATH = re.compile(r"^/submissions/CIK(\d{10})\.json$")


def ownership_xml(name: str) -> str:
    """The text of a synthetic ownership document, ``fixtures/sec/form4/<name>.xml`` or ``.../bot/``."""
    for folder in XML_FOLDERS:
        path = folder / f"{name}.xml"
        if path.exists():
            return path.read_text(encoding="utf-8")
    raise FileNotFoundError(f"no ownership fixture named {name!r}")


def _values(xml: str, tag: str) -> list[str]:
    return [" ".join(found.split()) for found in re.findall(rf"<{tag}>\s*(.*?)\s*</{tag}>", xml, re.S)]


@dataclass(frozen=True)
class Facts:
    """What an ownership document says about who filed it, read with regular expressions."""

    document_type: str
    issuer_cik: str  # 10 digits
    issuer_name: str
    symbol: str | None  # None for a blank or the placeholder NONE
    owners: tuple[tuple[str, str], ...]  # (10-digit CIK, name) in document order
    period: str  # YYYY-MM-DD


def facts(xml: str) -> Facts:
    owners = re.findall(
        r"<rptOwnerCik>\s*(\d+)\s*</rptOwnerCik>\s*<rptOwnerName>\s*(.*?)\s*</rptOwnerName>", xml, re.S
    )
    symbol = (_values(xml, "issuerTradingSymbol") or [""])[0].upper()
    return Facts(
        document_type=_values(xml, "documentType")[0],
        issuer_cik=_values(xml, "issuerCik")[0].zfill(10),
        issuer_name=_values(xml, "issuerName")[0],
        symbol=symbol if symbol and symbol != "NONE" else None,
        owners=tuple((cik.zfill(10), " ".join(name.split())) for cik, name in owners),
        period=_values(xml, "periodOfReport")[0],
    )


def utc(stamp: str) -> datetime:
    """``2026-12-10T21:05:00Z`` -> aware datetime."""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


@dataclass(frozen=True)
class Listed:
    """One filing as the fake EDGAR serves it: an ownership document, its accession number and the
    moment EDGAR accepted it. The filing date is the Eastern date of acceptance (Forms 3, 4, 5)."""

    accession: str
    xml: str
    accepted: datetime  # aware
    form: str = "4"
    sic: str | None = "3569"

    @property
    def facts(self) -> Facts:
        return facts(self.xml)

    @property
    def filed(self) -> str:
        return self.accepted.astimezone(EASTERN).date().isoformat()

    @property
    def filers(self) -> list[tuple[str, str, str]]:
        """``(cik, name, role)`` in the order the feed lists them: the owners, then the issuer."""
        f = self.facts
        return [(cik, name, "Reporting") for cik, name in f.owners] + [
            (f.issuer_cik, f.issuer_name, "Issuer")
        ]


def listed(
    fixture: str, accession: str, accepted: str, *, form: str | None = None, sic: str | None = "3569"
) -> Listed:
    """A filing made of the ownership fixture ``fixture``; ``form`` defaults to its document type."""
    xml = ownership_xml(fixture)
    return Listed(accession, xml, utc(accepted), form or facts(xml).document_type, sic)


# --- URLs, in the published layout --------------------------------------------------------------------
def folder_url(cik: str, accession: str) -> str:
    return f"{ARCHIVES_URL}/{int(cik)}/{accession.replace('-', '')}"


def index_url(cik: str, accession: str) -> str:
    return f"{folder_url(cik, accession)}/{accession}-index.htm"


def submission_url(cik: str, accession: str) -> str:
    return f"{folder_url(cik, accession)}/{accession}.txt"


# --- documents ----------------------------------------------------------------------------------------
def feed_entries(filing: Listed) -> list[str]:
    """The Atom entries of one filing: one per filer, each with its own link, as the format says."""
    updated = filing.accepted.astimezone(EASTERN).isoformat(timespec="seconds")
    return [
        "<entry>\n"
        f"<title>{escape(filing.form)} - {escape(name)} ({cik}) ({role})</title>\n"
        f'<link rel="alternate" type="text/html" href="{index_url(cik, filing.accession)}"/>\n'
        f'<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; {filing.filed} &lt;b&gt;AccNo:&lt;/b&gt; '
        f"{filing.accession} &lt;b&gt;Size:&lt;/b&gt; 5 KB</summary>\n"
        f"<updated>{updated}</updated>\n"
        f'<category scheme="https://www.sec.gov/" label="form type" term="{escape(filing.form)}"/>\n'
        f"<id>urn:tag:sec.gov,2008:accession-number={filing.accession}</id>\n"
        "</entry>"
        for cik, name, role in filing.filers
    ]


def atom(entries: Iterable[str]) -> str:
    return (
        '<?xml version="1.0" encoding="ISO-8859-1" ?>\n'
        "<!-- SYNTHETIC: built by tests/sec_helpers.py from synthetic ownership XML. -->\n"
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        "<title>Latest Filings</title>\n"
        "<id>https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent</id>\n"
        + "".join(f"{entry}\n" for entry in entries)
        + "</feed>\n"
    )


def submission_text(filing: Listed) -> str:
    """The complete submission text file: header (acceptance stamp on the Eastern clock, owners,
    issuer with its SIC code) and the ownership XML in the document of type 4 or 4/A."""
    f = filing.facts
    stamp = filing.accepted.astimezone(EASTERN).strftime("%Y%m%d%H%M%S")
    day = stamp[:8]
    owners = "".join(
        "REPORTING-OWNER:\n\tOWNER DATA:\n"
        f"\t\tCOMPANY CONFORMED NAME:\t\t\t{name}\n"
        f"\t\tCENTRAL INDEX KEY:\t\t\t{cik}\n"
        for cik, name in f.owners
    )
    sic = (
        f"\t\tSTANDARD INDUSTRIAL CLASSIFICATION:\tSYNTHETIC INDUSTRY [{filing.sic}]\n" if filing.sic else ""
    )
    return (
        f"<SEC-DOCUMENT>{filing.accession}.txt : {day}\n"
        f"<SEC-HEADER>{filing.accession}.hdr.sgml : {day}\n"
        f"<ACCEPTANCE-DATETIME>{stamp}\n"
        f"ACCESSION NUMBER:\t\t{filing.accession}\n"
        f"CONFORMED SUBMISSION TYPE:\t{filing.form}\n"
        "PUBLIC DOCUMENT COUNT:\t\t1\n"
        f"CONFORMED PERIOD OF REPORT:\t{f.period.replace('-', '')}\n"
        f"FILED AS OF DATE:\t\t{day}\n"
        f"{owners}"
        "ISSUER:\n\tCOMPANY DATA:\n"
        f"\t\tCOMPANY CONFORMED NAME:\t\t\t{f.issuer_name}\n"
        f"\t\tCENTRAL INDEX KEY:\t\t\t{f.issuer_cik}\n"
        f"{sic}"
        "</SEC-HEADER>\n"
        "<DOCUMENT>\n"
        f"<TYPE>{filing.form}\n<SEQUENCE>1\n<FILENAME>form4.xml\n<DESCRIPTION>FORM {filing.form}\n<TEXT>\n"
        f"<XML>\n{filing.xml.strip()}\n</XML>\n"
        "</TEXT>\n</DOCUMENT>\n</SEC-DOCUMENT>\n"
    )


def submissions_doc(
    cik: str, name: str, filings: Iterable[Listed], *, tickers: tuple[str, ...] = (), sic: str = "3569"
) -> dict[str, Any]:
    """A submissions-API document (``data.sec.gov/submissions/CIK<cik>.json``) listing ``filings``,
    newest first, with the parallel columns the client reads and real UTC acceptance times."""
    rows = sorted(filings, key=lambda f: f.accepted, reverse=True)
    return {
        "cik": cik,
        "entityType": "operating",
        "sic": sic,
        "sicDescription": "SYNTHETIC INDUSTRY",
        "name": name,
        "tickers": list(tickers),
        "exchanges": ["Nasdaq"] * len(tickers),
        "filings": {
            "recent": {
                "accessionNumber": [f.accession for f in rows],
                "filingDate": [f.filed for f in rows],
                "reportDate": [f.facts.period for f in rows],
                "acceptanceDateTime": [
                    f.accepted.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z") for f in rows
                ],
                "form": [f.form for f in rows],
                "primaryDocument": ["xslF345X05/form4.xml" for _ in rows],
            },
            "files": [],
        },
    }


def efts_page(filings: Iterable[Listed], total: int) -> dict[str, Any]:
    """An EFTS result page: hits carry the owners' CIKs first and the issuer's last, no acceptance time."""
    hits = []
    for filing in filings:
        f = filing.facts
        issuer = (
            f"{f.issuer_name}  ({f.symbol})  (CIK {f.issuer_cik})"
            if f.symbol
            else f"{f.issuer_name}  (CIK {f.issuer_cik})"
        )
        hits.append(
            {
                "_index": "edgar_file",
                "_id": f"{filing.accession}:form4.xml",
                "_score": None,
                "_source": {
                    "ciks": [cik for cik, _ in f.owners] + [f.issuer_cik],
                    "display_names": [f"{name}  (CIK {cik})" for cik, name in f.owners] + [issuer],
                    "form": filing.form,
                    "file_type": filing.form,
                    "root_forms": ["4"],
                    "file_date": filing.filed,
                    "adsh": filing.accession,
                },
            }
        )
    return {
        "took": 1,
        "timed_out": False,
        "hits": {"total": {"value": total, "relation": "eq"}, "hits": hits},
    }


# --- the fake hosts ---------------------------------------------------------------------------------
class FakeSec:
    """``www.sec.gov``, ``data.sec.gov`` and ``efts.sec.gov``, served from memory through respx.

    * ``feed``: the filings the Atom feed lists (served newest first). A page holds ``count`` entries
      from ``start`` on, one entry per filer, so a filing can straddle two pages as on the real feed.
      ``feed_answers[start]`` replaces one page with a canned response (a broken body, a 403).
    * ``files``: the filings whose submission text file can be fetched, by accession, under the
      folder of any of their filers (another folder answers 404). ``file_answers[accession]``
      replaces one with a canned response, or a list of responses served in turn.
    * ``issuers``: submissions-API documents by 10-digit CIK; any other CIK answers 404.
      ``issuer_answers[cik]`` replaces one with a canned response (a 503, a body that echoes the
      User-Agent).
    * ``search``: the filings EFTS lists, in its order; ``search_answers[offset]`` replaces a page.
    * ``router``: the respx router, for a test that needs a host of its own (a redirect target).
    """

    def __init__(self, router: respx.MockRouter):
        self.router = router
        self.feed: list[Listed] = []
        self.feed_answers: dict[int, httpx.Response] = {}
        self.files: dict[str, Listed] = {}
        self.file_answers: dict[str, httpx.Response | list[httpx.Response]] = {}
        self.issuers: dict[str, dict[str, Any]] = {}
        self.issuer_answers: dict[str, httpx.Response] = {}
        self.search: list[Listed] = []
        self.search_answers: dict[int, httpx.Response] = {}
        self.feed_route = router.get(FEED_URL).mock(side_effect=self._feed)
        self.file_route = router.get(url__regex=r"^https://www\.sec\.gov/Archives/").mock(
            side_effect=self._file
        )
        self.issuer_route = router.get(url__regex=r"^https://data\.sec\.gov/").mock(side_effect=self._issuer)
        self.search_route = router.get(EFTS_URL).mock(side_effect=self._search)

    def add(self, *filings: Listed, feed: bool = True) -> None:
        """Make ``filings`` fetchable and, unless ``feed`` is False, listed on the feed."""
        for filing in filings:
            self.files[filing.accession] = filing
            if feed:
                self.feed.append(filing)

    def entries(self) -> list[str]:
        ordered = sorted(self.feed, key=lambda f: f.accepted, reverse=True)
        return [entry for filing in ordered for entry in feed_entries(filing)]

    # what was asked for ----------------------------------------------------------------------------
    def feed_starts(self) -> list[int]:
        return [int(call.request.url.params["start"]) for call in self.feed_route.calls]

    def fetched(self) -> list[str]:
        """Accession numbers of the submission files asked for, in order."""
        return [_FILE_PATH.match(call.request.url.path).group(3) for call in self.file_route.calls]

    def issuers_asked(self) -> list[str]:
        return [_SUBMISSIONS_PATH.match(call.request.url.path).group(1) for call in self.issuer_route.calls]

    # answers ---------------------------------------------------------------------------------------
    def _feed(self, request: httpx.Request) -> httpx.Response:
        start, count = int(request.url.params["start"]), int(request.url.params["count"])
        if start in self.feed_answers:
            return self.feed_answers[start]
        body = atom(self.entries()[start : start + count]).encode("latin-1")
        return httpx.Response(200, content=body, headers={"Content-Type": "application/atom+xml"})

    def _file(self, request: httpx.Request) -> httpx.Response:
        found = _FILE_PATH.match(request.url.path)
        accession = found.group(3) if found else ""
        canned = self.file_answers.get(accession)
        if isinstance(canned, list):
            return canned.pop(0) if len(canned) > 1 else canned[0]
        if canned is not None:
            return canned
        filing = self.files.get(accession)
        if (
            filing is None
            or found is None
            or int(found.group(1)) not in {int(c) for c, _, _ in filing.filers}
        ):
            return httpx.Response(404, text="<html><body>Not Found</body></html>")
        return httpx.Response(200, content=submission_text(filing).encode("utf-8"))

    def _issuer(self, request: httpx.Request) -> httpx.Response:
        found = _SUBMISSIONS_PATH.match(request.url.path)
        if found and found.group(1) in self.issuer_answers:
            return self.issuer_answers[found.group(1)]
        doc = self.issuers.get(found.group(1)) if found else None
        if doc is None:
            return httpx.Response(404, text="<?xml version='1.0'?><Error><Code>NoSuchKey</Code></Error>")
        return httpx.Response(
            200, content=json.dumps(doc).encode(), headers={"Content-Type": "application/json"}
        )

    def _search(self, request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("from", "0"))
        if offset in self.search_answers:
            return self.search_answers[offset]
        page = self.search[offset : offset + 100]
        return httpx.Response(200, json=efts_page(page, len(self.search)))
