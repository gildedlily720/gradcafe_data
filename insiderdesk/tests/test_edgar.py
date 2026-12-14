"""Tests for the EDGAR client (``insiderdesk.sources.edgar``).

The fixtures live in ``tests/fixtures/sec/edgar/`` and their ``MANIFEST.md`` says where each came from:

* real captures of 2026-12-13 for EFTS and for the data.sec.gov submissions API (some trimmed);
* synthetic files, named ``*_synthetic.*``, for the three formats served by www.sec.gov, which could
  not be contacted without a declared contact: the Atom feed, the submission text file, the ticker file.

The section "B. against real files" adds minimal copies, kept inline, of real submission text files from
public GitHub mirrors (``tests/fixtures/sec/real/``, never fetched from sec.gov by this project): cut down
line by line, with their tabs and spacing, to the parts each test is about.

Everything above the last section runs offline; HTTP is mocked with respx. The tests marked ``live``
call the real endpoints and are skipped unless ``SEC_USER_AGENT`` is configured.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import FrozenInstanceError, asdict, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from defusedxml import ElementTree as SafeET
from respx.models import AllMockedAssertionError

from helpers import FIXTURES, no_sleep, run
from insiderdesk.config import Settings
from insiderdesk.http import ConfigurationError, HostBlocked, Http, HTTPError
from insiderdesk.sectors import sector_for_sic
from insiderdesk.sources import edgar
from insiderdesk.sources.edgar import EdgarError, FeedEntry
from insiderdesk.store import Store
from insiderdesk.timeutil import (
    EDGAR_CLOSE_HOUR,
    EDGAR_OPEN_HOUR,
    business_days_between,
    is_business_day,
    iso,
    parse_iso,
    to_eastern,
    utcnow,
)

FX = FIXTURES / "sec" / "edgar"
ROOT = Path(__file__).resolve().parents[1]

FEED = "current_feed_synthetic.atom"
FEED_EMPTY = "current_feed_empty_synthetic.atom"
SUBMISSION = "submission_form4_synthetic.txt"
SUBMISSION_4A = "submission_form4a_two_owners_synthetic.txt"
TICKERS = "company_tickers_synthetic.json"
EFTS_P1 = "efts_form4_2026-12-11_p1.json"
EFTS_P2 = "efts_form4_2026-12-11_p2.json"
EFTS_LAST = "efts_form4_2026-12-11_p8_last.json"
EFTS_SATURDAY = "efts_form4_2026-12-12_saturday_empty.json"
EFTS_CAPPED = "efts_form4_30days_capped_total.json"
EFTS_ERROR = "efts_error_result_window.json"
APPLE = "submissions_CIK0000320193_apple.json"
NVIDIA = "submissions_CIK0001045810_nvidia.json"
BERKSHIRE = "submissions_CIK0001067983_berkshire.json"
FUND = "submissions_CIK0001937073_fund_no_ticker.json"
OWNER = "submissions_CIK0002152188_owner.json"
UNKNOWN_CIK_BODY = "submissions_404_unknown_cik.xml"

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
FEED_URL = "https://www.sec.gov/cgi-bin/browse-edgar"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"
# The synthetic filing every other test module of this project uses (tests/factories.py: FILING_URL).
ACCESSION = "0000999001-26-000010"
SUBMISSION_URL = f"{ARCHIVES}/999001/000099900126000010/{ACCESSION}.txt"
EDGAR_LOGGER = "insiderdesk.sources.edgar"

FEED_ACCESSIONS = [
    "0000999001-26-000012",
    "0000999001-26-000010",
    "0000999002-26-000007",
    "0000999002-26-000003",
    "0000999004-26-000002",
]


@pytest.fixture(autouse=True)
def offline(request: pytest.FixtureRequest) -> Iterator[None]:
    """No offline test of this module can reach the network: a request that no route of the test
    answers is refused by this empty router instead of being sent."""
    if request.node.get_closest_marker("live") is not None:
        yield
        return
    with respx.mock(assert_all_called=False):
        yield


def raw(name: str) -> bytes:
    return (FX / name).read_bytes()


def text(name: str) -> str:
    return raw(name).decode("utf-8")


def doc(name: str) -> Any:
    return json.loads(raw(name))


def swap(body: str, old: str, new: str) -> str:
    """``str.replace`` that fails loudly when the fixture no longer contains the text to vary."""
    assert old in body, f"fixture text not found: {old!r}"
    return body.replace(old, new)


def client(settings: Settings, store: Store | None = None, **options: Any) -> Http:
    return Http(settings, store, sleep=no_sleep, **options)


def submissions_url(cik: str) -> str:
    return f"https://data.sec.gov/submissions/CIK{cik}.json"


def json_body(name: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=raw(name), headers={"Content-Type": "application/json"})


def atom(*entries: str) -> str:
    return (
        '<?xml version="1.0" encoding="ISO-8859-1" ?>\n<feed xmlns="http://www.w3.org/2005/Atom">\n'
        + "\n".join(entries)
        + "\n</feed>\n"
    )


GOOD_ENTRY = """<entry>
<title>4 - Vance Eleanor R (0001700001) (Reporting)</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/1700001/000099900126000010/0000999001-26-000010-index.htm"/>
<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; 2026-12-10 &lt;b&gt;AccNo:&lt;/b&gt; 0000999001-26-000010 &lt;b&gt;Size:&lt;/b&gt; 5 KB</summary>
<updated>2026-12-10T16:05:00-05:00</updated>
<category scheme="https://www.sec.gov/" label="form type" term="4"/>
<id>urn:tag:sec.gov,2008:accession-number=0000999001-26-000010</id>
</entry>"""
NO_ACCESSION_ENTRY = """<entry>
<title>4 - Nameless Filer (0001700009) (Reporting)</title>
<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; 2026-12-10 &lt;b&gt;Size:&lt;/b&gt; 5 KB</summary>
<updated>2026-12-10T16:00:00-05:00</updated>
<category scheme="https://www.sec.gov/" label="form type" term="4"/>
</entry>"""
NO_FORM_ENTRY = """<entry>
<title>Something that is not a filing title</title>
<updated>2026-12-10T15:00:00-05:00</updated>
</entry>"""
OTHER_FORM_ENTRY = """<entry>
<title>3 - Vance Eleanor R (0001700001) (Reporting)</title>
<updated>2026-12-10T15:00:00-05:00</updated>
<category scheme="https://www.sec.gov/" label="form type" term="3"/>
<id>urn:tag:sec.gov,2008:accession-number=0000999001-26-000008</id>
</entry>"""


# --- the public surface the bot imports -----------------------------------------------------------------
def test_public_surface_has_the_agreed_names_and_signatures():
    def shape(function: Any) -> str:
        """Parameter names and defaults, without annotations: ``(http, *, start=0, count=100)``."""
        signature = inspect.signature(function)
        bare = [p.replace(annotation=inspect.Parameter.empty) for p in signature.parameters.values()]
        return str(signature.replace(parameters=bare, return_annotation=inspect.Signature.empty))

    signatures = {
        "cik10": "(value)",
        "accession_nodash": "(accession)",
        "index_url": "(cik, accession)",
        "submission_url": "(cik, accession)",
        "parse_current_feed": "(atom)",
        "current_feed": "(http, *, start=0, count=100)",
        "parse_efts": "(payload)",
        "search_form4": "(http, start, end, *, offset=0)",
        "parse_submission": "(text)",
        "fetch_submission": "(http, cik, accession)",
        "parse_issuer": "(payload)",
        "recent_form4s": "(payload, since)",
        "fetch_issuer": "(http, store, cik)",
        "issuer_profile": "(http, store, cik, *, max_age_days=30)",
        "load_ticker_map": "(http, store, *, max_age_hours=24)",
        "lookup_ticker": "(http, store, ticker)",
        "checked_link": "(link, accession)",
        "redact_contact": "(text, contact='')",
    }
    coroutines = (
        "current_feed search_form4 fetch_submission fetch_issuer issuer_profile load_ticker_map lookup_ticker"
    )
    for name, expected in signatures.items():
        function = getattr(edgar, name)
        assert shape(function) == expected, name
        assert inspect.iscoroutinefunction(function) == (name in coroutines.split()), name
    assert sorted(edgar.__all__) == sorted([*signatures, "EdgarError", "FeedEntry", "Issuer", "Submission"])

    assert issubclass(EdgarError, RuntimeError)
    feed_entry = "accession form accepted_at filed_date ciks names index_url xml_name"
    submission = (
        "accession form_type filed_date accepted_at period "
        "issuer_cik issuer_name issuer_sic owner_ciks xml documents"
    )
    issuer = "cik name tickers exchanges sic sic_description sector fetched_at"
    assert [f.name for f in fields(FeedEntry)] == feed_entry.split()
    assert [f.name for f in fields(edgar.Submission)] == submission.split()
    assert [f.name for f in fields(edgar.Issuer)] == issuer.split()
    entry = FeedEntry(ACCESSION, "4", None, None, (), (), None, None)
    with pytest.raises(FrozenInstanceError):
        entry.form = "4/A"  # type: ignore[misc]
    assert {entry: "hashable"}[FeedEntry(ACCESSION, "4", None, None, (), (), None, None)] == "hashable"


# --- identifiers and URLs -------------------------------------------------------------------------------
@pytest.mark.parametrize("value", ["320193", 320193, " 320193\n", "0000320193", "00320193"])
def test_cik10_pads_to_ten_digits(value: str | int):
    assert edgar.cik10(value) == "0000320193"
    assert edgar.cik10(0) == "0000000000" and edgar.cik10("9999999999") == "9999999999"


NOT_A_CIK: list[Any] = ["", " ", "abc", "32 0193", "320193.0", "-5", "+5", "12345678901", "CIK320193"]
NOT_A_CIK += [
    320193.0,
    -5,
    None,
    True,
    "\N{ARABIC-INDIC DIGIT THREE}\N{ARABIC-INDIC DIGIT TWO}",
    "\N{SUPERSCRIPT TWO}",
]


@pytest.mark.parametrize("value", NOT_A_CIK)
def test_cik10_rejects_what_is_not_a_cik(value: Any):
    with pytest.raises(EdgarError, match="not a CIK"):
        edgar.cik10(value)


def test_accession_nodash_validates_the_shape():
    assert edgar.accession_nodash(ACCESSION) == "000099900126000010"
    assert edgar.accession_nodash(f"  {ACCESSION}\n") == "000099900126000010"
    wrong_shapes = "000099900126000010 0000999001-26-00001 0000999001-26-0000100 x0000999001-26-000010"
    for bad in (
        *wrong_shapes.split(),
        "",
        "0000999001/26/000010",
        "0000999001-2026-000010",
        None,
        99900126000010,
    ):
        with pytest.raises(EdgarError, match="not an accession number"):
            edgar.accession_nodash(bad)  # type: ignore[arg-type]


def test_url_builders_follow_the_archive_layout():
    index = f"{ARCHIVES}/999001/000099900126000010/0000999001-26-000010-index.htm"
    for cik in ("0000999001", "999001", 999001):
        assert edgar.index_url(cik, ACCESSION) == index
        assert edgar.submission_url(cik, ACCESSION) == SUBMISSION_URL
    # any filer's folder: here the reporting owner's
    assert edgar.index_url("0001700001", ACCESSION) == index.replace("/999001/", "/1700001/")
    assert edgar.submission_url(1700001, f" {ACCESSION} ") == SUBMISSION_URL.replace("/999001/", "/1700001/")
    for builder in (edgar.index_url, edgar.submission_url):
        with pytest.raises(EdgarError, match="not a CIK"):
            builder("apple", ACCESSION)
        with pytest.raises(EdgarError, match="not an accession number"):
            builder("320193", "000099900126000010")


# --- A. the latest-filings Atom feed (synthetic fixtures) ------------------------------------------------
def test_feed_entries_of_one_accession_are_merged_in_feed_order():
    entries = edgar.parse_current_feed(raw(FEED))
    assert [e.accession for e in entries] == FEED_ACCESSIONS  # 12 entries, one of them a 424B2: five filings
    assert [e.form for e in entries] == ["4", "4", "4/A", "4", "4"]
    assert all(e.xml_name is None and e.filed_date == "2026-12-10" for e in entries)

    multi = entries[0]  # two reporting owners and the issuer: three feed entries
    assert multi.ciks == ("0001700003", "0001700004", "0000999001")
    assert multi.names == ("Okafor Daniel T", "Okafor Family Trust", "Example Robotics Inc")
    assert multi.accepted_at == "2026-12-10T22:31:45Z"  # 17:31:45-05:00
    assert multi.index_url == f"{ARCHIVES}/1700003/000099900126000012/0000999001-26-000012-index.htm"

    assert entries[1] == FeedEntry(
        accession=ACCESSION,
        form="4",
        accepted_at="2026-12-10T21:05:00Z",
        filed_date="2026-12-10",
        ciks=("0001700001", "0000999001"),
        names=("Vance Eleanor R", "Example Robotics Inc"),
        index_url=f"{ARCHIVES}/1700001/000099900126000010/0000999001-26-000010-index.htm",
        xml_name=None,
    )
    amendment = entries[2]
    assert amendment.form == "4/A" and amendment.accepted_at == "2026-12-10T20:40:12Z"
    assert amendment.names == ("Harbor (Cayman) Partners Ltd", "Harbor GP LLC", "Example Biotech Corp")
    assert amendment.ciks == ("0001700006", "0001700010", "0000999002")
    # newest first, as the feed gives them
    stamps = [e.accepted_at for e in entries]
    assert stamps == sorted(stamps, reverse=True)


def test_feed_falls_back_for_a_missing_id_category_or_link():
    entries = {e.accession: e for e in edgar.parse_current_feed(raw(FEED))}
    # reporting-owner entry without <id> (accession from the link), issuer entry without <category>
    # (form from the title prefix)
    mixed = entries["0000999002-26-000003"]
    assert mixed.form == "4" and mixed.ciks == ("0001700005", "0000999002")
    assert mixed.names == ("Brightwater Holdings LLC", "Example Biotech Corp")
    assert mixed.index_url == f"{ARCHIVES}/1700005/000099900226000003/0000999002-26-000003-index.htm"
    # neither <id> nor <link>: the accession comes from the summary and there is no page to point at
    bare = entries["0000999004-26-000002"]
    assert bare.index_url is None and bare.ciks == ("0001700008",) and bare.names == ("Lindqvist Marta",)
    assert bare.accepted_at == "2026-12-10T11:02:11Z" and bare.filed_date == "2026-12-10"


def test_feed_reads_bytes_in_the_declared_encoding_and_text_alike():
    varied = swap(text(FEED), "Lindqvist Marta", "Muñoz José")
    from_bytes = edgar.parse_current_feed(varied.encode("iso-8859-1"))
    assert from_bytes[-1].names == ("Muñoz José",)
    assert edgar.parse_current_feed(varied) == from_bytes
    assert edgar.parse_current_feed("\n\n" + text(FEED)) == edgar.parse_current_feed(raw(FEED))
    assert edgar.parse_current_feed(b"\r\n" + raw(FEED)) == edgar.parse_current_feed(raw(FEED))


def test_feed_times_carry_their_own_offset_across_daylight_saving():
    summer = swap(GOOD_ENTRY, "2026-12-10T16:05:00-05:00", "2026-10-30T16:05:00-04:00")
    assert edgar.parse_current_feed(atom(summer))[0].accepted_at == "2026-10-30T20:05:00Z"
    assert edgar.parse_current_feed(atom(GOOD_ENTRY))[0].accepted_at == "2026-12-10T21:05:00Z"
    late = swap(GOOD_ENTRY, "2026-12-10T16:05:00-05:00", "2026-12-10T21:59:59-05:00")
    assert edgar.parse_current_feed(atom(late))[0].accepted_at == "2026-12-11T02:59:59Z"
    unreadable = swap(GOOD_ENTRY, "2026-12-10T16:05:00-05:00", "yesterday")
    entry = edgar.parse_current_feed(atom(unreadable))[0]
    assert entry.accepted_at is None and entry.accession == ACCESSION
    undated = swap(GOOD_ENTRY, "&lt;b&gt;Filed:&lt;/b&gt; 2026-12-10 ", "")
    assert edgar.parse_current_feed(atom(undated))[0].filed_date is None


def test_feed_accession_and_cik_can_come_from_a_folder_link():
    entry = """<entry>
<title>4 - Vance Eleanor R</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/1700001/000099900126000010/"/>
<updated>2026-12-10T16:05:00-05:00</updated>
<category scheme="https://www.sec.gov/" label="form type" term="4"/>
</entry>"""
    (parsed,) = edgar.parse_current_feed(atom(entry))
    assert parsed.accession == ACCESSION
    assert parsed.ciks == ("0001700001",) and parsed.names == ("Vance Eleanor R",)
    assert parsed.index_url == "https://www.sec.gov/Archives/edgar/data/1700001/000099900126000010/"
    assert parsed.filed_date is None


def test_feed_matches_elements_without_their_namespace():
    plain = atom(GOOD_ENTRY).replace(' xmlns="http://www.w3.org/2005/Atom"', "")
    prefixed = (
        atom(GOOD_ENTRY)
        .replace("<feed xmlns=", "<a:feed xmlns:a=")
        .replace("</feed>", "</a:feed>")
        .replace("<entry>", "<a:entry>")
        .replace("</entry>", "</a:entry>")
    )
    expected = edgar.parse_current_feed(atom(GOOD_ENTRY))
    assert [e.accession for e in expected] == [ACCESSION]
    assert edgar.parse_current_feed(plain) == expected
    assert edgar.parse_current_feed(prefixed) == expected


def test_an_empty_feed_is_an_empty_list():
    assert edgar.parse_current_feed(raw(FEED_EMPTY)) == []
    assert edgar.parse_current_feed(atom()) == []
    assert edgar.parse_current_feed(atom(OTHER_FORM_ENTRY)) == []  # only forms that are not 4 or 4/A


ATOM_NS = b'xmlns="http://www.w3.org/2005/Atom"'


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"   ",
        b'{"hits": {}}',
        b"<!DOCTYPE html><html><head><title>Request Rate Threshold Exceeded</title></head>"
        b"<body>&nbsp;</body></html>",  # an HTML notice: the entity is not defined in XML
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title></channel></rss>',
        b'<?xml version="1.0"?><!DOCTYPE feed [<!ENTITY a "aaaa">]><feed ' + ATOM_NS + b">&a;</feed>",
        b'<?xml version="1.0" encoding="x-unknown"?><feed ' + ATOM_NS + b"/>",
        b"<feed " + ATOM_NS + b"><entry>",  # cut short
    ],
    ids=["empty", "blank", "json", "html", "rss", "entity-declaration", "unknown-encoding", "truncated"],
)
def test_what_is_not_an_atom_feed_is_an_error(body: bytes):
    with pytest.raises(EdgarError, match="not an Atom feed"):
        edgar.parse_current_feed(body)
    if b"encoding=" not in body:  # text is already decoded, so a declared encoding is not consulted
        with pytest.raises(EdgarError, match="not an Atom feed"):
            edgar.parse_current_feed(body.decode("ascii"))


def test_an_unreadable_feed_entry_is_skipped_and_logged(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.WARNING, logger=EDGAR_LOGGER)
    entries = edgar.parse_current_feed(atom(GOOD_ENTRY, NO_ACCESSION_ENTRY, NO_FORM_ENTRY, OTHER_FORM_ENTRY))
    assert [e.accession for e in entries] == [ACCESSION]
    assert "2 of 4 records could not be read" in caplog.text


def test_a_feed_in_which_nothing_can_be_read_is_an_error():
    with pytest.raises(EdgarError, match="none of its 2 records could be read"):
        edgar.parse_current_feed(atom(NO_ACCESSION_ENTRY, NO_FORM_ENTRY))


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example.org/Archives/edgar/data/1700001/000099900126000010/x-index.htm",
        "http://www.sec.gov/Archives/edgar/data/1700001/000099900126000010/0000999001-26-000010-index.htm",
        "https://www.sec.gov/Archives/edgar/data/1700001/000099900126000099/0000999001-26-000099-index.htm",
        "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
        "javascript:alert(1)",
    ],
)
def test_a_feed_link_outside_the_filing_folder_is_replaced_by_the_built_address(link: str):
    entry = GOOD_ENTRY.replace(
        "https://www.sec.gov/Archives/edgar/data/1700001/000099900126000010/0000999001-26-000010-index.htm",
        link.replace("&", "&amp;"),
    )
    (parsed,) = edgar.parse_current_feed(atom(entry))
    assert parsed.index_url == edgar.index_url("0001700001", ACCESSION)
    assert edgar.checked_link(link, ACCESSION) is None


def test_checked_link_keeps_an_archive_address_of_the_same_filing():
    link = f"{ARCHIVES}/1700001/000099900126000010/0000999001-26-000010-index.htm"
    assert edgar.checked_link(link, ACCESSION) == link
    assert edgar.checked_link(f" {link}\n", ACCESSION) == link
    assert edgar.checked_link(f"{ARCHIVES}/1700001/000099900126000010/../../../x", ACCESSION) is None
    assert edgar.checked_link(None, ACCESSION) is None and edgar.checked_link("", ACCESSION) is None


def test_an_updated_time_without_a_zone_leaves_the_acceptance_time_unknown(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.WARNING, logger=EDGAR_LOGGER)
    naive = GOOD_ENTRY.replace("2026-12-10T16:05:00-05:00", "2026-12-10T16:05:00")
    (entry,) = edgar.parse_current_feed(atom(naive))
    assert entry.accepted_at is None  # an Eastern clock read as UTC would be five hours off
    assert entry.filed_date == "2026-12-10"
    assert "without a zone" in caplog.text
    (zulu,) = edgar.parse_current_feed(
        atom(GOOD_ENTRY.replace("2026-12-10T16:05:00-05:00", "2026-12-10T21:05:00Z"))
    )
    assert zulu.accepted_at == "2026-12-10T21:05:00Z"


def test_digits_other_than_ascii_are_not_read_as_a_cik_or_an_accession(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.WARNING, logger=EDGAR_LOGGER)
    odd_cik = GOOD_ENTRY.replace("Vance Eleanor R (0001700001)", "ODD NAME (\u0661\u0662\u0663)")
    (entry,) = edgar.parse_current_feed(atom(odd_cik))
    assert entry.ciks == ("0001700001",)  # taken from the link instead
    fullwidth = "".join(chr(ord(c) + 0xFEE0) if c.isdigit() else c for c in ACCESSION)  # U+FF10..
    odd_id = GOOD_ENTRY.replace(
        "<id>urn:tag:sec.gov,2008:accession-number=0000999001-26-000010</id>", f"<id>{fullwidth}</id>"
    )
    (entry,) = edgar.parse_current_feed(atom(odd_id))
    assert entry.accession == ACCESSION  # from the link, not from the full-width digits
    # an entry whose filer cannot be read keeps no CIK and no link, and the rest of the page is read
    neither = odd_cik.replace(
        "https://www.sec.gov/Archives/edgar/data/1700001/000099900126000010/0000999001-26-000010-index.htm",
        "https://www.sec.gov/Archives/edgar/data/\u0661\u0662/000099900126000011/0000999001-26-000011-index.htm",
    ).replace("0000999001-26-000010", "0000999001-26-000011")
    entries = edgar.parse_current_feed(atom(GOOD_ENTRY, neither))
    assert [e.accession for e in entries] == [ACCESSION, "0000999001-26-000011"]
    assert entries[1].ciks == () and entries[1].index_url is None


@pytest.mark.parametrize(
    ("text", "contact", "expected"),
    [
        (
            "upstream error for Review Operator reviewer@example.org",
            "Review Operator reviewer@example.org",
            "upstream error for [contact]",
        ),
        (
            "blocked: review operator <Reviewer@example.org>",
            "Review Operator reviewer@example.org",
            "blocked: [contact] <[address]>",
        ),
        (
            "ua=Review%20Operator%20reviewer%40example.org",
            "Review Operator reviewer@example.org",
            "ua=[contact]",
        ),
        ("contact someone@example.org", "", "contact [address]"),
        (
            "HTTP 503 for https://www.sec.gov/x: 'busy'",
            "Review Operator reviewer@example.org",
            "HTTP 503 for https://www.sec.gov/x: 'busy'",
        ),
    ],
)
def test_redact_contact(text: str, contact: str, expected: str):
    assert edgar.redact_contact(text, contact) == expected


def test_an_efts_error_message_that_echoes_an_address_is_redacted():
    with pytest.raises(EdgarError) as caught:
        edgar.parse_efts(
            {"errorType": "x", "errorMessage": "denied for Review Operator reviewer@example.org"}
        )
    assert "@" not in str(caught.value) and "[address]" in str(caught.value)


# --- EFTS (real captures) -------------------------------------------------------------------------------
def test_efts_first_page():
    entries, total = edgar.parse_efts(doc(EFTS_P1))
    assert total == 717 and len(entries) == 31  # the fixture keeps 31 of the 100 hits of the page
    assert entries[0] == FeedEntry(
        accession="0002169554-26-000004",
        form="4",
        accepted_at=None,
        filed_date="2026-12-11",
        ciks=("0002169554", "0001517375"),
        names=("Graupmann Erin Elizabeth", "Sprout Social, Inc."),
        index_url=f"{ARCHIVES}/1517375/000216955426000004/0002169554-26-000004-index.htm",
        xml_name="wk-form4_1797023183.xml",
    )
    assert all(e.accepted_at is None and e.filed_date == "2026-12-11" for e in entries)
    assert all(len(e.ciks) == len(e.names) == 2 for e in entries)
    by_accession = {e.accession: e for e in entries}
    # forms=4 returns amendments too
    amendment = by_accession["0002136935-26-000007"]
    assert amendment.form == "4/A" and amendment.xml_name == "ownership.xml"
    assert amendment.names == ("Shechter Guy", "AMTECH SYSTEMS INC")
    assert [e.form for e in entries].count("4/A") == 1
    # an issuer with two tickers and one without any: both display names are reduced to the name
    assert by_accession["0002060058-26-000008"].names == ("Culloty Maeve C", "Hewlett Packard Enterprise Co")
    fund = by_accession["0001963836-26-000001"]
    assert fund.names == ("Hemley Joshua", "Calamos Aksia Alternative Credit & Income Fund")
    assert fund.ciks == ("0001963836", "0001937073") and fund.xml_name == "primary_doc.xml"


def test_efts_display_names_keep_their_own_parentheses_and_all_nine_filers():
    entries, _ = edgar.parse_efts(doc(EFTS_P2))
    group = next(e for e in entries if e.accession == "0001663577-26-000396")
    assert len(group.ciks) == len(group.names) == 9
    assert group.ciks[-1] == "0001795851" and group.names[-1] == "Stewards, Inc."
    assert "Stewards (International) Ltd" in group.names
    assert group.index_url == f"{ARCHIVES}/1795851/000166357726000396/0001663577-26-000396-index.htm"
    raw_names = next(h for h in doc(EFTS_P2)["hits"]["hits"] if h["_source"]["adsh"] == group.accession)
    assert raw_names["_source"]["display_names"][2] == "Stewards (International) Ltd  (CIK 0002156095)"
    assert [e.form for e in entries].count("4/A") == 2
    assert {e.xml_name for e in entries if e.form == "4/A"} == {
        "wk-form4a_1797031206.xml",
        "wk-form4a_1797025801.xml",
    }


DISPLAY_NAME = re.compile(
    r"^(?P<name>.+?)(?:  \((?P<tickers>[A-Z0-9.\-]+(?:, [A-Z0-9.\-]+)*)\))?  \(CIK (?P<cik>\d{10})\)$"
)


def test_efts_hits_name_every_filer_with_its_cik_and_show_the_ticker_on_the_last_one():
    """What ``docs/sources/sec.md`` says about a hit, on the 74 hits kept of the 217 captured for the day."""
    ticker_on_last = no_ticker = names = 0
    forms: Counter[str] = Counter()
    filers: Counter[int] = Counter()
    for page in (EFTS_P1, EFTS_P2, EFTS_LAST):
        entries = {entry.accession: entry for entry in edgar.parse_efts(doc(page))[0]}
        for hit in doc(page)["hits"]["hits"]:
            source = hit["_source"]
            parsed = [DISPLAY_NAME.match(display_name) for display_name in source["display_names"]]
            assert all(parsed), source["display_names"]
            assert [found["cik"] for found in parsed] == source["ciks"]
            assert entries[source["adsh"]].names == tuple(found["name"] for found in parsed)
            with_ticker = [i for i, found in enumerate(parsed) if found["tickers"]]
            assert with_ticker in ([], [len(parsed) - 1])  # never on a reporting owner
            ticker_on_last += bool(with_ticker)
            no_ticker += not with_ticker
            names += len(parsed)
            forms[source["form"]] += 1
            filers[len(source["ciks"])] += 1
            assert not [key for key in source if "accept" in key.lower() or "time" in key.lower()]
    assert (names, ticker_on_last, no_ticker) == (155, 72, 2)
    assert forms == {"4": 71, "4/A": 3} and filers == {2: 73, 9: 1}


def test_efts_names_that_do_not_fit_the_layout_are_kept_whole():
    payload = doc(EFTS_SATURDAY)
    hit = json.loads(json.dumps(doc(EFTS_P1)["hits"]["hits"][0]))
    hit["_source"]["display_names"] = [
        "XYZ Holdings (UK)  (CIK 0002169554)",
        "Odd layout without a CIK group",
    ]
    payload["hits"]["hits"] = [hit]
    payload["hits"]["total"]["value"] = 1
    ((entry,), total) = edgar.parse_efts(payload)
    assert total == 1 and entry.names == ("XYZ Holdings (UK)", "Odd layout without a CIK group")


def test_efts_pages_do_not_overlap_and_follow_the_hit_id_downwards():
    pages = [edgar.parse_efts(doc(name))[0] for name in (EFTS_P1, EFTS_P2, EFTS_LAST)]
    accessions = [[e.accession for e in page] for page in pages]
    for page in accessions:
        assert page == sorted(page, reverse=True) and len(set(page)) == len(page)
    assert min(accessions[0]) > max(accessions[1]) and min(accessions[1]) > max(accessions[2])
    # the sort key is the hit id (accession:file), so the order is not chronological within the day
    for name in (EFTS_P1, EFTS_P2, EFTS_LAST):
        ids = [hit["_id"] for hit in doc(name)["hits"]["hits"]]
        assert ids == sorted(ids, reverse=True)
        assert all(
            hit["_id"] == f"{hit['_source']['adsh']}:{hit['_id'].split(':')[1]}"
            for hit in doc(name)["hits"]["hits"]
        )
        assert doc(name)["query"]["sort"] == [{"file_date": {"order": "desc"}}, {"_id": {"order": "desc"}}]


def test_efts_last_page_and_a_day_without_filings():
    entries, total = edgar.parse_efts(doc(EFTS_LAST))  # requested with from=700
    assert (len(entries), total) == (17, 717) and doc(EFTS_LAST)["query"]["from"] == 700
    assert entries[0].names == ("Johnston Hugh F", "MICROSOFT CORP")
    assert edgar.parse_efts(doc(EFTS_SATURDAY)) == ([], 0)


def test_efts_capped_total_is_replaced_by_the_exact_form_count():
    payload = doc(EFTS_CAPPED)
    assert payload["hits"]["total"] == {"value": 10000, "relation": "gte"}
    entries, total = edgar.parse_efts(payload)
    assert total == 13831 and len(entries) == 5
    del payload["aggregations"]["form_filter"]
    assert edgar.parse_efts(payload)[1] == 10000
    # when the total is exact the aggregation agrees with it and is not needed
    exact = doc(EFTS_P1)
    assert exact["aggregations"]["form_filter"]["buckets"] == [{"key": "4", "doc_count": 717}]
    del exact["aggregations"]
    assert edgar.parse_efts(exact)[1] == 717


def test_efts_error_body_and_other_shapes_are_errors():
    with pytest.raises(EdgarError, match="Result window is too large"):
        edgar.parse_efts(doc(EFTS_ERROR))
    no_total, no_list = {"hits": {"hits": []}}, {"hits": {"total": {"value": 0}}}
    odd_total, odd_list = {"hits": {"hits": [], "total": 3}}, {"hits": {"hits": {}, "total": {"value": 0}}}
    for payload in ([], {}, "x", None, {"hits": []}, no_total, no_list, odd_total, odd_list):
        with pytest.raises(EdgarError, match="EFTS did not return search results: no hits object"):
            edgar.parse_efts(payload)  # type: ignore[arg-type]


def test_efts_unreadable_hits(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.WARNING, logger=EDGAR_LOGGER)
    payload = doc(EFTS_P1)
    hits = payload["hits"]["hits"]
    hits[0]["_source"]["adsh"], hits[0]["_id"] = "not-an-accession", "x:y.xml"
    hits[1]["_source"]["ciks"] = ["not a cik"]
    del hits[2]["_source"]
    hits[3]["_source"]["form"] = hits[3]["_source"]["file_type"] = "3"  # another form: dropped, not an error
    entries, total = edgar.parse_efts(payload)
    assert total == 717 and len(entries) == 31 - 4
    assert "3 of 31 records could not be read" in caplog.text

    for hit in hits:
        hit["_source"] = {"form": "4"}
        hit["_id"] = ""
    with pytest.raises(EdgarError, match="none of its 31 records could be read"):
        edgar.parse_efts(payload)


def test_efts_reads_the_accession_and_form_from_their_fallback_fields():
    payload = doc(EFTS_P1)
    hit = payload["hits"]["hits"][0]
    del hit["_source"]["adsh"]
    del hit["_source"]["form"]
    hit["_source"]["file_type"] = "4/a"
    hit["_source"]["file_date"] = "not a date"
    entries, _ = edgar.parse_efts(payload)
    first = entries[0]
    assert (first.accession, first.form, first.filed_date) == ("0002169554-26-000004", "4/A", None)
    assert first.xml_name == "wk-form4_1797023183.xml"


# --- data.sec.gov submissions (real captures) -----------------------------------------------------------
def test_an_efts_hit_is_in_the_filing_list_of_its_issuer_and_of_its_owner():
    hit = next(e for e in edgar.parse_efts(doc(EFTS_P1))[0] if e.accession == "0002152188-26-000012")
    assert hit.ciks == ("0002152188", "0001045810") and hit.names == ("Parker Nicholas P.", "NVIDIA CORP")
    in_issuer_list = {e.accession: e for e in edgar.recent_form4s(doc(NVIDIA), date(2026, 12, 11))}
    in_owner_list = {e.accession: e for e in edgar.recent_form4s(doc(OWNER), date(2026, 12, 11))}
    for listed, cik, name in (
        (in_issuer_list[hit.accession], "0001045810", "NVIDIA CORP"),
        (in_owner_list[hit.accession], "0002152188", "Parker Nicholas P."),
    ):
        assert (listed.form, listed.filed_date, listed.xml_name) == (hit.form, hit.filed_date, hit.xml_name)
        assert listed.accepted_at == "2026-12-11T22:03:48Z"  # 17:03:48 in Washington, same day
        assert listed.ciks == (cik,) and listed.names == (name,)
        assert listed.index_url == edgar.index_url(cik, hit.accession)
    # the second NVIDIA hit of that day, found on the second EFTS page, is in the issuer's list as well
    other = next(e for e in edgar.parse_efts(doc(EFTS_P2))[0] if e.accession == "0001696841-26-000020")
    assert in_issuer_list[other.accession].xml_name == other.xml_name == "wk-form4_1797026527.xml"
    # and so is the filing about an issuer without a ticker
    fund_hit = next(e for e in edgar.parse_efts(doc(EFTS_P1))[0] if e.accession == "0001963836-26-000001")
    fund_row = edgar.recent_form4s(doc(FUND), date(2026, 12, 11))[0]
    assert (fund_row.accession, fund_row.xml_name) == (fund_hit.accession, "primary_doc.xml")


def test_parse_issuer_profiles(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(edgar, "utcnow", lambda: datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc))
    apple = edgar.parse_issuer(doc(APPLE))
    assert asdict(apple) == {
        "cik": "0000320193",
        "name": "Apple Inc.",
        "tickers": ["AAPL"],
        "exchanges": ["Nasdaq"],
        "sic": "3571",
        "sic_description": "Electronic Computers",
        "sector": "technology",
        "fetched_at": "2026-12-13T12:00:00Z",
    }
    nvidia = edgar.parse_issuer(doc(NVIDIA))
    assert (nvidia.name, nvidia.tickers, nvidia.sic, nvidia.sector) == (
        "NVIDIA CORP",
        ["NVDA"],
        "3674",
        "technology",
    )
    berkshire = edgar.parse_issuer(doc(BERKSHIRE))
    assert berkshire.tickers == ["BRK-B", "BRK-A"] and berkshire.exchanges == ["NYSE", "NYSE"]
    assert (berkshire.sic, berkshire.sic_description, berkshire.sector) == (
        "6331",
        "Fire, Marine & Casualty Insurance",
        "financials",
    )
    fund = edgar.parse_issuer(doc(FUND))
    assert fund.name == "Calamos Aksia Alternative Credit & Income Fund"
    assert (fund.tickers, fund.exchanges, fund.sic, fund.sic_description, fund.sector) == (
        [],
        [],
        None,
        None,
        None,
    )
    owner = edgar.parse_issuer(doc(OWNER))
    assert (owner.cik, owner.name, owner.tickers, owner.sic) == ("0002152188", "Parker Nicholas P.", [], None)


def test_parse_issuer_tolerates_small_variations_and_rejects_other_documents():
    payload = doc(BERKSHIRE)
    payload["cik"] = 1067983  # older documentation shows a bare number
    payload["tickers"] = ["brk-b", "", None, "BRK-A"]
    payload["exchanges"] = ["NYSE", "x", "y"]
    issuer = edgar.parse_issuer(payload)
    assert issuer.cik == "0001067983"
    assert issuer.tickers == ["BRK-B", "BRK-A"] and issuer.exchanges == ["NYSE", None]
    for other in ({}, [], None, {"cik": ""}, {"name": "x"}):
        with pytest.raises(EdgarError, match="not a submissions document"):
            edgar.parse_issuer(other)  # type: ignore[arg-type]
    with pytest.raises(EdgarError, match="not a CIK"):
        edgar.parse_issuer({"cik": "abc"})


def test_recent_form4s_filters_by_filing_date_and_form():
    payload = doc(NVIDIA)
    two_days = edgar.recent_form4s(payload, date(2026, 12, 10))
    assert [(e.accession, e.accepted_at) for e in two_days] == [
        ("0001243821-26-000011", "2026-12-11T22:05:44Z"),
        ("0001588670-26-000018", "2026-12-11T22:04:47Z"),
        ("0002152188-26-000012", "2026-12-11T22:03:48Z"),
        ("0001283854-26-000014", "2026-12-11T22:02:49Z"),
        ("0001696841-26-000020", "2026-12-11T22:02:10Z"),
        ("0001243821-26-000009", "2026-12-10T22:12:07Z"),
        ("0001696841-26-000018", "2026-12-10T22:11:21Z"),
        ("0001283854-26-000012", "2026-12-10T22:10:39Z"),
        ("0002152188-26-000009", "2026-12-10T22:09:37Z"),
        ("0001588670-26-000016", "2026-12-10T22:08:39Z"),
    ]
    first = two_days[0]
    assert first == FeedEntry(
        accession="0001243821-26-000011",
        form="4",
        accepted_at="2026-12-11T22:05:44Z",
        filed_date="2026-12-11",
        ciks=("0001045810",),
        names=("NVIDIA CORP",),
        index_url=f"{ARCHIVES}/1045810/000124382126000011/0001243821-26-000011-index.htm",
        xml_name="wk-form4_1797026742.xml",  # primaryDocument is "xslF345X06/wk-form4_1797026742.xml"
    )
    since_october = edgar.recent_form4s(payload, date(2026, 10, 13))
    assert len(since_october) == 15
    assert [(e.accession, e.xml_name) for e in since_october if e.form == "4/A"] == [
        ("0002152188-26-000007", "wk-form4a_1791925767.xml")
    ]
    # the floor is inclusive
    assert since_october[-1].form == "4/A" and since_october[-1].filed_date == "2026-10-13"
    assert len(edgar.recent_form4s(payload, date(2026, 10, 14))) == 14
    # 25 x "4" and 1 x "4/A" in the 40 rows kept
    assert len(edgar.recent_form4s(payload, date(2000, 1, 1))) == 26
    assert edgar.recent_form4s(payload, date(2026, 12, 12)) == []
    # a datetime means its date
    assert edgar.recent_form4s(payload, datetime(2026, 12, 10, 23, 59)) == two_days
    forms = set(payload["filings"]["recent"]["form"])
    assert {"3", "144", "8-K"} <= forms  # other forms are in the list and are left out


def test_recent_form4s_sorts_newest_first_whatever_the_source_order():
    payload = doc(BERKSHIRE)
    expected = edgar.recent_form4s(payload, date(2000, 1, 1))
    keys = [(e.filed_date, e.accepted_at) for e in expected]
    assert keys == sorted(keys, reverse=True) and len(expected) == 18
    recent = payload["filings"]["recent"]
    for column in recent:
        recent[column] = recent[column][::-1]
    assert edgar.recent_form4s(payload, date(2000, 1, 1)) == expected


def test_acceptance_time_is_utc_so_an_evening_filing_keeps_its_filing_date():
    rows = {e.accession: e for e in edgar.recent_form4s(doc(BERKSHIRE), date(2000, 1, 1))}
    evening = rows["0001193125-26-465872"]
    # acceptanceDateTime "2026-11-18T00:18:44.000Z" is 19:18:44 on 17 November in Washington
    assert (evening.filed_date, evening.accepted_at) == ("2026-11-17", "2026-11-18T00:18:44Z")
    assert (
        to_eastern(parse_iso(evening.accepted_at)).strftime("%Y-%m-%d %H:%M:%S %Z")
        == "2026-11-17 19:18:44 EST"
    )
    crossing = sorted(e.accession for e in rows.values() if e.accepted_at[:10] != e.filed_date)
    assert crossing == [
        "0001193125-26-397059",
        "0001193125-26-403089",
        "0001193125-26-414744",
        "0001193125-26-445930",
        "0001193125-26-465872",
    ]
    # the instant is never shifted: the stored stamp is the source stamp without its milliseconds
    for name in (APPLE, NVIDIA, BERKSHIRE, FUND, OWNER):
        payload = doc(name)
        recent = payload["filings"]["recent"]
        source = dict(zip(recent["accessionNumber"], recent["acceptanceDateTime"], strict=True))
        for entry in edgar.recent_form4s(payload, date(2000, 1, 1)):
            assert source[entry.accession] == entry.accepted_at.replace("Z", ".000Z")
            local = to_eastern(parse_iso(entry.accepted_at))
            assert local.date().isoformat() == entry.filed_date
            assert EDGAR_OPEN_HOUR <= local.hour < EDGAR_CLOSE_HOUR and is_business_day(local.date())
    # the same wall-clock habit on both sides of the end of daylight saving (1 November 2026)
    apple = {e.filed_date: e.accepted_at for e in edgar.recent_form4s(doc(APPLE), date(2026, 10, 29))}
    assert apple["2026-10-29"] == "2026-10-29T22:30:14Z" and apple["2026-11-05"] == "2026-11-05T23:30:13Z"
    assert to_eastern(parse_iso(apple["2026-10-29"])).strftime("%H:%M %Z") == "18:30 EDT"
    assert to_eastern(parse_iso(apple["2026-11-05"])).strftime("%H:%M %Z") == "18:30 EST"


SECTION_16_FORMS = {"3", "3/A", "4", "4/A", "5", "5/A"}
# cik: (rows, outside 06:00-22:00 when the digits are read as Washington time, the same when read as UTC,
#       weekend days when read as Washington time, the same when read as UTC, Section 16 rows)
CLOCK_EVIDENCE = {
    "0000320193": (1002, 665, 2, 0, 0, 607),
    "0001045810": (1002, 331, 1, 63, 0, 573),
    "0001067983": (1018, 294, 0, 33, 0, 326),
    "0001937073": (162, 20, 1, 2, 0, 51),
    "0002152188": (5, 2, 0, 0, 0, 5),
}


def test_the_acceptance_clock_evidence_quoted_in_the_docs():
    """Recomputes, from all 3,189 rows of the five complete captures, the numbers ``docs/sources/sec.md``
    gives for "acceptanceDateTime is real UTC", for EDGAR's hours and for the filing-date rule."""
    evidence = doc("acceptance_times.json")
    assert evidence["rows"] == 3189 and [e["cik"] for e in evidence["entities"]] == list(CLOCK_EVIDENCE)
    later_day = later_day_after_cutoff = section16_after_cutoff = next_business_day = 0
    dated_much_later: list[tuple[str, int]] = []
    dated_earlier: Counter[str] = Counter()
    outside_hours: list[tuple[str, str]] = []
    form4_hours: Counter[int] = Counter()
    filed_dates: list[str] = []
    for entity in evidence["entities"]:
        printed_outside = utc_outside = printed_weekend = utc_weekend = section16 = 0
        columns = zip(entity["form"], entity["filingDate"], entity["acceptanceDateTime"], strict=True)
        for form, filed, stamp in columns:
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.000Z", stamp)
            # the digits, as if they were a Washington wall clock
            printed = datetime.fromisoformat(stamp[:19])
            # the stamp taken at its word: UTC
            local = to_eastern(parse_iso(stamp))
            after_cutoff = (local.hour, local.minute) >= (17, 30)
            filed_dates.append(filed)
            printed_outside += not EDGAR_OPEN_HOUR <= printed.hour < EDGAR_CLOSE_HOUR
            printed_weekend += printed.weekday() >= 5
            utc_weekend += local.weekday() >= 5
            if not EDGAR_OPEN_HOUR <= local.hour < EDGAR_CLOSE_HOUR:
                utc_outside += 1
                outside_hours.append((form, local.strftime("%Y-%m-%d %H:%M")))
            if form in SECTION_16_FORMS:
                section16 += 1
                section16_after_cutoff += after_cutoff
                assert local.date().isoformat() == filed  # true for every one of the 1,562 rows
            elif date.fromisoformat(filed) > local.date():
                later_day += 1
                later_day_after_cutoff += after_cutoff
                if business_days_between(local.date(), date.fromisoformat(filed)) == 1:
                    next_business_day += 1
                else:
                    dated_much_later.append((form, (date.fromisoformat(filed) - local.date()).days))
            elif date.fromisoformat(filed) < local.date():
                dated_earlier[form] += 1
            if form in edgar.FORMS:
                form4_hours[local.hour] += 1
        counted = (entity["rows"], printed_outside, utc_outside, printed_weekend, utc_weekend, section16)
        assert counted == CLOCK_EVIDENCE[entity["cik"]], entity["name"]
    totals = [sum(row[i] for row in CLOCK_EVIDENCE.values()) for i in range(6)]
    assert totals == [3189, 1312, 4, 98, 0, 1562]
    assert (min(filed_dates), max(filed_dates)) == ("2015-10-19", "2026-12-11")
    assert round(100 * 1312 / 3189) == 41
    # the four acceptances outside 06:00-22:00 Eastern: two Form 4s minutes after closing time, and
    # two notices of effectiveness, which SEC issues itself
    assert sorted(outside_hours) == [
        ("4", "2022-10-04 22:02"),
        ("4", "2022-10-04 22:05"),
        ("EFFECT", "2023-05-17 00:15"),
        ("EFFECT", "2023-06-01 00:15"),
    ]
    # Forms 3, 4 and 5 keep their day up to 22:00; the other forms that are dated a later day were
    # all accepted after the 17:30 cut-off, Washington time, and all but one are dated the next
    # business day. The exception, a notice of application, is a document SEC issues itself, and so
    # are the only rows dated before their acceptance: no-action letters and notices of effectiveness
    assert section16_after_cutoff == 1113
    assert (later_day, later_day_after_cutoff, next_business_day) == (112, 112, 111)
    assert dated_much_later == [("APP NTC", 24)]
    assert dated_earlier == {"NO ACT": 7, "EFFECT": 2}
    # when Form 4s arrive: before 16:00, from 16:00 to 22:00, just after 22:00
    before_close = sum(count for hour, count in form4_hours.items() if hour < 16)
    evening = sum(count for hour, count in form4_hours.items() if 16 <= hour < 22)
    assert (sum(form4_hours.values()), before_close, evening, form4_hours[22]) == (1480, 67, 1411, 2)


def test_filing_lists_come_newest_first_by_filing_date_then_acceptance_time():
    """What ``docs/sources/sec.md`` (section 2.2) says about the order of ``filings.recent``, recomputed
    from the 3,189 rows of the five complete captures, kept in their original order."""

    def dated_another_day(row: tuple[str, str, str]) -> bool:
        """A ``(form, filing date, acceptance)`` row whose filing date is not its day of acceptance."""
        _, filed, stamp = row
        return to_eastern(parse_iso(stamp)).date().isoformat() != filed

    pairs = same_day = out_of_key_order = 0
    # for each pair out of acceptance order alone: the forms in it that are dated another day
    clock_exceptions: list[list[str]] = []
    for entity in doc("acceptance_times.json")["entities"]:
        rows = list(zip(entity["form"], entity["filingDate"], entity["acceptanceDateTime"], strict=True))
        for newer, older in zip(rows, rows[1:], strict=False):  # adjacent rows
            pairs += 1
            same_day += newer[1] == older[1]
            out_of_key_order += newer[1:] < older[1:]  # (filing date, acceptance time)
            if newer[2] < older[2]:  # acceptance time alone
                clock_exceptions.append([row[0] for row in (newer, older) if dated_another_day(row)])
    # never out of (filing date, acceptance time) order; ten times out of acceptance order alone
    assert (pairs, same_day, out_of_key_order, len(clock_exceptions)) == (3184, 1403, 0, 10)
    # each time because a row's filing date is not its day of acceptance: forms accepted after the
    # 17:30 cut-off and dated the next business day, and letters and notices SEC issued itself
    assert all(clock_exceptions)
    shifted = Counter(form for pair in clock_exceptions for form in pair)
    assert shifted == {"NO ACT": 4, "11-K": 3, "8-K": 2, "10-Q": 1, "APP NTC": 1, "POS EX": 1}


def test_a_filing_list_mixes_issuer_and_owner_roles():
    def rows_of(name: str) -> list[tuple[str, str, str]]:
        """``(form, act, fileNumber)`` of every row kept in a submissions fixture."""
        columns = doc(name)["filings"]["recent"]
        return list(zip(columns["form"], columns["act"], columns["fileNumber"], strict=True))

    def own_number(name: str) -> set[str]:
        """The file number on the filer's own periodic reports."""
        return {number for form, _, number in rows_of(name) if form in ("10-K", "10-Q", "8-K")}

    def form4_stamps(name: str) -> Counter[tuple[str, str]]:
        return Counter((act, number) for form, act, number in rows_of(name) if form in edgar.FORMS)

    # a person is only ever the reporting owner: every row carries the issuer's registration, NVIDIA's
    assert own_number(NVIDIA) == {"000-23985"}
    assert form4_stamps(OWNER) == {("34", "000-23985"): 4}
    # in an issuer's own list the same columns are empty
    assert form4_stamps(APPLE) == {("", ""): 26} and form4_stamps(NVIDIA) == {("", ""): 26}
    assert form4_stamps(FUND) == {("", ""): 8}
    # Berkshire also reports its holdings in other issuers: those Form 4s sit in the same list, under
    # file numbers that are not its own
    assert own_number(BERKSHIRE) == {"001-14905"}
    assert form4_stamps(BERKSHIRE) == {
        ("", ""): 11,
        ("34", "001-11749"): 4,
        ("34", "001-14106"): 2,
        ("34", "001-34295"): 1,
    }
    flags = ("insiderTransactionForOwnerExists", "insiderTransactionForIssuerExists")
    owner_and_issuer = {name: tuple(doc(name)[flag] for flag in flags) for name in (OWNER, APPLE, BERKSHIRE)}
    assert owner_and_issuer == {OWNER: (1, 0), APPLE: (0, 1), BERKSHIRE: (1, 1)}

    # the client attaches no role: a row names the entity whose list it is, and nothing else
    payload = doc(BERKSHIRE)
    recent = payload["filings"]["recent"]
    act = dict(zip(recent["accessionNumber"], recent["act"], strict=True))
    rows = edgar.recent_form4s(payload, date(2000, 1, 1))
    as_owner = [e.accession for e in rows if act[e.accession] == "34"]
    assert (len(rows), len(as_owner)) == (18, 7) and "0001193125-26-445930" in as_owner
    assert all(e.ciks == ("0001067983",) and e.names == ("BERKSHIRE HATHAWAY INC",) for e in rows)


def test_recent_form4s_refuses_a_document_of_another_shape():
    with pytest.raises(EdgarError, match="not a submissions document"):
        edgar.recent_form4s({}, date(2026, 1, 1))
    with pytest.raises(EdgarError, match="has no filings.recent"):
        edgar.recent_form4s({"cik": "320193"}, date(2026, 1, 1))
    with pytest.raises(EdgarError, match="has no filings.recent"):
        edgar.recent_form4s({"cik": "320193", "filings": {"files": []}}, date(2026, 1, 1))

    payload = doc(APPLE)
    del payload["filings"]["recent"]["acceptanceDateTime"]
    with pytest.raises(EdgarError, match="does not carry the parallel columns"):
        edgar.recent_form4s(payload, date(2026, 1, 1))
    payload = doc(APPLE)
    payload["filings"]["recent"]["form"].pop()
    with pytest.raises(EdgarError, match="does not carry the parallel columns"):
        edgar.recent_form4s(payload, date(2026, 1, 1))
    payload = doc(APPLE)
    payload["filings"]["recent"]["accessionNumber"][0] = "000114036126047716"
    with pytest.raises(EdgarError, match="not an accession number"):
        edgar.recent_form4s(payload, date(2026, 1, 1))
    payload = doc(APPLE)
    payload["filings"]["recent"]["filingDate"][0] = ""
    with pytest.raises(EdgarError, match="row 0 .* has no filing date"):
        edgar.recent_form4s(payload, date(2026, 1, 1))
    # an unreadable time or document name does not hide the filing
    payload = doc(APPLE)
    payload["filings"]["recent"]["acceptanceDateTime"][0] = "soon"
    payload["filings"]["recent"]["primaryDocument"][0] = ""
    newest = edgar.recent_form4s(payload, date(2026, 12, 10))[0]
    assert (newest.accession, newest.accepted_at, newest.xml_name) == ("0001140361-26-047716", None, None)


# --- B. the complete submission text file (synthetic fixtures) ------------------------------------------
def test_parse_submission_in_the_published_layout():
    submission = edgar.parse_submission(raw(SUBMISSION))
    assert submission.accession == ACCESSION
    assert submission.form_type == "4"
    assert submission.filed_date == "2026-12-10" and submission.period == "2026-12-09"
    assert submission.accepted_at == "2026-12-10T21:05:00Z"  # 16:05:00 in Washington, winter
    assert submission.issuer_cik == "0000999001" and submission.issuer_name == "Example Robotics Inc"
    assert submission.issuer_sic == "3569" and sector_for_sic(submission.issuer_sic) == "industrials"
    assert submission.owner_ciks == ["0001700001"]
    assert submission.documents == [{"type": "4", "filename": "wk-form4_1765400700.xml"}]
    assert submission.xml.startswith('<?xml version="1.0"?>\n<ownershipDocument>')
    assert submission.xml.endswith("</ownershipDocument>")
    assert "<XML>" not in submission.xml and "<TEXT>" not in submission.xml

    # the wrapped document is a well-formed ownership document that says the same as the header
    root = SafeET.fromstring(submission.xml)
    assert root.tag == "ownershipDocument"
    assert root.findtext("schemaVersion") == "X0609" and root.findtext("documentType") == submission.form_type
    assert root.findtext("periodOfReport") == submission.period
    assert root.findtext("issuer/issuerCik") == submission.issuer_cik
    assert root.findtext("issuer/issuerName") == submission.issuer_name
    assert root.findtext("issuer/issuerTradingSymbol") == "ACME"
    assert [o.findtext("reportingOwnerId/rptOwnerCik") for o in root.findall("reportingOwner")] == [
        "0001700001"
    ]
    transaction = root.find("nonDerivativeTable/nonDerivativeTransaction")
    assert transaction is not None
    assert transaction.findtext("transactionCoding/transactionCode") == "P"
    assert transaction.findtext("transactionAmounts/transactionShares/value") == "10000"
    assert transaction.findtext("transactionAmounts/transactionPricePerShare/value") == "100"
    assert transaction.findtext("transactionAmounts/transactionAcquiredDisposedCode/value") == "A"
    assert transaction.findtext("ownershipNature/directOrIndirectOwnership/value") == "D"


def test_parse_submission_with_blocks_in_another_order_two_owners_and_an_exhibit():
    submission = edgar.parse_submission(raw(SUBMISSION_4A))
    assert (submission.accession, submission.form_type) == ("0000999002-26-000007", "4/A")
    assert (submission.filed_date, submission.period) == ("2026-12-10", "2026-12-01")
    assert submission.accepted_at == "2026-12-10T20:40:12Z"
    # the issuer block comes first here, and its former name is not its name
    assert (submission.issuer_cik, submission.issuer_name, submission.issuer_sic) == (
        "0000999002",
        "Example Biotech Corp",
        "2834",
    )
    assert sector_for_sic(submission.issuer_sic) == "healthcare"
    # one owner block written "REPORTING-OWNER:" with tabs, one "REPORTING OWNER:" with spaces
    assert submission.owner_ciks == ["0001700006", "0001700010"]
    assert submission.documents == [
        {"type": "4/A", "filename": "wk-form4a_1765399212.xml"},
        {"type": "EX-24", "filename": "ex24_poa.txt"},
    ]
    assert "POWER OF ATTORNEY" not in submission.xml and submission.xml.endswith("</ownershipDocument>")
    root = SafeET.fromstring(submission.xml)
    assert root.findtext("documentType") == "4/A"
    assert root.findtext("dateOfOriginalSubmission") == "2026-12-03"
    owners = [o.findtext("reportingOwnerId/rptOwnerCik") for o in root.findall("reportingOwner")]
    assert owners == submission.owner_ciks
    assert root.findtext("issuer/issuerCik") == submission.issuer_cik
    assert [f.get("id") for f in root.findall("footnotes/footnote")] == ["F1", "F2"]


def test_the_feed_and_the_submission_fixtures_describe_the_same_filings():
    feed = {e.accession: e for e in edgar.parse_current_feed(raw(FEED))}
    for name in (SUBMISSION, SUBMISSION_4A):
        submission = edgar.parse_submission(raw(name))
        entry = feed[submission.accession]
        assert entry.form == submission.form_type and entry.accepted_at == submission.accepted_at
        assert entry.filed_date == submission.filed_date
        assert entry.ciks == (*submission.owner_ciks, submission.issuer_cik)


def test_parse_submission_reads_text_bytes_and_other_line_endings_alike():
    expected = edgar.parse_submission(raw(SUBMISSION_4A))
    assert edgar.parse_submission(text(SUBMISSION_4A)) == expected
    windows = edgar.parse_submission(text(SUBMISSION_4A).replace("\n", "\r\n"))
    assert windows.xml.replace("\r\n", "\n") == expected.xml
    windows.xml = expected.xml
    assert windows == expected
    # carriage returns alone, as EDGAR's dissemination files use them
    carriage = edgar.parse_submission(text(SUBMISSION_4A).replace("\n", "\r"))
    assert carriage.xml.replace("\r", "\n") == expected.xml
    carriage.xml = expected.xml
    assert carriage == expected
    # not UTF-8: read as Latin-1 instead of failing
    renamed = swap(text(SUBMISSION), "Example Robotics Inc", "Société Exemple SA")
    assert edgar.parse_submission(renamed.encode("iso-8859-1")).issuer_name == "Société Exemple SA"
    assert edgar.parse_submission(renamed).issuer_name == "Société Exemple SA"


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ("20260306160500", "2026-03-06T21:05:00Z"),  # Friday before daylight saving starts: UTC-5
        ("20260309160500", "2026-03-09T20:05:00Z"),  # Monday after (it started on 8 March 2026): UTC-4
        ("20261030160500", "2026-10-30T20:05:00Z"),  # Friday before it ends: UTC-4
        ("20261102160500", "2026-11-02T21:05:00Z"),  # Monday after (it ended on 1 November 2026): UTC-5
        ("20261210215959", "2026-12-11T02:59:59Z"),  # the last second EDGAR is open: next day in UTC
        ("20260701060000", "2026-07-01T10:00:00Z"),  # opening time in summer
        ("20261340250000", None),  # not a time
    ],
)
def test_header_acceptance_time_is_converted_from_washington_time(stamp: str, expected: str | None):
    varied = swap(text(SUBMISSION), "<ACCEPTANCE-DATETIME>20261210160500", f"<ACCEPTANCE-DATETIME>{stamp}")
    assert edgar.parse_submission(varied).accepted_at == expected


def test_parse_submission_tolerates_missing_optional_parts():
    body = text(SUBMISSION)
    no_stamp = edgar.parse_submission(swap(body, "<ACCEPTANCE-DATETIME>20261210160500\n", ""))
    assert no_stamp.accepted_at is None and no_stamp.accession == ACCESSION
    sic_line = "\t\tSTANDARD INDUSTRIAL CLASSIFICATION:\tGENERAL INDUSTRIAL MACHINERY & EQUIPMENT [3569]\n"
    assert edgar.parse_submission(swap(body, sic_line, "")).issuer_sic is None
    unclassified = swap(body, "GENERAL INDUSTRIAL MACHINERY & EQUIPMENT [3569]", "[]")
    assert edgar.parse_submission(unclassified).issuer_sic is None
    no_period = edgar.parse_submission(swap(body, "CONFORMED PERIOD OF REPORT:\t20261209\n", ""))
    assert no_period.period is None and no_period.filed_date == "2026-12-10"
    bad_dates = swap(
        swap(body, "FILED AS OF DATE:\t\t20261210", "FILED AS OF DATE:\t\t20261310"),
        "20261209\n",
        "2026-12-09\n",
    )
    undated = edgar.parse_submission(bad_dates)
    assert undated.filed_date is None and undated.period is None
    # the accession number can come from the first line, the form from the document type
    by_first_line = edgar.parse_submission(swap(body, "ACCESSION NUMBER:\t\t0000999001-26-000010\n", ""))
    assert by_first_line.accession == ACCESSION
    by_document = edgar.parse_submission(swap(body, "CONFORMED SUBMISSION TYPE:\t4\n", ""))
    assert by_document.form_type == "4"
    # a header that is not closed ends where the first document starts
    unclosed = edgar.parse_submission(swap(body, "</SEC-HEADER>\n", ""))
    assert unclosed == edgar.parse_submission(body)
    # no issuer block, no owner block: nothing is made up
    stripped = swap(body, body[body.index("REPORTING-OWNER:") : body.index("</SEC-HEADER>")], "")
    bare = edgar.parse_submission(stripped)
    assert (bare.issuer_cik, bare.issuer_name, bare.issuer_sic, bare.owner_ciks) == (None, None, None, [])
    # spacing does not matter, and a repeated owner block is one owner
    spaced = swap(body, "\t\tCENTRAL INDEX KEY:\t\t\t0001700001\n", "    CENTRAL   INDEX KEY :   1700001  \n")
    assert edgar.parse_submission(spaced).owner_ciks == ["0001700001"]
    owner_block = body[body.index("REPORTING-OWNER:") : body.index("ISSUER:")]
    assert edgar.parse_submission(swap(body, owner_block, owner_block * 2)).owner_ciks == ["0001700001"]
    odd_owner = swap(
        body, "\t\tCENTRAL INDEX KEY:\t\t\t0001700001\n", "\t\tCENTRAL INDEX KEY:\t\t\tunknown\n"
    )
    assert edgar.parse_submission(odd_owner).owner_ciks == []
    no_file_name = edgar.parse_submission(swap(body, "<FILENAME>wk-form4_1765400700.xml\n", ""))
    assert no_file_name.documents == [{"type": "4", "filename": None}]


def test_parse_submission_errors():
    body = text(SUBMISSION)
    for not_a_submission in (
        "",
        "<html><body>Not Found</body></html>",
        '{"error": "x"}',
        body.replace("<SEC-HEADER>", "<HEADER>"),
    ):
        with pytest.raises(EdgarError, match="no <SEC-HEADER>"):
            edgar.parse_submission(not_a_submission)
    with pytest.raises(EdgarError, match="no <SEC-HEADER>"):
        edgar.parse_submission(b"\xff\xfe\x00 not text")

    xml_start, xml_end = body.index("<XML>"), body.index("</XML>") + len("</XML>")
    paper_style = body[:xml_start] + "FORM 4 filed on paper, transcribed as text.\n" + body[xml_end + 1 :]
    with pytest.raises(
        EdgarError, match="0000999001-26-000010 has no <XML> block in a document of type 4 or 4/A"
    ):
        edgar.parse_submission(paper_style)
    with pytest.raises(EdgarError, match="has no <XML> block"):
        edgar.parse_submission(body[:xml_start] + "<XML>\n   \n</XML>" + body[xml_end:])
    with pytest.raises(EdgarError, match="has no <XML> block"):
        edgar.parse_submission(body[: body.index("</ownershipDocument>")])  # a download cut short
    with pytest.raises(EdgarError, match="has no <XML> block"):
        edgar.parse_submission(swap(body, "<TYPE>4\n", "<TYPE>3\n"))  # XML, but of another form
    with pytest.raises(EdgarError, match="has no <XML> block"):
        edgar.parse_submission(body[: body.index("<DOCUMENT>")])  # header only
    no_number = swap(
        swap(body, "ACCESSION NUMBER:\t\t0000999001-26-000010\n", ""),
        "<SEC-DOCUMENT>0000999001-26-000010.txt",
        "<SEC-DOCUMENT>x.txt",
    )
    with pytest.raises(EdgarError, match="carries no accession number"):
        edgar.parse_submission(no_number)


def test_the_xml_is_taken_from_the_form_4_document_even_when_it_is_not_the_first():
    body = text(SUBMISSION_4A)
    first = body[body.index("<DOCUMENT>") : body.index("</DOCUMENT>") + len("</DOCUMENT>\n")]
    rest = body[body.index("</DOCUMENT>") + len("</DOCUMENT>\n") :]
    second = rest[: rest.index("</DOCUMENT>") + len("</DOCUMENT>\n")]
    reordered = body.replace(first + second, second + first)
    assert reordered != body
    submission = edgar.parse_submission(reordered)
    assert [d["type"] for d in submission.documents] == ["EX-24", "4/A"]
    assert submission.xml == edgar.parse_submission(body).xml


# --- B. against real files: minimal copies ------------------------------------------------------------------
# tests/fixtures/sec/real/ holds real EDGAR documents taken from public mirrors; none was fetched from sec.gov
# by this project. parse_submission was run over the fourteen complete submission bodies among them (see
# section 0.3 of docs/sources/sec.md). The tests below keep a minimal copy of each case that showed
# something, with the original tabs and spacing, so that they do not depend on files this module does not own.

# form4lens/0001193125-26-476417.txt, cut down: the first owner block whole, the four others down to their
# OWNER DATA, the issuer block without its addresses, the XML down to its issuer and owner identities, and
# the second document (an HTML exhibit) without its content.
REAL_FIVE_OWNERS = """\
<SEC-DOCUMENT>0001193125-26-476417.txt : 20261124
<SEC-HEADER>0001193125-26-476417.hdr.sgml : 20261124
<ACCEPTANCE-DATETIME>20261124184314
ACCESSION NUMBER:\t\t0001193125-26-476417
CONFORMED SUBMISSION TYPE:\t4
PUBLIC DOCUMENT COUNT:\t\t2
CONFORMED PERIOD OF REPORT:\t20261120
FILED AS OF DATE:\t\t20261124
DATE AS OF CHANGE:\t\t20261124

REPORTING-OWNER:\t

\tOWNER DATA:\t
\t\tCOMPANY CONFORMED NAME:\t\t\tApollo Principal Holdings B GP, LLC
\t\tCENTRAL INDEX KEY:\t\t\t0002011937
\t\tORGANIZATION NAME:           \t
\t\tSTATE OF INCORPORATION:\t\t\tDE
\t\tFISCAL YEAR END:\t\t\t1231

\tFILING VALUES:
\t\tFORM TYPE:\t\t4
\t\tSEC ACT:\t\t1934 Act
\t\tSEC FILE NUMBER:\t000-56723
\t\tFILM NUMBER:\t\t261594208

\tBUSINESS ADDRESS:\t
\t\tSTREET 1:\t\t9 WEST 57TH STREET
\t\tSTREET 2:\t\t41ST FLOOR
\t\tCITY:\t\t\tNEW YORK
\t\tSTATE:\t\t\tNY
\t\tZIP:\t\t\t10019
\t\tBUSINESS PHONE:\t\t2125153265

\tFORMER NAME:\t
\t\tFORMER CONFORMED NAME:\tApollo Principal Holdings VI GP, LLC
\t\tDATE OF NAME CHANGE:\t20240213

REPORTING-OWNER:\t

\tOWNER DATA:\t
\t\tCOMPANY CONFORMED NAME:\t\t\tAPH Holdings (DC), L.P.
\t\tCENTRAL INDEX KEY:\t\t\t0002021690
\t\tORGANIZATION NAME:           \t

REPORTING-OWNER:\t

\tOWNER DATA:\t
\t\tCOMPANY CONFORMED NAME:\t\t\tApollo Origination Advisors II, L.P.
\t\tCENTRAL INDEX KEY:\t\t\t0002064631
\t\tORGANIZATION NAME:           \t

REPORTING-OWNER:\t

\tOWNER DATA:\t
\t\tCOMPANY CONFORMED NAME:\t\t\tApollo Origination Advisors II GP, LLC
\t\tCENTRAL INDEX KEY:\t\t\t0002063728
\t\tORGANIZATION NAME:           \t

REPORTING-OWNER:\t

\tOWNER DATA:\t
\t\tCOMPANY CONFORMED NAME:\t\t\tApollo Origination Partnership II (Unlevered AIV), L.P.
\t\tCENTRAL INDEX KEY:\t\t\t0002063785
\t\tORGANIZATION NAME:           \t

ISSUER:\t\t

\tCOMPANY DATA:\t
\t\tCOMPANY CONFORMED NAME:\t\t\tApollo Origination II (UL) Capital Trust
\t\tCENTRAL INDEX KEY:\t\t\t0002052153
\t\tORGANIZATION NAME:           \t
\t\tEIN:\t\t\t\t000000000
\t\tSTATE OF INCORPORATION:\t\t\tDE
\t\tFISCAL YEAR END:\t\t\t1231
</SEC-HEADER>
<DOCUMENT>
<TYPE>4
<SEQUENCE>1
<FILENAME>ownership.xml
<DESCRIPTION>4
<TEXT>
<XML>
<?xml version="1.0"?>
<ownershipDocument>

    <schemaVersion>X0609</schemaVersion>

    <documentType>4</documentType>

    <periodOfReport>2026-11-20</periodOfReport>

    <issuer>
        <issuerCik>0002052153</issuerCik>
        <issuerName>Apollo Origination II (UL) Capital Trust</issuerName>
        <issuerTradingSymbol>NONE</issuerTradingSymbol>
    </issuer>

    <reportingOwner>
        <reportingOwnerId>
            <rptOwnerCik>0002011937</rptOwnerCik>
            <rptOwnerName>Apollo Principal Holdings B GP, LLC</rptOwnerName>
        </reportingOwnerId>
    </reportingOwner>

    <reportingOwner>
        <reportingOwnerId>
            <rptOwnerCik>0002021690</rptOwnerCik>
            <rptOwnerName>APH Holdings (DC), L.P.</rptOwnerName>
        </reportingOwnerId>
    </reportingOwner>

    <reportingOwner>
        <reportingOwnerId>
            <rptOwnerCik>0002063785</rptOwnerCik>
            <rptOwnerName>Apollo Origination Partnership II (Unlevered AIV), L.P.</rptOwnerName>
        </reportingOwnerId>
    </reportingOwner>

    <reportingOwner>
        <reportingOwnerId>
            <rptOwnerCik>0002064631</rptOwnerCik>
            <rptOwnerName>Apollo Origination Advisors II, L.P.</rptOwnerName>
        </reportingOwnerId>
    </reportingOwner>

    <reportingOwner>
        <reportingOwnerId>
            <rptOwnerCik>0002063728</rptOwnerCik>
            <rptOwnerName>Apollo Origination Advisors II GP, LLC</rptOwnerName>
        </reportingOwnerId>
    </reportingOwner>
</ownershipDocument>
</XML>
</TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>EX-99.1
<SEQUENCE>2
<FILENAME>none-ex99_1.htm
<DESCRIPTION>EX-99.1
<TEXT>
<html>
</TEXT>
</DOCUMENT>
</SEC-DOCUMENT>
"""


def test_a_real_header_lists_five_owners_in_an_order_of_its_own_and_no_classification():
    submission = edgar.parse_submission(REAL_FIVE_OWNERS)
    assert (submission.accession, submission.form_type) == ("0001193125-26-476417", "4")
    assert (submission.filed_date, submission.period) == ("2026-11-24", "2026-11-20")
    assert submission.accepted_at == "2026-11-24T23:43:14Z"  # 18:43:14 in Washington
    assert (submission.issuer_cik, submission.issuer_name) == (
        "0002052153",
        "Apollo Origination II (UL) Capital Trust",
    )
    assert submission.issuer_sic is None  # the issuer block has no classification line at all
    assert submission.documents == [
        {"type": "4", "filename": "ownership.xml"},
        {"type": "EX-99.1", "filename": "none-ex99_1.htm"},
    ]
    # owner_ciks is the header's order ...
    assert submission.owner_ciks == ["0002011937", "0002021690", "0002064631", "0002063728", "0002063785"]
    # ... and the XML has another: which owner comes first is for the XML to say
    root = SafeET.fromstring(submission.xml)
    in_xml = [owner.findtext("reportingOwnerId/rptOwnerCik") for owner in root.findall("reportingOwner")]
    assert in_xml == ["0002011937", "0002021690", "0002063785", "0002064631", "0002063728"]
    assert in_xml != submission.owner_ciks and sorted(in_xml) == sorted(submission.owner_ciks)
    assert root.findtext("issuer/issuerCik") == submission.issuer_cik


# edgartools/test_problem2_full_footnote_fallback_on_real_pre_checkbox_filing.yaml: two responses recorded
# by another project on 2026-06-19, one from www.sec.gov (this text file, asked for under the reporting
# owner's folder) and one from data.sec.gov (that owner's submissions document). Kept: the top of the
# header, both blocks down to their keys, the opening of the XML, and from the submissions document the
# one row about the same filing, in the columns recent_form4s reads.
REAL_RECORDED_URL = f"{ARCHIVES}/1462356/000032019322000061/0000320193-22-000061.txt"
REAL_RECORDED_HEADER = """\
<SEC-DOCUMENT>0000320193-22-000061.txt : 20220506
<SEC-HEADER>0000320193-22-000061.hdr.sgml : 20220506
<ACCEPTANCE-DATETIME>20220506183057
ACCESSION NUMBER:\t\t0000320193-22-000061
CONFORMED SUBMISSION TYPE:\t4
PUBLIC DOCUMENT COUNT:\t\t1
CONFORMED PERIOD OF REPORT:\t20220504
FILED AS OF DATE:\t\t20220506
DATE AS OF CHANGE:\t\t20220506

REPORTING-OWNER:\t

\tOWNER DATA:\t
\t\tCENTRAL INDEX KEY:\t\t\t0001462356

\tFILING VALUES:
\t\tFORM TYPE:\t\t4
\t\tSEC ACT:\t\t1934 Act
\t\tSEC FILE NUMBER:\t001-36743
\t\tFILM NUMBER:\t\t22902747

ISSUER:\t\t

\tCOMPANY DATA:\t
\t\tCOMPANY CONFORMED NAME:\t\t\tApple Inc.
\t\tCENTRAL INDEX KEY:\t\t\t0000320193
\t\tSTANDARD INDUSTRIAL CLASSIFICATION:\tELECTRONIC COMPUTERS [3571]

\tFORMER COMPANY:\t
\t\tFORMER CONFORMED NAME:\tAPPLE INC
\t\tDATE OF NAME CHANGE:\t20070109

\tFORMER COMPANY:\t
\t\tFORMER CONFORMED NAME:\tAPPLE COMPUTER INC
\t\tDATE OF NAME CHANGE:\t19970808
</SEC-HEADER>
<DOCUMENT>
<TYPE>4
<SEQUENCE>1
<FILENAME>wf-form4_165187623819106.xml
<DESCRIPTION>FORM 4
<TEXT>
<XML>
<?xml version="1.0"?>
<ownershipDocument>

    <schemaVersion>X0306</schemaVersion>

    <documentType>4</documentType>

    <periodOfReport>2022-05-04</periodOfReport>

    <issuer>
        <issuerCik>0000320193</issuerCik>
        <issuerName>Apple Inc.</issuerName>
        <issuerTradingSymbol>AAPL</issuerTradingSymbol>
    </issuer>

    <reportingOwner>
        <reportingOwnerId>
            <rptOwnerCik>0001462356</rptOwnerCik>
        </reportingOwnerId>
    </reportingOwner>
</ownershipDocument>
</XML>
</TEXT>
</DOCUMENT>
</SEC-DOCUMENT>
"""
REAL_RECORDED_ROW = {
    "cik": "0001462356",
    "filings": {
        "recent": {
            "accessionNumber": ["0000320193-22-000061"],
            "filingDate": ["2022-05-06"],
            "acceptanceDateTime": ["2022-05-06T22:30:57.000Z"],
            "form": ["4"],
            "primaryDocument": ["xslF345X03/wf-form4_165187623819106.xml"],
        }
    },
}


def test_a_real_header_stamp_read_as_washington_time_is_the_utc_instant_of_the_submissions_api():
    """The one real pair at hand that carries the same acceptance twice: the header's stamp has no zone,
    the submissions API's is verified UTC (``docs/sources/sec.md``, section 4)."""
    submission = edgar.parse_submission(REAL_RECORDED_HEADER)
    (row,) = edgar.recent_form4s(REAL_RECORDED_ROW, date(2022, 5, 6))
    assert submission.accession == row.accession == "0000320193-22-000061"
    assert submission.accepted_at == row.accepted_at == "2022-05-06T22:30:57Z"  # 18:30:57 EDT
    # read as UTC, the header would place the filing four hours earlier
    as_utc = datetime.strptime("20220506183057", "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    assert iso(as_utc) == "2022-05-06T18:30:57Z" != submission.accepted_at
    assert (submission.filed_date, submission.form_type) == (row.filed_date, row.form)
    # the raw file the submissions API points at is the header's document
    assert row.xml_name == submission.documents[0]["filename"] == "wf-form4_165187623819106.xml"
    assert (submission.issuer_cik, submission.issuer_sic, submission.owner_ciks) == (
        "0000320193",
        "3571",
        ["0001462356"],
    )
    # the recording asked for the file under the reporting owner's folder, the address built here
    assert edgar.submission_url(row.ciks[0], row.accession) == REAL_RECORDED_URL


# edgartools/0001562180-25-000280.nc, cut down: one filing in the dissemination format of EDGAR's daily
# feed archives. Its first line ends with a line feed, every other line with a carriage return alone.
REAL_DISSEMINATION = (
    "<SUBMISSION>\n<ACCESSION-NUMBER>0001562180-25-000280\r<TYPE>4\r<PUBLIC-DOCUMENT-COUNT>1\r"
    "<PERIOD>20250106\r<FILING-DATE>20250108\r<DATE-OF-FILING-DATE-CHANGE>20250108\r<REPORTING-OWNER>\r"
    "<OWNER-DATA>\r<CIK>0002009134\r</OWNER-DATA>\r</REPORTING-OWNER>\r<ISSUER>\r<COMPANY-DATA>\r"
    "<CONFORMED-NAME>2seventy bio, Inc.\r<CIK>0001860782\r<ASSIGNED-SIC>2834\r</COMPANY-DATA>\r</ISSUER>\r"
    "<DOCUMENT>\r<TYPE>4\r<SEQUENCE>1\r<FILENAME>primarydocument.xml\r<DESCRIPTION>PRIMARY DOCUMENT\r"
    '<TEXT>\r<XML>\r<?xml version="1.0"?>\r<ownershipDocument>\r\r    <schemaVersion>X0508</schemaVersion>\r'
    "\r    <documentType>4</documentType>\r</ownershipDocument>\r</XML>\r</TEXT>\r</DOCUMENT>\r</SUBMISSION>\r"
)


def test_the_dissemination_format_of_the_feed_archives_is_another_format():
    """The client reads the complete submission text file of ``/Archives``; a file of the daily feed
    archives has no ``<SEC-HEADER>`` and no acceptance stamp, and is refused rather than half read."""
    for body in (REAL_DISSEMINATION, REAL_DISSEMINATION.encode("ascii")):
        with pytest.raises(EdgarError, match="not a complete submission text file: there is no <SEC-HEADER>"):
            edgar.parse_submission(body)


# --- the async functions, through respx -------------------------------------------------------------------
def test_an_unmocked_request_is_refused_before_it_is_sent(settings: Settings):
    """The ``offline`` fixture at work; the address is under the reserved ``.invalid`` domain."""

    async def go() -> None:
        async with client(settings, retries=0) as http:
            await http.get("https://unmocked.invalid/")

    with pytest.raises(AllMockedAssertionError):
        run(go())


def sec_request_is_identified(request: httpx.Request, settings: Settings) -> bool:
    agent = request.headers["User-Agent"]
    conditional = {"if-none-match", "if-modified-since"} & {name.lower() for name in request.headers}
    return agent == settings.sec_user_agent and agent != settings.user_agent and not conditional


@respx.mock
def test_current_feed_asks_for_the_published_url(settings: Settings):
    route = respx.get(FEED_URL).mock(
        return_value=httpx.Response(200, content=raw(FEED), headers={"Content-Type": "application/atom+xml"})
    )

    async def go() -> tuple[list[FeedEntry], list[FeedEntry]]:
        async with client(settings) as http:
            return await edgar.current_feed(http), await edgar.current_feed(http, start=100, count=40)

    first_page, second_page = run(go())
    assert [e.accession for e in first_page] == FEED_ACCESSIONS and second_page == first_page
    first, second = (call.request for call in route.calls)
    assert str(first.url) == (
        "https://www.sec.gov/cgi-bin/browse-edgar"
        "?action=getcurrent&type=4&company=&dateb=&owner=only&start=0&count=100&output=atom"
    )
    assert str(second.url) == (
        "https://www.sec.gov/cgi-bin/browse-edgar"
        "?action=getcurrent&type=4&company=&dateb=&owner=only&start=100&count=40&output=atom"
    )
    assert sec_request_is_identified(first, settings) and sec_request_is_identified(second, settings)


@respx.mock
@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_sec_requests_do_not_follow_redirects(settings: Settings, store: Store, status: int):
    elsewhere = {"Location": "https://collector.example.org/catch"}
    trap = respx.get("https://collector.example.org/catch").mock(return_value=httpx.Response(200, text="{}"))
    respx.get(FEED_URL).mock(return_value=httpx.Response(status, headers=elsewhere))
    respx.get(SUBMISSION_URL).mock(return_value=httpx.Response(status, headers=elsewhere))
    respx.get(submissions_url("0000999001")).mock(return_value=httpx.Response(status, headers=elsewhere))
    respx.get(EFTS_URL).mock(return_value=httpx.Response(status, headers=elsewhere))
    respx.get(TICKERS_URL).mock(return_value=httpx.Response(status, headers=elsewhere))

    async def go() -> None:
        async with client(settings, store) as http:
            calls = (
                edgar.current_feed(http),
                edgar.fetch_submission(http, "999001", ACCESSION),
                edgar.fetch_issuer(http, store, "999001"),
                edgar.search_form4(http, date(2026, 12, 11), date(2026, 12, 11)),
                edgar.load_ticker_map(http, store),
            )
            for call in calls:
                with pytest.raises(EdgarError, match="redirect") as caught:
                    await call
                assert caught.value.status == status

    run(go())
    assert trap.call_count == 0  # the contact header never went to the other address


@respx.mock
def test_current_feed_errors(settings: Settings):
    route = respx.get(FEED_URL).mock(return_value=httpx.Response(200, text="<html><body>busy</body></html>"))

    async def go() -> None:
        async with client(settings) as http:
            for start, count in ((-1, 100), (0, 0)):
                with pytest.raises(EdgarError, match="cannot be asked for"):
                    await edgar.current_feed(http, start=start, count=count)
            assert route.call_count == 0
            with pytest.raises(EdgarError, match="not an Atom feed") as caught:
                await edgar.current_feed(http)
            assert caught.value.url is not None and caught.value.url.startswith(
                FEED_URL + "?action=getcurrent"
            )
            assert "browse-edgar?action=getcurrent" in str(caught.value)

    run(go())
    assert route.call_count == 1


@respx.mock
def test_search_form4_request_shape_and_paging(settings: Settings):
    def answer(request: httpx.Request) -> httpx.Response:
        return json_body(EFTS_P2 if request.url.params.get("from") == "100" else EFTS_P1)

    route = respx.get(EFTS_URL).mock(side_effect=answer)
    day = date(2026, 12, 11)

    async def go() -> tuple[tuple[list[FeedEntry], int], tuple[list[FeedEntry], int]]:
        async with client(settings) as http:
            first_page = await edgar.search_form4(http, day, day)
            return first_page, await edgar.search_form4(http, day, day, offset=100)

    (first, total), (second, total_again) = run(go())
    assert total == total_again == 717
    assert first == edgar.parse_efts(doc(EFTS_P1))[0] and second == edgar.parse_efts(doc(EFTS_P2))[0]
    assert not {e.accession for e in first} & {e.accession for e in second}
    one, two = (call.request for call in route.calls)
    # exactly the two requests that were captured live
    assert str(one.url) == f"{EFTS_URL}?q=&forms=4&dateRange=custom&startdt=2026-12-11&enddt=2026-12-11"
    assert (
        str(two.url) == f"{EFTS_URL}?q=&forms=4&dateRange=custom&startdt=2026-12-11&enddt=2026-12-11&from=100"
    )
    recorded = {e["n"]: e["url"] for e in doc("recon_exchanges.json")["exchanges"]}
    assert (str(one.url), str(two.url)) == (recorded[1], recorded[2])
    assert sec_request_is_identified(one, settings) and sec_request_is_identified(two, settings)


@respx.mock
def test_search_form4_date_range_and_last_offset(settings: Settings):
    route = respx.get(EFTS_URL).mock(return_value=json_body(EFTS_CAPPED))

    async def go() -> tuple[list[FeedEntry], int]:
        async with client(settings) as http:
            await edgar.search_form4(http, datetime(2026, 11, 12, 9, 30), datetime(2026, 12, 11, 17, 0))
            return await edgar.search_form4(http, date(2026, 11, 12), date(2026, 12, 11), offset=9900)

    entries, total = run(go())
    assert total == 13831 and len(entries) == 5
    assert dict(route.calls[0].request.url.params) == {
        "q": "",
        "forms": "4",
        "dateRange": "custom",
        "startdt": "2026-11-12",
        "enddt": "2026-12-11",
    }
    assert route.calls[1].request.url.params["from"] == "9900"
    assert str(route.calls[0].request.url) == doc("recon_exchanges.json")["exchanges"][8]["url"]


@respx.mock
def test_search_form4_takes_dates_and_datetimes_alike(settings: Settings):
    route = respx.get(EFTS_URL).mock(return_value=json_body(EFTS_SATURDAY))
    saturday = date(2026, 12, 12)

    async def go() -> None:
        async with client(settings) as http:
            assert await edgar.search_form4(http, saturday, datetime(2026, 12, 12, 23, 59)) == ([], 0)
            assert await edgar.search_form4(http, datetime(2026, 12, 12, 0, 1), saturday) == ([], 0)
            with pytest.raises(EdgarError, match="ends before it starts"):  # not a TypeError
                await edgar.search_form4(http, saturday, datetime(2026, 12, 11, 23, 59))

    run(go())
    assert route.call_count == 2
    recorded = doc("recon_exchanges.json")["exchanges"][6]["url"]  # request 7, the Saturday
    assert [str(call.request.url) for call in route.calls] == [recorded, recorded]


def test_search_form4_does_not_ask_for_what_efts_cannot_serve(settings: Settings):
    day = date(2026, 12, 11)

    async def go() -> None:
        async with client(settings) as http:
            with pytest.raises(EdgarError, match="ends before it starts"):
                await edgar.search_form4(http, day, day - timedelta(days=1))
            for offset in (-1, -100, 9901, 10000, 20000):
                with pytest.raises(EdgarError, match="first 10000 results"):
                    await edgar.search_form4(http, day, day, offset=offset)

    with respx.mock(assert_all_called=False) as router:
        route = router.get(EFTS_URL).mock(return_value=json_body(EFTS_P1))
        run(go())
    assert route.call_count == 0


@respx.mock
def test_search_form4_error_bodies_become_edgar_errors(settings: Settings):
    route = respx.get(EFTS_URL).mock(
        side_effect=[
            json_body(EFTS_ERROR),  # what EFTS really answers past its window: HTTP 200 and an error object
            httpx.Response(200, text="<html>maintenance</html>"),
        ]
    )
    day = date(2026, 12, 11)

    async def go() -> None:
        async with client(settings) as http:
            with pytest.raises(EdgarError, match="Result window is too large") as window:
                await edgar.search_form4(http, day, day)
            assert (
                window.value.url
                == f"{EFTS_URL}?q=&forms=4&dateRange=custom&startdt=2026-12-11&enddt=2026-12-11"
            )
            with pytest.raises(EdgarError, match="not JSON") as html:
                await edgar.search_form4(http, day, day)
            assert html.value.status == 200 and html.value.url == window.value.url
            assert http.blocked_for("efts.sec.gov") == 0

    run(go())
    assert route.call_count == 2


@respx.mock
def test_fetch_submission_reads_the_file_under_any_filer(settings: Settings):
    under_issuer = respx.get(SUBMISSION_URL).mock(return_value=httpx.Response(200, content=raw(SUBMISSION)))
    under_owner = respx.get(SUBMISSION_URL.replace("/999001/", "/1700001/")).mock(
        return_value=httpx.Response(200, content=raw(SUBMISSION))
    )

    async def go() -> tuple[edgar.Submission, edgar.Submission]:
        async with client(settings) as http:
            return (
                await edgar.fetch_submission(http, "0000999001", ACCESSION),
                await edgar.fetch_submission(http, 1700001, ACCESSION),
            )

    by_issuer, by_owner = run(go())
    assert by_issuer == by_owner == edgar.parse_submission(raw(SUBMISSION))
    assert under_issuer.call_count == under_owner.call_count == 1
    assert str(under_issuer.calls.last.request.url) == SUBMISSION_URL
    assert sec_request_is_identified(under_issuer.calls.last.request, settings)
    assert sec_request_is_identified(under_owner.calls.last.request, settings)


@respx.mock
def test_a_missing_submission_is_an_edgar_error_and_does_not_block_the_host(settings: Settings):
    missing = f"{ARCHIVES}/999001/000099900126000099/0000999001-26-000099.txt"
    gone = respx.get(missing).mock(
        return_value=httpx.Response(404, text="<html><body>Not Found</body></html>")
    )
    present = respx.get(SUBMISSION_URL).mock(return_value=httpx.Response(200, content=raw(SUBMISSION)))

    async def go() -> edgar.Submission:
        async with client(settings) as http:
            with pytest.raises(EdgarError) as caught:
                await edgar.fetch_submission(http, 999001, "0000999001-26-000099")
            assert caught.value.url == missing and caught.value.status == 404
            assert missing in str(caught.value) and "404" in str(caught.value)
            # the host is not cooling down, and the miss is not counted as a failure of the host
            assert http.blocked_for(missing) == 0 and http.blocked_for("data.sec.gov") == 0
            assert http.stats["www.sec.gov"].errors == 0 and http.stats["www.sec.gov"].last_status == 404
            return await edgar.fetch_submission(http, 999001, ACCESSION)

    assert run(go()).accession == ACCESSION
    assert gone.call_count == 1 and present.call_count == 1  # one request each: a 404 is not retried


@respx.mock
def test_fetch_submission_refuses_an_unreadable_or_different_file(settings: Settings):
    respx.get(SUBMISSION_URL).mock(
        side_effect=[
            httpx.Response(200, content=raw(SUBMISSION_4A)),  # another filing's file
            httpx.Response(200, text="<html><body>Please declare your traffic</body></html>"),
        ]
    )

    async def go() -> None:
        async with client(settings) as http:
            with pytest.raises(
                EdgarError,
                match="asked for 0000999001-26-000010, the file is submission 0000999002-26-000007",
            ) as other:
                await edgar.fetch_submission(http, 999001, ACCESSION)
            assert other.value.url == SUBMISSION_URL
            with pytest.raises(EdgarError, match="no <SEC-HEADER>") as page:
                await edgar.fetch_submission(http, 999001, ACCESSION)
            assert page.value.url == SUBMISSION_URL and SUBMISSION_URL in str(page.value)
            with pytest.raises(EdgarError, match="not an accession number"):
                await edgar.fetch_submission(http, 999001, "000099900126000010")

    run(go())


def test_a_refusal_is_not_swallowed_and_pauses_every_sec_host(settings: Settings, store: Store):
    day = date(2026, 12, 11)

    async def go() -> None:
        async with client(settings, store) as http:
            with pytest.raises(HostBlocked) as caught:
                await edgar.fetch_submission(http, 999001, ACCESSION)
            assert caught.value.status == 403
            assert http.blocked_for("www.sec.gov") > 600
            # data.sec.gov and efts.sec.gov share the cool-down: nothing more is sent to any of them
            with pytest.raises(HostBlocked):
                await edgar.fetch_issuer(http, store, 320193)
            with pytest.raises(HostBlocked):
                await edgar.search_form4(http, day, day)
            with pytest.raises(HostBlocked):
                await edgar.current_feed(http)

    with respx.mock(assert_all_called=False) as router:
        refused = router.get(SUBMISSION_URL).mock(
            return_value=httpx.Response(403, text="Undeclared Automated Tool")
        )
        others = router.route(host__regex=r"(data|efts)\.sec\.gov").mock(return_value=json_body(APPLE))
        run(go())
    assert refused.call_count == 1 and others.call_count == 0


def test_without_a_declared_contact_nothing_is_sent(tmp_path: Path):
    undeclared = Settings(sec_user_agent="", db_path=tmp_path / "undeclared.db")
    assert not undeclared.sec_contact_declared
    store = Store(undeclared.db_path)
    day = date(2026, 12, 11)

    async def go() -> None:
        async with client(undeclared, store) as http:
            calls = (
                lambda: edgar.current_feed(http),
                lambda: edgar.search_form4(http, day, day),
                lambda: edgar.fetch_submission(http, 999001, ACCESSION),
                lambda: edgar.fetch_issuer(http, store, 320193),
                lambda: edgar.issuer_profile(http, store, 320193),
                lambda: edgar.load_ticker_map(http, store),
                lambda: edgar.lookup_ticker(http, store, "AAPL"),
            )
            for call in calls:
                with pytest.raises(ConfigurationError, match="SEC_USER_AGENT is not set"):
                    await call()

    try:
        with respx.mock(assert_all_called=False) as router:
            everything = router.route().mock(return_value=httpx.Response(200, json={}))
            run(go())
    finally:
        store.close()
    assert everything.call_count == 0


@respx.mock
def test_fetch_issuer_is_one_request_that_caches_the_profile_and_stores_the_ticker(
    settings: Settings, store: Store
):
    url = submissions_url("0000320193")
    route = respx.get(url).mock(
        return_value=httpx.Response(
            200, content=raw(APPLE), headers={"Content-Type": "application/json", "ETag": '"abc"'}
        )
    )

    async def go() -> list[tuple[edgar.Issuer, dict[str, Any]]]:
        async with client(settings, store) as http:
            return [await edgar.fetch_issuer(http, store, cik) for cik in (320193, "0000320193")]

    (issuer, payload), (again, _) = run(go())
    assert route.call_count == 2  # always one request per call: this function never answers from the cache
    assert [str(call.request.url) for call in route.calls] == [url, url]
    # identified to SEC, and never conditional
    assert all(sec_request_is_identified(call.request, settings) for call in route.calls)
    assert payload == doc(APPLE)
    assert (issuer.cik, issuer.name, issuer.tickers, issuer.exchanges) == (
        "0000320193",
        "Apple Inc.",
        ["AAPL"],
        ["Nasdaq"],
    )
    assert (issuer.sic, issuer.sic_description, issuer.sector) == (
        "3571",
        "Electronic Computers",
        "technology",
    )
    assert store.kv_get("sec:issuer:0000320193") == asdict(again)
    assert abs((utcnow() - parse_iso(issuer.fetched_at)).total_seconds()) < 60
    row = store.get_entity("AAPL")
    assert row is not None
    assert {k: row[k] for k in ("ticker", "cik", "name", "sic", "sic_description", "sector", "exchange")} == {
        "ticker": "AAPL",
        "cik": "0000320193",
        "name": "Apple Inc.",
        "sic": "3571",
        "sic_description": "Electronic Computers",
        "sector": "technology",
        "exchange": "Nasdaq",
    }
    assert store.entity_count() == 1
    # the payload is what recent_form4s reads
    assert edgar.recent_form4s(payload, date(2026, 12, 10))[0].accession == "0001140361-26-047716"


@respx.mock
def test_fetch_issuer_with_two_tickers_and_with_none(settings: Settings, store: Store):
    respx.get(submissions_url("0001067983")).mock(return_value=json_body(BERKSHIRE))
    respx.get(submissions_url("0001937073")).mock(return_value=json_body(FUND))
    respx.get(submissions_url("0002152188")).mock(return_value=json_body(OWNER))

    async def go() -> list[edgar.Issuer]:
        async with client(settings, store) as http:
            return [(await edgar.fetch_issuer(http, store, cik))[0] for cik in (1067983, 1937073, 2152188)]

    berkshire, fund, owner = run(go())
    assert store.entity_count() == 2  # one row per Berkshire ticker; nothing for the fund or the person
    for ticker in ("BRK-B", "BRK-A"):
        row = store.get_entity(ticker)
        assert row is not None
        assert (row["cik"], row["sic"], row["sector"], row["exchange"]) == (
            "0001067983",
            "6331",
            "financials",
            "NYSE",
        )
        assert row["name"] == "BERKSHIRE HATHAWAY INC"
    assert store.entity_by_cik("0001067983")["ticker"] == "BRK-A"
    assert (fund.tickers, fund.sic, fund.sector) == ([], None, None)
    assert store.kv_get("sec:issuer:0001937073") == asdict(fund)
    assert store.kv_get("sec:issuer:0002152188")["name"] == owner.name == "Parker Nicholas P."
    assert berkshire.tickers == ["BRK-B", "BRK-A"]


@respx.mock
def test_an_unknown_cik_is_an_edgar_error(settings: Settings, store: Store):
    url = submissions_url("0000000000")
    # what data.sec.gov really answered: 404, an XML error body, and a JSON content type
    route = respx.get(url).mock(return_value=json_body(UNKNOWN_CIK_BODY, status=404))
    other = respx.get(submissions_url("0000320193")).mock(return_value=json_body(APPLE))

    async def go() -> None:
        async with client(settings, store) as http:
            with pytest.raises(EdgarError, match="no filer with CIK 0000000000") as caught:
                await edgar.fetch_issuer(http, store, 0)
            assert (caught.value.url, caught.value.status) == (url, 404) and url in str(caught.value)
            with pytest.raises(EdgarError, match="no filer with CIK 0000000000"):
                await edgar.issuer_profile(http, store, "0")
            assert http.blocked_for("data.sec.gov") == 0 and http.stats["data.sec.gov"].errors == 0
            await edgar.fetch_issuer(http, store, 320193)  # the host still answers

    run(go())
    assert route.call_count == 2 and other.call_count == 1  # a miss is not cached and not retried
    assert store.kv_get("sec:issuer:0000000000") is None
    assert raw(UNKNOWN_CIK_BODY).startswith(
        b'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>NoSuchKey</Code>'
    )


@respx.mock
def test_fetch_issuer_refuses_unusable_documents(settings: Settings, store: Store):
    url = submissions_url("0001045810")
    respx.get(url).mock(
        side_effect=[
            json_body(APPLE),  # a document about someone else
            httpx.Response(200, text="<html>maintenance</html>"),
            httpx.Response(200, json=["not", "an", "object"]),
            httpx.Response(503, text="unavailable"),
        ]
    )

    async def go() -> None:
        async with client(settings, store, retries=0) as http:
            with pytest.raises(
                EdgarError, match="asked for CIK 0001045810, the document describes CIK 0000320193"
            ):
                await edgar.fetch_issuer(http, store, 1045810)
            with pytest.raises(EdgarError, match="not JSON") as html:
                await edgar.fetch_issuer(http, store, 1045810)
            assert html.value.url == url
            with pytest.raises(EdgarError, match="not a submissions document") as array:
                await edgar.fetch_issuer(http, store, 1045810)
            assert array.value.url == url
            with pytest.raises(HTTPError) as unavailable:  # the HTTP layer's own errors pass through
                await edgar.fetch_issuer(http, store, 1045810)
            assert unavailable.value.status == 503 and not isinstance(unavailable.value, HostBlocked)

    run(go())
    assert store.kv_get("sec:issuer:0001045810") is None and store.kv_get("sec:issuer:0000320193") is None
    assert store.entity_count() == 0


@respx.mock
def test_issuer_profile_answers_from_the_cache(settings: Settings, store: Store):
    route = respx.get(submissions_url("0001045810")).mock(return_value=json_body(NVIDIA))
    key = "sec:issuer:0001045810"

    async def go() -> None:
        async with client(settings, store) as http:
            first = await edgar.issuer_profile(http, store, 1045810)
            assert route.call_count == 1 and first.sic == "3674"
            for cik in (1045810, "1045810", "0001045810"):
                assert await edgar.issuer_profile(http, store, cik) == first
            assert route.call_count == 1  # the cache prevented three more requests

            assert (await edgar.issuer_profile(http, store, 1045810, max_age_days=0)).cik == first.cik
            assert route.call_count == 2  # zero days: always fetched

            aged = dict(store.kv_get(key), fetched_at=iso(utcnow() - timedelta(days=29, hours=23)))
            store.kv_set(key, aged)
            assert (await edgar.issuer_profile(http, store, 1045810)).fetched_at == aged["fetched_at"]
            assert route.call_count == 2  # one hour short of thirty days: still good
            store.kv_set(key, dict(aged, fetched_at=iso(utcnow() - timedelta(days=30, minutes=1))))
            refreshed = await edgar.issuer_profile(http, store, 1045810)
            assert route.call_count == 3 and refreshed.fetched_at > aged["fetched_at"]
            assert await edgar.issuer_profile(http, store, 1045810, max_age_days=1) == refreshed
            assert route.call_count == 3

            unusable: tuple[Any, ...] = (
                "garbage",
                {"cik": "0001045810"},  # fields missing
                dict(asdict(refreshed), extra="field"),  # written by some other version
                dict(asdict(refreshed), fetched_at="not a time"),
                dict(asdict(refreshed), fetched_at=None),
                dict(asdict(refreshed), cik="0000320193"),  # another filer's profile under this key
            )
            for calls, value in enumerate(unusable, start=4):
                store.kv_set(key, value)
                assert (await edgar.issuer_profile(http, store, 1045810)).name == "NVIDIA CORP"
                assert route.call_count == calls
                assert store.kv_get(key)["cik"] == "0001045810"  # and the cache is good again

    run(go())


@respx.mock
def test_load_ticker_map_stores_the_file_at_most_once_a_day(settings: Settings, store: Store):
    route = respx.get(TICKERS_URL).mock(return_value=json_body(TICKERS))

    async def go() -> None:
        async with client(settings, store) as http:
            assert await edgar.load_ticker_map(http, store) == 6
            loaded_at = store.kv_get("sec:tickers:loaded_at")
            assert abs((utcnow() - parse_iso(loaded_at)).total_seconds()) < 60
            assert await edgar.load_ticker_map(http, store) == 0  # still fresh: no request
            assert await edgar.load_ticker_map(http, store, max_age_hours=0.5) == 0
            assert route.call_count == 1
            assert await edgar.load_ticker_map(http, store, max_age_hours=0) == 6
            assert route.call_count == 2
            store.kv_set("sec:tickers:loaded_at", iso(utcnow() - timedelta(hours=23, minutes=59)))
            assert await edgar.load_ticker_map(http, store) == 0 and route.call_count == 2
            store.kv_set("sec:tickers:loaded_at", iso(utcnow() - timedelta(hours=24, minutes=1)))
            assert await edgar.load_ticker_map(http, store) == 6 and route.call_count == 3
            for unusable in ("not a time", 12345, None):
                store.kv_set("sec:tickers:loaded_at", unusable)
                assert await edgar.load_ticker_map(http, store) == 6

    run(go())
    assert route.call_count == 6
    assert all(str(call.request.url) == TICKERS_URL for call in route.calls)
    assert all(sec_request_is_identified(call.request, settings) for call in route.calls)
    assert store.entity_count() == 6
    apple = store.get_entity("aapl")
    assert apple is not None
    assert (apple["ticker"], apple["cik"], apple["name"]) == ("AAPL", "0000320193", "Apple Inc.")
    assert (apple["sic"], apple["sic_description"], apple["sector"], apple["exchange"]) == (
        None,
        None,
        None,
        None,
    )
    assert {store.get_entity(t)["cik"] for t in ("BRK-B", "BRK-A")} == {"0001067983"}
    assert store.get_entity("ACME")["cik"] == "0000999001"


@respx.mock
def test_load_ticker_map_reads_a_list_passes_over_bad_rows_and_refuses_garbage(
    settings: Settings, store: Store, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.WARNING, logger=EDGAR_LOGGER)
    rows = list(doc(TICKERS).values())
    odd = [
        *rows,
        {"cik_str": 1, "ticker": ""},
        {"ticker": "NOCIK"},
        {"cik_str": "x", "ticker": "BADCIK"},
        "text",
        None,
    ]
    # a CIK as text, a padded ticker, no title
    odd.append({"cik_str": "0000999003", "ticker": " exca ", "title": ""})
    respx.get(TICKERS_URL).mock(
        side_effect=[
            httpx.Response(200, json=odd),
            httpx.Response(200, json={}),
            httpx.Response(200, json=[{"ticker": ""}, {"cik_str": 5}]),
            httpx.Response(200, json="tickers"),
            httpx.Response(200, text="<html>busy</html>"),
        ]
    )

    async def go() -> None:
        async with client(settings, store) as http:
            assert await edgar.load_ticker_map(http, store, max_age_hours=0) == 7
            stamp = store.kv_get("sec:tickers:loaded_at")
            for message in (
                "carries no ticker",
                "none of its 2 records",
                "neither an object nor a list",
                "not JSON",
            ):
                with pytest.raises(EdgarError, match=message) as caught:
                    await edgar.load_ticker_map(http, store, max_age_hours=0)
                assert caught.value.url == TICKERS_URL
            assert store.kv_get("sec:tickers:loaded_at") == stamp  # a failed load is not recorded as a load

    run(go())
    assert "5 of 12 records could not be read" in caplog.text
    assert store.entity_count() == 7
    extra = store.get_entity("EXCA")
    assert extra is not None and (extra["cik"], extra["name"]) == ("0000999003", None)


@respx.mock
def test_a_ticker_that_changes_hands_loses_the_previous_classification(settings: Settings, store: Store):
    before = doc(TICKERS)
    after = json.loads(json.dumps(before))
    # ACME now names another registrant
    after["4"] = {"cik_str": 1045810, "ticker": "ACME", "title": "NVIDIA CORP"}
    respx.get(TICKERS_URL).mock(
        side_effect=[httpx.Response(200, json=before), httpx.Response(200, json=after)]
    )
    profile = respx.get(submissions_url("0001045810")).mock(return_value=json_body(NVIDIA))
    old_facts = {"sic": "3569", "sic_description": "General Industrial Machinery", "sector": "industrials"}

    async def go() -> dict[str, Any] | None:
        async with client(settings, store) as http:
            await edgar.load_ticker_map(http, store)
            store.put_entities(
                [
                    {"ticker": "ACME", "exchange": "NYSE", **old_facts},
                    {"ticker": "AAPL", "sic": "3571", "sector": "technology", "exchange": "Nasdaq"},
                ]
            )
            await edgar.load_ticker_map(http, store, max_age_hours=0)
            moved = store.get_entity("ACME")
            assert (moved["cik"], moved["name"]) == ("0001045810", "NVIDIA CORP")
            assert (moved["sic"], moved["sic_description"], moved["sector"], moved["exchange"]) == (
                "",
                "",
                "",
                "",
            )
            kept = store.get_entity("AAPL")  # same registrant as before: nothing is touched
            assert (kept["sic"], kept["sector"], kept["exchange"]) == ("3571", "technology", "Nasdaq")
            assert profile.call_count == 0
            return await edgar.lookup_ticker(http, store, "ACME")

    row = run(go())
    assert profile.call_count == 1
    assert row is not None and (row["cik"], row["sic"], row["sector"]) == ("0001045810", "3674", "technology")
    assert row["sic_description"] == "Semiconductors & Related Devices"


@respx.mock
def test_lookup_ticker_loads_the_map_and_fills_the_classification_once(settings: Settings, store: Store):
    tickers = respx.get(TICKERS_URL).mock(return_value=json_body(TICKERS))
    profile = respx.get(submissions_url("0000320193")).mock(return_value=json_body(APPLE))

    async def go() -> list[dict[str, Any] | None]:
        async with client(settings, store) as http:
            return [await edgar.lookup_ticker(http, store, symbol) for symbol in ("aapl", "AAPL", " Aapl ")]

    first, second, third = run(go())
    assert first is not None
    assert {
        k: first[k] for k in ("ticker", "cik", "name", "sic", "sic_description", "sector", "exchange")
    } == {
        "ticker": "AAPL",
        "cik": "0000320193",
        "name": "Apple Inc.",
        "sic": "3571",
        "sic_description": "Electronic Computers",
        "sector": "technology",
        "exchange": "Nasdaq",
    }
    assert second == first and third == first
    assert tickers.call_count == 1 and profile.call_count == 1  # two requests for three lookups
    assert sec_request_is_identified(tickers.calls.last.request, settings)
    assert sec_request_is_identified(profile.calls.last.request, settings)


@respx.mock
def test_lookup_ticker_finds_share_classes_under_any_spelling(settings: Settings, store: Store):
    respx.get(TICKERS_URL).mock(return_value=json_body(TICKERS))
    profile = respx.get(submissions_url("0001067983")).mock(return_value=json_body(BERKSHIRE))

    async def go() -> dict[str, dict[str, Any] | None]:
        async with client(settings, store) as http:
            symbols = ("BRK.B", "brk-b", "BRK/B", "Brk B", "BRK.A", "BRK-A")
            return {symbol: await edgar.lookup_ticker(http, store, symbol) for symbol in symbols}

    rows = run(go())
    for symbol, row in rows.items():
        assert row is not None, symbol
        assert row["ticker"] == ("BRK-A" if symbol.upper().endswith("A") else "BRK-B")
        assert (row["cik"], row["sic"], row["sector"], row["exchange"]) == (
            "0001067983",
            "6331",
            "financials",
            "NYSE",
        )
    assert profile.call_count == 1  # one profile serves both classes and every spelling


@respx.mock
def test_lookup_ticker_prefers_the_spelling_as_given(settings: Settings, store: Store):
    store.kv_set("sec:tickers:loaded_at", iso(utcnow()))
    store.put_entities(
        [
            {
                "ticker": "BRK.B",
                "cik": "0001067983",
                "sic": "6331",
                "sector": "financials",
                "name": "as written by a bot",
            },
            {
                "ticker": "BRK-B",
                "cik": "0001067983",
                "sic": "6331",
                "sector": "financials",
                "name": "as written by SEC",
            },
        ]
    )

    async def go() -> list[str]:
        async with client(settings, store) as http:  # no route is mocked: any request would fail the test
            rows = [await edgar.lookup_ticker(http, store, symbol) for symbol in ("BRK.B", "BRK-B", "brk/b")]
            return [row["name"] for row in rows if row is not None]

    assert run(go()) == ["as written by a bot", "as written by SEC", "as written by SEC"]


@respx.mock
def test_lookup_ticker_unknown_symbol_is_none(settings: Settings, store: Store):
    tickers = respx.get(TICKERS_URL).mock(return_value=json_body(TICKERS))

    async def go() -> list[dict[str, Any] | None]:
        async with client(settings, store) as http:
            blank = [await edgar.lookup_ticker(http, store, symbol) for symbol in ("", "   ")]
            assert tickers.call_count == 0  # nothing to look up: nothing is fetched
            return blank + [
                await edgar.lookup_ticker(http, store, symbol) for symbol in ("ZZZZ", "ZZZZ", "N/A")
            ]

    assert run(go()) == [None] * 5
    assert tickers.call_count == 1  # the map is fresh after the first miss


@respx.mock
def test_lookup_ticker_returns_an_issuer_without_a_classification_as_it_is(
    settings: Settings, store: Store, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.WARNING, logger=EDGAR_LOGGER)
    respx.get(TICKERS_URL).mock(return_value=json_body(TICKERS))
    unclassified = dict(doc(FUND), cik="0000999002")  # a real profile without SIC, under the synthetic CIK
    no_sic = respx.get(submissions_url("0000999002")).mock(
        return_value=httpx.Response(200, json=unclassified)
    )
    no_profile = respx.get(submissions_url("0000999001")).mock(
        return_value=json_body(UNKNOWN_CIK_BODY, status=404)
    )

    async def go() -> tuple[list[dict[str, Any] | None], list[dict[str, Any] | None]]:
        async with client(settings, store) as http:
            fund = [await edgar.lookup_ticker(http, store, "EXBT") for _ in range(3)]
            missing = [await edgar.lookup_ticker(http, store, "ACME") for _ in range(2)]
            assert http.blocked_for("data.sec.gov") == 0
            return fund, missing

    fund, missing = run(go())
    for row in fund:
        assert row is not None and (row["cik"], row["sic"], row["sector"]) == ("0000999002", None, None)
    assert no_sic.call_count == 1  # the profile, though empty, is cached
    for row in missing:
        assert row is not None and (row["cik"], row["sic"], row["sector"]) == ("0000999001", None, None)
    assert no_profile.call_count == 2  # a missing profile is asked for again next time
    assert "no EDGAR profile for the issuer of ACME" in caplog.text


@respx.mock
def test_lookup_ticker_computes_a_missing_sector_without_a_request(settings: Settings, store: Store):
    store.kv_set("sec:tickers:loaded_at", iso(utcnow()))
    store.put_entities(
        [
            {"ticker": "EXBT", "cik": "0000999002", "sic": "2834"},
            {"ticker": "GOVT", "cik": "0000999005", "sic": "9995"},  # a SIC code no sector covers
            {"ticker": "NOCIK"},
        ]
    )

    async def go() -> list[dict[str, Any] | None]:
        async with client(settings, store) as http:  # no route is mocked: any request would fail the test
            return [await edgar.lookup_ticker(http, store, symbol) for symbol in ("EXBT", "GOVT", "NOCIK")]

    pharma, unclassified, bare = run(go())
    assert pharma is not None and (pharma["sic"], pharma["sector"]) == ("2834", "healthcare")
    assert store.get_entity("EXBT")["sector"] == "healthcare"
    assert unclassified is not None and (unclassified["sic"], unclassified["sector"]) == ("9995", None)
    assert bare is not None and (bare["cik"], bare["sic"], bare["sector"]) == (None, None, None)


@respx.mock
def test_lookup_ticker_serves_the_stored_row_when_the_refresh_fails(
    settings: Settings, store: Store, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.WARNING, logger=EDGAR_LOGGER)
    store.put_entities(
        [{"ticker": "AAPL", "cik": "0000320193", "name": "Apple Inc.", "sic": "3571", "sector": "technology"}]
    )
    tickers = respx.get(TICKERS_URL).mock(
        side_effect=[
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, text="<html>busy</html>"),
            httpx.Response(200, text="<html>busy</html>"),
            httpx.Response(403, text="Undeclared Automated Tool"),
        ]
    )

    async def go() -> None:
        async with client(settings, store, retries=0) as http:
            known = await edgar.lookup_ticker(http, store, "AAPL")  # a server error: the stored row
            assert known is not None and (known["cik"], known["sector"]) == ("0000320193", "technology")
            assert (await edgar.lookup_ticker(http, store, "AAPL"))["sic"] == "3571"  # not asked again
            with pytest.raises(EdgarError, match="not asked for again until"):  # nothing stored for it
                await edgar.lookup_ticker(http, store, "ZZZZ")
            assert tickers.call_count == 1
            store.kv_set("sec:tickers:unanswered_at", iso(utcnow() - timedelta(minutes=6)))
            # an answer that is not the file is no reason to wait: the next lookup asks again
            assert (await edgar.lookup_ticker(http, store, "AAPL"))["sic"] == "3571"
            with pytest.raises(EdgarError):  # nothing stored for it: the failure is the answer
                await edgar.lookup_ticker(http, store, "ZZZZ")
            assert tickers.call_count == 3
            assert (await edgar.lookup_ticker(http, store, "AAPL"))["sic"] == "3571"  # refused: 403
            assert http.blocked_for("www.sec.gov") > 600
            # cooling down: the host is not asked, and the stored row is still served
            assert (await edgar.lookup_ticker(http, store, "AAPL"))["sic"] == "3571"
            with pytest.raises(HostBlocked):
                await edgar.lookup_ticker(http, store, "ZZZZ")

    run(go())
    assert tickers.call_count == 4
    assert store.kv_get("sec:tickers:loaded_at") is None
    assert caplog.text.count("SEC ticker file could not be refreshed") == 5
    assert settings.sec_user_agent not in caplog.text  # the contact declaration never reaches the log


@respx.mock
@pytest.mark.parametrize(
    "answer",
    [
        lambda: httpx.Response(302, headers={"Location": "https://www.sec.gov/challenge"}),
        lambda: httpx.Response(301, headers={"Location": "https://example.org/"}),
        lambda: httpx.Response(503, text="unavailable"),
    ],
    ids=["302", "301", "503"],
)
def test_a_ticker_file_answered_by_a_redirect_or_a_server_error_is_not_asked_for_again_for_a_while(
    settings: Settings, store: Store, answer
):
    """A redirect (never followed) or a server error was asked for again for every ticker looked up, and
    each can cost an error page read for seconds: up to forty tickers a pass."""
    tickers = respx.get(TICKERS_URL).mock(side_effect=lambda request: answer())

    async def go() -> None:
        async with client(settings, store, retries=0) as http:
            with pytest.raises((HTTPError, EdgarError)):
                await edgar.lookup_ticker(http, store, "AAPL")
            with pytest.raises(EdgarError, match="not asked for again until"):
                await edgar.lookup_ticker(http, store, "MSFT")
            assert tickers.call_count == 1
            store.kv_set("sec:tickers:unanswered_at", iso(utcnow() - timedelta(minutes=6)))
            with pytest.raises((HTTPError, EdgarError)):
                await edgar.lookup_ticker(http, store, "MSFT")
            assert tickers.call_count == 2  # asked again once the five minutes are over

    run(go())


# --- the evidence itself --------------------------------------------------------------------------------
def test_recon_transcript_matches_the_fixture_files():
    exchanges = doc("recon_exchanges.json")["exchanges"]
    assert [e["n"] for e in exchanges] == list(range(1, 13))  # the whole allowance of twelve requests
    assert sorted(e["status"] for e in exchanges) == [200] * 11 + [404]
    assert {httpx.URL(e["url"]).host for e in exchanges} == {"efts.sec.gov", "data.sec.gov"}
    assert all(e["method"] == "GET" for e in exchanges)
    times = [parse_iso(e["time"]) for e in exchanges]
    gaps = [(later - earlier).total_seconds() for earlier, later in zip(times, times[1:], strict=False)]
    assert min(gaps) >= 1.5  # the allowance; the log, kept to the second, shows 10 seconds and more
    assert (times[0], times[-1]) == (parse_iso("2026-12-13T05:20:54Z"), parse_iso("2026-12-13T05:27:56Z"))
    for exchange in exchanges:
        # neither host offers cache validators, which is why no request of the client is conditional
        names = set(exchange["response_headers"]) | set(exchange["other_response_header_names"])
        assert not names & {"etag", "last-modified", "cache-control", "expires"}
        assert exchange["response_headers"]["content-type"] == "application/json"
        blob = raw(exchange["fixture"])
        assert len(blob) == exchange["fixture_bytes"]
        assert hashlib.sha256(blob).hexdigest() == exchange["fixture_sha256"]
        if exchange["fixture_is"] == "byte-for-byte":
            assert (len(blob), exchange["fixture_sha256"]) == (
                exchange["body_bytes"],
                exchange["body_sha256"],
            )
        else:
            assert exchange["fixture_is"].startswith("trimmed: ") and len(blob) < exchange["body_bytes"]
    listed = {e["fixture"] for e in exchanges} | {
        "recon_exchanges.json",
        "acceptance_times.json",
        "MANIFEST.md",
    }
    synthetic = {p.name for p in FX.iterdir() if "_synthetic." in p.name}
    assert synthetic == {FEED, FEED_EMPTY, SUBMISSION, SUBMISSION_4A, TICKERS}
    assert {p.name for p in FX.iterdir() if not p.name.startswith(".")} == listed | synthetic


def test_fixtures_code_and_docs_carry_no_contact_address():
    address = re.compile(rb"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
    files = [p for p in FX.iterdir() if p.is_file()]
    files += [
        ROOT / "src" / "insiderdesk" / "sources" / "edgar.py",
        ROOT / "docs" / "sources" / "sec.md",
        Path(__file__),
    ]
    for path in files:
        found = {match.decode() for match in address.findall(path.read_bytes())}
        assert all(item.endswith("@example.org") for item in found), (path.name, found)
    manifest = (FX / "MANIFEST.md").read_text(encoding="utf-8")
    for path in FX.iterdir():
        if path.is_file() and path.name not in ("MANIFEST.md", ".gitattributes"):
            assert f"`{path.name}`" in manifest, f"{path.name} is not described in MANIFEST.md"


# --- live checks: the real endpoints, only with a declared contact ----------------------------------------
APPLE_CIK = "0000320193"


@pytest.fixture
def live(tmp_path: Path) -> Iterator[tuple[Settings, Store]]:
    """The operator's real settings and a scratch database; skips unless a SEC contact is declared."""
    loaded = Settings.load()
    if not loaded.sec_contact_declared:
        pytest.skip("SEC_USER_AGENT is not set: SEC asks automated clients to declare a contact")
    store = Store(tmp_path / "live.db")
    yield loaded, store
    store.close()


def check_listed(entry: FeedEntry) -> None:
    assert entry.form in edgar.FORMS
    assert edgar.accession_nodash(entry.accession)
    assert entry.ciks and all(re.fullmatch(r"\d{10}", cik) for cik in entry.ciks)
    assert len(entry.names) == len(entry.ciks) and all(entry.names)


@pytest.mark.live
def test_live_latest_filings_feed(live: tuple[Settings, Store]):
    """Format A: the Atom feed parses, lists Form 4 and 4/A newest first, each with its filers,
    its acceptance time, its filing date and a link to its index page."""
    settings, store = live

    async def go() -> list[FeedEntry]:
        async with Http(settings, store) as http:
            return await edgar.current_feed(http, count=40)

    entries = run(go())
    if len(entries) < 2:
        pytest.skip("the feed lists fewer than two Form 4s at the moment")
    for entry in entries:
        check_listed(entry)
        assert entry.accepted_at is not None and entry.filed_date is not None
        assert entry.index_url is not None and entry.index_url.endswith(f"{entry.accession}-index.htm")
        assert entry.xml_name is None
    # every filing but the last, which the end of the page may cut, names an owner and the issuer
    assert all(len(entry.ciks) >= 2 for entry in entries[:-1])
    stamps = [entry.accepted_at for entry in entries]
    assert stamps == sorted(stamps, reverse=True)
    newest = parse_iso(stamps[0])
    assert newest is not None and utcnow() - newest < timedelta(days=5)


@pytest.mark.live
def test_live_feed_entry_is_served_under_every_filer_with_the_same_clock(live: tuple[Settings, Store]):
    """Formats A and B together: a filing the feed lists can be fetched under each of its filers,
    its header names exactly those filers, and the header's acceptance stamp, read as Eastern time,
    is the instant the feed gives with an explicit offset."""
    settings, store = live

    async def go() -> tuple[FeedEntry, list[edgar.Submission]] | None:
        async with Http(settings, store) as http:
            entries = await edgar.current_feed(http, count=40)
            if len(entries) < 3:
                return None
            entry = entries[len(entries) // 2]  # not the newest (still settling), not the last (cut)
            return entry, [await edgar.fetch_submission(http, cik, entry.accession) for cik in entry.ciks]

    result = run(go())
    if result is None:
        pytest.skip("the feed lists fewer than three Form 4s at the moment")
    entry, submissions = result
    first = submissions[0]
    assert all(submission == first for submission in submissions)  # one file, whichever folder
    assert first.accession == entry.accession
    assert first.form_type == entry.form and first.filed_date == entry.filed_date
    assert first.accepted_at == entry.accepted_at
    assert first.issuer_cik is not None and first.owner_ciks
    assert set(entry.ciks) == {first.issuer_cik, *first.owner_ciks}
    assert "<ownershipDocument>" in first.xml and first.period is not None


@pytest.mark.live
def test_live_submission_header_time_equals_the_utc_time_of_the_submissions_api(live: tuple[Settings, Store]):
    """Format B against the verified API: for Apple's newest Form 4, the header's acceptance stamp
    (read as Eastern time) must be the very instant ``acceptanceDateTime`` gives in UTC."""
    settings, store = live

    async def go() -> tuple[edgar.Issuer, FeedEntry, edgar.Submission]:
        async with Http(settings, store) as http:
            issuer, payload = await edgar.fetch_issuer(http, store, APPLE_CIK)
            newest = edgar.recent_form4s(payload, to_eastern(utcnow()).date() - timedelta(days=365))[0]
            return issuer, newest, await edgar.fetch_submission(http, issuer.cik, newest.accession)

    issuer, newest, submission = run(go())
    check_listed(newest)
    assert (issuer.cik, issuer.tickers, issuer.sic) == (APPLE_CIK, ["AAPL"], "3571")
    assert submission.accepted_at == newest.accepted_at
    assert submission.filed_date == newest.filed_date and submission.form_type == newest.form
    assert (submission.issuer_cik, submission.issuer_sic) == (issuer.cik, issuer.sic)
    assert submission.owner_ciks and newest.xml_name in [d["filename"] for d in submission.documents]
    assert "<ownershipDocument>" in submission.xml


@pytest.mark.live
def test_live_missing_submission_answers_404_and_the_host_stays_usable(live: tuple[Settings, Store]):
    settings, store = live

    async def go() -> float:
        async with Http(settings, store) as http:
            with pytest.raises(EdgarError) as caught:
                await edgar.fetch_submission(http, APPLE_CIK, "0000320193-99-999999")
            assert caught.value.status == 404
            return http.blocked_for("www.sec.gov")

    assert run(go()) == 0


@pytest.mark.live
def test_live_efts_pages_through_a_business_day(live: tuple[Settings, Store]):
    """The verified endpoint again, against drift: paging, page size and what a hit carries."""
    settings, store = live
    today = to_eastern(utcnow()).date()

    async def go() -> tuple[date, list[FeedEntry], int, list[FeedEntry]]:
        async with Http(settings, store) as http:
            for days_back in range(1, 8):  # the most recent day with filings: skips weekends and holidays
                day = today - timedelta(days=days_back)
                first, total = await edgar.search_form4(http, day, day)
                if total:
                    break
            second = (await edgar.search_form4(http, day, day, offset=100))[0] if total > 100 else []
            return day, first, total, second

    day, first, total, second = run(go())
    assert total >= len(first) > 0
    for entry in (*first, *second):
        check_listed(entry)
        assert entry.filed_date == day.isoformat() and entry.xml_name and entry.accepted_at is None
    assert not {e.accession for e in first} & {e.accession for e in second}
    if total > 100:
        assert len(first) == 100 and len(second) == min(100, total - 100)


@pytest.mark.live
def test_live_ticker_file_and_lookup(live: tuple[Settings, Store]):
    """Format C: the ticker file loads, and tickers resolve to the registrants verified on data.sec.gov."""
    settings, store = live

    async def go() -> tuple[int, int, list[dict[str, Any] | None]]:
        async with Http(settings, store) as http:
            loaded = await edgar.load_ticker_map(http, store)
            again = await edgar.load_ticker_map(http, store)
            symbols = ("AAPL", "NVDA", "BRK.B", "BRK-A", "ZZZZZZZZ")
            return loaded, again, [await edgar.lookup_ticker(http, store, symbol) for symbol in symbols]

    loaded, again, (apple, nvidia, class_b, class_a, unknown) = run(go())
    assert loaded > 5000 and again == 0 and store.entity_count() >= loaded
    assert apple is not None and (apple["cik"], apple["sic"], apple["sector"]) == (
        APPLE_CIK,
        "3571",
        "technology",
    )
    assert nvidia is not None and (nvidia["cik"], nvidia["sic"]) == ("0001045810", "3674")
    assert class_b is not None and class_a is not None
    assert class_b["cik"] == class_a["cik"] == "0001067983" and class_b["sector"] == "financials"
    assert unknown is None
