"""House Clerk source: the index and search parsers against the captures, and the client against a
replay of the site.

Offline, with one exception: the test marked ``live`` (deselected by default) sends the three
request shapes to the real site. The fixtures were captured on 2026-12-13
(``tests/fixtures/house/MANIFEST.md``). Time is pinned; nothing depends on the wall clock.
"""

from __future__ import annotations

import asyncio
import collections
import html as html_lib
import inspect
import io
import json
import logging
import re
import threading
import zipfile
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest
import respx

from helpers import FIXTURES, no_sleep, run
from insiderdesk import http as http_layer
from insiderdesk.config import Settings
from insiderdesk.http import HostBlocked, Http
from insiderdesk.models import SRC_HOUSE
from insiderdesk.sources import house, house_pdf
from insiderdesk.sources.house import (
    HouseClerk,
    HouseError,
    HouseNotFound,
    HouseParseError,
    index_url,
    parse_index,
    parse_ptr_url,
    parse_search,
    ptr_url,
    read_index_zip,
    split_search_name,
    years_to_watch,
)
from insiderdesk.sources.ptr import ReportRef
from insiderdesk.sources.senate import SenateEFD
from insiderdesk.store import Store
from insiderdesk.timeutil import iso, parse_iso

HOUSE = FIXTURES / "house"
NOW = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)  # Sunday 00:00 in Washington
SINCE = date(2026, 11, 13)  # 44 PTRs of the 2026 index were filed from this day on
SUMMER = date(2026, 7, 1)  # early enough for the three documents of the small site

SEARCH_2026 = (HOUSE / "search" / "member_2026_all.html").read_bytes()
SEARCH_CA16 = (HOUSE / "search" / "member_2026_CA16.html").read_bytes()
EMPTY_TABLE = (HOUSE / "search" / "member_2027_empty.html").read_bytes()
INDEX_ZIP = {year: (HOUSE / "index" / f"{year}FD.zip").read_bytes() for year in (2025, 2026)}
IIS_404 = (HOUSE / "index" / "2027FD.zip.404.html").read_bytes()
# The three documents of the CA16 search fixture, oldest first: filed 2026-07-27, 2026-11-30 (on
# paper) and 2026-12-03.
CA16 = ("20034736", "9116426", "20037958")


# --- helpers ------------------------------------------------------------------------------------------
def golden(path: str) -> dict:
    return json.loads((HOUSE / "expected" / path).read_text(encoding="utf-8"))


def header_of(dump: str, name: str) -> str:
    text = (HOUSE / "headers" / dump).read_text(encoding="utf-8")
    return re.search(rf"(?mi)^{name}: (.+?)\s*$", text).group(1)


INDEX_MODIFIED = {
    year: header_of(f"{year}FD.zip.GET.200.headers.txt", "last-modified") for year in (2025, 2026)
}
INDEX_ETAG = {year: header_of(f"{year}FD.zip.GET.200.headers.txt", "etag") for year in (2025, 2026)}


def index_rows(year: int) -> house.Rows:
    return parse_index(INDEX_ZIP[year], year)


def index_lines(year: int) -> dict[str, str]:
    """DocID -> the raw TXT line of that document in the fixture index."""
    with zipfile.ZipFile(io.BytesIO(INDEX_ZIP[year])) as archive:
        text = archive.read(f"{year}FD.txt").decode("utf-8")
    return {line.rsplit("\t", 1)[1]: line for line in text.split("\r\n")[1:] if line}


def index_zip(year: int, lines: list[str], *, members: dict[str, bytes] | None = None) -> bytes:
    """A ZIP in the layout of the site's: ``{year}FD.txt`` (the header and ``lines``) and ``{year}FD.xml``."""
    text = "\r\n".join(["\t".join(house.INDEX_COLUMNS), *lines]) + "\r\n"
    files = {f"{year}FD.txt": text.encode("utf-8"), f"{year}FD.xml": b"\xef\xbb\xbf<FinancialDisclosure />"}
    if members is not None:
        files = members
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return out.getvalue()


def search_rows_html(body: bytes) -> dict[str, str]:
    """DocID -> the ``<tr>`` block of that document in a search answer, as the site wrote it."""
    blocks = re.findall(r'[ \t]*<tr role="row">\s*<td.*?</tr>\r?\n', body.decode("utf-8"), flags=re.S)
    return {re.search(r"/(\d+)\.pdf", block).group(1): block for block in blocks}


def search_page(blocks: list[str]) -> bytes:
    """A search answer with exactly these ``<tr>`` blocks, in the frame of the site's empty answer."""
    head, tail = EMPTY_TABLE.decode("utf-8").split("<tbody>\r\n")
    return (head + "<tbody>\r\n" + "".join(blocks) + tail).encode("utf-8")


def search_block(row: dict, *, label: str = "PTR Original", directory: str = "ptr-pdfs") -> str:
    """The ``<tr>`` block the site would print for an index row (the link text rule of section 3.3)."""
    prefix = f"{row['Prefix']}. " if row["Prefix"] else ""
    suffix = f"{row['Suffix']}." if row["Suffix"] else ""
    name = html_lib.escape(f"{row['Last']}, {prefix}{row['First']} {suffix}", quote=False)
    return (
        '                    <tr role="row">\r\n'
        '                        <td data-label="Name" class="memberName">\r\n'
        f'                            <a href="public_disc/{directory}/{row["Year"]}/{row["DocID"]}.pdf" '
        f'target="_blank">{name}</a>\r\n'
        "                        </td>\r\n"
        f'                        <td data-label="Office">{row["StateDst"]}</td>\r\n'
        f'                        <td data-label="Filing Year">{row["Year"]}</td>\r\n'
        f'                        <td data-label="Filing">{label}</td>\r\n'
        "                    </tr>\r\n"
    )


def search_2025() -> bytes:
    """What the 2025 search answered on 2026-12-13, rebuilt from the index: every PTR but DocID 20029046."""
    return search_page(
        [
            search_block(row)
            for row in index_rows(2025)
            if row["FilingType"] == "P" and row["DocID"] != "20029046"
        ]
    )


class FakeSite:
    """The three endpoints, replayed from the captures of 2026-12-13 (docs/sources/house.md, 2 to 4)."""

    def __init__(self, router: respx.MockRouter) -> None:
        self.log: list[str] = []  # "POST search 2026", "GET index 2026", "GET ptr 2026/20037958"
        self.requests: list[httpx.Request] = []
        self.search: dict[int, bytes] = {2026: SEARCH_2026, 2025: search_2025()}  # other years: no rows
        self.index: dict[int, tuple[bytes, str]] = {
            year: (INDEX_ZIP[year], INDEX_MODIFIED[year]) for year in (2025, 2026)
        }
        self.pdfs: dict[tuple[int, str], bytes] = {}
        self.canned: dict[str, object] = {}  # log key -> factory of an answer that replaces the site's
        router.post(house.SEARCH_URL).mock(side_effect=self._search)
        router.get(
            url__regex=r"^https://disclosures-clerk\.house\.gov/public_disc/financial-pdfs/(?P<year>\d{4})FD\.zip$"
        ).mock(side_effect=self._index)
        router.get(
            url__regex=r"^https://disclosures-clerk\.house\.gov/public_disc/ptr-pdfs/(?P<year>\d{4})/(?P<doc_id>\d+)\.pdf$"
        ).mock(side_effect=self._pdf)

    def _seen(self, key: str, request: httpx.Request) -> httpx.Response | None:
        self.log.append(key)
        self.requests.append(request)
        return self.canned[key]() if key in self.canned else None

    def _search(self, request: httpx.Request) -> httpx.Response:
        form = dict(parse_qsl(request.content.decode(), keep_blank_values=True))
        year = int(form["FilingYear"])
        canned = self._seen(f"POST search {year}", request)
        if canned is not None:
            return canned
        return httpx.Response(
            200,
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "max-age=0, no-cache, no-store",
            },
            content=self.search.get(year, EMPTY_TABLE),
        )

    def _index(self, request: httpx.Request, year: str) -> httpx.Response:
        canned = self._seen(f"GET index {year}", request)
        if canned is not None:
            return canned
        if int(year) not in self.index:
            return httpx.Response(
                404, headers={"Content-Type": "text/html", "Cache-Control": "max-age=43200"}, content=IIS_404
            )
        body, modified = self.index[int(year)]
        headers = {
            "Last-Modified": modified,
            "ETag": INDEX_ETAG.get(int(year), '"0:0"'),
            "Cache-Control": "max-age=12714",
        }
        since = request.headers.get("if-modified-since")  # If-None-Match is ignored, as on the site
        if since is not None and parsedate_to_datetime(since) >= parsedate_to_datetime(modified):
            return httpx.Response(304, headers=headers)
        return httpx.Response(
            200, headers={"Content-Type": "application/x-zip-compressed", **headers}, content=body
        )

    def _pdf(self, request: httpx.Request, year: str, doc_id: str) -> httpx.Response:
        canned = self._seen(f"GET ptr {year}/{doc_id}", request)
        if canned is not None:
            return canned
        body = self.pdfs.get((int(year), doc_id))
        if body is None:
            return httpx.Response(
                404, headers={"Content-Type": "text/html", "Cache-Control": "max-age=604800"}, content=IIS_404
            )
        dump = f"ptr_{doc_id}.pdf.GET.200.headers.txt"
        return httpx.Response(
            200,
            headers={
                "Content-Type": "application/pdf",
                "Last-Modified": header_of(dump, "last-modified"),
                "ETag": header_of(dump, "etag"),
                "Accept-Ranges": "bytes",
            },
            content=body,
        )

    def small(self, search: tuple[str, ...] = CA16, index: tuple[str, ...] = CA16) -> None:
        """Shrink 2026 to the three CA16 documents; 2025 has no search rows and no index."""
        blocks = search_rows_html(SEARCH_CA16)
        lines = index_lines(2026)
        self.search = {2026: search_page([blocks[doc_id] for doc_id in search])}
        self.index = {2026: (index_zip(2026, [lines[doc_id] for doc_id in index]), INDEX_MODIFIED[2026])}

    def form(self, position: int) -> dict[str, str]:
        return dict(parse_qsl(self.requests[position].content.decode(), keep_blank_values=True))


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def site():
    with respx.mock(assert_all_called=False) as router:
        yield FakeSite(router)


def drive(settings: Settings, store: Store | None, scenario, *, clock=None):
    """Run ``scenario(client, http)`` with a fresh HTTP layer and client: the same as a new process."""

    async def go():
        async with Http(settings, store, sleep=no_sleep) as http:
            return await scenario(HouseClerk(http, settings, store, now=clock or Clock()), http)

    return run(go())


def answer(status: int, body: bytes = b"", **headers: str):
    return lambda: httpx.Response(
        status, headers={name.replace("_", "-"): value for name, value in headers.items()}, content=body
    )


def stored_ref(doc_id: str, year: int = 2026, **changes) -> ReportRef:
    """The reference ``discover`` builds for a document of the fixture index."""
    row = next(r for r in index_rows(year) if r["DocID"] == doc_id)
    fields = {
        "source": SRC_HOUSE,
        "report_id": doc_id,
        "url": f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc_id}.pdf",
        "filer_name": f"{row['First']} {row['Last']}",
        "filing_date": row["filing_date_iso"],
        "first_name": row["First"],
        "last_name": row["Last"],
        "state_district": row["StateDst"],
        "paper": len(doc_id) == 7,
        "extra": {"year": year},
    }
    fields.update(changes)
    return ReportRef(**fields)


# --- the yearly index ---------------------------------------------------------------------------------
@pytest.mark.parametrize("year", [2025, 2026])
def test_index_fixture_parses_to_the_facts_of_its_golden(year: int):
    expected = golden(f"index/{year}FD.json")
    rows = index_rows(year)
    assert rows.skipped == 0 and rows.warnings == []
    assert list(rows[0])[:9] == expected["txt"]["header"] == list(house.INDEX_COLUMNS)
    assert len(rows) == expected["txt"]["data_rows"]
    counts = collections.Counter(row["DocID"] for row in rows)
    assert len(counts) == expected["distinct_doc_ids"]
    assert {doc_id: n for doc_id, n in counts.items() if n > 1} == expected["duplicated_doc_ids"]
    assert dict(collections.Counter(row["FilingType"] for row in rows)) == expected["filing_type_counts"]
    assert sum(row["FilingDate"] == "" for row in rows) == expected["rows_with_empty_filing_date"]
    assert sum(row["StateDst"] == "" for row in rows) == expected["rows_with_empty_state_dst"]
    assert all((row["filing_date_iso"] is None) == (row["FilingDate"] == "") for row in rows)
    assert all(row["Year"] == str(year) for row in rows)
    assert (
        dict(collections.Counter((row["filing_date_iso"] or "")[:4] for row in rows))
        == expected["filing_date_year_counts"]
    )

    ptrs = [row for row in rows if row["FilingType"] == "P"]
    assert len(ptrs) == expected["ptr"]["rows"]
    assert sum(house.is_efiled(row["DocID"]) for row in ptrs) == expected["ptr"]["electronic_8_digit_doc_id"]
    assert sum(len(row["DocID"]) == 7 for row in ptrs) == expected["ptr"]["paper_7_digit_doc_id"]
    assert min(row["filing_date_iso"] for row in ptrs) == expected["ptr"]["min_filing_date"]
    assert max(row["filing_date_iso"] for row in ptrs) == expected["ptr"]["max_filing_date"]
    by_month = {
        month: {"total": 0, "electronic": 0, "paper": 0} for month in expected["ptr"]["by_filing_month"]
    }
    for row in ptrs:
        by_month[row["filing_date_iso"][:7]]["total"] += 1
        by_month[row["filing_date_iso"][:7]]["electronic" if house.is_efiled(row["DocID"]) else "paper"] += 1
    assert by_month == expected["ptr"]["by_filing_month"]
    filers = {(row["Last"], row["First"], row["StateDst"]) for row in ptrs}
    assert len(filers) == expected["ptr"]["distinct_filers_by_last_first_statedst"]
    with zipfile.ZipFile(io.BytesIO(INDEX_ZIP[year])) as archive:
        members = [{"name": info.filename, "size": info.file_size} for info in archive.infolist()]
    assert members == expected["zip_members"]
    text = read_index_zip(INDEX_ZIP[year], year)
    assert expected["txt"]["member"] == f"{year}FD.txt" and len(text) == expected["zip_members"][0]["size"]
    facts = tuple(expected["txt"][key] for key in ("encoding", "bom", "line_ending", "delimiter"))
    assert facts == ("utf-8", False, "CRLF", "TAB")
    assert not text.startswith(b"\xef\xbb\xbf") and text.count(b"\n") == text.count(b"\r\n") == len(rows) + 1
    assert all(line.count(b"\t") == 8 for line in text.split(b"\r\n")[:-1])
    assert text.decode("utf-8")
    paper = expected["ptr"]["paper_7_digit_doc_id"]
    assert expected["ptr"]["paper_share_pct"] == round(100 * paper / len(ptrs), 1)

    by_doc = {row["DocID"]: row for row in rows}
    for sample in expected["sample_rows"]:
        row = by_doc[sample["DocID"]]
        for column in ("FilingType", "StateDst", "Year", "FilingDate"):
            assert row[column] == sample[column]
        assert row["filing_date_iso"] == sample["filing_date_iso"]
        if sample["FilingType"] == "P":
            assert ptr_url(year, row["DocID"]) == sample["pdf_url"]
            assert (not house.is_efiled(row["DocID"])) is sample["ptr_is_paper"]


def test_the_index_is_read_from_the_txt_bytes_or_from_the_whole_zip():
    text = read_index_zip(INDEX_ZIP[2026], 2026)
    assert text.startswith(b"Prefix\tLast\tFirst\tSuffix\tFilingType\tStateDst\tYear\tFilingDate\tDocID\r\n")
    assert read_index_zip(INDEX_ZIP[2026]) == text
    assert parse_index(text, 2026) == parse_index(INDEX_ZIP[2026], 2026)
    assert len(text) == golden("index/2026FD.json")["zip_members"][0]["size"]


def test_quotes_inside_a_name_are_data_and_never_swallow_a_line():
    """The fixture has double quotes inside ``First``; a reader that honours quotes would merge lines."""
    quoted = [row for row in index_rows(2026) if '"' in row["First"]]
    assert len(quoted) == 7 and all(row["First"].count('"') == 2 for row in quoted)

    lines = [
        'Hon.\tO"Stray\tFirst One\t\tP\tCA11\t2026\t12/1/2026\t20030001',
        "Hon.\tPlain\tSecond\tJr\tP\tCA12\t2026\t12/2/2026\t20030002",
        'Mr.\t"Lead\tThird "Nick\t\tC\tTX01\t2026\t1/5/2026\t10030003',
    ]
    rows = parse_index(index_zip(2026, lines), 2026)
    assert [row["DocID"] for row in rows] == ["20030001", "20030002", "10030003"]
    assert (rows[0]["Last"], rows[2]["Last"], rows[2]["First"]) == ('O"Stray', '"Lead', 'Third "Nick')
    assert [row["filing_date_iso"] for row in rows] == ["2026-12-01", "2026-12-02", "2026-01-05"]
    assert rows.skipped == 0


def test_a_malformed_index_row_is_left_out_and_counted_and_the_rest_is_read():
    good = "Hon.\tLast\tFirst\t\tP\tCA11\t2026\t12/1/2026\t20030001"
    lines = [
        good,
        "Hon.\tLast\tFirst\t\tP\tCA11\t2026\t12/1/2026",  # eight fields
        "Hon.\tLast\tFirst\t\tP\tCA11\t2026\t12/1/2026\t20030002\textra",  # ten fields
        "Hon.\tLast\tFirst\t\tP\tCA11\t2026\t12/1/2026\tABC",  # no numeric DocID
        "Hon.\tLast\tFirst\t\tP\tCA11\t2025\t12/1/2025\t20030003",  # another year
        "",  # an empty line in the middle
        "Hon.\tLast\tFirst\t\tP\tCA11\t2026\t13/45/2026\t20030004",  # kept: the date is not a date
        "Hon.\tLast\tFirst\t\tW\t\t2026\t\t8200",  # kept: some rows have no district and no date
    ]
    rows = parse_index(index_zip(2026, lines), 2026)
    assert [row["DocID"] for row in rows] == ["20030001", "20030004", "8200"]
    assert rows.skipped == 5
    assert [row["filing_date_iso"] for row in rows] == ["2026-12-01", None, None]
    assert len(rows.warnings) == 6 and "13/45/2026" in rows.warnings[-1]
    assert sum("was left out" in w for w in rows.warnings) == 5

    data = (
        "\t".join(house.INDEX_COLUMNS).encode()
        + b"\r\n"
        + good.encode()
        + b"\r\nHon.\tL\xff\tF\t\tP\t\t2026\t\t1\r\n"
    )
    rows = parse_index(data, 2026)
    assert len(rows) == 1 and rows.skipped == 1 and "not UTF-8" in rows.warnings[0]


@pytest.mark.parametrize(
    "data, problem",
    [
        (b"", "does not start with the nine column names"),
        (
            b"\xef\xbb\xbfPrefix\tLast\tFirst\tSuffix\tFilingType\tStateDst\tYear\tFilingDate\tDocID\r\n",
            "nine column",
        ),
        (
            b"Prefix\tLast\tFirst\tSuffix\tFilingType\tStateDst\tYear\tFilingDate\tDocID\nA\tB\n",
            "nine column",
        ),
        (b"Prefix,Last,First,Suffix,FilingType,StateDst,Year,FilingDate,DocID\r\n", "nine column"),
        (b"<html><body>Not found</body></html>", "nine column"),
        (
            b"Prefix\tLast\tFirst\tSuffix\tFilingType\tStateDst\tYear\tFilingDate\tDocID\r\nonly one field\r\n",
            "none of the 1 lines",
        ),
    ],
)
def test_a_file_that_is_not_the_index_is_refused_as_a_whole(data: bytes, problem: str):
    with pytest.raises(HouseParseError, match=problem):
        parse_index(data, 2026)


def test_an_index_with_the_header_and_no_rows_is_an_empty_index():
    rows = parse_index(index_zip(2027, []), 2027)
    assert rows == [] and rows.skipped == 0 and rows.warnings == []


def test_the_zip_guards(monkeypatch):
    line = "Hon.\tLast\tFirst\t\tP\tCA11\t2026\t12/1/2026\t20030001"
    text = ("\t".join(house.INDEX_COLUMNS) + "\r\n" + line + "\r\n").encode()
    assert read_index_zip(index_zip(2026, [line]), 2026) == text
    assert read_index_zip(index_zip(2026, [], members={"2026FD.txt": text})) == text  # the XML is not needed

    many = {f"{2020 + n}FD.txt": text for n in range(5)}
    cases = [
        (many, None, "has 5 members"),
        ({"2026FD.txt": text, "readme.txt": b"x"}, None, "unexpected member in the index ZIP: 'readme.txt'"),
        ({"../2026FD.txt": text}, None, "unexpected member"),
        ({"data/2026FD.txt": text}, None, "unexpected member"),
        ({"2026fd.txt": text}, None, "unexpected member"),
        ({"2025FD.txt": text}, 2026, "unexpected member in the index ZIP: '2025FD.txt'"),
        ({"2026FD.txt": text, "2025FD.xml": b"x"}, None, "does not hold one TXT of one year"),
        ({"2026FD.xml": b"<x/>"}, None, "does not hold one TXT of one year"),
        ({}, None, "does not hold one TXT of one year"),
    ]
    for members, year, problem in cases:
        with pytest.raises(HouseParseError, match=problem):
            read_index_zip(index_zip(2026, [], members=members), year)

    twice = io.BytesIO()
    with zipfile.ZipFile(twice, "w") as archive, pytest.warns(UserWarning, match="Duplicate name"):
        archive.writestr("2026FD.txt", text)
        archive.writestr("2026FD.txt", text)
    with pytest.raises(HouseParseError, match="does not hold one TXT of one year"):
        read_index_zip(twice.getvalue())

    for junk in (b"", b"PK\x03\x04 not really a zip", text, INDEX_ZIP[2026][:2000]):
        with pytest.raises(HouseParseError, match="could not be read"):
            read_index_zip(junk)

    monkeypatch.setattr(house, "MAX_INDEX_ZIP_BYTES", 1000)
    with pytest.raises(HouseParseError, match="more than the 1,000 accepted"):
        read_index_zip(INDEX_ZIP[2026])


def test_a_member_that_declares_more_than_the_limit_is_refused_without_being_unpacked(monkeypatch):
    bomb = index_zip(2026, [], members={"2026FD.txt": bytes(60 * 1024 * 1024)})  # 60 MB of zeros: about 58 KB
    assert len(bomb) < 100_000 and house.MAX_INDEX_MEMBER_BYTES == 50 * 1024 * 1024
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda *a, **k: pytest.fail("the member was opened"))
    with pytest.raises(HouseParseError, match=r"declares 62,914,560 bytes"):
        read_index_zip(bomb)
    with pytest.raises(HouseParseError, match=r"declares 62,914,560 bytes"):
        parse_index(bomb, 2026)


# --- the member search --------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name", ["member_2026_CA16", "member_2026_NV", "member_2026_AK00", "member_2027_empty"]
)
def test_search_fixture_parses_to_exactly_its_golden(name: str):
    expected = golden(f"search/{name}.json")
    rows = parse_search((HOUSE / "search" / f"{name}.html").read_bytes(), int(name.split("_")[1]))
    golden_fields = (
        "href",
        "pdf_url",
        "pdf_dir",
        "url_year",
        "doc_id",
        "office",
        "filing_year",
        "filing",
    )
    assert [{field: row[field] for field in golden_fields} for row in rows] == expected["rows"]
    assert len(rows) == expected["row_count"]
    assert rows.skipped == 0 and rows.warnings == []
    assert all(row["pdf_url"] == ptr_url(row["url_year"], row["doc_id"]) for row in rows)


def test_the_full_year_answer_lists_the_ptrs_of_the_index_and_keeps_the_site_s_quirks():
    rows = parse_search(SEARCH_2026, 2026)
    assert len(rows) == 521 and rows.skipped == 0
    assert collections.Counter(row["filing"] for row in rows) == {
        "PTR Original": 512,
        "Extension": 5,
        "New Filer": 2,
        "Termination": 2,
    }
    ptrs = [row for row in rows if row["filing"] == "PTR Original"]
    assert all(row["pdf_dir"] == "ptr-pdfs" and row["url_year"] == 2026 for row in ptrs)
    assert {row["doc_id"] for row in ptrs} == {r["DocID"] for r in index_rows(2026) if r["FilingType"] == "P"}

    by_doc = {row["DocID"]: row for row in index_rows(2026)}
    assert all(row["office"] == by_doc[row["doc_id"]]["StateDst"] for row in rows)
    shapes = collections.Counter(re.sub(r"[A-Z]{2}\d{2}", "AA99", row["office_text"]) for row in rows)
    assert shapes == {"AA99": 516, "Former Member (AA99      )": 5}  # the cell is stripped, not its inside
    assert collections.Counter(row["filing_year"] for row in rows) == {"2026": 518, "2025 - 2026": 3}
    assert rows.warnings == []  # a range that contains the year asked for is not an oddity

    # the link text gives back the four name columns of the index, for every row
    for row in rows:
        listed = by_doc[row["doc_id"]]
        assert split_search_name(row["name"]) == (
            listed["Prefix"],
            listed["Last"],
            listed["First"],
            listed["Suffix"],
        )
    assert sum(row["name"].endswith(" ") for row in rows) == 482  # no suffix: the text ends with a space


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Last, Hon.. First ", ("Hon.", "Last", "First", "")),
        ("Last, Hon.. First M. ", ("Hon.", "Last", "First M.", "")),
        ("Last, Hon.. First M. Jr.", ("Hon.", "Last", "First M.", "Jr")),
        ("Last, Hon.. First Jr..", ("Hon.", "Last", "First", "Jr.")),
        ("Two Words, First III.", ("", "Two Words", "First", "III")),
        ("Last, First ", ("", "Last", "First", "")),
        ("Last, First M.", ("", "Last", "First M.", "")),  # an initial is not a suffix
        ("Last, Mr.. First Esq.", ("Mr.", "Last", "First Esq.", "")),  # an unknown suffix is not cut off
        ("No comma here", None),
        (", Hon.. First ", None),
    ],
)
def test_split_search_name(text: str, expected):
    assert split_search_name(text) == expected


@pytest.mark.parametrize(
    "body, problem",
    [
        ((HOUSE / "search" / "candidate_2026_NV.html").read_bytes(), "does not have the columns"),
        ((HOUSE / "search" / "ViewSearch.html").read_bytes(), "not the result table"),
        ((HOUSE / "search" / "FinancialDisclosure.html").read_bytes(), "not the result table"),
        (IIS_404, "not the result table"),
        (b"", "not the result table"),
        (b'{"error": "nope"}', "not the result table"),
        (b"<html><body><h1>Access Denied</h1><p>Request blocked.</p></body></html>", "not the result table"),
        (EMPTY_TABLE + EMPTY_TABLE, "not the result table .2 tables"),
        (EMPTY_TABLE.replace(b"<tbody>", b"").replace(b"</tbody>", b""), "does not have the columns"),
        (SEARCH_CA16[: SEARCH_CA16.index(b"</tbody>")], "cut off before the end of its table"),
        (SEARCH_CA16.replace(b"public_disc/", b"https://elsewhere.example/"), "none of the 3 rows"),
        (b"\xff\xfe" + EMPTY_TABLE, "not UTF-8"),
    ],
)
def test_an_answer_that_is_not_the_table_is_an_error_and_never_no_filings(body: bytes, problem: str):
    with pytest.raises(HouseError, match=problem):
        parse_search(body, 2026)


def test_a_search_row_that_cannot_be_read_is_left_out_and_counted():
    blocks = search_rows_html(SEARCH_CA16)
    broken = blocks["9116426"].replace("public_disc/ptr-pdfs/2026/9116426.pdf", "/somewhere/else.pdf")
    rows = parse_search(search_page([blocks["20034736"], broken, blocks["20037958"]]), 2026)
    assert [row["doc_id"] for row in rows] == ["20034736", "20037958"]
    assert rows.skipped == 1 and "row 2" in rows.warnings[0]

    other_year = parse_search(SEARCH_CA16, 2027)
    assert len(other_year) == 3 and len(other_year.warnings) == 3 and other_year.skipped == 0


def test_parse_search_takes_text_as_well_as_bytes():
    assert parse_search(SEARCH_CA16.decode("utf-8"), 2026) == parse_search(SEARCH_CA16, 2026)


# --- addresses and constants --------------------------------------------------------------------------
def test_addresses():
    assert index_url(2026) == "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2026FD.zip"
    url = "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20038015.pdf"
    assert ptr_url(2026, "20038015") == url
    assert parse_ptr_url(url) == (2026, "20038015")
    assert parse_ptr_url(ptr_url(2025, "8221285")) == (2025, "8221285")
    for year, doc_id in ((2026, ""), (2026, "2003801a"), (2026, "../x"), (26, "20038015"), (2026, "２０")):
        with pytest.raises(HouseError):
            ptr_url(year, doc_id)
    with pytest.raises(HouseError):
        index_url(26)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2026/20038015.pdf",
        "http://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20038015.pdf",
        "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20038015.pdf?x=1",
        "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20038015.pdf#x",
        "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20038015.pdf/",
        "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/../2026/20038015.pdf",
        "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/26/20038015.pdf",
        "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/abc.pdf",
        "https://disclosures-clerk.house.gov//public_disc/ptr-pdfs/2026/20038015.pdf",
        "https://DISCLOSURES-CLERK.HOUSE.GOV/public_disc/ptr-pdfs/2026/20038015.pdf",
        "https://disclosures-clerk.house.gov:8443/public_disc/ptr-pdfs/2026/20038015.pdf",
        "https://disclosures-clerk.house.gov@localhost/public_disc/ptr-pdfs/2026/20038015.pdf",
        "https://disclosures-clerk.house.gov.elsewhere.example/public_disc/ptr-pdfs/2026/20038015.pdf",
        "https://elsewhere.example/public_disc/ptr-pdfs/2026/20038015.pdf",
        "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20038015.pdf\n",
        " https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20038015.pdf",
    ],
)
def test_only_the_exact_ptr_address_is_one(url: str):
    with pytest.raises(HouseError, match="not the address of a PTR document"):
        parse_ptr_url(url)


@pytest.mark.parametrize(
    "now, expected",
    [
        (datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc), (2026,)),
        (datetime(2027, 1, 1, 4, 59, tzinfo=timezone.utc), (2026,)),  # still 31 December in Washington
        (datetime(2027, 1, 1, 5, 0, tzinfo=timezone.utc), (2027, 2026)),
        (datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc), (2027, 2026)),
        (datetime(2027, 2, 1, 4, 59, tzinfo=timezone.utc), (2027, 2026)),  # 31 January, 23:59 Eastern
        (datetime(2027, 2, 1, 5, 0, tzinfo=timezone.utc), (2027,)),
        (datetime(2027, 2, 10, 12, 0, tzinfo=timezone.utc), (2027,)),
        (datetime(2027, 7, 4, 3, 0, tzinfo=timezone.utc), (2027,)),  # summer time: UTC-4
    ],
)
def test_years_to_watch(now: datetime, expected: tuple[int, ...]):
    assert years_to_watch(now) == expected


def test_the_use_notice_is_the_site_s_own_text_and_the_client_is_a_ptr_source():
    page = (HOUSE / "search" / "ViewSearch.html").read_text(encoding="utf-8")
    shown = " ".join(
        html_lib.unescape(re.search(r"<p>\s*(It is unlawful.*?)</p>", page, re.S).group(1)).split()
    )
    assert house.USE_NOTICE == shown
    assert house.USE_NOTICE.startswith("It is unlawful to use the information contained in these")
    assert house.USE_NOTICE.endswith("not required to be disclosed, has been redacted.")

    assert (
        house.HOST == "disclosures-clerk.house.gov"
        and house.BASE_URL == "https://disclosures-clerk.house.gov"
    )
    assert http_layer.HOST_MIN_INTERVAL[house.HOST] >= house.POLITE_INTERVAL == 1.0
    assert HouseClerk.source == SRC_HOUSE == "house_ptr"
    assert list(inspect.signature(HouseClerk.__init__).parameters) == list(
        inspect.signature(SenateEFD.__init__).parameters
    )
    assert issubclass(HouseNotFound, HouseError) and issubclass(HouseParseError, HouseError)
    assert house.HouseError is house_pdf.HouseError and house.HouseParseError is house_pdf.HouseParseError


def test_no_file_of_this_source_holds_a_contact_address():
    root = FIXTURES.parent.parent
    files = [
        root / "src" / "insiderdesk" / "sources" / "house.py",
        root / "src" / "insiderdesk" / "sources" / "house_pdf.py",
        Path(__file__),
        Path(__file__).with_name("test_house_pdf.py"),
    ]
    address = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")
    for path in files:
        assert address.findall(path.read_text(encoding="utf-8")) == []


# --- discover against the replayed site ---------------------------------------------------------------
def test_first_discover_asks_the_search_and_the_index_of_both_years(
    site: FakeSite, settings: Settings, store: Store
):
    refs = drive(settings, store, lambda client, http: client.discover(date(2026, 1, 1)))

    assert site.log == ["POST search 2026", "GET index 2026", "POST search 2025", "GET index 2025"]
    assert site.form(0) == {"FilingYear": "2026"} and site.form(2) == {"FilingYear": "2025"}
    assert site.requests[0].content == b"FilingYear=2026"
    assert site.requests[0].headers["content-type"] == "application/x-www-form-urlencoded"
    assert "if-modified-since" not in site.requests[1].headers  # nothing is held yet

    listed = {
        row["DocID"]: row for year in (2025, 2026) for row in index_rows(year) if row["FilingType"] == "P"
    }
    expected = {doc_id for doc_id, row in listed.items() if row["filing_date_iso"] >= "2026-01-01"}
    assert len(expected) == 512 + 5  # every PTR of 2026, and five paper ones of January listed under 2025
    assert {ref.report_id for ref in refs} == expected and len(refs) == len(expected)

    for ref in refs:
        row = listed[ref.report_id]
        assert ref.source == SRC_HOUSE and ref.amendment == 0 and ref.original_report_date is None
        assert ref.url == ptr_url(int(row["Year"]), ref.report_id)
        assert (ref.first_name, ref.last_name) == (row["First"], row["Last"])
        assert ref.filer_name == f"{row['First']} {row['Last']}"
        assert (ref.filing_date, ref.state_district) == (row["filing_date_iso"], row["StateDst"])
        assert ref.paper is (len(ref.report_id) == 7)
        assert ref.extra == {
            "year": int(row["Year"]),
            "prefix": row["Prefix"],
            "suffix": row["Suffix"],
            "in_index": True,
            "in_search": True,
            "office": ref.extra["office"],
        }
        assert row["StateDst"] in ref.extra["office"]

    order = [(ref.filing_date, int(ref.report_id)) for ref in refs]
    assert order == sorted(order, reverse=True)  # newest first, then DocID descending
    assert refs[0].filing_date == "2026-12-10" and refs[-1].filing_date == "2026-01-01"
    assert sum(ref.paper for ref in refs) == 68 + 5

    known = store.query("SELECT key, length(value) AS size FROM kv")
    assert {row["key"] for row in known} == {
        "house:search:2026",
        "house:index:2026",
        "house:checks:2026",
        "house:search:2025",
        "house:index:2025",
        "house:checks:2025",
    }
    assert max(row["size"] for row in known) < 60_000  # two years of PTRs stay well under 250 kB in all


def test_a_ref_carries_the_search_s_office_text_and_the_index_s_names(
    site: FakeSite, settings: Settings, store: Store
):
    refs = drive(settings, store, lambda client, http: client.discover(SINCE))
    by_doc = {ref.report_id: ref for ref in refs}
    assert by_doc["20037958"] == stored_ref(
        "20037958",
        extra={
            "year": 2026,
            "prefix": "Hon.",
            "suffix": "",
            "in_index": True,
            "in_search": True,
            "office": "CA16",
        },
    )
    assert by_doc["20037958"].filing_date == "2026-12-03" and by_doc["20037958"].state_district == "CA16"
    assert by_doc["9116421"].paper is True and by_doc["9116421"].extra["year"] == 2026
    offices = collections.Counter(len(ref.extra["office"]) for ref in refs)
    assert set(offices) <= {4, 26}  # "AA99" or "Former Member (AA99      )", exactly as printed


def test_a_second_discover_with_nothing_new_costs_one_small_post(
    site: FakeSite, settings: Settings, store: Store, monkeypatch
):
    parses = []
    real_parse = house.parse_search
    monkeypatch.setattr(
        house, "parse_search", lambda body, year: parses.append(year) or real_parse(body, year)
    )
    clock = Clock()

    async def scenario(client: HouseClerk, http: Http):
        first = await client.discover(SINCE)
        clock.now += timedelta(minutes=10)
        second = await client.discover(SINCE)
        clock.now += timedelta(hours=11, minutes=49)  # 11:59 after the index was asked for
        third = await client.discover(SINCE)
        return first, second, third

    first, second, third = drive(settings, store, scenario, clock=clock)
    assert site.log == [
        "POST search 2026",
        "GET index 2026",
        "POST search 2025",
        "GET index 2025",
        "POST search 2026",
        "POST search 2026",
    ]
    assert parses == [2026, 2025]  # an answer with the hash of the last one is not parsed again
    assert first == second == third and len(first) == 44  # the PTRs filed from 13 November on


def test_the_index_is_asked_again_after_12_hours_with_if_modified_since(
    site: FakeSite, settings: Settings, store: Store, monkeypatch
):
    clock = Clock()
    unzips = []
    real_read = house.read_index_zip
    monkeypatch.setattr(
        house, "read_index_zip", lambda data, year=None: unzips.append(year) or real_read(data, year)
    )

    async def scenario(client: HouseClerk, http: Http):
        first = await client.discover(SINCE)
        clock.now += timedelta(hours=12)
        second = await client.discover(SINCE)
        clock.now += timedelta(hours=12)
        third = await client.discover(SINCE)
        return first, second, third, client.state()

    first, second, third, state = drive(settings, store, scenario, clock=clock)
    assert site.log[4:] == [
        "POST search 2026",
        "GET index 2026",  # 12 hours: the index again; the old year is looked at once a day
        "POST search 2026",
        "GET index 2026",
        "POST search 2025",
        "GET index 2025",
    ]
    conditional = [r for r in site.requests if r.method == "GET"][2:]
    assert [r.headers["if-modified-since"] for r in conditional] == [
        INDEX_MODIFIED[2026],
        INDEX_MODIFIED[2026],
        INDEX_MODIFIED[2025],
    ]
    assert all("if-none-match" not in r.headers for r in site.requests)  # the site ignores it
    assert unzips == [2026, 2025]  # a 304 is not unpacked again
    assert first == second == third
    assert state["years"]["2026"]["index_status"] == 304
    assert state["years"]["2026"]["index_refreshed_at"] == iso(NOW)
    assert state["years"]["2026"]["index_checked_at"] == iso(NOW + timedelta(hours=24))


def test_a_new_process_asks_for_the_index_no_sooner_than_the_old_one_would_have(
    site: FakeSite, settings: Settings, store: Store
):
    """Review finding F6: the deployment starts a process every 15 minutes, so when the index was
    asked and how it answered are kept in the store, not in the process."""
    clock = Clock()
    first = drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    clock.now += timedelta(minutes=10)
    del site.log[:]
    del site.requests[:]
    second = drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    assert site.log == ["POST search 2026"]  # the index 10 minutes ago, the old year too
    clock.now = NOW + timedelta(hours=12)
    third = drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    assert site.log == ["POST search 2026", "POST search 2026", "GET index 2026"]
    assert site.requests[2].headers["if-modified-since"] == INDEX_MODIFIED[2026]
    assert second == first == third


def test_in_one_pass_mode_the_index_is_asked_for_twice_a_day(
    site: FakeSite, settings: Settings, store: Store
):
    """Review finding F6: 96 new processes in 24 hours, as deploy/github-actions-desk.yml runs them."""
    clock = Clock()
    for run_number in range(97):
        clock.now = NOW + timedelta(minutes=15 * run_number)
        drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    assert collections.Counter(site.log) == {
        "POST search 2026": 97,
        "GET index 2026": 3,  # at 05:00, 17:00 and 05:00 the next day
        "POST search 2025": 2,  # the old year once a day
        "GET index 2025": 2,
    }


def test_a_changed_index_is_read_again(site: FakeSite, settings: Settings, store: Store):
    site.small(index=CA16[:2])
    clock = Clock()

    async def scenario(client: HouseClerk, http: Http):
        before = await client.discover(SUMMER)
        lines = index_lines(2026)
        site.index[2026] = (index_zip(2026, [lines[d] for d in CA16]), "Mon, 14 Dec 2026 14:09:30 GMT")
        clock.now += timedelta(hours=12)
        return before, await client.discover(SUMMER), client.state()

    before, after, state = drive(settings, store, scenario, clock=clock)
    assert [ref.filing_date for ref in before] == [None, "2026-11-30", "2026-07-27"]
    assert [ref.report_id for ref in after] == ["20037958", "9116426", "20034736"]
    assert [ref.filing_date for ref in after] == ["2026-12-03", "2026-11-30", "2026-07-27"]
    assert state["years"]["2026"]["index_last_modified"] == "Mon, 14 Dec 2026 14:09:30 GMT"
    assert state["index_last_modified"]["2026"] == "Mon, 14 Dec 2026 14:09:30 GMT"


def test_the_search_omits_a_row_the_index_has(site: FakeSite, settings: Settings, store: Store):
    site.small(search=("20034736", "20037958"))
    refs = drive(settings, store, lambda client, http: client.discover(SUMMER))
    assert [ref.report_id for ref in refs] == ["20037958", "9116426", "20034736"]
    by_doc = {ref.report_id: ref for ref in refs}
    assert by_doc["9116426"].extra["in_search"] is False and by_doc["9116426"].extra["office"] is None
    assert by_doc["9116426"].extra["in_index"] is True and by_doc["9116426"].filing_date == "2026-11-30"
    assert by_doc["20037958"].extra["in_search"] is True and by_doc["20037958"].extra["office"] == "CA16"


def test_the_real_gap_of_2025_is_closed_by_the_index(site: FakeSite, settings: Settings, store: Store):
    """Verified 2026-12-13: DocID 20029046 is in the 2025 index and not in the 2025 search."""
    refs = drive(settings, store, lambda client, http: client.discover(date(2025, 1, 1)))
    by_doc = {ref.report_id: ref for ref in refs}
    assert len(refs) == 512 + 515
    assert by_doc["20029046"].extra["in_search"] is False and by_doc["20029046"].filing_date == "2025-04-21"
    assert sum(not ref.extra["in_search"] for ref in refs) == 1
    assert by_doc["8221285"].url.endswith(
        "/ptr-pdfs/2025/8221285.pdf"
    )  # filed 6 January 2026, listed under 2025
    assert by_doc["8221285"].filing_date == "2026-01-06" and by_doc["8221285"].extra["year"] == 2025


def test_the_search_has_a_row_the_index_lacks(site: FakeSite, settings: Settings, store: Store):
    site.small(index=("20034736", "9116426"))
    refs = drive(settings, store, lambda client, http: client.discover(SUMMER))
    assert [ref.report_id for ref in refs] == ["20037958", "9116426", "20034736"]  # the undated one first
    new = refs[0]
    listed = stored_ref("20037958")  # what the index will say once it lists the document
    assert new.filing_date is None
    assert (new.first_name, new.last_name, new.filer_name) == (
        listed.first_name,
        listed.last_name,
        listed.filer_name,
    )
    assert (new.url, new.state_district, new.paper) == (listed.url, "CA16", False)
    assert new.extra == {
        "year": 2026,
        "prefix": "Hon.",
        "suffix": "",
        "in_index": False,
        "in_search": True,
        "office": "CA16",
    }
    later = drive(settings, store, lambda client, http: client.discover(date(2030, 1, 1)))
    assert [ref.report_id for ref in later] == ["20037958"]  # a document without a date is never filtered out


def test_since_keeps_the_filing_date_and_later_and_takes_a_datetime(
    site: FakeSite, settings: Settings, store: Store
):
    site.small()

    async def scenario(client: HouseClerk, http: Http):
        return [
            [ref.report_id for ref in await client.discover(since)]
            for since in (
                date(2026, 7, 27),  # the day the oldest of the three was filed
                date(2026, 7, 28),
                date(2026, 11, 30),
                date(2026, 12, 3),
                date(2026, 12, 4),
                datetime(2026, 11, 30, 23, 59, tzinfo=timezone.utc),
                datetime(2026, 12, 4, 4, 59, tzinfo=timezone.utc),  # still 3 December in Washington
                datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 3, 23, 0),  # no zone: the day as given
            )
        ]

    assert drive(settings, store, scenario) == [
        ["20037958", "9116426", "20034736"],
        ["20037958", "9116426"],
        ["20037958", "9116426"],
        ["20037958"],
        [],
        ["20037958", "9116426"],
        ["20037958"],
        [],
        ["20037958"],
    ]


def test_the_new_year_has_no_index_yet_and_that_is_asked_every_12_hours(
    site: FakeSite, settings: Settings, store: Store
):
    clock = Clock(datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc))
    site.index.pop(2025)

    async def scenario(client: HouseClerk, http: Http):
        counts = [len(await client.discover(date(2026, 12, 1)))]
        for step in (timedelta(minutes=10), timedelta(hours=11, minutes=49), timedelta(minutes=1)):
            clock.now += step
            counts.append(len(await client.discover(date(2026, 12, 1))))
        return counts, client.state()

    counts, state = drive(settings, store, scenario, clock=clock)
    assert site.log == [
        "POST search 2027",
        "GET index 2027",  # 404: not published yet, and not an error
        "POST search 2026",
        "GET index 2026",
        "POST search 2027",  # ten minutes later: the two searches and nothing else
        "POST search 2026",
        "POST search 2027",  # 11:59 after the 404: still not asked again
        "POST search 2026",
        "POST search 2027",  # 12 hours: both indexes again
        "GET index 2027",
        "POST search 2026",
        "GET index 2026",
    ]
    assert counts == [22, 22, 22, 22]  # the PTRs of December 2026; 2027 has none
    assert state["years_watched"] == [2027, 2026]
    assert state["years"]["2027"]["index_status"] == 404 and state["years"]["2027"]["index_ptrs"] == 0
    assert state["years"]["2027"]["every_poll"] and state["years"]["2026"]["every_poll"]
    assert store.kv_get("house:index:2027") is None  # a 404 leaves no rows, only the answer in the checks
    assert store.kv_get("house:checks:2027")["index_status"] == 404

    del site.log[:]
    clock.now += timedelta(minutes=1)
    drive(settings, store, lambda client, http: client.discover(date(2026, 12, 1)), clock=clock)
    assert site.log == ["POST search 2027", "POST search 2026"]  # a new process trusts the 404 as long

    del site.log[:]
    clock.now += timedelta(hours=12)
    drive(settings, store, lambda client, http: client.discover(date(2026, 12, 1)), clock=clock)
    assert site.log == ["POST search 2027", "GET index 2027", "POST search 2026", "GET index 2026"]


def test_the_first_filing_of_a_new_year_is_listed_when_search_and_index_show_it(
    site: FakeSite, settings: Settings, store: Store
):
    clock = Clock(datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc))
    line = "Hon.\tLast\tFirst\t\tP\tCA11\t2027\t1/2/2027\t20039001"
    row = dict(zip(house.INDEX_COLUMNS, line.split("\t"), strict=True))

    async def scenario(client: HouseClerk, http: Http):
        before = await client.discover(date(2027, 1, 1))
        site.search[2027] = search_page([search_block(row)])
        clock.now += timedelta(minutes=10)
        searched = await client.discover(date(2027, 1, 1))
        site.index[2027] = (index_zip(2027, [line]), "Mon, 04 Jan 2027 14:09:30 GMT")
        clock.now += timedelta(hours=12)
        return before, searched, await client.discover(date(2027, 1, 1))

    before, searched, indexed = drive(settings, store, scenario, clock=clock)
    assert before == []
    assert [(r.report_id, r.filing_date, r.filer_name, r.state_district) for r in searched] == [
        ("20039001", None, "First Last", "CA11")
    ]
    assert searched[0].url == "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2027/20039001.pdf"
    assert [(r.report_id, r.filing_date, r.extra["in_index"], r.extra["in_search"]) for r in indexed] == [
        ("20039001", "2027-01-02", True, True)
    ]


def test_from_february_the_old_year_is_looked_at_once_a_day(site: FakeSite, settings: Settings, store: Store):
    clock = Clock(datetime(2027, 2, 10, 12, 0, tzinfo=timezone.utc))
    site.index[2027] = (index_zip(2027, []), "Fri, 05 Feb 2027 14:09:30 GMT")

    async def scenario(client: HouseClerk, http: Http):
        for step in (
            timedelta(0),
            timedelta(minutes=10),
            timedelta(hours=23, minutes=49),
            timedelta(minutes=1),
        ):
            clock.now += step
            site.log.append(f"-- {iso(clock.now)}")
            await client.discover(date(2027, 1, 1))
        return client.state()

    state = drive(settings, store, scenario, clock=clock)
    assert site.log == [
        "-- 2027-02-10T12:00:00Z",
        "POST search 2027",
        "GET index 2027",
        "POST search 2026",  # never looked at before: now
        "GET index 2026",
        "-- 2027-02-10T12:10:00Z",
        "POST search 2027",
        "-- 2027-02-11T11:59:00Z",
        "POST search 2027",
        "GET index 2027",  # the 12 hour refresh of the current year
        "-- 2027-02-11T12:00:00Z",
        "POST search 2027",
        "POST search 2026",  # one day after the last look
        "GET index 2026",
    ]
    assert state["years_watched"] == [2027, 2026]
    assert state["years"]["2027"]["every_poll"] is True and state["years"]["2026"]["every_poll"] is False


def test_the_year_is_the_one_in_washington_not_in_greenwich(site: FakeSite, settings: Settings, store: Store):
    clock = Clock(datetime(2027, 1, 1, 3, 0, tzinfo=timezone.utc))  # 22:00 on 31 December in Washington
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    assert site.log == ["POST search 2026", "GET index 2026", "POST search 2025", "GET index 2025"]


# --- failures -----------------------------------------------------------------------------------------
def test_the_search_fails_but_the_index_works(site: FakeSite, settings: Settings, store: Store, caplog):
    site.small()
    site.canned["POST search 2026"] = answer(500, b"Server Error")
    with caplog.at_level(logging.WARNING, logger="insiderdesk.sources.house"):
        refs = drive(settings, store, lambda client, http: client.discover(SUMMER))
    assert site.log.count("POST search 2026") == 1  # a 5xx is not retried
    assert [ref.report_id for ref in refs] == ["20037958", "9116426", "20034736"]
    assert all(
        ref.extra == {**ref.extra, "in_index": True, "in_search": False, "office": None} for ref in refs
    )
    assert any("House search for 2026 failed" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    "broken",
    [
        answer(200, b"<html><body><h1>Maintenance</h1></body></html>", content_type="text/html"),
        answer(200, SEARCH_CA16[:900], content_type="text/html; charset=utf-8"),
        answer(302, b"", location="https://disclosures-clerk.house.gov/FinancialDisclosure"),
        answer(405, b"Method Not Allowed"),
        answer(503, b"Service Unavailable"),
    ],
)
def test_a_search_answer_that_is_not_the_table_falls_back_to_the_index(
    site: FakeSite, settings: Settings, store: Store, broken
):
    site.small()
    site.canned["POST search 2026"] = broken
    refs = drive(settings, store, lambda client, http: client.discover(SUMMER))
    assert site.log == ["POST search 2026", "GET index 2026", "POST search 2025", "GET index 2025"]
    assert [ref.report_id for ref in refs] == ["20037958", "9116426", "20034736"]
    assert not any(ref.extra["in_search"] for ref in refs)


def test_the_index_fails_but_the_search_works_and_the_next_call_asks_again(
    site: FakeSite, settings: Settings, store: Store, caplog
):
    site.small()
    site.canned["GET index 2026"] = answer(502, b"Bad Gateway")
    clock = Clock()

    async def scenario(client: HouseClerk, http: Http):
        with caplog.at_level(logging.WARNING, logger="insiderdesk.sources.house"):
            with pytest.raises(HouseError) as failed:
                await client.discover(SUMMER)
        state = client.state()
        del site.canned["GET index 2026"]
        clock.now += timedelta(minutes=1)
        return str(failed.value), state, await client.discover(SUMMER), client.state()

    message, state, recovered, state_after = drive(settings, store, scenario, clock=clock)
    # Review finding F2: this desk has never read the 2026 index, so the search alone cannot tell its
    # old documents from new ones. They are not passed on undated; the poll is a failure instead.
    assert message.startswith(
        "the search for 2026 answered, but the index of 2026 has never been read (HTTP 502"
    )
    assert (
        state["years"]["2026"]["index_status"] == "failed" and state["years"]["2026"]["index_failures"] == 1
    )
    assert state["years"]["2026"]["search_ptrs"] == 3  # what the search said is kept
    assert state["counts"]["ptrs"] == 0 and state["counts"]["held_back"] == 3
    assert "3 PTRs that only the search lists are held back" in state["problems"][-1]
    assert state_after["years"]["2026"]["index_status"] == 200 and state_after["problems"] == []
    assert state_after["counts"]["held_back"] == 0
    assert any("House index 2026 could not be refreshed" in record.getMessage() for record in caplog.records)
    assert site.log == [
        "POST search 2026",
        "GET index 2026",  # 502, and not retried inside the call
        "POST search 2025",
        "GET index 2025",
        "POST search 2026",
        "GET index 2026",  # the next call asks again
    ]
    assert [(ref.report_id, ref.filing_date) for ref in recovered] == [
        ("20037958", "2026-12-03"),
        ("9116426", "2026-11-30"),
        ("20034736", "2026-07-27"),
    ]


def test_an_index_that_keeps_failing_is_asked_for_less_and_less_often(
    site: FakeSite, settings: Settings, store: Store
):
    site.small()
    clock = Clock(NOW - timedelta(hours=12))
    drive(settings, store, lambda client, http: client.discover(SUMMER), clock=clock)  # read once
    site.canned["GET index 2026"] = answer(200, b"<html>not a ZIP</html>", content_type="text/html")

    async def scenario(client: HouseClerk, http: Http):
        asked = []
        for minute in range(0, 24 * 60 + 1, 5):  # a poll every five minutes for a day
            clock.now = NOW + timedelta(minutes=minute)
            before = site.log.count("GET index 2026")
            refs = await client.discover(SUMMER)
            # the search still works, and what the index said before is kept
            assert [ref.filing_date for ref in refs] == ["2026-12-03", "2026-11-30", "2026-07-27"]
            if site.log.count("GET index 2026") > before:
                asked.append(minute)
        return asked

    asked = drive(settings, store, scenario, clock=clock)
    # the next call, then 15 minutes after the second failure, 30, 60 ... and at most 12 hours
    assert asked == [0, 5, 20, 50, 110, 230, 470, 950]
    assert site.log.count("POST search 2026") == 1 + 24 * 12 + 1
    assert [house.HouseClerk._index_retry_wait(n) for n in (0, 1, 2, 3, 6, 7, 8, 50, 10_000)] == [
        timedelta(0),
        timedelta(0),
        timedelta(minutes=15),
        timedelta(minutes=30),
        timedelta(hours=4),
        timedelta(hours=8),
        timedelta(hours=12),
        timedelta(hours=12),
        timedelta(hours=12),
    ]


def test_a_new_process_asks_again_after_one_failure_and_keeps_the_back_off_after_two(
    site: FakeSite, settings: Settings, store: Store
):
    """Review finding F6: the failures of the index are counted in the store, not in the process."""
    site.small()
    clock = Clock(NOW - timedelta(hours=12))
    drive(settings, store, lambda client, http: client.discover(SUMMER), clock=clock)  # read once
    site.canned["GET index 2026"] = answer(502, b"Bad Gateway")
    del site.log[:]

    def new_process(minutes: int) -> list[ReportRef]:
        clock.now = NOW + timedelta(minutes=minutes)
        site.log.append(f"-- {minutes}")
        return drive(settings, store, lambda client, http: client.discover(SUMMER), clock=clock)

    new_process(0)  # fails
    new_process(1)  # one failure: asked again at once
    new_process(10)  # two failures in a row: left alone for 15 minutes, whichever process polls
    del site.canned["GET index 2026"]
    refs = new_process(16)
    assert site.log == [
        "-- 0",
        "POST search 2026",
        "GET index 2026",
        "-- 1",
        "POST search 2026",
        "GET index 2026",
        "-- 10",
        "POST search 2026",
        "-- 16",
        "POST search 2026",
        "GET index 2026",
    ]
    assert [ref.filing_date for ref in refs] == ["2026-12-03", "2026-11-30", "2026-07-27"]
    assert store.kv_get("house:checks:2026")["index_failures"] == 0


@pytest.mark.parametrize(
    "broken_index",
    [
        answer(200, b"<html><body>Not a ZIP</body></html>", content_type="text/html"),
        answer(200, INDEX_ZIP[2026][:5000], content_type="application/x-zip-compressed"),
        answer(301, b"", location="https://elsewhere.example/2026FD.zip"),
        answer(304),  # "not modified" although nothing is held
    ],
)
def test_an_index_answer_that_is_not_the_zip_keeps_what_the_search_said_until_an_index_is_read(
    site: FakeSite, settings: Settings, store: Store, broken_index
):
    site.small()
    site.canned["GET index 2026"] = broken_index

    async def scenario(client: HouseClerk, http: Http):
        with pytest.raises(HouseError, match="the index of 2026 has never been read"):
            await client.discover(SUMMER)
        return client.state()

    state = drive(settings, store, scenario)
    assert store.kv_get("house:index:2026") is None
    assert state["years"]["2026"]["index_status"] == "failed"
    assert state["years"]["2026"]["search_ptrs"] == 3 and state["counts"]["held_back"] == 3
    assert state["pause"] is None  # one odd answer is a failure, not a refusal


def test_a_failed_refresh_does_not_lose_what_was_stored(site: FakeSite, settings: Settings, store: Store):
    site.small()
    clock = Clock()
    good = drive(settings, store, lambda client, http: client.discover(SUMMER), clock=clock)
    assert [ref.report_id for ref in good] == ["20037958", "9116426", "20034736"]
    clock.now += timedelta(hours=13)
    site.canned["GET index 2026"] = answer(
        200, b"PK\x03\x04 damaged", content_type="application/x-zip-compressed"
    )
    assert drive(settings, store, lambda client, http: client.discover(SUMMER), clock=clock) == good
    del site.canned["GET index 2026"]
    site.canned["POST search 2026"] = answer(500)
    clock.now += timedelta(minutes=10)
    assert drive(settings, store, lambda client, http: client.discover(SUMMER), clock=clock) == good


def test_when_neither_answers_for_a_year_it_is_an_error_and_the_other_year_is_still_done(
    site: FakeSite, settings: Settings, store: Store
):
    clock = Clock()
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)  # a good poll first
    del site.log[:]
    site.canned["POST search 2026"] = answer(500, b"Server Error")
    site.canned["GET index 2026"] = answer(500, b"Server Error")
    clock.now += timedelta(days=2)

    async def scenario(client: HouseClerk, http: Http):
        with pytest.raises(HouseError) as caught:
            await client.discover(SINCE)
        return str(caught.value), client.state()

    message, state = drive(settings, store, scenario, clock=clock)
    assert site.log == ["POST search 2026", "GET index 2026", "POST search 2025", "GET index 2025"]
    assert "nothing could be read about 2026" in message and "2025" not in message.replace("2026", "")
    assert state["years"]["2025"]["search_checked_at"] == iso(clock.now)  # the old year was still looked at
    assert state["years"]["2026"]["search_checked_at"] == iso(NOW)
    assert state["counts"]["ptrs"] == 512 + 515  # and nothing that was known is forgotten


def test_while_both_fail_every_poll_is_an_error_and_the_index_is_left_alone_between_retries(
    site: FakeSite, settings: Settings, store: Store
):
    site.small()
    site.canned["POST search 2026"] = answer(500, b"Server Error")
    site.canned["GET index 2026"] = answer(200, b"<html>not a ZIP</html>", content_type="text/html")
    clock = Clock()

    async def scenario(client: HouseClerk, http: Http):
        messages = []
        for minute in (0, 10, 20, 25):
            clock.now = NOW + timedelta(minutes=minute)
            site.log.append(f"-- {iso(clock.now)}")
            with pytest.raises(HouseError) as caught:
                await client.discover(SUMMER)
            messages.append(str(caught.value))
        return messages

    messages = drive(settings, store, scenario, clock=clock)
    assert site.log == [
        "-- 2026-12-13T05:00:00Z",
        "POST search 2026",
        "GET index 2026",
        "POST search 2025",
        "GET index 2025",
        "-- 2026-12-13T05:10:00Z",
        "POST search 2026",
        "GET index 2026",  # the next call asks again
        "-- 2026-12-13T05:20:00Z",
        "POST search 2026",  # two failures in a row: left alone for 15 minutes
        "-- 2026-12-13T05:25:00Z",
        "POST search 2026",
        "GET index 2026",
    ]
    assert all(
        message.startswith("nothing could be read about 2026: the search failed") for message in messages
    )
    assert all("nine column names" in message for message in messages)
    assert (
        "at 2026-12-13T05:10:00Z; after 2 failures in a row it is asked for again 15 minutes after"
        in messages[2]
    )


def test_a_failed_look_at_the_old_year_is_repeated_at_the_next_poll(
    site: FakeSite, settings: Settings, store: Store
):
    clock = Clock(datetime(2027, 2, 10, 12, 0, tzinfo=timezone.utc))
    site.index[2027] = (index_zip(2027, []), "Fri, 05 Feb 2027 14:09:30 GMT")
    site.canned["POST search 2026"] = answer(500, b"Server Error")

    async def scenario(client: HouseClerk, http: Http):
        counts = []
        for fixed in (False, False, True, True):
            if fixed:
                site.canned.pop("POST search 2026", None)
            site.log.append(f"-- {iso(clock.now)}")
            counts.append(len(await client.discover(date(2026, 12, 1))))  # the index alone is enough
            clock.now += timedelta(minutes=10)
        return counts

    assert drive(settings, store, scenario, clock=clock) == [22, 22, 22, 22]
    assert site.log == [
        "-- 2027-02-10T12:00:00Z",
        "POST search 2027",
        "GET index 2027",
        "POST search 2026",  # fails
        "GET index 2026",
        "-- 2027-02-10T12:10:00Z",
        "POST search 2027",
        "POST search 2026",  # fails again: the look at the old year is not done
        "-- 2027-02-10T12:20:00Z",
        "POST search 2027",
        "POST search 2026",  # answers: done for a day
        "-- 2027-02-10T12:30:00Z",
        "POST search 2027",
    ]


def test_a_year_with_a_failed_search_and_no_index_yet_is_an_error(
    site: FakeSite, settings: Settings, store: Store
):
    clock = Clock(datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc))
    # A failed search, not an odd answer: two of those in a row would pause the feed (S39).
    site.canned["POST search 2027"] = answer(502, b"Bad Gateway", content_type="text/html")

    async def scenario(client: HouseClerk, http: Http):
        with pytest.raises(HouseError, match="nothing could be read about 2027.*does not exist yet"):
            await client.discover(SINCE)
        clock.now += timedelta(minutes=10)
        with pytest.raises(HouseError, match="nothing could be read about 2027.*asked for every 12 hours"):
            await client.discover(SINCE)

    drive(settings, store, scenario, clock=clock)
    assert site.log.count("GET index 2027") == 1 and site.log.count("POST search 2027") == 2


# --- refusals -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("status", [403, 429, 407])
def test_a_refusal_stops_the_feed_at_once_and_propagates(
    site: FakeSite, settings: Settings, store: Store, status: int
):
    site.canned["POST search 2026"] = answer(status, b"Access Denied", retry_after="1")

    async def scenario(client: HouseClerk, http: Http):
        with pytest.raises(HostBlocked) as first:
            await client.discover(SINCE)
        with pytest.raises(HostBlocked) as second:  # asked again at once: nothing is sent
            await client.discover(SINCE)
        with pytest.raises(HostBlocked):
            await client.fetch(stored_ref("20037958"))
        return first.value, second.value, client.enabled(), client.state()

    first, second, (enabled, reason), state = drive(settings, store, scenario)
    assert site.log == ["POST search 2026"]  # no retry, no index, no other year, no document
    assert (first.status, first.retry_in) == (status, 15 * 60.0)
    assert (second.status, second.retry_in) == (0, 15 * 60.0)
    assert enabled is False
    assert f"HTTP {status}" in reason and "paused until 2026-12-13T05:15:00Z" in reason
    assert "refused the member search" in reason and "Nothing is sent to the site before then" in reason
    assert state["enabled"] is False and state["pause"] == {
        "at": "2026-12-13T05:00:00Z",
        "until": "2026-12-13T05:15:00Z",
        "minutes": 15,
        "refusals": 1,
        "status": status,
        "request": "the member search",
    }
    assert store.kv_get("house:pause") == state["pause"]


class _SlowPage(httpx.AsyncByteStream):
    """A refusal's page that never ends (a byte every 50 ms), or that breaks off after its first words."""

    def __init__(self, breaks_off: bool = False) -> None:
        self.breaks_off = breaks_off

    async def __aiter__(self):
        if self.breaks_off:
            yield b"Access Denied"
            raise httpx.ReadError("connection reset")
        while True:
            await asyncio.sleep(0.05)
            yield b"x"


@pytest.mark.parametrize("page", ["slow", "broken", "undecodable"])
def test_a_refusal_whose_page_trickles_or_breaks_off_still_pauses_the_feed(
    site: FakeSite, settings: Settings, store: Store, page: str
):
    """R4H-02: the refusals are in the ``ok_statuses`` this client gives the HTTP layer (it keeps its
    own pause), and their page was read like an answer: one that trickled past the deadline gave
    DeadlineExceeded, one that broke off, or came in a coding the HTTP layer does not read, gave
    another error of status 0; none of them a pause, and the next pass asked again at once."""
    stream = {
        "slow": _SlowPage,
        "broken": lambda: _SlowPage(breaks_off=True),
        "undecodable": lambda: httpx.ByteStream(b"\x8b\x02\x80refused\x03"),
    }[page]
    headers = {"Content-Encoding": "br"} if page == "undecodable" else {}
    site.canned["POST search 2026"] = lambda: httpx.Response(403, headers=headers, stream=stream())

    async def scenario(client: HouseClerk, http: Http):
        http.deadline = 0.5
        with pytest.raises(HostBlocked) as first:
            await client.discover(SINCE)
        with pytest.raises(HostBlocked) as second:  # asked again at once: nothing is sent
            await client.discover(SINCE)
        return first.value, second.value

    first, second = drive(settings, store, scenario)
    assert site.log == ["POST search 2026"]
    assert (first.status, first.retry_in, second.status) == (403, 15 * 60.0, 0)
    pause = store.kv_get("house:pause")
    assert (pause["status"], pause["minutes"], pause["request"]) == (403, 15, "the member search")


def test_the_pause_doubles_up_to_a_day_survives_a_restart_and_a_success_clears_it(
    site: FakeSite, settings: Settings, store: Store
):
    clock = Clock()
    site.canned["POST search 2026"] = answer(403, b"Forbidden")
    minutes = []
    for _attempt in range(9):
        with pytest.raises(HostBlocked):  # a new process each time: only the store remembers
            drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
        pause = store.kv_get("house:pause")
        minutes.append(pause["minutes"])
        clock.now += timedelta(minutes=pause["minutes"] - 1)
        enabled, reason = drive(settings, store, lambda client, http: _enabled(client), clock=clock)
        assert enabled is False and f"paused until {pause['until']}" in reason
        clock.now += timedelta(minutes=1)
        assert drive(settings, store, lambda client, http: _enabled(client), clock=clock) == (True, "")
    assert minutes == [15, 30, 60, 120, 240, 480, 960, 1440, 1440]
    assert site.log == ["POST search 2026"] * 9  # one request per pause, never a retry inside one
    assert "refusal 9 in a row" in HouseClerk._pause_reason(store.kv_get("house:pause"))

    del site.canned["POST search 2026"]
    refs = drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    assert refs and store.kv_get("house:pause") is None

    site.canned["GET index 2026"] = answer(429, b"Too Many Requests")
    clock.now += timedelta(hours=13)
    with pytest.raises(HostBlocked):
        drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    assert store.kv_get("house:pause")["minutes"] == 15  # after a success the count starts again
    assert store.kv_get("house:pause")["request"] == "the yearly index"
    assert site.log.count("GET index 2026") == 2  # the 429 was not retried


async def _enabled(client: HouseClerk) -> tuple[bool, str]:
    return client.enabled()


def test_a_refusal_of_a_document_pauses_too_and_a_cool_down_of_the_http_layer_is_not_a_refusal(
    site: FakeSite, settings: Settings, store: Store
):
    site.canned["GET ptr 2026/20037958"] = answer(403, b"Forbidden")
    clock = Clock()

    async def scenario(client: HouseClerk, http: Http):
        with pytest.raises(HostBlocked) as refused:
            await client.fetch(stored_ref("20037958"))
        clock.now += timedelta(minutes=16)  # the pause is over
        refs = await client.discover(SINCE)
        kept = store.kv_get("house:pause")
        # another request through the same HTTP layer is refused: the layer cools down for two minutes
        site.canned["POST search 2026"] = answer(429, b"Too Many Requests")
        with pytest.raises(HostBlocked):
            await http.request("POST", house.SEARCH_URL, data={"FilingYear": "2026"}, retries=0)
        with pytest.raises(HostBlocked) as cooling:
            await client.fetch(stored_ref("20037958"))
        return refused.value.status, len(refs), kept, cooling.value.status, client.enabled()

    status, count, kept, cooling, enabled = drive(settings, store, scenario, clock=clock)
    assert (status, count, cooling, enabled) == (403, 44, 0, (True, ""))
    # the search's answer says nothing about documents: the record of their refusal stands (F1)
    assert kept["request"] == "a PTR document" and kept["minutes"] == 15
    assert store.kv_get("house:pause") == kept  # the layer's refusal to send is not a new refusal
    assert site.log == [
        "GET ptr 2026/20037958",
        "POST search 2026",
        "GET index 2026",
        "POST search 2025",
        "GET index 2025",
        "POST search 2026",  # sent by the HTTP layer directly
    ]


# --- documents ----------------------------------------------------------------------------------------
def test_fetch_downloads_once_and_parses_in_a_worker_thread(
    site: FakeSite, settings: Settings, store: Store, monkeypatch
):
    site.pdfs[(2026, "20037958")] = (HOUSE / "ptr" / "20037958.pdf").read_bytes()
    threads = []
    real_parse = house_pdf.parse_ptr_pdf

    def watched(*args, **kwargs):
        threads.append(threading.current_thread())
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(house_pdf, "parse_ptr_pdf", watched)
    ref = stored_ref("20037958")
    report = drive(settings, store, lambda client, http: client.fetch(ref))

    assert site.log == ["GET ptr 2026/20037958"]
    assert len(threads) == 1 and threads[0] is not threading.main_thread()
    assert report.ref is ref and report.paper is False and report.warnings == []
    # Last-Modified is 03:48 GMT on the 4th: 22:48 on the 3rd in Washington, the day on the signature line
    assert (report.filed_at, report.filed_precision) == ("2026-12-04T03:48:32Z", "minute")
    assert report.extra["signed_date"] == "2026-12-03" == ref.filing_date
    assert report.extra["last_modified"] == "Fri, 04 Dec 2026 03:48:32 GMT"
    assert report.extra["etag"] == '"553dc754a283dd1:0"'
    assert report.extra["content_length"] == 89686 == len(site.pdfs[(2026, "20037958")])
    assert len(report.rows) == 1 and report.rows[0].row == "1"
    expected = golden("ptr/20037958.json")
    assert report.filer_name == expected["filer"]["name"]
    assert report.rows[0].tx_date == expected["transactions"][0]["transaction_date"]
    assert report.rows[0].asset_type_raw == "GS" and report.rows[0].ticker is None
    assert not [
        key for key in store.query("SELECT key FROM kv") if "20037958" in key["key"]
    ]  # nothing marked


@pytest.mark.parametrize("doc_id", ["20036867", "20034452", "20035003"])
def test_fetch_gives_the_filing_instant_of_other_fixtures_too(
    site: FakeSite, settings: Settings, store: Store, doc_id: str
):
    site.pdfs[(2026, doc_id)] = (HOUSE / "ptr" / f"{doc_id}.pdf").read_bytes()
    report = drive(settings, store, lambda client, http: client.fetch(stored_ref(doc_id)))
    header = header_of(f"ptr_{doc_id}.pdf.GET.200.headers.txt", "last-modified")
    assert report.filed_precision == "minute" and report.warnings == []
    assert report.filed_at == iso(parsedate_to_datetime(header))
    assert len(report.rows) == len(golden(f"ptr/{doc_id}.json")["transactions"])


def test_fetch_of_a_scan_is_a_paper_report(site: FakeSite, settings: Settings, store: Store):
    site.pdfs[(2026, "9116421")] = (HOUSE / "ptr_paper" / "9116421.pdf").read_bytes()
    ref = stored_ref("9116421")
    report = drive(settings, store, lambda client, http: client.fetch(ref))
    assert ref.paper is True and report.paper is True and report.rows == []
    assert (report.filed_at, report.filed_precision) == ("2026-12-03T05:00:00Z", "date")
    assert report.filer_name == ref.filer_name
    assert report.extra["etag"] and report.extra["content_length"] == len(site.pdfs[(2026, "9116421")])


def test_fetch_of_a_document_the_site_does_not_have(site: FakeSite, settings: Settings, store: Store):
    async def scenario(client: HouseClerk, http: Http):
        with pytest.raises(HouseNotFound, match="DocID 20037958 under 2026"):
            await client.fetch(stored_ref("20037958"))
        return client.enabled()

    assert drive(settings, store, scenario) == (True, "")
    assert site.log == ["GET ptr 2026/20037958"]  # asked once


@pytest.mark.parametrize(
    "changes",
    [
        {"url": "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2026/20037958.pdf"},
        {"url": "http://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20037958.pdf"},
        {"url": "https://elsewhere.example/public_disc/ptr-pdfs/2026/20037958.pdf"},
        {"url": "https://disclosures-clerk.house.gov@localhost/public_disc/ptr-pdfs/2026/20037958.pdf"},
        {"url": "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20037958.pdf?download=1"},
        {"url": "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/../../x/20037958.pdf"},
        {"url": "https://disclosures-clerk.house.gov/FinancialDisclosure/ViewMemberSearchResult"},
        {"url": ""},
        {
            "url": "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20038015.pdf"
        },  # another DocID
        {"url": "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2025/20037958.pdf"},  # another year
        {"report_id": "20037959"},
        {"source": "senate_ptr"},
        {"extra": {}},  # the reference does not say which index year it is from
        {"extra": {"year": 2025}},
        {"extra": {"year": "2026"}},
        {"extra": {"year": None}},
    ],
)
def test_fetch_refuses_any_address_that_is_not_the_document_of_the_ref(
    site: FakeSite, settings: Settings, store: Store, changes: dict
):
    async def scenario(client: HouseClerk, http: Http):
        with pytest.raises(HouseError):
            await client.fetch(stored_ref("20037958", **changes))

    drive(settings, store, scenario)
    assert site.log == []  # refused before anything is sent


def test_fetch_never_follows_a_redirect(site: FakeSite, settings: Settings, store: Store):
    site.pdfs[(2026, "20038015")] = (HOUSE / "ptr" / "20038015.pdf").read_bytes()
    for status in (301, 302, 303, 307, 308):
        site.canned["GET ptr 2026/20037958"] = answer(
            status, b"", location="https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20038015.pdf"
        )

        async def scenario(client: HouseClerk, http: Http):
            with pytest.raises(HouseError, match="a redirect; it is not followed"):
                await client.fetch(stored_ref("20037958"))
            with pytest.raises(HouseNotFound):  # the site's own answer in between (see F9 below)
                await client.fetch(stored_ref("9116421"))

        drive(settings, store, scenario)
    assert site.log == ["GET ptr 2026/20037958", "GET ptr 2026/9116421"] * 5
    assert store.kv_get("house:pause") is None


def test_fetch_refuses_a_document_over_the_size_limit_and_an_incomplete_one(
    site: FakeSite, settings: Settings, store: Store, monkeypatch
):
    body = (HOUSE / "ptr" / "20037958.pdf").read_bytes()
    site.pdfs[(2026, "20037958")] = body
    monkeypatch.setattr(house_pdf, "parse_ptr_pdf", lambda *a, **k: pytest.fail("the document was parsed"))

    async def scenario(client: HouseClerk, http: Http):
        with pytest.raises(HouseError) as caught:
            await client.fetch(stored_ref("20037958"))
        return str(caught.value)

    monkeypatch.setattr(house_pdf, "MAX_PDF_BYTES", len(body) - 1)
    assert "more than the 89,685 accepted" in drive(settings, store, scenario)
    monkeypatch.setattr(house_pdf, "MAX_PDF_BYTES", 20 * 1024 * 1024)

    site.canned["GET ptr 2026/20037958"] = lambda: httpx.Response(
        200, headers={"Content-Type": "application/pdf", "Content-Length": "30000000"}, stream=_Lying(body)
    )
    assert "30,000,000 bytes" in drive(settings, store, scenario)
    site.canned["GET ptr 2026/20037958"] = lambda: httpx.Response(
        200,
        headers={"Content-Type": "application/pdf", "Content-Length": "90000"},
        stream=_Lying(body[:80000]),
    )
    assert "arrived incomplete: 80,000 of 90,000 bytes" in drive(settings, store, scenario)


class _Lying(httpx.AsyncByteStream):
    """A response body whose length is not the one its Content-Length header declares."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self):
        yield self.body


def test_a_document_that_cannot_be_read_raises_the_parse_error(
    site: FakeSite, settings: Settings, store: Store
):
    site.pdfs[(2026, "20037958")] = (HOUSE / "ptr" / "20037958.pdf").read_bytes()[:40000]

    async def scenario(client: HouseClerk, http: Http):
        with pytest.raises(HouseParseError):
            await client.fetch(stored_ref("20037958"))

    drive(settings, store, scenario)


# --- after the review of 2026-12-13 (findings F1, F2 and F4 to F10) ------------------------------------
CHALLENGE = b"<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>"


async def _state(client: HouseClerk) -> dict:
    return client.state()


def _until(record: dict) -> datetime:
    return parse_iso(record["until"])


def test_a_refusal_that_follows_an_answer_to_another_request_still_doubles_the_pause(
    site: FakeSite, settings: Settings, store: Store
):
    """F1: the search answers at every poll while the document keeps being refused."""
    site.pdfs[(2026, "20037958")] = (HOUSE / "ptr" / "20037958.pdf").read_bytes()
    clock = Clock()
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    site.canned["GET ptr 2026/20037958"] = answer(403, b"Forbidden")

    async def poll(client: HouseClerk, http: Http):
        refs = await client.discover(SINCE)
        return await client.fetch(next(ref for ref in refs if ref.report_id == "20037958"))

    minutes = []
    for _attempt in range(5):  # a new process after each pause, as `insiderdesk once` runs
        with pytest.raises(HostBlocked):
            drive(settings, store, poll, clock=clock)
        minutes.append(store.kv_get("house:pause")["minutes"])
        clock.now = _until(store.kv_get("house:pause"))
    assert minutes == [15, 30, 60, 120, 240]
    assert site.log.count("GET ptr 2026/20037958") == 5 and site.log.count("POST search 2026") == 1 + 5
    assert "refusal 5 in a row" in HouseClerk._pause_reason(store.kv_get("house:pause"))

    del site.canned["GET ptr 2026/20037958"]
    report = drive(settings, store, poll, clock=clock)
    assert report.rows and store.kv_get("house:pause") is None  # the document's own answer clears it


def test_a_refused_index_doubles_the_pause_and_is_shown_as_refused(
    site: FakeSite, settings: Settings, store: Store
):
    """F1: the index keeps answering 429 while the search answers."""
    clock = Clock()
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    site.canned["GET index 2026"] = answer(429, b"Too Many Requests")
    clock.now += timedelta(hours=12)
    minutes = []
    for _attempt in range(3):
        with pytest.raises(HostBlocked):
            drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
        minutes.append(store.kv_get("house:pause")["minutes"])
        clock.now = _until(store.kv_get("house:pause"))
    assert minutes == [15, 30, 60]
    checks = store.kv_get("house:checks:2026")
    assert (checks["index_status"], checks["index_failures"], checks["index_error"]) == (
        "refused",
        3,
        "refused with HTTP 429",
    )

    del site.canned["GET index 2026"]
    refs = drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    assert len(refs) == 44 and store.kv_get("house:pause") is None
    assert store.kv_get("house:checks:2026")["index_status"] == 304
    assert store.kv_get("house:checks:2026")["index_failures"] == 0


@pytest.mark.parametrize(
    ("retry_after", "minutes"),
    [
        ("7200", 120),
        ("Sun, 13 Dec 2026 08:00:00 GMT", 180),  # three hours after NOW
        ("172800", 1440),  # two days asked for: a day at most
        ("60", 15),  # shorter than the first pause
        ("soon", 15),  # not a Retry-After value
        ("9" * 400, 1440),  # R3H-02: float() makes it inf, and the pause in minutes is a whole number
    ],
)
def test_retry_after_that_asks_for_longer_than_the_pause_is_followed_up_to_a_day(
    site: FakeSite, settings: Settings, store: Store, retry_after: str, minutes: int
):
    """F1: the refusal is read here, so its Retry-After header is not lost."""
    site.canned["POST search 2026"] = answer(429, b"Slow down", retry_after=retry_after)
    with pytest.raises(HostBlocked) as refused:
        drive(settings, store, lambda client, http: client.discover(SINCE))
    assert store.kv_get("house:pause")["minutes"] == minutes
    assert refused.value.retry_in == minutes * 60.0


def test_the_record_of_a_refusal_is_forgotten_a_day_after_its_pause_ended(
    site: FakeSite, settings: Settings, store: Store
):
    """F1: the escalation is not reset by an unrelated answer, but it does not last for ever."""
    site.canned["POST search 2026"] = answer(403, b"Forbidden")
    clock = Clock()
    minutes = []
    for wait_after_pause in (timedelta(0), timedelta(hours=23, minutes=59), timedelta(days=1)):
        with pytest.raises(HostBlocked):
            drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
        pause = store.kv_get("house:pause")
        minutes.append((pause["minutes"], pause["refusals"]))
        clock.now = _until(pause) + wait_after_pause
    with pytest.raises(HostBlocked):
        drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    pause = store.kv_get("house:pause")
    minutes.append((pause["minutes"], pause["refusals"]))
    assert minutes == [(15, 1), (30, 2), (60, 3), (15, 1)]


def test_two_answers_in_a_row_that_are_not_the_site_s_own_count_as_a_refusal(
    site: FakeSite, settings: Settings, store: Store
):
    """F9: a challenge page served with HTTP 200 instead of the result table."""
    clock = Clock()
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    site.canned["POST search 2026"] = answer(200, CHALLENGE, content_type="text/html")
    clock.now += timedelta(minutes=10)
    first = drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    assert len(first) == 44 and store.kv_get("house:pause") is None  # one odd answer: a failed search

    clock.now += timedelta(minutes=10)
    with pytest.raises(HostBlocked) as second:
        drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    pause = store.kv_get("house:pause")
    assert (second.value.status, pause["status"], pause["minutes"], pause["request"]) == (
        200,
        200,
        15,
        "the member search",
    )
    assert pause["strange"].startswith("a page that is not its result table")
    reason = HouseClerk._pause_reason(pause)
    assert "the second answer in a row that is not its own" in reason and "handled as a refusal" in reason

    clock.now = _until(pause)
    with pytest.raises(HostBlocked):  # still not the site's own answer: the pause doubles
        drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    assert store.kv_get("house:pause")["minutes"] == 30

    del site.canned["POST search 2026"]
    clock.now = _until(store.kv_get("house:pause"))
    assert len(drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)) == 44
    assert store.kv_get("house:pause") is None and store.kv_get("house:strange") is None
    assert site.log.count("POST search 2026") == 1 + 4


def test_the_site_s_own_answer_between_two_odd_ones_starts_the_count_again(
    site: FakeSite, settings: Settings, store: Store
):
    clock = Clock()
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    for odd in (True, False, True, False, True):
        if odd:
            site.canned["POST search 2026"] = answer(200, CHALLENGE, content_type="text/html")
        else:
            site.canned.pop("POST search 2026")
        clock.now += timedelta(minutes=10)
        assert len(drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)) == 44
    assert store.kv_get("house:pause") is None
    assert store.kv_get("house:strange")["the member search"]["count"] == 1


@pytest.mark.parametrize("odd_year", [2027, 2026])
def test_in_january_the_other_year_s_table_does_not_start_the_count_again(
    site: FakeSite, settings: Settings, store: Store, odd_year: int
):
    """S39: both years are asked at every poll in January. Before, the table of the year that still
    read reset the count, so odd answers for the other year never counted as a refusal: a failed
    search at every poll, and a pass note of "nothing new" while its index still answered."""
    clock = Clock(datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc))
    site.index[2027] = (index_zip(2027, []), "Sat, 02 Jan 2027 09:00:00 GMT")
    since = date(2026, 12, 1)
    drive(settings, store, lambda client, http: client.discover(since), clock=clock)
    site.canned[f"POST search {odd_year}"] = answer(200, CHALLENGE, content_type="text/html")
    clock.now += timedelta(minutes=10)
    assert len(drive(settings, store, lambda client, http: client.discover(since), clock=clock)) == 22
    assert store.kv_get("house:pause") is None  # one odd answer: a failed search, the index still serves

    clock.now += timedelta(minutes=10)
    with pytest.raises(HostBlocked) as second:
        drive(settings, store, lambda client, http: client.discover(since), clock=clock)
    pause = store.kv_get("house:pause")
    assert (second.value.status, pause["request"], pause["minutes"]) == (200, "the member search", 15)
    assert pause["strange"].startswith("a page that is not its result table")

    clock.now = _until(pause)  # the other year's table does not clear the record either: the pause doubles
    with pytest.raises(HostBlocked):
        drive(settings, store, lambda client, http: client.discover(since), clock=clock)
    assert (store.kv_get("house:pause")["minutes"], store.kv_get("house:pause")["refusals"]) == (30, 2)

    del site.canned[f"POST search {odd_year}"]
    clock.now = _until(store.kv_get("house:pause"))
    assert len(drive(settings, store, lambda client, http: client.discover(since), clock=clock)) == 22
    assert store.kv_get("house:pause") is None and store.kv_get("house:strange") is None


@pytest.mark.parametrize(
    ("first", "last", "old_year"),
    [
        # 31 January, 23:30 and 23:50 in Washington. From 1 February 2026 is looked at once a day, and
        # not before a day has passed since the last poll of January read it.
        ("2027-02-01T04:30:00Z", "2027-02-01T04:50:00Z", 2026),
        # 30 December, 23:45, and the daily look at 2025 on 31 December, 23:50. From 1 January 2025 is
        # not looked at any more.
        ("2026-12-31T04:45:00Z", "2027-01-01T04:50:00Z", 2025),
    ],
)
def test_an_odd_answer_for_a_year_the_next_poll_does_not_ask_about_does_not_hold_the_count(
    site: FakeSite, settings: Settings, store: Store, first: str, last: str, old_year: int
):
    """R3X-02: an odd answer for the old year in the last poll of January held the count of odd search
    answers for a day, while the new year's table came in at every poll, so one odd answer for the new
    year hours later paused the feed, and each later one doubled the pause. Only a year that the next
    poll asks about again can hold the count (S39 stays: in January both years are asked)."""
    clock = Clock(parse_iso(first))
    site.index[2027] = (index_zip(2027, []), "Thu, 31 Dec 2026 09:00:00 GMT")
    since = date(2026, 12, 1)

    def poll() -> None:
        drive(settings, store, lambda client, http: client.discover(since), clock=clock)

    poll()
    site.canned[f"POST search {old_year}"] = answer(200, CHALLENGE, content_type="text/html")
    clock.now = parse_iso(last)
    poll()  # one odd answer: a failed search
    assert store.kv_get("house:strange")["the member search"]["years"] == [old_year]
    del site.canned[f"POST search {old_year}"]
    for _round in range(3):
        clock.now += timedelta(hours=1)
        poll()
        assert store.kv_get("house:strange") is None, "the table of 2027 did not start the count again"
        site.canned["POST search 2027"] = answer(200, CHALLENGE, content_type="text/html")
        clock.now += timedelta(minutes=10)
        poll()  # one odd answer for 2027 between its tables: a failed search, no pause
        assert store.kv_get("house:pause") is None
        del site.canned["POST search 2027"]
        clock.now += timedelta(minutes=10)
        poll()
    assert site.log.count(f"POST search {old_year}") == 2


def test_the_old_year_s_daily_look_holds_the_count_of_odd_answers_outside_january(
    site: FakeSite, settings: Settings, store: Store
):
    """R3X review: from February to December the old year is looked at once a day and the new year at
    every poll. Two odd answers in a row for the old year's daily look are a refusal: the new year's
    tables between them do not start the count again, because the old year is still due (its look
    failed). Before the hold was checked against the years due, this branch had no test: asking
    about every watched year instead passed the whole suite."""
    clock = Clock(datetime(2027, 3, 10, 12, 0, tzinfo=timezone.utc))
    site.index[2027] = (index_zip(2027, []), "Sat, 02 Jan 2027 09:00:00 GMT")
    since = date(2027, 2, 1)

    def poll() -> None:
        drive(settings, store, lambda client, http: client.discover(since), clock=clock)

    poll()
    clock.now += timedelta(days=1, minutes=5)  # the daily look at 2026 is due again
    site.canned["POST search 2026"] = answer(200, CHALLENGE, content_type="text/html")
    poll()  # one odd answer: a failed search, no pause
    assert store.kv_get("house:pause") is None
    clock.now += timedelta(minutes=10)
    with pytest.raises(HostBlocked) as blocked:
        poll()
    pause = store.kv_get("house:pause")
    assert (blocked.value.status, pause["request"], pause["minutes"]) == (200, "the member search", 15)
    assert site.log.count("POST search 2026") == 3


def test_an_odd_answer_holds_the_count_for_a_day_at_most_while_that_year_s_search_keeps_failing(
    site: FakeSite, settings: Settings, store: Store
):
    """R3X review: after one odd answer for 2026, its search only failed (HTTP 500), so 2026 stayed due
    and held the count, renewed by every odd answer for 2027; isolated odd answers for 2027 about a day
    apart then paused the feed for days, each pause twice as long (30 minutes after 1 day 16 hours,
    60 after 2 days 13 hours). A year holds the count for a day at most after its own last odd answer:
    "the second in a row within a day"."""
    clock = Clock(datetime(2027, 3, 10, 12, 0, tzinfo=timezone.utc))
    site.index[2027] = (index_zip(2027, []), "Sat, 02 Jan 2027 09:00:00 GMT")
    since = date(2027, 2, 1)

    def poll() -> None:
        drive(settings, store, lambda client, http: client.discover(since), clock=clock)

    poll()
    clock.now += timedelta(days=1, minutes=5)  # the daily look at 2026 is due
    site.canned["POST search 2026"] = answer(200, CHALLENGE, content_type="text/html")
    poll()  # 2026's only odd answer
    odd_2026_at = clock.now
    site.canned["POST search 2026"] = answer(500, b"busy", content_type="text/html")  # then it only fails
    pauses = []
    for _round in range(3):
        for _ in range(4):
            clock.now += timedelta(hours=5)
            poll()  # 2027 answers its table at every poll
        site.canned["POST search 2027"] = answer(200, CHALLENGE, content_type="text/html")
        clock.now += timedelta(minutes=10)
        try:
            poll()
        except HostBlocked:
            pause = store.kv_get("house:pause")
            pauses.append((clock.now - odd_2026_at, pause["minutes"], pause["refusals"]))
            clock.now = _until(pause)
        del site.canned["POST search 2027"]
    # The first odd answer for 2027 comes 20 hours 10 minutes after 2026's, with no answer of 2026's own
    # between them: that is a refusal. The later ones come more than a day after it: failed searches.
    assert pauses == [(timedelta(hours=20, minutes=10), 15, 1)]


def test_an_answer_that_is_not_the_site_s_own_never_clears_the_record_of_a_refusal(
    site: FakeSite, settings: Settings, store: Store
):
    """F9: before, any answer but 403, 407 or 429 deleted the record, a challenge page included."""
    clock = Clock()
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    site.canned["POST search 2026"] = answer(403, b"Forbidden")
    clock.now += timedelta(minutes=10)
    with pytest.raises(HostBlocked):
        drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    clock.now = _until(store.kv_get("house:pause"))
    site.canned["POST search 2026"] = answer(200, CHALLENGE, content_type="text/html")
    assert len(drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)) == 44
    assert store.kv_get("house:pause")["minutes"] == 15  # kept
    clock.now += timedelta(minutes=10)
    with pytest.raises(HostBlocked):
        drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    assert (store.kv_get("house:pause")["minutes"], store.kv_get("house:pause")["refusals"]) == (30, 2)


@pytest.mark.parametrize(
    ("odd", "first_error"),
    [
        (answer(200, b"<html><body>Access check</body></html>", content_type="text/html"), HouseParseError),
        (answer(302, b"", location="https://disclosures-clerk.house.gov/"), HouseError),
    ],
)
def test_two_odd_answers_to_documents_in_a_row_pause_the_feed(
    site: FakeSite, settings: Settings, store: Store, odd, first_error
):
    """F9: a pass can fetch up to 120 documents; a challenge must not be met 120 times."""
    site.canned["GET ptr 2026/20037958"] = odd
    site.canned["GET ptr 2026/20038015"] = odd

    async def scenario(client: HouseClerk, http: Http):
        with pytest.raises(first_error):
            await client.fetch(stored_ref("20037958"))
        with pytest.raises(HostBlocked) as second:
            await client.fetch(stored_ref("20038015"))
        with pytest.raises(HostBlocked) as third:  # nothing is sent while the pause runs
            await client.fetch(stored_ref("20037958"))
        return second.value.status, third.value.status

    second, third = drive(settings, store, scenario)
    assert third == 0 and second in (200, 302)
    assert site.log == ["GET ptr 2026/20037958", "GET ptr 2026/20038015"]
    assert store.kv_get("house:pause")["request"] == "a PTR document"


def test_two_redirects_whose_body_trickles_still_pause_the_feed(
    site: FakeSite, settings: Settings, store: Store
):
    """R5H-01: a redirect comes back to this client unfollowed, and its body was read like an answer,
    for the whole deadline: one that trickled ended as an error of status 0, which is no answer at all,
    so a site that redirected every request that way was asked again and again, never paused."""
    for doc_id in ("20037958", "20038015"):
        site.canned[f"GET ptr 2026/{doc_id}"] = lambda: httpx.Response(
            302, headers={"Location": "https://disclosures-clerk.house.gov/"}, stream=_SlowPage()
        )

    async def scenario(client: HouseClerk, http: Http):
        http.deadline = 0.5
        with pytest.raises(HouseError, match="a redirect; it is not followed"):
            await client.fetch(stored_ref("20037958"))
        with pytest.raises(HostBlocked) as second:
            await client.fetch(stored_ref("20038015"))
        with pytest.raises(HostBlocked) as third:  # nothing is sent while the pause runs
            await client.fetch(stored_ref("20037958"))
        return second.value.status, third.value.status

    assert drive(settings, store, scenario) == (302, 0)
    assert site.log == ["GET ptr 2026/20037958", "GET ptr 2026/20038015"]
    pause = store.kv_get("house:pause")
    assert (pause["request"], pause["status"], pause["minutes"]) == ("a PTR document", 302, 15)


def test_a_desk_that_never_read_the_index_does_not_pass_old_documents_off_as_new(
    site: FakeSite, settings: Settings, store: Store
):
    """F2, case (a) of the review: before, this poll returned all 512 PTRs of 2026 without a date."""
    since = date(2026, 10, 29)  # what CONGRESS RADAR passes on 13 December with 45 days of backfill
    site.canned["GET index 2026"] = answer(502, b"Bad Gateway")
    clock = Clock()
    with pytest.raises(HouseError, match="the index of 2026 has never been read"):
        drive(settings, store, lambda client, http: client.discover(since), clock=clock)
    assert (
        drive(settings, store, lambda client, http: _state(client), clock=clock)["counts"]["held_back"] == 512
    )
    del site.canned["GET index 2026"]
    clock.now += timedelta(minutes=10)
    refs = drive(settings, store, lambda client, http: client.discover(since), clock=clock)
    assert len(refs) == 66 and all(ref.filing_date >= "2026-10-29" for ref in refs)


def test_the_old_year_s_search_rows_wait_for_its_index_and_the_current_year_goes_on(
    site: FakeSite, settings: Settings, store: Store, caplog
):
    """F2 and F5: the daily look at 2025 cannot read its index; 2026 is not held up by it."""
    site.canned["GET index 2025"] = answer(502, b"Bad Gateway")

    async def scenario(client: HouseClerk, http: Http):
        with caplog.at_level(logging.WARNING, logger="insiderdesk.sources.house"):
            refs = await client.discover(SINCE)
        return refs, client.state()

    refs, state = drive(settings, store, scenario)
    assert len(refs) == 44 and all(ref.filing_date for ref in refs)  # before: 44 + 514 undated
    assert state["counts"]["held_back"] == 514
    assert state["years"]["2025"]["index_failures"] == 1
    assert any(
        "the daily look at 2025 did not go through" in record.getMessage() for record in caplog.records
    )


def test_a_newer_index_that_leaves_out_ptrs_keeps_their_filing_dates(
    site: FakeSite, settings: Settings, store: Store, caplog
):
    """F2, case (b) of the review: a well-formed index that lists half of the PTRs it listed before."""
    since = date(2026, 10, 29)
    clock = Clock()
    before = drive(settings, store, lambda client, http: client.discover(since), clock=clock)
    lines = index_lines(2026)
    ptrs = [row["DocID"] for row in index_rows(2026) if row["FilingType"] == "P"]
    gone = set(ptrs[len(ptrs) // 2 :])
    site.index[2026] = (
        index_zip(2026, [line for doc_id, line in lines.items() if doc_id not in gone]),
        "Mon, 14 Dec 2026 14:09:30 GMT",
    )
    clock.now += timedelta(hours=12)
    with caplog.at_level(logging.WARNING, logger="insiderdesk.sources.house"):
        after = drive(settings, store, lambda client, http: client.discover(since), clock=clock)
        clock.now += timedelta(minutes=10)
        drive(settings, store, lambda client, http: client.discover(since), clock=clock)
    assert [(ref.report_id, ref.filing_date) for ref in after] == [
        (ref.report_id, ref.filing_date) for ref in before
    ]  # before the fix: 285 refs, 256 of them without a date
    left_out = [ref for ref in after if ref.report_id in gone]
    assert left_out and all(not ref.extra["in_index"] and ref.extra["in_search"] for ref in left_out)
    assert len(store.kv_get("house:index:2026")["dropped"]) == len(gone) == 256
    warned = [record.getMessage() for record in caplog.records if "no longer lists" in record.getMessage()]
    assert len(warned) == 1 and "no longer lists 256 PTRs" in warned[0]

    site.index[2026] = (INDEX_ZIP[2026], "Tue, 15 Dec 2026 14:09:30 GMT")
    clock.now += timedelta(hours=12)
    back = drive(settings, store, lambda client, http: client.discover(since), clock=clock)
    assert all(ref.extra["in_index"] for ref in back) and "dropped" not in store.kv_get("house:index:2026")


def test_a_row_the_index_cannot_read_keeps_the_filing_date_it_had(
    site: FakeSite, settings: Settings, store: Store
):
    """F2, case (c) of the review: a stray tab makes parse_index leave out the row of an old PTR."""
    clock = Clock()
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    oldest = min(
        (row for row in index_rows(2026) if row["FilingType"] == "P" and row["filing_date_iso"]),
        key=lambda row: row["filing_date_iso"],
    )
    lines = index_lines(2026)
    fields = lines[oldest["DocID"]].split("\t")
    fields[2] += "\t"  # a stray tab in the first name: ten fields
    broken = "\t".join(fields)
    site.index[2026] = (
        index_zip(2026, [broken if doc_id == oldest["DocID"] else line for doc_id, line in lines.items()]),
        "Mon, 14 Dec 2026 14:09:30 GMT",
    )
    clock.now += timedelta(hours=12)

    async def scenario(client: HouseClerk, http: Http):
        return await client.discover(SINCE), await client.discover(date(2026, 1, 1))

    recent, whole_year = drive(settings, store, scenario, clock=clock)
    assert len(recent) == 44 and oldest["DocID"] not in {ref.report_id for ref in recent}
    ref = next(ref for ref in whole_year if ref.report_id == oldest["DocID"])
    assert (ref.filing_date, ref.extra["in_index"], ref.extra["in_search"]) == (
        oldest["filing_date_iso"],
        False,
        True,
    )


def _february(site: FakeSite, settings: Settings, store: Store, clock: Clock) -> None:
    """December went normally; on 10 February 2027 the 2026 index has a column more in its header."""
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    with zipfile.ZipFile(io.BytesIO(INDEX_ZIP[2026])) as archive:
        text = archive.read("2026FD.txt").decode("utf-8")
    header, rest = text.split("\r\n", 1)
    wider = {"2026FD.txt": f"{header}\tExtra\r\n{rest}".encode(), "2026FD.xml": b"<FinancialDisclosure />"}
    site.index[2026] = (index_zip(2026, [], members=wider), "Mon, 01 Feb 2027 14:09:30 GMT")
    site.index[2027] = (index_zip(2027, []), "Mon, 08 Feb 2027 14:09:30 GMT")
    line = "Hon.\tLast\tFirst\t\tP\tCA11\t2027\t2/9/2027\t20040001"
    site.search[2027] = search_page(
        [search_block(dict(zip(house.INDEX_COLUMNS, line.split("\t"), strict=True)))]
    )
    clock.now = datetime(2027, 2, 10, 5, 0, tzinfo=timezone.utc)
    del site.log[:]


def test_from_february_a_failing_index_of_the_old_year_does_not_send_its_search_at_every_poll(
    site: FakeSite, settings: Settings, store: Store
):
    """F4: before, the whole-year search of 2026 went out at every poll, 144 times a day."""
    clock = Clock()
    _february(site, settings, store, clock)

    async def day(client: HouseClerk, http: Http):
        for _poll in range(144):
            assert [ref.report_id for ref in await client.discover(date(2027, 1, 1))] == ["20040001"]
            clock.now += timedelta(minutes=10)

    drive(settings, store, day, clock=clock)
    counts = collections.Counter(site.log)
    assert (counts["POST search 2026"], counts["GET index 2026"], counts["POST search 2027"]) == (1, 1, 144)
    assert store.kv_get("house:checks:2026")["index_failures"] == 1


def test_a_failed_daily_look_at_the_old_year_does_not_hide_the_current_year(
    site: FakeSite, settings: Settings, store: Store, caplog
):
    """F5: before, every poll raised and the new PTR of 2027 was never returned."""
    clock = Clock()
    _february(site, settings, store, clock)
    site.canned["POST search 2026"] = answer(500, b"Server Error")

    async def scenario(client: HouseClerk, http: Http):
        with caplog.at_level(logging.WARNING, logger="insiderdesk.sources.house"):
            refs = await client.discover(date(2027, 1, 1))
        return refs, client.state()

    refs, state = drive(settings, store, scenario, clock=clock)
    assert [ref.report_id for ref in refs] == ["20040001"]
    assert state["years"]["2026"]["search_failures"] == 1 and state["years"]["2026"]["index_failures"] == 1
    assert len(state["problems"]) == 2 and all("2026" in problem for problem in state["problems"])
    assert any(
        "the daily look at 2026 did not go through" in record.getMessage() for record in caplog.records
    )


def test_a_search_outage_is_shown_in_the_state(site: FakeSite, settings: Settings, store: Store):
    """F7: while the index is current the poll goes through, so the outage has to show in state()."""
    clock = Clock()
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    site.canned["POST search 2026"] = answer(503, b"Service Unavailable")
    for _poll in range(3):
        clock.now += timedelta(minutes=10)
        assert len(drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)) == 44
    state = drive(settings, store, lambda client, http: _state(client), clock=clock)
    year = state["years"]["2026"]
    assert (year["search_failures"], year["search_failed_at"], year["search_checked_at"]) == (
        3,
        iso(clock.now),
        iso(NOW),
    )
    assert year["search_error"].startswith("HTTP 503 for https://disclosures-clerk.house.gov/")
    assert state["problems"] == [
        f"the member search for 2026 failed 3 times in a row, last at {iso(clock.now)}: {year['search_error']}"
    ]
    del site.canned["POST search 2026"]
    clock.now += timedelta(minutes=10)
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    state = drive(settings, store, lambda client, http: _state(client), clock=clock)
    assert state["years"]["2026"]["search_failures"] == 0 and state["problems"] == []


def test_oddities_are_logged_once_per_new_answer_and_never_by_state(
    site: FakeSite, settings: Settings, store: Store, caplog
):
    """F8: before, each of these was logged at every poll and at every state() call."""
    blocks = search_rows_html(SEARCH_CA16)
    odd_name = re.sub(r'(target="_blank">)[^<]*(</a>)', r"\1NoCommaName\2", blocks["20037958"])
    odd_name = odd_name.replace("/20037958.pdf", "/20039999.pdf")
    other_year = blocks["20034736"].replace("ptr-pdfs/2026/20034736", "ptr-pdfs/2025/20034736")
    site.search = {2026: search_page([blocks["20037958"], blocks["9116426"], other_year, odd_name])}
    lines = index_lines(2026)
    site.index = {
        2026: (index_zip(2026, [lines[doc_id] for doc_id in CA16]), INDEX_MODIFIED[2026]),
        2025: (index_zip(2025, [lines["20037958"].replace("\t2026\t", "\t2025\t")]), INDEX_MODIFIED[2025]),
    }
    clock = Clock()

    async def scenario(client: HouseClerk, http: Http):
        with caplog.at_level(logging.WARNING, logger="insiderdesk.sources.house"):
            for _poll in range(30):
                await client.discover(SUMMER)
                clock.now += timedelta(hours=1)
            for _call in range(20):
                client.state()

    drive(settings, store, scenario, clock=clock)
    messages = [record.getMessage() for record in caplog.records]
    assert sum("DocID 20039999 is not in the verified shape" in m for m in messages) == 1
    assert (
        sum("links DocID 20034736 under 2025 but the index lists it under 2026" in m for m in messages) == 1
    )
    assert sum("that the index of 2026 lists too (20037958)" in m for m in messages) == 1
    assert site.log.count("GET index 2026") == 3  # read, then two 304s: no new body, nothing logged again
    assert site.log.count("POST search 2026") == 30


def test_search_rows_under_another_label_are_left_out_with_one_warning_per_answer(
    site: FakeSite, settings: Settings, store: Store, caplog
):
    """F10: a renamed label used to make the search give no PTR at all, without a word."""
    clock = Clock()
    drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)
    site.search[2026] = SEARCH_2026.replace(b"PTR Original", b"PTR Filing")
    with caplog.at_level(logging.WARNING, logger="insiderdesk.sources.house"):
        for _poll in range(3):
            clock.now += timedelta(minutes=10)
            assert len(drive(settings, store, lambda client, http: client.discover(SINCE), clock=clock)) == 44
    messages = [record.getMessage() for record in caplog.records]
    label = [m for m in messages if "under another label" in m]
    assert len(label) == 1 and "512 rows" in label[0] and "'PTR Filing' 512" in label[0]
    empty = [m for m in messages if "and no PTR" in m]
    assert empty == [
        "House search 2026: the answer lists 521 filings and no PTR, where the last answer listed 512 PTRs"
    ]
    assert store.kv_get("house:search:2026")["rows"] == []


# --- what goes out, and what is kept -------------------------------------------------------------------
def test_every_request_is_identified_as_the_project_and_none_carries_a_name(
    site: FakeSite, settings: Settings, store: Store
):
    site.pdfs[(2026, "20037958")] = (HOUSE / "ptr" / "20037958.pdf").read_bytes()
    clock = Clock()

    async def scenario(client: HouseClerk, http: Http):
        refs = await client.discover(SINCE)
        clock.now += timedelta(hours=12)
        await client.discover(SINCE)
        await client.fetch(next(ref for ref in refs if ref.report_id == "20037958"))

    drive(settings, store, scenario, clock=clock)
    assert len(site.requests) == 4 + 2 + 1
    names = {row["Last"] for row in index_rows(2026) if row["FilingType"] == "P" and len(row["Last"]) > 3}
    for request in site.requests:
        assert request.headers["user-agent"] == settings.user_agent == "insiderdesk-test/0 (unit tests)"
        assert request.url.host == "disclosures-clerk.house.gov" and request.url.scheme == "https"
        assert (
            request.url.query == b"" and "cookie" not in request.headers and "referer" not in request.headers
        )
        sent = request.content.decode() + str(request.url) + " ".join(request.headers.values())
        assert not any(field in sent for field in ("LastName", "State", "District", "@"))
        assert not any(name in sent for name in names)
        if request.method == "POST":
            assert re.fullmatch(rb"FilingYear=20\d\d", request.content)
        else:
            assert request.content == b""


def test_state_for_the_status_panel(site: FakeSite, settings: Settings, store: Store):
    async def scenario(client: HouseClerk, http: Http):
        empty = client.state()
        await client.discover(SINCE)
        return empty, client.state()

    empty, state = drive(settings, store, scenario)
    assert empty["counts"]["ptrs"] == 0 and empty["last_search_check"] is None and empty["pause"] is None
    assert empty["enabled"] is True and empty["years_watched"] == [2026, 2025]
    assert state["source"] == SRC_HOUSE and state["enabled"] is True and state["reason"] == ""
    assert state["last_search_check"] == state["last_index_refresh"] == iso(NOW)
    assert state["index_last_modified"] == {"2026": INDEX_MODIFIED[2026], "2025": INDEX_MODIFIED[2025]}
    assert state["years"]["2026"] == {
        "every_poll": True,
        "search_checked_at": iso(NOW),
        "search_changed_at": iso(NOW),
        "search_ptrs": 512,
        "search_failures": 0,
        "search_failed_at": None,
        "search_error": None,
        "index_checked_at": iso(NOW),
        "index_status": 200,
        "index_refreshed_at": iso(NOW),
        "index_last_modified": INDEX_MODIFIED[2026],
        "index_ptrs": 512,
        "index_failures": 0,
        "index_failed_at": None,
        "index_error": None,
    }
    assert state["problems"] == [] and empty["problems"] == []
    assert state["years"]["2025"]["every_poll"] is False
    assert (state["years"]["2025"]["search_ptrs"], state["years"]["2025"]["index_ptrs"]) == (514, 515)
    assert state["counts"] == {
        "ptrs": 1027,
        "electronic": 444 + 449,
        "paper": 68 + 66,
        "in_index": 1027,
        "in_search": 1026,
        "search_only": 0,
        "index_only": 1,
        "without_filing_date": 0,
        "held_back": 0,
    }
    json.dumps(state)  # the panel gets plain data


def test_the_client_works_without_a_store(site: FakeSite, settings: Settings):
    site.small()
    clock = Clock()

    async def scenario(client: HouseClerk, http: Http):
        first = await client.discover(SUMMER)
        clock.now += timedelta(minutes=10)
        return first, await client.discover(SUMMER), sorted(client._memory)

    first, second, keys = drive(settings, None, scenario, clock=clock)
    assert first == second and len(first) == 3
    assert site.log == [
        "POST search 2026",
        "GET index 2026",
        "POST search 2025",
        "GET index 2025",
        "POST search 2026",
    ]
    assert all(key.startswith("house:") for key in keys)


def test_stored_rows_that_are_not_this_class_s_own_are_ignored(
    site: FakeSite, settings: Settings, store: Store
):
    site.small()
    drive(settings, store, lambda client, http: client.discover(SINCE))
    record = store.kv_get("house:index:2026")
    record["rows"] += [["../../etc", "", "x", "y", "", "CA01", None], "junk", [1, 2], None]
    store.kv_set("house:index:2026", record)
    store.kv_set("house:search:2025", {"sha256": "x", "rows": "not a list"})
    store.kv_set("house:pause", {"until": "not a time"})

    async def scenario(client: HouseClerk, http: Http):
        return client.enabled(), client.state()["counts"]["ptrs"]

    assert drive(settings, store, scenario) == ((True, ""), 3)


# --- the real site ------------------------------------------------------------------------------------
def _is_the_site_s_own(kind: str, status: int, content: bytes) -> bool:
    """Whether an answer has the shape seen on 2026-12-13 for that kind of request."""
    if kind == "search":
        return status == 200 and b"<table" in content and b"Filing Year" in content
    if kind == "index":
        return status in (304, 404) or (status == 200 and content[:2] == b"PK")
    return status == 404 or (status == 200 and content[:5] == b"%PDF-")


@pytest.mark.live
def test_live_search_index_and_one_document(tmp_path: Path):
    """Against disclosures-clerk.house.gov itself: one search, one conditional index request, one PDF.

    The store is first filled from the committed captures through the replayed site, as if 12
    hours earlier, so that the index is due and its request is the conditional one, and the
    previous year is not due (in January it is asked about as well). Shapes only are asserted.
    Every answer is looked at before the next request leaves: one that is not the site's own (an
    error, a refusal, a challenge page) is handed to the client as a refusal, which stops the run
    with nothing more sent.
    """
    settings = Settings(db_path=tmp_path / "live.db", price_provider="none")
    store = Store(settings.db_path)
    now = datetime.now(timezone.utc)
    year = years_to_watch(now)[0]
    since = (now - timedelta(days=45)).date()
    sent: list[tuple[str, str, int]] = []
    live_log = logging.getLogger("insiderdesk.tests.house.live")

    async def offline():
        async with Http(settings, store, sleep=no_sleep) as http:
            earlier = HouseClerk(http, settings, store, now=lambda: now - house.INDEX_REFRESH)
            await earlier.discover(since)

    async def live():
        async with Http(settings, store) as http:
            real_request = http.request

            async def watched(method: str, url: str, **options):
                kind = "search" if url == house.SEARCH_URL else "index" if url.endswith("FD.zip") else "ptr"
                try:
                    resp = await real_request(method, url, **options)
                except http_layer.HTTPError as exc:
                    sent.append((method, kind, exc.status))
                    live_log.info("live %s %s -> HTTP %s: the run stops", method, kind, exc.status)
                    if isinstance(exc, HostBlocked):
                        raise
                    raise HostBlocked(exc.status or 599, url, 0.0, "an error: the live run stops") from exc
                sent.append((method, kind, resp.status))
                live_log.info("live %s %s -> HTTP %s, %s bytes", method, kind, resp.status, len(resp.content))
                if not _is_the_site_s_own(kind, resp.status, resp.content):
                    raise HostBlocked(resp.status, url, 0.0, "not the site's own answer: the live run stops")
                return resp

            http.request = watched
            client = HouseClerk(http, settings, store)
            refs = await client.discover(since)
            live_log.info(
                "live discover: %s PTRs filed since %s, %s listed by the search only, %s by the index only",
                len(refs),
                since,
                sum(not ref.extra["in_index"] for ref in refs),
                sum(not ref.extra["in_search"] for ref in refs),
            )
            newest = next((ref for ref in refs if not ref.paper and ref.filing_date), None)
            report = await client.fetch(newest) if newest else None
            if report is not None:
                live_log.info(
                    "live document %s: %s rows, %s warnings, filed at %s (%s), sha256 %s",
                    report.ref.report_id,
                    len(report.rows),
                    len(report.warnings),
                    report.filed_at,
                    report.filed_precision,
                    report.extra["sha256"],
                )
            return refs, report

    try:
        with respx.mock(assert_all_called=False) as router:
            replay = FakeSite(router)
            replay.search = {year: SEARCH_2026} if year == 2026 else {}
            replay.index = {y: (INDEX_ZIP[y], INDEX_MODIFIED[y]) for y in (2025, 2026)}
            run(offline())
        refs, report = run(live())
    finally:
        store.close()

    expected = [("POST", "search"), ("GET", "index")] * len(years_to_watch(now))
    assert [(method, kind) for method, kind, _status in sent] == expected + [("GET", "ptr")] * bool(report)
    assert all(ref.source == SRC_HOUSE and re.fullmatch(r"\d{4,8}", ref.report_id) for ref in refs)
    assert all(parse_ptr_url(ref.url) == (ref.extra["year"], ref.report_id) for ref in refs)
    assert all(ref.filing_date is None or re.fullmatch(r"\d{4}-\d{2}-\d{2}", ref.filing_date) for ref in refs)
    assert len({ref.report_id for ref in refs}) == len(refs)
    if report is not None:
        assert report.paper is False and report.rows
        assert report.filed_precision in ("minute", "date") and report.filed_at
        assert report.extra["status_labels"] == len(report.rows)
        assert re.fullmatch(r"[0-9a-f]{64}", report.extra["sha256"])
