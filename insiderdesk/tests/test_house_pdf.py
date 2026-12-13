"""House Clerk PTR PDFs: the parser against the committed documents and their golden files.

Offline. The PDFs, their response headers and the goldens were captured on 2026-12-13
(``tests/fixtures/house/MANIFEST.md``); the goldens were read by eye against the documents.
Nothing here depends on the wall clock, the locale or the time zone of the machine.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import io
import json
import math
import re
import struct
import time
import zlib
from collections.abc import Sequence

import pdfplumber
import pytest
from pdfminer.arcfour import Arcfour
from pdfminer.cmapdb import FileUnicodeMap
from pdfminer.data_structures import NumberTree
from pdfminer.pdfdocument import PDFDocument, PDFXRefFallback
from pdfminer.pdfinterp import PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser

from helpers import FIXTURES
from insiderdesk.models import SRC_HOUSE
from insiderdesk.sources import house_pdf
from insiderdesk.sources.house_pdf import (
    HouseError,
    HouseParseError,
    count_status_anchors,
    is_efiled,
    key_text,
    nul_key,
    parse_http_date,
    parse_ptr_pdf,
    us_date,
)
from insiderdesk.sources.ptr import PtrReport, PtrRow, ReportRef, parse_amount

HOUSE = FIXTURES / "house"
PTR = HOUSE / "ptr"
PAPER = HOUSE / "ptr_paper"
GOLDEN = HOUSE / "expected" / "ptr"
GOLDEN_PAPER = HOUSE / "expected" / "ptr_paper"

DOC_IDS = sorted(p.stem for p in GOLDEN.glob("*.json"))
PAPER_IDS = sorted(p.stem for p in GOLDEN_PAPER.glob("*.json"))
ENCRYPTED = {  # MANIFEST.md: the nine fixtures filed up to 2026-07-15
    "20020055",
    "20026489",
    "20030594",
    "20033705",
    "20033725",
    "20034452",
    "20034579",
    "20034589",
    "20035003",
}
LISTED_NAME = "Name As Listed"  # stands in for the name of the index row; never a real one


# --- helpers ------------------------------------------------------------------------------------------
def pdf_bytes(doc_id: str) -> bytes:
    return ((PTR if is_efiled(doc_id) else PAPER) / f"{doc_id}.pdf").read_bytes()


def golden(doc_id: str) -> dict:
    folder = GOLDEN if is_efiled(doc_id) else GOLDEN_PAPER
    return json.loads((folder / f"{doc_id}.json").read_text(encoding="utf-8"))


def last_modified_of(doc_id: str) -> str:
    """The Last-Modified header the site sent with the fixture PDF (headers/ptr_<DocID>.pdf.GET.200...)."""
    dump = (HOUSE / "headers" / f"ptr_{doc_id}.pdf.GET.200.headers.txt").read_text(encoding="utf-8")
    return re.search(r"(?mi)^last-modified: (.+?)\s*$", dump).group(1)


def ref_for(doc_id: str, **changes) -> ReportRef:
    """The reference the index gives for a fixture document (the golden's ``source`` block)."""
    source = golden(doc_id)["source"]
    fields = {
        "source": SRC_HOUSE,
        "report_id": doc_id,
        "url": source["url"],
        "filer_name": LISTED_NAME,
        "filing_date": source["index_filing_date"],
        "state_district": source["index_state_dst"],
        "paper": not is_efiled(doc_id),
        "extra": {"year": source["index_year"]},
    }
    fields.update(changes)
    return ReportRef(**fields)


@functools.cache
def parsed(doc_id: str, with_header: bool = True) -> PtrReport:
    """One parse per fixture for the read-only tests (13 pages take a second)."""
    header = last_modified_of(doc_id) if with_header else None
    return parse_ptr_pdf(pdf_bytes(doc_id), ref_for(doc_id), last_modified=header)


def row_as_golden(row: PtrRow) -> dict:
    """A ``PtrRow`` in the schema of expected/ptr/*.json: every golden field comes out of the row.

    The golden keeps an exact amount as floor and ceiling plus the printed decimals; ``PtrRow`` keeps
    the exact value in both bounds and the printed decimals in ``details["amount_exact"]``.
    """
    details = row.details
    return {
        "n": int(row.row),
        "transaction_id": details["amended_id"],
        "owner": row.owner_raw or None,
        "asset_raw": details["asset_raw"],
        "asset_name": row.asset_name,
        "ticker": row.ticker,
        "asset_type": row.asset_type_raw,
        "transaction_type": row.tx_type_raw,
        "transaction_date": row.tx_date,
        "notification_date": row.notified_date,
        "amount_raw": row.amount_raw,
        "amount_kind": details["amount_kind"],
        "amount_min": None if row.amount_min is None else math.floor(row.amount_min),
        "amount_max": None if row.amount_max is None else math.ceil(row.amount_max),
        "amount_exact": details["amount_exact"],
        "cap_gains_over_200": details["cap_gains_over_200"],
        "filing_status": details["filing_status"],
        "subholding_of": details["subholding"],
        "location": details["location"],
        "description": details["description"],
        "comments": details["comments"],
    }


def report_as_golden(report: PtrReport) -> dict:
    extra = report.extra
    return {
        "doc_id": extra["filing_id"],
        "page_count": extra["page_count"],
        "filer": extra["filer"],
        "signed_name": extra["signed_name"],
        "signed_date": extra["signed_date"],
        "ipo": extra["ipo"],
        "document_comments": extra["document_comments"],
        "transactions": [row_as_golden(row) for row in report.rows],
    }


def golden_differences(report: PtrReport, expected: dict) -> list[str]:
    """Every field where a parsed report and its golden disagree, each named (``row 3 ticker: 'A' != 'B'``)."""
    mine = report_as_golden(report)
    differences = [
        f"{key}: {mine.get(key)!r} != {expected.get(key)!r}"
        for key in sorted(set(mine) | set(expected))
        if key != "transactions" and mine.get(key) != expected.get(key)
    ]
    rows, golden_rows = mine["transactions"], expected.get("transactions") or []
    if len(rows) != len(golden_rows):
        differences.append(f"{len(rows)} rows parsed but {len(golden_rows)} in the golden")
    for row, golden_row in zip(rows, golden_rows, strict=False):  # a length mismatch is reported above
        differences += [
            f"row {golden_row.get('n')} {key}: {row.get(key)!r} != {golden_row.get(key)!r}"
            for key in sorted(set(row) | set(golden_row))
            if row.get(key) != golden_row.get(key)
        ]
    return differences


def stream_object(content: bytes, *, compress: bool = True, keys: bytes = b"") -> bytes:
    """The body of a stream object; FlateDecode-compressed unless ``compress`` is False."""
    data = zlib.compress(content) if compress else content
    flate = b"/Filter /FlateDecode " if compress else b""
    return b"<< %s%s/Length %d >>\nstream\n%s\nendstream" % (keys, flate, len(data), data)


GREY_PIXEL = (  # a 1 x 1 image, the stand-in for the one scanned image every page of a paper PTR draws
    b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8 "
    b"/Length 1 >>\nstream\n\x80\nendstream"
)
DRAW_PIXEL = b"q 612 0 0 792 0 0 cm /Im0 Do Q"


def assemble(bodies: dict[int, bytes], *, trailer: bytes = b"") -> bytes:
    """A PDF of objects 1 to N with these bodies and a classic cross-reference table.

    ``trailer`` keys go into the trailer dictionary as given.
    """
    out = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for n in sorted(bodies):
        offsets[n] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (n, bodies[n])
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(bodies) + 1)
    for n in sorted(bodies):
        out += b"%010d 00000 n \n" % offsets[n]
    out += b"trailer\n<< /Size %d /Root 1 0 R %s>>\nstartxref\n%d\n%%%%EOF\n" % (
        len(bodies) + 1,
        trailer,
        xref,
    )
    return bytes(out)


def build_pdf(
    contents: list[bytes],
    *,
    compress: bool = True,
    form: bytes | None = None,
    keys: bytes = b"",
    objects: Sequence[bytes] = (),
    trailer: bytes = b"",
) -> bytes:
    """A minimal, valid PDF: one page per content stream, Helvetica as /F1 and a 1 x 1 image as /Im0.

    The content is FlateDecode-compressed, as in every e-filed PTR, unless ``compress`` is False.
    ``form`` adds a form XObject /X0 with that content to every page; like the page 1 form of a PTR
    it has no resources of its own and uses those of the page. ``keys`` go into the dictionary of
    every page content stream, as given (with ``compress=False``, a stream encoded by the test).
    ``objects`` are added as they are, numbered after all the others, and nothing refers to them;
    ``trailer`` keys go into the trailer.
    """
    bodies: dict[int, bytes] = {
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        4: GREY_PIXEL,
    }
    xobjects = b"/Im0 4 0 R"
    number = 5
    if form is not None:
        bodies[number] = stream_object(
            form, compress=compress, keys=b"/Type /XObject /Subtype /Form /BBox [0 0 612 792] "
        )
        xobjects += b" /X0 %d 0 R" % number
        number += 1
    kids: list[bytes] = []
    for content in contents:
        bodies[number] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> /XObject << %s >> >> /Contents %d 0 R >>"
            % (xobjects, number + 1)
        )
        bodies[number + 1] = stream_object(content, compress=compress, keys=keys)
        kids.append(b"%d 0 R" % number)
        number += 2
    bodies[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    bodies[2] = b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % len(kids)
    for body in objects:
        bodies[number] = body
        number += 1
    return assemble(bodies, trailer=trailer)


def text_content(lines: list[str]) -> bytes:
    """Content that shows the lines in Helvetica 10 pt, one under the other (no parentheses in them)."""
    shown = b" ".join(b"(" + line.encode("latin-1") + b") Tj T*" for line in lines)
    return b"BT /F1 10 Tf 72 720 Td 14 TL " + shown + b" ET"


def tiny_pdf(pages: list[list[str]], *, compress: bool = True) -> bytes:
    """A minimal, valid text PDF (Helvetica 10 pt): one list of lines per page, no parentheses in them."""
    return build_pdf([text_content(lines) for lines in pages], compress=compress)


def scan_pdf(page_count: int) -> bytes:
    """A minimal scan: every page draws one image and shows no text, as the three paper PTRs do."""
    return build_pdf([DRAW_PIXEL] * page_count)


def stream_span(data: bytes, objid: int) -> tuple[int, int]:
    """Where the bytes of stream object ``objid`` start and end in the file."""
    head = re.search(rb"(?<![0-9])%d 0 obj" % objid, data)
    start = data.index(b"stream", head.end()) + len(b"stream")
    start += 2 if data[start : start + 2] == b"\r\n" else 1
    return start, data.index(b"endstream", start)


def content_objids(data: bytes) -> list[list[int]]:
    """The object numbers of the content streams of every page, read with pdfminer."""
    doc = PDFDocument(PDFParser(io.BytesIO(data)))
    pages = []
    for page in PDFPage.create_pages(doc):
        value = page.attrs["Contents"]
        refs = value if isinstance(value, list) else [value]
        pages.append([ref.objid for ref in refs])
    return pages


def edit_lines(monkeypatch, edit) -> None:
    """Let ``edit(page_number, lines)`` change what the parser sees of each page before it reads it."""
    original = house_pdf._page_lines

    def edited(page):
        lines = original(page)
        changed = edit(page.page_number, lines)
        for line in lines if changed is None else changed:
            line.text = " ".join(word["text"] for word in line.words)
        return lines if changed is None else changed

    monkeypatch.setattr(house_pdf, "_page_lines", edited)


DATE_WORD = re.compile(r"\d{2}/\d{2}/\d{4}")


def is_row_line(line) -> bool:
    return line.size == 9.0 and sum(bool(DATE_WORD.fullmatch(w["text"])) for w in line.words) >= 2


def is_status_line(line) -> bool:
    return line.text.startswith(key_text("F5 S5") + ":")


def all_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from all_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from all_strings(item)


# --- the documents against their goldens ------------------------------------------------------------
def test_every_golden_has_its_pdf_and_the_other_way_round():
    assert len(DOC_IDS) == 15 and len(PAPER_IDS) == 2
    assert sorted(p.stem for p in PTR.glob("*.pdf")) == DOC_IDS
    assert sorted(p.stem for p in PAPER.glob("*.pdf")) == PAPER_IDS
    assert all(is_efiled(doc_id) for doc_id in DOC_IDS)
    assert not any(is_efiled(doc_id) for doc_id in PAPER_IDS)


@pytest.mark.parametrize("doc_id", DOC_IDS)
def test_report_parses_to_exactly_its_golden(doc_id: str):
    expected = golden(doc_id)
    source = expected.pop("source")
    report = parsed(doc_id)
    assert golden_differences(report, expected) == []
    assert report.warnings == []
    assert report.paper is False
    assert report.ref.report_id == doc_id == report.extra["filing_id"]
    assert report.filer_name == expected["filer"]["name"]
    assert report.extra["filer"]["state_district"] == source["index_state_dst"]
    assert report.extra["signed_date"] == source["index_filing_date"]
    assert [row.row for row in report.rows] == [str(n) for n in range(1, len(report.rows) + 1)]
    assert report.extra["status_labels"] == len(report.rows) == len(expected["transactions"])


def test_a_golden_mismatch_names_the_field_that_differs():
    expected = golden("20036867")
    expected.pop("source")
    expected["signed_date"] = "2026-12-11"
    expected["transactions"][0]["ticker"] = "XYZ"
    assert golden_differences(parsed("20036867"), expected) == [
        "signed_date: '2026-12-10' != '2026-12-11'",
        "row 1 ticker: 'STT' != 'XYZ'",
    ]
    expected["transactions"].append(dict(expected["transactions"][0], n=2))
    assert "1 rows parsed but 2 in the golden" in golden_differences(parsed("20036867"), expected)


def test_the_fixture_set_holds_223_transactions_on_15_reports():
    assert sum(len(parsed(doc_id).rows) for doc_id in DOC_IDS) == 223


@pytest.mark.parametrize("doc_id", DOC_IDS)
def test_normalised_fields_follow_the_printed_ones(doc_id: str):
    owners = {"": "self", "SP": "spouse", "JT": "joint", "DC": "child"}
    types = {"P": "purchase", "S": "sale_full", "S (partial)": "sale_partial", "E": "exchange"}
    for row in parsed(doc_id).rows:
        assert row.owner == owners[row.owner_raw]
        assert row.tx_type == types[row.tx_type_raw]
        assert row.asset_type == {"ST": "stock", "OP": "option"}.get(row.asset_type_raw, "other")
        assert (row.amount_min, row.amount_max) == parse_amount(row.amount_raw)
        assert row.comment == row.details["description"]
        assert 1 <= row.details["page"] <= parsed(doc_id).extra["page_count"]
        assert row.details["filing_status"] in ("New", "Amended")
        assert (row.details["amended_id"] is None) == (row.details["filing_status"] == "New")
        tail = f" ({row.ticker})" if row.ticker else ""
        assert row.details["asset_raw"] == f"{row.asset_name}{tail} [{row.asset_type_raw}]"


def test_facts_read_off_the_documents_by_hand():
    """Values checked by eye against the PDFs on 2026-12-13 (docs/sources/house.md sections 4.4 to 4.6)."""
    row = parsed("20036867").rows[0]  # a spouse's partial sale with the cap-gains box ticked
    assert (row.owner, row.owner_raw, row.ticker) == ("spouse", "SP", "STT")
    assert (row.asset_name, row.asset_type) == ("State Street Corporation Common Stock", "stock")
    assert (row.tx_type, row.tx_date, row.notified_date) == ("sale_partial", "2026-11-17", "2026-11-17")
    assert (row.amount_min, row.amount_max, row.amount_raw) == (50001.0, 100000.0, "$50,001 - $100,000")
    assert row.details["cap_gains_over_200"] is True and row.details["page"] == 1

    row = parsed("20020055").rows[0]  # blank owner column: the member; no ticker; an [HN] asset
    assert (row.owner, row.owner_raw, row.ticker, row.asset_type, row.asset_type_raw) == (
        "self",
        "",
        None,
        "other",
        "HN",
    )

    options = [r for r in parsed("20033725").rows if r.asset_type == "option"]
    assert [(r.row, r.ticker, r.asset_type_raw) for r in options] == [
        ("3", "GOOGL", "OP"),
        ("5", "AMZN", "OP"),
        ("9", "AAPL", "OP"),
        ("11", "NVDA", "OP"),
    ]
    assert options[0].comment == (
        "Purchased 20 call options with a strike price of $150 and an expiration date of 1/15/27."
    )
    exchange = parsed("20033725").rows[15]  # an exchange with an exact amount, cents included
    assert (exchange.tx_type, exchange.amount_raw) == ("exchange", "$15.00")
    assert (exchange.amount_min, exchange.amount_max) == (15.0, 15.0)
    assert (exchange.details["amount_kind"], exchange.details["amount_exact"]) == ("exact", "15.00")

    cents = parsed("20035563").rows[22]
    assert (cents.amount_raw, cents.amount_min, cents.amount_max) == ("$344.99", 344.99, 344.99)
    assert cents.details["amount_exact"] == "344.99"
    assert parsed("20035563").rows[5].ticker == "BRK.B"
    late = parsed("20035563").rows[31]  # dated the day after the report was filed: passed through
    assert late.tx_date == "2026-10-28" and parsed("20035563").extra["signed_date"] == "2026-10-27"

    over = parsed("20034579").rows[1]  # the open-ended bracket, wrapped over two lines
    assert (over.amount_raw, over.amount_min, over.amount_max) == (
        "Spouse/DC Over $1,000,000",
        1000001.0,
        None,
    )
    assert over.details["amount_kind"] == "over" and over.details["location"] is not None

    for doc_id, printed_id in (("20034452", "2000154444"), ("20030594", "2000140313")):
        amended = parsed(doc_id).rows[0]
        assert (amended.details["amended_id"], amended.details["filing_status"]) == (printed_id, "Amended")

    cusip = parsed("20035821").rows[1]  # a CUSIP in parentheses is not a ticker and stays in the name
    assert cusip.ticker is None and cusip.asset_name.endswith("(91282CGJ4)") and cusip.asset_type_raw == "GS"

    assert parsed("20035003").extra["document_comments"]
    assert all(parsed(doc_id).extra["ipo"] is False for doc_id in DOC_IDS)


def test_identical_rows_are_both_kept():
    rows = parsed("20035491").rows
    assert len(rows) == 99
    first, second = row_as_golden(rows[69]), row_as_golden(rows[70])
    assert (first.pop("n"), second.pop("n")) == (70, 71)
    assert first == second
    assert {row.owner for row in rows} == {"self", "joint", "child"}


def test_the_2025_documents_read_like_the_2026_ones():
    for doc_id in ("20026489", "20030594"):
        assert golden(doc_id)["source"]["index_year"] == 2025
        report = parsed(doc_id)
        assert report.warnings == [] and len(report.rows) == 1
        assert report.extra["signed_date"].startswith("2025-")
    crypto = parsed("20026489").rows[0]
    assert (crypto.asset_type_raw, crypto.asset_type, crypto.ticker, crypto.tx_date) == (
        "CT",
        "other",
        None,
        "2024-12-03",
    )


def test_encrypted_documents_parse_like_the_others_and_the_set_holds_both_kinds():
    seen = set()
    for doc_id in DOC_IDS:
        raw = pdf_bytes(doc_id)
        encrypted = b"/Encrypt" in raw  # read off the file itself, not asked of the parser
        assert parsed(doc_id).extra["encrypted"] is encrypted
        assert encrypted == (doc_id in ENCRYPTED)
        seen.add(encrypted)
    assert seen == {True, False}
    assert all(parsed(doc_id).warnings == [] and parsed(doc_id).rows for doc_id in ENCRYPTED)


def test_no_nul_character_reaches_any_value():
    for doc_id in DOC_IDS + PAPER_IDS:
        report = parsed(doc_id)
        texts = [report.filer_name, *all_strings(report.extra), *report.warnings]
        for row in report.rows:
            texts += [v for v in vars(row).values() if isinstance(v, str)]
            texts += list(all_strings(row.details))
        assert not any("\x00" in text or house_pdf.UNMAPPED in text for text in texts)


# --- paper filings ----------------------------------------------------------------------------------
@pytest.mark.parametrize("doc_id", PAPER_IDS)
def test_a_scan_is_a_paper_report_without_rows_and_not_an_error(doc_id: str):
    expected = golden(doc_id)
    assert expected["expected_parse_status"] == "needs_ocr" and expected["transactions"] is None
    report = parsed(doc_id)
    assert report.paper is True and report.rows == []
    assert report.extra["page_count"] == expected["page_count"]
    assert report.extra["filing_id"] is None and report.extra["encrypted"] is False
    assert report.filer_name == LISTED_NAME  # a scan prints no name that can be read
    assert len(report.warnings) == 1 and "no text layer" in report.warnings[0]
    midnight_eastern = {"8221321": "2026-02-09T05:00:00Z", "9116421": "2026-12-03T05:00:00Z"}[doc_id]
    assert (report.filed_at, report.filed_precision) == (midnight_eastern, "date")
    assert report.extra["last_modified"] == last_modified_of(doc_id)  # kept, but it is the scan time


def test_a_scan_the_index_has_not_dated_yet_has_no_filing_time():
    report = parse_ptr_pdf(pdf_bytes("9116421"), ref_for("9116421", filing_date=None))
    assert report.paper and report.filed_at is None and report.filed_precision == "date"
    assert any("filing date is not known" in w for w in report.warnings)


def test_paper_is_decided_by_the_document_and_a_disagreeing_docid_is_reported():
    scan = parse_ptr_pdf(pdf_bytes("9116421"), ref_for("9116421", report_id="20039999"))
    assert scan.paper and scan.rows == []
    assert any("20039999 has the shape of an electronic filing" in w for w in scan.warnings)

    imaged = parse_ptr_pdf(scan_pdf(1), ref_for("9116421"))
    assert imaged.paper and len(imaged.warnings) == 1

    electronic = parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867", report_id="9116421"))
    assert electronic.paper is False and len(electronic.rows) == 1
    assert any("does not have the shape of an electronic filing" in w for w in electronic.warnings)
    assert any("prints Filing ID 20036867 but was listed as DocID 9116421" in w for w in electronic.warnings)


def test_a_text_pdf_that_is_not_the_form_is_never_read_as_one():
    other = tiny_pdf([["Some other document", "with two lines of text"]])
    with pytest.raises(HouseParseError, match="none of the headings"):
        parse_ptr_pdf(other, ref_for("20036867"))
    listed_as_paper = parse_ptr_pdf(other, ref_for("9116421"))
    assert listed_as_paper.paper and listed_as_paper.rows == []
    assert any("text layer but none of the headings" in w for w in listed_as_paper.warnings)


# --- when the report was filed -----------------------------------------------------------------------
@pytest.mark.parametrize("doc_id", DOC_IDS)
def test_last_modified_is_the_filing_instant_of_every_e_filed_fixture(doc_id: str):
    header = last_modified_of(doc_id)
    report = parsed(doc_id)
    instant = parse_http_date(header)
    assert report.filed_precision == "minute"
    assert report.filed_at == instant.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert report.extra["last_modified"] == header


def test_a_filing_late_in_the_evening_keeps_its_instant_on_the_next_gmt_day():
    assert last_modified_of("20037958") == "Fri, 04 Dec 2026 03:48:32 GMT"
    report = parsed("20037958")
    assert report.extra["signed_date"] == "2026-12-03"  # 22:48 on the 3rd in Washington
    assert (report.filed_at, report.filed_precision) == ("2026-12-04T03:48:32Z", "minute")
    assert report.warnings == []


def test_without_a_header_the_printed_date_at_midnight_eastern_is_used():
    winter = parsed("20037958", with_header=False)
    assert (winter.filed_at, winter.filed_precision) == ("2026-12-03T05:00:00Z", "date")
    summer = parsed("20020055", with_header=False)  # filed 12 June: daylight saving time
    assert (summer.filed_at, summer.filed_precision) == ("2026-06-12T04:00:00Z", "date")
    assert winter.warnings == [] and summer.warnings == []
    assert winter.extra["last_modified"] is None


@pytest.mark.parametrize(
    "header, problem",
    [
        (
            "Sat, 05 Dec 2026 12:00:00 GMT",
            "is 2026-12-05 in U.S. Eastern time but the printed signature date",
        ),
        (
            "Thu, 03 Dec 2026 03:00:00 GMT",
            "is 2026-12-02 in U.S. Eastern time but the printed signature date",
        ),
        ("2026-12-04T03:48:32Z", "not an HTTP date"),
        ("Fri, 04 Dec 2026 03:48:32 +0100", "not an HTTP date"),
    ],
)
def test_a_header_that_disagrees_with_the_printed_date_does_not_win(header: str, problem: str):
    report = parse_ptr_pdf(pdf_bytes("20037958"), ref_for("20037958"), last_modified=header)
    assert (report.filed_at, report.filed_precision) == ("2026-12-03T05:00:00Z", "date")
    assert len(report.warnings) == 1 and problem in report.warnings[0]
    assert report.extra["last_modified"] == header
    assert report_as_golden(report)["transactions"] == golden("20037958")["transactions"]


def test_what_the_listing_said_is_compared_with_what_the_report_prints():
    report = parse_ptr_pdf(
        pdf_bytes("20037958"),
        ref_for("20037958", filing_date="2026-12-04", state_district="CA17"),
        last_modified=last_modified_of("20037958"),
    )
    assert any("prints State/District CA16 but was listed under CA17" in w for w in report.warnings)
    assert any(
        "dated 2026-12-03 but the index gives the filing date 2026-12-04" in w for w in report.warnings
    )
    assert (report.filed_at, report.filed_precision) == ("2026-12-04T03:48:32Z", "minute")  # the print stands


def test_the_result_does_not_depend_on_the_time_zone_of_the_process(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("the process time zone cannot be changed on this platform")
    results = []
    try:
        for zone in ("Asia/Tokyo", "America/Los_Angeles", "UTC"):
            monkeypatch.setenv("TZ", zone)
            time.tzset()
            with_header = parse_ptr_pdf(
                pdf_bytes("20037958"), ref_for("20037958"), last_modified=last_modified_of("20037958")
            )
            without = parse_ptr_pdf(pdf_bytes("20037958"), ref_for("20037958"))
            results.append((with_header.filed_at, without.filed_at, report_as_golden(with_header)))
    finally:
        monkeypatch.undo()
        time.tzset()
    assert results[0] == results[1] == results[2]
    assert results[0][:2] == ("2026-12-04T03:48:32Z", "2026-12-03T05:00:00Z")


@pytest.mark.parametrize(
    "value, expected",
    [
        ("Fri, 04 Dec 2026 03:48:32 GMT", "2026-12-04T03:48:32+00:00"),
        ("  Mon, 09 Feb 2026 20:01:44 GMT ", "2026-02-09T20:01:44+00:00"),
        ("Fri, 04 Dec 2026 03:48:32", None),
        ("Fri, 31 Feb 2026 03:48:32 GMT", None),
        ("Friday, 04-Dec-26 03:48:32 GMT", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_http_date(value, expected):
    result = parse_http_date(value)
    assert (result.isoformat() if result else None) == expected


# --- the self-check and the limits -------------------------------------------------------------------
def test_the_label_keys_are_the_ones_the_fixtures_print():
    """A pdfplumber or pdfminer release that maps the small-caps glyphs differently must fail here."""
    assert house_pdf.SECTION_KEYS == {
        "P7 T10 R5": "title",
        "F4 I10": "filer",
        "T11": "transactions",
        "I9 V6 D6": "vehicles",
        "C7": "comments",
        "I6 P5 O8": "ipo",
        "C12 3 S8": "certification",
    }
    assert house_pdf.LABEL_KEYS == {
        "F5 S5": "filing_status",
        "S9 O1": "subholding",
        "L7": "location",
        "D10": "description",
        "C7": "comments",
    }
    assert house_pdf.STATUS_LABEL_KEY == "F5 S5"
    assert nul_key("F" + "\x00" * 5 + " S" + "\x00" * 5) == "F5 S5" and nul_key("plain") is None
    assert all(nul_key(key_text(key)) == key for key in (*house_pdf.SECTION_KEYS, *house_pdf.LABEL_KEYS))

    def keys_of(doc_id: str) -> list[str]:
        found = []
        with pdfplumber.open(PTR / f"{doc_id}.pdf") as pdf:
            for page in pdf.pages:
                for line in (page.extract_text() or "").split("\n"):
                    key = nul_key(line)
                    if key is not None:
                        label, colon, _ = key.partition(":")
                        found.append(label + colon)
        return found

    headings = ["P7 T10 R5", "F4 I10", "T11", "I9 V6 D6", "I6 P5 O8", "C12 3 S8"]
    assert keys_of("20036867") == [*headings[:3], "F5 S5:", "S9 O1:", *headings[3:]]
    assert "C7" in keys_of("20035003") and "L7:" in keys_of("20034579") and "D10:" in keys_of("20033725")
    known = set(house_pdf.SECTION_KEYS) | {key + ":" for key in house_pdf.LABEL_KEYS}
    for doc_id in DOC_IDS:
        assert set(keys_of(doc_id)) <= known


@pytest.mark.parametrize("doc_id", DOC_IDS)
def test_the_flat_text_holds_one_status_label_per_transaction(doc_id: str):
    flat = (PTR / f"{doc_id}.pdfplumber.txt").read_text(encoding="utf-8")
    assert count_status_anchors(flat) == len(golden(doc_id)["transactions"])


def test_a_row_count_that_differs_from_the_label_count_is_an_error_naming_both(monkeypatch):
    monkeypatch.setattr(house_pdf, "count_status_anchors", lambda text: 0)
    with pytest.raises(
        HouseParseError, match=r"self-check failed: 4 transaction rows .* 0 filing-status labels"
    ):
        parse_ptr_pdf(pdf_bytes("20038015"), ref_for("20038015"))
    monkeypatch.setattr(house_pdf, "count_status_anchors", lambda text: 3)
    with pytest.raises(HouseParseError, match=r"4 transaction rows .* 6 filing-status labels"):
        parse_ptr_pdf(pdf_bytes("20038015"), ref_for("20038015"))  # two pages, three counted on each


def test_a_row_the_position_parser_misses_is_caught_by_the_label_count(monkeypatch):
    def drop_second_row(page_number, lines):
        starts = [i for i, line in enumerate(lines) if is_row_line(line)]
        if page_number == 1 and len(starts) >= 2:
            end = (
                starts[2]
                if len(starts) > 2
                else next(i for i, x in enumerate(lines) if x.text.startswith("*"))
            )
            return lines[: starts[1]] + lines[end:]
        return None

    edit_lines(monkeypatch, drop_second_row)
    with pytest.raises(
        HouseParseError, match=r"self-check failed: 3 transaction rows .* 4 filing-status labels"
    ):
        parse_ptr_pdf(pdf_bytes("20038015"), ref_for("20038015"))


@pytest.mark.parametrize(
    "data, problem",
    [
        (b"", "empty"),
        (b"this is not a PDF at all, just some bytes" * 50, "not a PDF"),
        (b"<html><body>Access denied</body></html>", "not a PDF"),
        (b"\x00" * 4096, "not a PDF"),
        (b"%PDF-1.4\n%%EOF\n", "could not be read"),
        (b"%PDF-1.4\n" + b"garbage " * 500 + b"\n%%EOF\n", "could not be read"),
    ],
)
def test_bytes_that_are_not_a_pdf_raise_the_module_s_own_error(data: bytes, problem: str):
    with pytest.raises(HouseParseError, match=problem):
        parse_ptr_pdf(data, ref_for("20036867"))


@pytest.mark.parametrize("doc_id", ["20036867", "20034452", "9116421"])
@pytest.mark.parametrize("keep", [0.1, 0.5, 0.9, 0.995])
def test_a_truncated_document_is_an_error_and_never_a_partial_result(doc_id: str, keep: float):
    data = pdf_bytes(doc_id)
    with pytest.raises(HouseParseError):
        parse_ptr_pdf(data[: int(len(data) * keep)], ref_for(doc_id))


def test_house_parse_error_is_a_house_error():
    assert issubclass(HouseParseError, HouseError) and issubclass(HouseError, RuntimeError)


def test_the_page_limit_is_enforced(monkeypatch):
    monkeypatch.setattr(house_pdf, "MAX_PDF_PAGES", 1)
    with pytest.raises(HouseParseError, match="more than the 1 pages"):
        parse_ptr_pdf(pdf_bytes("20038015"), ref_for("20038015"))  # two pages of text
    with pytest.raises(HouseParseError, match="more than the 1 pages"):
        parse_ptr_pdf(pdf_bytes("8221321"), ref_for("8221321"))  # a two-page scan
    assert len(parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867")).rows) == 1
    monkeypatch.setattr(house_pdf, "MAX_PDF_PAGES", 80)
    with pytest.raises(HouseParseError, match="more than the 80 pages"):
        parse_ptr_pdf(tiny_pdf([["page"]] * 81), ref_for("9116421"))
    assert parse_ptr_pdf(scan_pdf(80), ref_for("9116421")).extra["page_count"] == 80


def test_the_size_limit_is_checked_before_anything_is_parsed(monkeypatch):
    assert house_pdf.MAX_PDF_BYTES == 20 * 1024 * 1024 and house_pdf.MAX_PDF_PAGES == 80
    data = pdf_bytes("20036867")
    monkeypatch.setattr(house_pdf, "MAX_PDF_BYTES", len(data) - 1)
    monkeypatch.setattr(pdfplumber, "open", lambda *a, **k: pytest.fail("the PDF was opened"))
    with pytest.raises(HouseParseError, match="more than the"):
        parse_ptr_pdf(data, ref_for("20036867"))


def test_an_error_inside_the_pdf_library_never_escapes_as_such(monkeypatch):
    def broken(page):
        raise KeyError("a pdfminer internal")

    monkeypatch.setattr(house_pdf, "_page_lines", broken)
    with pytest.raises(HouseParseError, match="could not be read .KeyError"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))


def test_a_long_library_message_is_clipped_in_the_error(monkeypatch):
    def broken(page):
        raise ValueError("x" * 5000)

    monkeypatch.setattr(house_pdf, "_page_lines", broken)
    with pytest.raises(HouseParseError) as caught:
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))
    assert len(str(caught.value)) < 250 and str(caught.value).endswith("...)")


# --- a damaged or hostile PDF: an error before any page is laid out, never a shorter report --------
def zeroed(data: bytes, objid: int, keep: float) -> bytes:
    """The file with stream ``objid`` zeroed from ``keep`` of its length to its end; the length is kept."""
    start, end = stream_span(data, objid)
    cut = start + int((end - start) * keep)
    return data[:cut] + b"\x00" * (end - cut) + data[end:]


def no_layout(monkeypatch) -> None:
    """Fail the test if pdfplumber lays out a page: the check under test has to come first."""
    monkeypatch.setattr(house_pdf, "_page_lines", lambda page: pytest.fail("a page was laid out"))


def no_pages(monkeypatch) -> None:
    """Fail the test if pdfplumber makes a ``Page``: it resolves the page's rotation and boxes in full."""
    monkeypatch.setattr(pdfplumber.pdf, "Page", lambda *a, **k: pytest.fail("pdfplumber made a page"))


@pytest.mark.parametrize("keep", [0.3, 0.5, 0.7])
def test_a_damaged_content_stream_is_an_error_and_never_a_shorter_report(monkeypatch, keep: float):
    """The end of page 9's content zeroed in place used to give 92, 94 or 96 of 99 rows and no warning."""
    data = pdf_bytes("20035491")
    (page9,) = content_objids(data)[8]
    no_layout(monkeypatch)
    with pytest.raises(HouseParseError, match=rf"stream object {page9} of the PDF is damaged or cut short"):
        parse_ptr_pdf(zeroed(data, page9, keep), ref_for("20035491"))


def test_flipped_bytes_inside_a_content_stream_are_an_error(monkeypatch):
    """64 inverted bytes in the middle of page 2's content used to lose rows behind a few warnings."""
    data = bytearray(pdf_bytes("20035563"))
    (page2,) = content_objids(bytes(data))[1]
    start, end = stream_span(bytes(data), page2)
    middle = (start + end) // 2
    data[middle : middle + 64] = bytes(b ^ 0xFF for b in data[middle : middle + 64])
    no_layout(monkeypatch)
    with pytest.raises(HouseParseError, match=rf"stream object {page2} of the PDF is damaged"):
        parse_ptr_pdf(bytes(data), ref_for("20035563"))


def test_a_pdf_whose_content_is_all_damaged_is_an_error_and_not_a_scan(monkeypatch):
    """Every page content of an e-filed PTR zeroed in place: this used to come back as a paper filing."""
    data = pdf_bytes("20038015")
    for objids in content_objids(data):
        for objid in objids:
            data = zeroed(data, objid, 0.3)
    no_layout(monkeypatch)
    with pytest.raises(HouseParseError, match="damaged"):
        parse_ptr_pdf(data, ref_for("20038015"))


def test_an_object_the_cross_reference_table_misplaces_is_an_error(monkeypatch):
    """Page 2's content pointed at another object used to read as an empty page: 90 of 99 rows, no warning."""
    data = bytearray(pdf_bytes("20035491"))
    (page2,) = content_objids(bytes(data))[1]
    table = re.compile(rb"xref\s+(\d+) \d+\s+").match(bytes(data), data.rindex(b"\nxref") + 1)
    first = int(table.group(1))
    entry, object_1 = table.end() + (page2 - first) * 20, table.end() + (1 - first) * 20
    data[entry : entry + 10] = data[object_1 : object_1 + 10]
    no_layout(monkeypatch)
    with pytest.raises(
        HouseParseError, match=rf"object {page2} is not at byte [\d,]+, where it should start"
    ):
        parse_ptr_pdf(bytes(data), ref_for("20035491"))
    # the check made once the file is open still holds without the one made before opening it
    monkeypatch.setattr(house_pdf, "_check_before_opening", lambda data: 1)  # the one section it would read
    with pytest.raises(HouseParseError, match=rf"object {page2}, listed in the cross-reference table"):
        parse_ptr_pdf(bytes(data), ref_for("20035491"))


def test_a_page_tree_that_declares_another_page_count_is_an_error():
    data = tiny_pdf([["one page"]]).replace(b"/Count 1", b"/Count 2")
    with pytest.raises(HouseParseError, match="declares 2 pages but 1 can be read"):
        parse_ptr_pdf(data, ref_for("9116421"))


def test_without_text_every_page_must_show_a_scanned_image():
    """A blank page is not a scan: a PDF without text and without images used to be a paper filing."""
    for doc_id in ("9116421", "20036867"):
        with pytest.raises(HouseParseError, match="page 1 of the PDF has neither text nor a scanned image"):
            parse_ptr_pdf(tiny_pdf([[]]), ref_for(doc_id))
    with pytest.raises(HouseParseError, match="page 2 of the PDF has neither text nor a scanned image"):
        parse_ptr_pdf(build_pdf([DRAW_PIXEL, b"", DRAW_PIXEL]), ref_for("9116421"))
    assert parse_ptr_pdf(scan_pdf(3), ref_for("9116421")).paper


def test_text_drawn_by_content_that_has_no_checksum_is_refused():
    """Uncompressed content cannot be checked for damage; every e-filed PTR compresses its content."""
    with pytest.raises(HouseParseError, match="is not FlateDecode-compressed, so it cannot be checked"):
        parse_ptr_pdf(tiny_pdf([["Some other document"]], compress=False), ref_for("9116421"))


@pytest.mark.parametrize(
    "keys, encoded, problem",
    [
        (
            b"/Filter /ASCIIHexDecode ",
            text_content(["hex"]).hex().encode() + b">",
            "uses the ASCIIHexDecode filter",
        ),
        (b"/Filter /LZWDecode ", b"\x80\x0b\x60\x50\x22\x0c\x0c\x85\x01", "uses the LZWDecode filter"),
        (b"/Filter /FlateDecode ", zlib.compress(text_content(["short"]))[:-6], "damaged or cut short"),
        (b"/Filter /FlateDecode ", zlib.compress(text_content(["junk"])) + b"JUNK", "4 bytes follow the end"),
    ],
)
def test_a_stream_that_cannot_be_checked_or_is_not_whole_is_an_error(monkeypatch, keys, encoded, problem):
    no_layout(monkeypatch)
    with pytest.raises(HouseParseError, match=problem):
        parse_ptr_pdf(build_pdf([encoded], compress=False, keys=keys), ref_for("9116421"))


def test_a_stream_that_inflates_too_far_is_refused_before_layout(monkeypatch):
    """1 MB of spaces in a 1 KB file used to be read in full (64 MB took 0.5 s and 160 MB)."""
    no_layout(monkeypatch)
    spaces = build_pdf([b" " * (house_pdf.MAX_STREAM_BYTES + 1)])
    with pytest.raises(HouseParseError, match=r"inflates to more than 1,048,576 bytes"):
        parse_ptr_pdf(spaces, ref_for("9116421"))
    monkeypatch.setattr(house_pdf, "MAX_INFLATED_BYTES", 10_000)
    with pytest.raises(HouseParseError, match=r"inflate to more than 10,000 bytes"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))


def test_a_form_drawn_again_and_again_counts_every_time(monkeypatch):
    """A 957-byte file drawing a 32 KB form 64 times took 11 s and 556 MB before the content limit."""
    monkeypatch.setattr(house_pdf, "MAX_PAGE_CONTENT", 10_000)
    form = text_content(["x" * 40] * 20)  # about 1,100 bytes
    assert parse_ptr_pdf(build_pdf([b"/X0 Do\n" * 5], form=form), ref_for("9116421")).paper
    no_layout(monkeypatch)
    with pytest.raises(
        HouseParseError, match=r"page 1 can make the interpreter read 2\d,\d{3} bytes of content"
    ):
        parse_ptr_pdf(build_pdf([b"/X0 Do\n" * 20], form=form), ref_for("9116421"))


def test_a_form_that_draws_itself_is_refused(monkeypatch):
    no_layout(monkeypatch)
    with pytest.raises(HouseParseError, match="forms are drawn inside forms more than 4 deep"):
        parse_ptr_pdf(build_pdf([b"/X0 Do"], form=b"/X0 Do"), ref_for("9116421"))


def test_the_content_of_all_pages_together_is_limited(monkeypatch):
    monkeypatch.setattr(house_pdf, "MAX_DOC_CONTENT", 1_000)
    no_layout(monkeypatch)
    with pytest.raises(HouseParseError, match=r"more than 1,000 bytes of content"):
        parse_ptr_pdf(tiny_pdf([["x" * 300]] * 4), ref_for("9116421"))


@pytest.mark.parametrize(
    "content, problem",
    [
        (text_content(["x" * 100] * 170), "page 1 draws more than 16,384 bytes of text"),
        (b"10 10 m 20 20 l S\n" * 2700, "page 1 draws more than 8,000 path segments"),
        (b"/Im0 Do\n" * 17, "page 1 draws more than 16 XObjects"),
    ],
)
def test_what_a_page_draws_is_limited_before_it_is_laid_out(monkeypatch, content: bytes, problem: str):
    """A 880-byte file showing 256 KB of text took 7 s and 590 MB; now it stops at the count."""
    no_layout(monkeypatch)
    with pytest.raises(HouseParseError, match=problem):
        parse_ptr_pdf(build_pdf([content]), ref_for("9116421"))


def test_what_the_whole_document_draws_is_limited_before_any_page_is_laid_out(monkeypatch):
    monkeypatch.setitem(house_pdf.DOC_LIMITS, "bytes of text", 500)
    no_layout(monkeypatch)
    with pytest.raises(HouseParseError, match="the PDF draws more than 500 bytes of text"):
        parse_ptr_pdf(tiny_pdf([["x" * 300]] * 2), ref_for("9116421"))


def test_the_page_limit_is_checked_before_any_stream_or_page_is_read(monkeypatch):
    """Not even on a refusal may pdfplumber make the pages (its PDF.close() used to make them all)."""
    monkeypatch.setattr(house_pdf, "MAX_PDF_PAGES", 1)
    monkeypatch.setattr(house_pdf, "_check_streams", lambda doc: pytest.fail("the streams were read"))
    no_layout(monkeypatch)
    no_pages(monkeypatch)
    with pytest.raises(HouseParseError, match="more than the 1 pages"):
        parse_ptr_pdf(pdf_bytes("20038015"), ref_for("20038015"))


def to_unicode(body: bytes) -> bytes:
    """A ToUnicode map with these ranges and characters, framed as the maps of the PTR fonts are."""
    return (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        b"/CMapName /Adobe-Identity-UCS def /CMapType 2 def\n"
        b"1 begincodespacerange <0000> <FFFF> endcodespacerange\n" + body + b"\nendcmap\nend end"
    )


PTR_MAP = b"2 beginbfchar <0003> <0020> <0024> <0041> endbfchar"  # two codes, written like the PTR maps
TYPE0_FONT = (  # the font of the e-filed PTRs: Type0, Identity-H, a ToUnicode map, a CIDFontType2 font
    b"<< /Type /Font /Subtype /Type0 /BaseFont /AAAAAA+Arial /Encoding /Identity-H "
    b"/DescendantFonts [6 0 R] /ToUnicode 7 0 R >>"
)
CID_FONT = (
    b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /AAAAAA+Arial /CIDSystemInfo << /Registry (Adobe) "
    b"/Ordering (Identity) /Supplement 0 >> /DW 1000 /W [3 [278] 36 [667]] >>"
)


def font_pdf(
    font: bytes = TYPE0_FONT,
    descendant: bytes = CID_FONT,
    unicode_map: bytes = to_unicode(PTR_MAP),
    *,
    named: bytes = b"/F1 5 0 R",
    more: Sequence[bytes] = (),
    content: bytes = b"BT /F1 10 Tf 72 720 Td <00030024> Tj ET",
) -> bytes:
    """One page that shows a line in the font object 5, by default a font built like those of the PTRs.

    Object 6 is its descendant font and object 7 its ToUnicode map; ``named`` is the font dictionary
    of the page; ``more`` are objects 8, 9 ...
    """
    bodies = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << %s >> >> "
        b"/Contents 4 0 R >>" % named,
        4: stream_object(content),
        5: font,
        6: descendant,
        7: stream_object(unicode_map),
    }
    bodies.update(enumerate(more, start=8))
    return assemble(bodies)


def fonts_not_built(monkeypatch) -> None:
    """Fail the test if pdfminer builds a font: the check under test has to come first."""
    monkeypatch.setattr(PDFResourceManager, "get_font", lambda *a, **k: pytest.fail("pdfminer built a font"))


def chain(first: int, levels: int, width: int = 1) -> dict[int, bytes]:
    """Objects ``first`` ... ``first + levels``: each an array naming the next ``width`` times; the last is 0.

    Resolved in full, that is ``width ** levels`` values nested ``levels`` deep: 2**40 fit in 1.8 KB.
    """
    bodies = {n: b"[" + b" ".join([b"%d 0 R" % (n + 1)] * width) + b"]" for n in range(first, first + levels)}
    bodies[first + levels] = b"0"
    return bodies


HEADINGS_MISSING = "shows none of the headings of the verified layout"  # a font that passed every check


@pytest.mark.parametrize(
    "unicode_map, descendant",
    [
        (to_unicode(PTR_MAP), CID_FONT),
        (to_unicode(b"1 beginbfrange <0000> <FFFF> <0000> endbfrange"), CID_FONT),  # 65,536 codes
        (to_unicode(b"[" * 16 + b"]" * 16), CID_FONT.replace(b"[3 [278] 36 [667]]", b"[0 65535 500]")),
    ],
)
def test_fonts_built_like_those_of_the_ptrs_pass_the_font_checks(unicode_map: bytes, descendant: bytes):
    with pytest.raises(HouseParseError, match=HEADINGS_MISSING):
        parse_ptr_pdf(font_pdf(unicode_map=unicode_map, descendant=descendant), ref_for("20036867"))


@pytest.mark.parametrize(
    "changes, problem",
    [
        (  # 4 billion codes: a 1,390-byte file took 19 s and 2.9 GB before it failed
            {"unicode_map": to_unicode(b"1 beginbfrange <00000000> <FFFFFFFF> <0041> endbfrange")},
            "the font F1: its ToUnicode map gives a text for more codes than the 65,536 this parser accepts",
        ),
        (
            {"unicode_map": to_unicode(b"1 begincidrange <00000000> <FFFFFFFF> 0 endcidrange")},
            "its ToUnicode map gives a text for more codes than the 65,536",
        ),
        (
            {
                "unicode_map": to_unicode(
                    b"2 beginbfrange <0000> <FFFF> <0041> <0000> <FFFF> <0041> endbfrange"
                )
            },
            "its ToUnicode map gives a text for more codes than the 65,536",
        ),
        (
            {"unicode_map": to_unicode(b"[" * 17 + b"]" * 17)},
            "its ToUnicode map nests arrays and dictionaries more than 16 deep",
        ),
        (
            {"unicode_map": to_unicode(b"/Adobe-Japan1-UCS2 usecmap")},
            r"its ToUnicode map includes another map by name \(usecmap\)",
        ),
        (
            {"unicode_map": to_unicode(b"%" + b" " * 70_000)},
            r"its ToUnicode map has 70,\d{3} bytes, more than the 65,536 this parser accepts",
        ),
        (  # without a map pdfminer reads the font program's own character map; one took over 90 s
            {"font": TYPE0_FONT.replace(b" /ToUnicode 7 0 R", b"")},
            "the font F1 has no ToUnicode map",
        ),
        ({"font": TYPE0_FONT.replace(b"/Identity-H", b"/UniJIS-UCS2-H")}, "has the encoding UniJIS-UCS2-H"),
        (
            {
                "font": TYPE0_FONT.replace(b"/Identity-H", b"8 0 R"),
                "more": [stream_object(b"", keys=b"/Type /CMap /CMapName /UniJIS-UCS2-H ")],
            },
            "has the encoding an embedded map",
        ),
        (  # 2 billion widths
            {"descendant": CID_FONT.replace(b"[3 [278] 36 [667]]", b"[0 2000000000 500]")},
            "the font F1 declares more glyph widths than the 65,536 this parser accepts",
        ),
        (
            {"descendant": b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"},
            "is a Type0 font whose first descendant is not a CID font",
        ),
        (
            {"named": b"/F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"},
            "the font F1 is written into the resource dictionary instead of being an object of its own",
        ),
        ({"font": b"<< /Type /Font /Subtype /Type9 /BaseFont /Helvetica >>"}, "is of the kind Type9"),
        (  # pdfplumber resolves the name in full for every character shown
            {
                "descendant": CID_FONT.replace(b" /DW", b" /FontDescriptor 8 0 R /DW"),
                "more": [b"<< /Type /FontDescriptor /FontName [/A /B] /FontBBox [0 0 1000 1000] >>"],
            },
            "the font F1 has a /FontName that is an array or a dictionary",
        ),
        (
            {
                "descendant": CID_FONT.replace(b" /DW", b" /FontDescriptor 8 0 R /DW"),
                "more": [
                    b"<< /Type /FontDescriptor /FontName /AAAAAA+Arial /FontBBox 9 0 R >>",
                    *chain(9, 17).values(),
                ],
            },
            "the font F1: its /FontBBox nests arrays and dictionaries more than 16 deep",
        ),
        (  # the descriptor of a simple font is read as that of a CID font
            {
                "font": b"<< /Type /Font /Subtype /TrueType /BaseFont /AAAAAA+Arial "
                b"/Encoding /WinAnsiEncoding "
                b"/FirstChar 65 /LastChar 65 /Widths [500] /FontDescriptor 8 0 R >>",
                "more": [b"<< /Type /FontDescriptor /FontName << /A 1 >> /FontBBox [0 0 1000 1000] >>"],
            },
            "the font F1 has a /FontName that is an array or a dictionary",
        ),
        (  # a Type 3 font without a descriptor: pdfminer resolves the font's own /FontBBox in full
            {
                "font": b"<< /Type /Font /Subtype /Type3 /FontBBox 8 0 R /FontMatrix [0.001 0 0 0.001 0 0] "
                b"/CharProcs << >> /Encoding << /Differences [65 /a] >> /FirstChar 65 /LastChar 65 "
                b"/Widths [500] >>",
                "more": list(chain(8, 17).values()),
            },
            "the font F1: its /FontBBox nests arrays and dictionaries more than 16 deep",
        ),
        (  # pdfminer resolves every width in full: here 2**40 values in 1.8 KB
            {"descendant": CID_FONT.replace(b"[3 [278] 36 [667]]", b"[3 [8 0 R]]"), "more": [b"[1 2]"]},
            "the font F1 declares a glyph width that is not a number",
        ),
        (
            {
                "font": b"<< /Type /Font /Subtype /TrueType /BaseFont /AAAAAA+Arial "
                b"/Encoding /WinAnsiEncoding "
                b"/FirstChar 65 /LastChar 66 /Widths [500 8 0 R] >>",
                "more": [b"[500]"],
            },
            "the font F1 declares a glyph width that is not a number",
        ),
        (  # a 1 MB Type 1 header of brackets took 5.6 s and 245 MB
            {
                "font": b"<< /Type /Font /Subtype /Type1 /BaseFont /AAAAAA+Embedded /FirstChar 65 /LastChar 65 "
                b"/Widths [500] /FontDescriptor 8 0 R >>",
                "more": [
                    b"<< /Type /FontDescriptor /FontName /AAAAAA+Embedded /Flags 4 /FontBBox [0 0 1000 1000] "
                    b"/ItalicAngle 0 /Ascent 800 /Descent -200 /CapHeight 700 /StemV 80 /FontFile 9 0 R >>",
                    stream_object(b"[" * 1000, keys=b"/Length1 1000 /Length2 0 /Length3 0 "),
                ],
            },
            "the font F1 has no /Encoding, so pdfminer would read one from its embedded Type 1 program",
        ),
    ],
)
def test_a_font_unlike_those_of_the_ptrs_is_refused_before_pdfminer_builds_it(monkeypatch, changes, problem):
    no_layout(monkeypatch)
    fonts_not_built(monkeypatch)
    with pytest.raises(HouseParseError, match=problem):
        parse_ptr_pdf(font_pdf(**changes), ref_for("20036867"))


def test_the_codes_and_widths_of_the_fonts_are_counted_over_the_document(monkeypatch):
    """pdfminer builds a map for every font that uses it, so a map two fonts share counts twice."""
    monkeypatch.setattr(house_pdf, "MAX_CMAP_ENTRIES", 100)
    monkeypatch.setattr(house_pdf, "MAX_WIDTH_ENTRIES", 100)
    sixty = to_unicode(b"1 beginbfrange <0000> <003B> <0041> endbfrange")
    with pytest.raises(HouseParseError, match=HEADINGS_MISSING):
        parse_ptr_pdf(font_pdf(unicode_map=sixty), ref_for("20036867"))
    no_layout(monkeypatch)
    fonts_not_built(monkeypatch)
    two_fonts = {"named": b"/F1 5 0 R /F2 8 0 R", "more": [TYPE0_FONT]}  # both use object 7
    with pytest.raises(
        HouseParseError, match="the font F2: its ToUnicode map gives a text for more codes than the 100"
    ):
        parse_ptr_pdf(font_pdf(unicode_map=sixty, **two_fonts), ref_for("20036867"))
    sixty_widths = CID_FONT.replace(b"[3 [278] 36 [667]]", b"[0 59 500]")
    with pytest.raises(HouseParseError, match="the font F2 declares more glyph widths than the 100"):
        parse_ptr_pdf(font_pdf(descendant=sixty_widths, **two_fonts), ref_for("20036867"))
    simple = (  # two TrueType fonts that share one /Widths array of 60: pdfminer builds 60 widths for each
        b"<< /Type /Font /Subtype /TrueType /BaseFont /AAAAAA+Arial /Encoding /WinAnsiEncoding /FirstChar 0 "
        b"/Widths 9 0 R >>"
    )
    with pytest.raises(HouseParseError, match="the font F2 declares more glyph widths than the 100"):
        parse_ptr_pdf(
            font_pdf(simple, named=b"/F1 5 0 R /F2 8 0 R", more=[simple, b"[" + b"500 " * 60 + b"]"]),
            ref_for("20036867"),
        )
    # a range is counted before pdfminer's code adds its codes one by one, even in the check itself
    monkeypatch.setattr(FileUnicodeMap, "add_cid2unichr", lambda *a: pytest.fail("a code was added"))
    with pytest.raises(
        HouseParseError, match="the font F1: its ToUnicode map gives a text for more codes than"
    ):
        parse_ptr_pdf(
            font_pdf(unicode_map=to_unicode(b"1 beginbfrange <0000> <00C7> <0041> endbfrange")),
            ref_for("20036867"),
        )


def test_the_number_of_fonts_and_the_size_of_a_map_are_limited(monkeypatch):
    no_layout(monkeypatch)
    fonts_not_built(monkeypatch)
    monkeypatch.setattr(house_pdf, "MAX_FONTS", 1)
    with pytest.raises(HouseParseError, match="the pages of the PDF name more than 1 fonts"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))
    monkeypatch.setattr(house_pdf, "MAX_CMAP_BYTES", 100)
    with pytest.raises(HouseParseError, match=r"its ToUnicode map has \d{3} bytes, more than the 100"):
        parse_ptr_pdf(font_pdf(), ref_for("20036867"))


@pytest.mark.parametrize(
    "contents, form, problem",
    [
        (
            [DRAW_PIXEL + b" " + b"[" * 17 + b"]" * 17],
            None,
            "nests arrays and dictionaries more than 16 deep",
        ),
        ([b"/X0 Do " + DRAW_PIXEL], b"[" * 17 + b"]" * 17, "nests arrays and dictionaries more than 16 deep"),
        (  # 64 K numbers and 32 K operators on one page of an 858-byte file took 5.4 s
            [DRAW_PIXEL + b" " + b"1 " * 65],
            None,
            "a content stream of the PDF leaves more than 64 operands waiting for an operator",
        ),
        ([DRAW_PIXEL + b" " + b"1 1 g " * 65], None, "leaves more than 64 operands waiting for an operator"),
    ],
)
def test_content_is_interpreted_with_bounds_before_it_is_laid_out(monkeypatch, contents, form, problem):
    """256 KiB of opening brackets on one page took 1.2 s and 96 MB; the PTRs nest 1 deep and hold 6."""
    no_layout(monkeypatch)
    with pytest.raises(HouseParseError, match=problem):
        parse_ptr_pdf(build_pdf(contents, form=form), ref_for("9116421"))


def test_content_within_the_bounds_is_read():
    within = DRAW_PIXEL + b" " + b"[" * 16 + b"]" * 16 + b" " + b"1 " * 63
    assert parse_ptr_pdf(build_pdf([within]), ref_for("9116421")).paper


def scan_with(
    *,
    page: bytes = b"",
    colorspace: bytes = b"/DeviceGray",
    more: dict[int, bytes] | None = None,
    trailer=b"",
    catalog: bytes = b"",
) -> bytes:
    """A one-page scan like ``scan_pdf(1)``: ``page`` keys are added to the page dictionary (a key given
    twice takes the second value), ``colorspace`` is the colour space of the image, ``more`` are objects
    6, 7 ..., ``trailer`` keys go into the trailer and ``catalog`` keys into the catalog."""
    bodies = {
        1: b"<< /Type /Catalog /Pages 2 0 R " + catalog + b">>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /XObject << /Im0 4 0 R >> >> "
        b"/Contents 5 0 R " + page + b">>",
        4: GREY_PIXEL.replace(b"/DeviceGray", colorspace),
        5: stream_object(DRAW_PIXEL),
        **(more or {}),
    }
    return assemble(bodies, trailer=trailer)


@pytest.mark.parametrize("key", ["Rotate", "MediaBox", "CropBox", "TrimBox", "BleedBox", "ArtBox"])
def test_the_rotation_and_boxes_of_a_page_are_walked_before_pdfplumber_resolves_them(monkeypatch, key):
    """Resolved in full when pdfplumber makes a page: a 2.7 KB /Rotate of 2**40 values ran for over 40 s."""
    no_pages(monkeypatch)
    no_layout(monkeypatch)
    data = scan_with(page=b"/%s 6 0 R " % key.encode(), more=chain(6, 17))
    with pytest.raises(
        HouseParseError, match=f"the /{key} of page 1 nests arrays and dictionaries more than 16"
    ):
        parse_ptr_pdf(data, ref_for("9116421"))
    wide = scan_with(page=b"/%s 6 0 R " % key.encode(), more=chain(6, 14, width=2))
    with pytest.raises(HouseParseError, match=f"the /{key} of page 1 brings the values .* past 10,000"):
        parse_ptr_pdf(wide, ref_for("9116421"))


def test_the_document_information_is_walked_before_pdfplumber_opens_the_file(monkeypatch):
    """pdfplumber resolves every value of it in full while it opens the file, before any check can run."""
    monkeypatch.setattr(pdfplumber, "open", lambda *a, **k: pytest.fail("pdfplumber opened the PDF"))
    info = {6: b"<< /Producer (scanner) /Title 7 0 R >>"}
    with pytest.raises(HouseParseError, match="the document information entry /Title nests arrays and dict"):
        parse_ptr_pdf(scan_with(more={**info, **chain(7, 17)}, trailer=b"/Info 6 0 R "), ref_for("9116421"))
    with pytest.raises(HouseParseError, match="the document information entry /Title brings the values"):
        parse_ptr_pdf(
            scan_with(more={**info, **chain(7, 14, 2)}, trailer=b"/Info 6 0 R "), ref_for("9116421")
        )


def label_tree(first: int, levels: int, width: int = 1) -> dict[int, bytes]:
    """Objects ``first`` ... ``first + levels`` of a page label tree: each node's /Kids names the next
    ``width`` times, and the last node labels every page with its number."""
    bodies = {
        n: b"<< /Kids [" + b" ".join([b"%d 0 R" % (n + 1)] * width) + b"] >>"
        for n in range(first, first + levels)
    }
    bodies[first + levels] = b"<< /Nums [0 << /S /D >>] >>"
    return bodies


def test_the_page_label_tree_is_walked_before_pdfminer_reads_it(monkeypatch):
    """pdfminer reads it when it yields the first page, every /Kids reference followed every time it is
    met: a 1.6 KB tree 8 nodes deep, each naming the next 10 times, ran for more than 30 s."""
    monkeypatch.setattr(NumberTree, "_parse", lambda self: pytest.fail("pdfminer read the page labels"))
    no_pages(monkeypatch)
    with pytest.raises(HouseParseError, match="the page label tree of the PDF nests arrays and dictionaries"):
        parse_ptr_pdf(scan_with(catalog=b"/PageLabels 6 0 R ", more=label_tree(6, 8)), ref_for("9116421"))
    with pytest.raises(
        HouseParseError, match="the page label tree of the PDF brings the values .* past 10,000"
    ):
        parse_ptr_pdf(
            scan_with(catalog=b"/PageLabels 6 0 R ", more=label_tree(6, 6, width=5)), ref_for("9116421")
        )


def test_what_pdfminer_copies_from_an_image_is_walked_every_time_the_image_is_drawn(monkeypatch):
    """pdfplumber resolves an image's size, mask, bits and colour space in full for every drawing of it."""
    no_layout(monkeypatch)
    with pytest.raises(HouseParseError, match="page 1: the image Im0: its /ColorSpace nests arrays"):
        parse_ptr_pdf(scan_with(colorspace=b"6 0 R", more=chain(6, 17)), ref_for("9116421"))
    # each page: its /MediaBox, 5 values, and the 4 values of its one image, each drawing counted
    monkeypatch.setattr(house_pdf, "MAX_RESOLVED", 17)
    with pytest.raises(
        HouseParseError, match="page 2: the image Im0: its /ColorSpace brings the values .* past 17"
    ):
        parse_ptr_pdf(scan_pdf(2), ref_for("9116421"))
    monkeypatch.setattr(house_pdf, "MAX_RESOLVED", 12)
    with pytest.raises(
        HouseParseError, match="page 1: the image Im0: its /ColorSpace brings the values .* past 12"
    ):
        parse_ptr_pdf(build_pdf([DRAW_PIXEL + b" " + DRAW_PIXEL]), ref_for("9116421"))


def test_values_within_the_bounds_are_resolved(monkeypatch):
    info = {6: b"<< /Title 7 0 R >>"}
    assert parse_ptr_pdf(
        scan_with(more={**info, **chain(7, 16)}, trailer=b"/Info 6 0 R "), ref_for("9116421")
    ).paper
    assert parse_ptr_pdf(scan_with(colorspace=b"6 0 R", more=chain(6, 12, 2)), ref_for("9116421")).paper
    labels = scan_with(catalog=b"/PageLabels 6 0 R ", more=label_tree(6, 6, width=2))  # 64 leaves, 14 deep
    assert parse_ptr_pdf(labels, ref_for("9116421")).paper
    monkeypatch.setattr(house_pdf, "MAX_RESOLVED", 18)
    assert parse_ptr_pdf(scan_pdf(2), ref_for("9116421")).paper
    monkeypatch.setattr(house_pdf, "MAX_RESOLVED", 13)
    assert parse_ptr_pdf(build_pdf([DRAW_PIXEL + b" " + DRAW_PIXEL]), ref_for("9116421")).paper


def test_the_walk_counts_every_value_as_often_as_it_is_reached_and_before_it_reads_it(monkeypatch):
    shared = [1, 2, 3]
    resolved = house_pdf._Resolved()
    resolved.walk([shared, {"A": shared}], "a test value")
    assert resolved.values == 1 + 2 + 3 + 1 + 3  # the list, its 2 items, the 3 of one, the 1 of the dict, 3
    nested: list = []
    for _ in range(15):
        nested = [nested]
    house_pdf._Resolved().walk(nested, "16 arrays")
    with pytest.raises(HouseParseError, match="17 arrays nests arrays and dictionaries more than 16 deep"):
        house_pdf._Resolved().walk([nested], "17 arrays")
    calls = []
    monkeypatch.setattr(house_pdf, "resolve1", lambda value: calls.append(value) or value)
    with pytest.raises(HouseParseError, match="a wide value brings the values .* past 10,000"):
        house_pdf._Resolved().walk([list(range(20_000))] * 10, "a wide value")
    assert (
        len(calls) == 2
    )  # the outer list and the first wide one: their items are counted before they are read


def xref_stream_pdf(
    *,
    xref_keys: bytes = b"",
    xref_extra: bytes = b"",
    xref_twice: bool = False,
    objstm_extra: bytes = b"",
    objstm_at: int = 0,
    prev_to_itself: bool = False,
) -> bytes:
    """A one-page scan built like the three paper PTRs, which pdfminer has to decode streams to open.

    Its cross-reference data is a stream (object 7) and its page tree (object 2) is kept in an object
    stream (object 5). ``xref_keys`` go into the dictionary of the cross-reference stream;
    ``xref_extra`` and ``objstm_extra`` are added to the decoded data of the two streams;
    ``xref_twice`` compresses the cross-reference stream twice, with two filters; ``objstm_at`` moves
    the entry of the object stream that many bytes; ``prev_to_itself`` names the section as its own
    previous one.
    """
    held = b"2 0 << /Type /Pages /Kids [3 0 R] /Count 1 >>" + objstm_extra
    bodies = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /XObject << /Im0 4 0 R >> >> "
        b"/Contents 6 0 R >>",
        4: GREY_PIXEL,
        5: stream_object(held, keys=b"/Type /ObjStm /N 1 /First 4 "),
        6: stream_object(DRAW_PIXEL),
    }
    out = bytearray(b"%PDF-1.5\n")
    offsets: dict[int, int] = {}
    for n in sorted(bodies):
        offsets[n] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (n, bodies[n])
    xref_at = len(out)
    entries = [
        (0, 0, 255),
        (1, offsets[1], 0),
        (2, 5, 0),  # object 2 is the first object of object stream 5
        (1, offsets[3], 0),
        (1, offsets[4], 0),
        (1, offsets[5] + objstm_at, 0),
        (1, offsets[6], 0),
        (1, xref_at, 0),
    ]
    table = b"".join(struct.pack(">BIB", *entry) for entry in entries) + xref_extra
    keys = b"/Type /XRef /Size 8 /W [1 4 1] /Root 1 0 R " + xref_keys
    if prev_to_itself:
        keys += b"/Prev %d " % xref_at
    if xref_twice:
        body = stream_object(
            zlib.compress(zlib.compress(table)), compress=False, keys=keys + b"/Filter [/Fl /Fl] "
        )
    else:
        body = stream_object(table, keys=keys)
    out += b"7 0 obj\n%s\nendobj\nstartxref\n%d\n%%%%EOF\n" % (body, xref_at)
    return bytes(out)


def not_opened(monkeypatch) -> None:
    """Fail the test if pdfminer opens the file: the check under test has to come first."""
    monkeypatch.setattr(pdfplumber, "open", lambda *a, **k: pytest.fail("the PDF was opened"))
    monkeypatch.setattr(house_pdf, "PDFDocument", lambda *a, **k: pytest.fail("the PDF was opened"))


def test_a_scan_whose_streams_must_be_decoded_to_open_it_is_read_like_the_paper_ptrs():
    report = parse_ptr_pdf(xref_stream_pdf(), ref_for("9116421"))
    assert report.paper and report.extra["page_count"] == 1 and report.rows == []


@pytest.mark.parametrize(
    "changes, problem",
    [
        (
            {"xref_extra": b"\x00" * (house_pdf.MAX_STREAM_BYTES + 1)},
            "stream object 7 of the PDF inflates to more than 1,048,576 bytes",
        ),
        (
            {"objstm_extra": b" " * (house_pdf.MAX_STREAM_BYTES + 1)},
            "stream object 5 of the PDF inflates to more than 1,048,576 bytes",
        ),
        (
            {"xref_twice": True},
            r"the cross-reference stream at byte [\d,]+ of the PDF uses the filters Fl, Fl",
        ),
        ({"xref_keys": b"/Index [0 2147483647] "}, "declares 2,147,483,647 entries but holds 8"),
        ({"xref_keys": b"/W [1 4 9] "}, "field widths that are not 0 to 8 bytes"),
        (
            {
                "xref_keys": b"/Encrypt << /Filter /Standard /V 1 /R 2 /O <00> /U <00> /P -4 >> /ID [<00> <00>]"
            },
            "encrypted and has a cross-reference stream",
        ),
        ({"objstm_at": 1}, "object stream 5 is not at byte"),
        ({"prev_to_itself": True}, "its cross-reference sections point back to each other"),
    ],
)
def test_what_pdfminer_decodes_while_opening_a_file_is_checked_before_it_opens_it(
    monkeypatch, changes: dict, problem: str
):
    """A 262 KB file whose cross-reference stream inflates to 256 MiB took 547 MB, and a 616-byte one
    whose stream declares 2**31 entries took 2.3 GB: pdfminer decoded them before any check ran."""
    not_opened(monkeypatch)
    with pytest.raises(HouseParseError, match=problem):
        parse_ptr_pdf(xref_stream_pdf(**changes), ref_for("9116421"))


def test_the_streams_decoded_while_opening_count_towards_the_document_limit(monkeypatch):
    not_opened(monkeypatch)
    monkeypatch.setattr(house_pdf, "MAX_INFLATED_BYTES", 60)
    with pytest.raises(HouseParseError, match="decodes while it opens the PDF inflate to more than 60 bytes"):
        parse_ptr_pdf(xref_stream_pdf(), ref_for("9116421"))


def test_too_many_objects_or_cross_reference_sections_are_refused_before_the_pdf_is_opened(monkeypatch):
    """A 8.9 MB file listing 200,000 objects took 2.9 s and 111 MB to be refused for its layout."""
    not_opened(monkeypatch)
    monkeypatch.setattr(house_pdf, "MAX_OBJECTS", 26)
    with pytest.raises(HouseParseError, match="lists 27 objects, more than the 26 this parser accepts"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))
    monkeypatch.setattr(house_pdf, "MAX_OBJECTS", 7)
    with pytest.raises(
        HouseParseError, match="stream of the PDF declares 8 entries, more than the 7 objects"
    ):
        parse_ptr_pdf(xref_stream_pdf(), ref_for("9116421"))
    monkeypatch.setattr(house_pdf, "MAX_XREF_SECTIONS", 0)
    with pytest.raises(HouseParseError, match="more than 0 cross-reference sections"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))


def test_a_section_that_names_itself_as_the_previous_one_is_refused_before_the_pdf_is_opened(monkeypatch):
    data = tiny_pdf([["one page"]])
    start = int(data.rsplit(b"startxref\n", 1)[1].split(b"\n")[0])
    not_opened(monkeypatch)
    with pytest.raises(HouseParseError, match="its cross-reference sections point back to each other"):
        parse_ptr_pdf(data.replace(b"trailer\n<< ", b"trailer\n<< /Prev %d " % start), ref_for("9116421"))


def test_a_stream_with_two_filters_is_refused_before_anything_decodes_it(monkeypatch):
    """A 1,193-byte page compressed twice took 3.6 s and 547 MB to be measured: one layer was checked."""
    monkeypatch.setattr(house_pdf, "_page_cost", lambda *args: pytest.fail("a page was measured"))
    twice = zlib.compress(zlib.compress(text_content(["twice"])))
    data = build_pdf([twice], compress=False, keys=b"/Filter [/FlateDecode /FlateDecode] ")
    with pytest.raises(HouseParseError, match="stream object 6 of the PDF has 2 filters"):
        parse_ptr_pdf(data, ref_for("9116421"))


@pytest.mark.parametrize(
    "objects, problem",
    [
        ([b"[" * 17 + b"]" * 17], "object 7 of the PDF nests arrays and dictionaries more than 16 deep"),
        ([b"[" + b"0 " * 40_000 + b"]"], "object 7 of the PDF runs to more than 65,536 bytes of PDF syntax"),
        ([b"(" + b"a" * 70_000 + b")"], "object 7 of the PDF runs to more than 65,536 bytes of PDF syntax"),
        (
            [b"<< /Length 8 0 R >>\nstream\nabc\nendstream", b"3"],
            "object 7 is a stream without a /Length number in its dictionary",
        ),
        (
            [b"<< /Length 2 >>\nstream\nabcdef\nendstream"],
            "object 7 of the PDF is damaged: endstream does not follow the 2 bytes of data its /Length gives",
        ),
    ],
)
def test_the_syntax_of_every_object_is_read_with_bounds_before_the_pdf_is_opened(
    monkeypatch, objects, problem
):
    """pdfminer reads object syntax without a bound: 1 MB of brackets took 197 MB and a 20 MB string 27 s.

    The objects here are in the file but nothing refers to them; pdfminer would still read them all.
    """
    not_opened(monkeypatch)
    with pytest.raises(HouseParseError, match=problem):
        parse_ptr_pdf(build_pdf([text_content(["one page"])], objects=objects), ref_for("9116421"))


@pytest.mark.parametrize(
    "objects, problem",
    [
        ([b"7 0 R"], "object 7 of the PDF is nothing but a reference to object 7"),
        ([b"8 0 R", b"7 0 R"], "object 7 of the PDF is nothing but a reference to object 8"),
    ],
)
def test_an_object_that_is_nothing_but_a_reference_is_refused_before_the_pdf_is_opened(
    monkeypatch, objects, problem
):
    """pdfminer's resolve1 follows such references with no guard: a 646-byte page whose content named an
    object naming itself hung for good."""
    not_opened(monkeypatch)
    with pytest.raises(HouseParseError, match=problem):
        parse_ptr_pdf(build_pdf([DRAW_PIXEL], objects=objects), ref_for("9116421"))


def test_a_bare_reference_inside_an_object_stream_is_never_read_as_one():
    """pdfminer reads the objects of an object stream one token at a time, so a lone R there raises."""
    with pytest.raises(HouseParseError, match="the PDF could not be read"):
        parse_ptr_pdf(xref_stream_pdf(objstm_extra=b" 2 0 R"), ref_for("9116421"))


def test_a_file_pdfminer_cannot_read_in_full_is_never_read_from_recovered_fragments(monkeypatch):
    """Even past the checks before opening, pdfminer's recovery (it decodes streams unchecked) never runs."""
    monkeypatch.setattr(PDFXRefFallback, "load", lambda *a: pytest.fail("pdfminer recovered the file"))
    data = tiny_pdf([["one page"]])
    table = data.rindex(b"startxref\n") + len(b"startxref\n")
    not_a_table = data.index(b"1 0 obj")
    monkeypatch.setattr(house_pdf, "_check_before_opening", lambda data: 1)
    with pytest.raises(HouseParseError, match="the PDF could not be read"):
        parse_ptr_pdf(data[:table] + b"%d\n%%%%EOF\n" % not_a_table, ref_for("9116421"))
    monkeypatch.setattr(house_pdf, "_check_before_opening", lambda data: 2)  # as if it read the /Prev
    with pytest.raises(HouseParseError, match="no usable cross-reference table"):
        parse_ptr_pdf(
            data.replace(b"trailer\n<< ", b"trailer\n<< /Prev %d " % not_a_table), ref_for("9116421")
        )


PASSWORD_PADDING = bytes.fromhex("28bf4e5e4e758a4164004e56fffa01082e2e00b6d0683e802f0ca9fe6453697a")
OWNER_ENTRY = bytes(range(32))  # the /O of the encrypted test files: with an empty user password any will do
FILE_ID = bytes(range(16))


def encrypted_scan(*extra: bytes) -> bytes:
    """``scan_pdf(1)`` encrypted as the PTRs filed up to September 2026 are: RC4 with a 128-bit key and an
    empty user password (PDF Reference, algorithms 3.2 and 3.5, revision 3). ``extra`` are objects 7, 8 ...,
    added as they are, unencrypted, and named by nothing."""
    key = hashlib.md5(PASSWORD_PADDING + OWNER_ENTRY + struct.pack("<i", -3904) + FILE_ID).digest()
    for _ in range(50):
        key = hashlib.md5(key).digest()
    user = Arcfour(key).encrypt(hashlib.md5(PASSWORD_PADDING + FILE_ID).digest())
    for i in range(1, 20):
        user = Arcfour(bytes(byte ^ i for byte in key)).encrypt(user)

    def encrypt(objid: int, data: bytes) -> bytes:
        return Arcfour(hashlib.md5(key + struct.pack("<L", objid)[:3] + b"\0\0").digest()).encrypt(data)

    content = encrypt(5, zlib.compress(DRAW_PIXEL))
    bodies = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /XObject << /Im0 4 0 R >> >> "
        b"/Contents 5 0 R >>",
        4: GREY_PIXEL.replace(b"\x80", encrypt(4, b"\x80")),
        5: b"<< /Filter /FlateDecode /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
        6: b"<< /Filter /Standard /V 2 /R 3 /Length 128 /P -3904 /O <%s> /U <%s> >>"
        % (OWNER_ENTRY.hex().encode(), (user * 2).hex().encode()),
        **dict(enumerate(extra, start=7)),
    }
    return assemble(
        bodies, trailer=b"/Encrypt 6 0 R /ID [<%s> <%s>] " % (FILE_ID.hex().encode(), FILE_ID.hex().encode())
    )


ENCRYPTED_SCAN_BYTES = 32 + 32 + 1 + len(zlib.compress(DRAW_PIXEL))  # /O, /U, the image and the content


def test_what_pdfminer_would_decrypt_is_limited_before_it_opens_the_file(monkeypatch):
    """pdfminer decrypts RC4 in pure Python, in time that grows with the square of the length (1 MiB took
    43 s), and the stream check decrypts every compressed stream: a 1 MiB file took 23 s."""
    assert parse_ptr_pdf(encrypted_scan(), ref_for("9116421")).paper
    not_opened(monkeypatch)
    stored = stream_object(bytes(128 * 1024 + 1), compress=False, keys=b"/Filter /FlateDecode ")
    with pytest.raises(
        HouseParseError,
        match="object 7 of the encrypted PDF is a stream of 131,073 bytes, more than the 131,072",
    ):
        parse_ptr_pdf(encrypted_scan(stored), ref_for("9116421"))
    with pytest.raises(
        HouseParseError,
        match="object 7 of the encrypted PDF holds a string of 4,097 bytes, more than the 4,096",
    ):
        parse_ptr_pdf(encrypted_scan(b"[(" + b"a" * 4097 + b")]"), ref_for("9116421"))
    monkeypatch.setattr(house_pdf, "MAX_ENCRYPTED_BYTES", ENCRYPTED_SCAN_BYTES - 1)
    with pytest.raises(
        HouseParseError,
        match=f"the streams and strings of the encrypted PDF hold more than {ENCRYPTED_SCAN_BYTES - 1} bytes",
    ):
        parse_ptr_pdf(encrypted_scan(), ref_for("9116421"))


def test_what_pdfminer_would_decrypt_within_the_bounds_is_read(monkeypatch):
    monkeypatch.setattr(house_pdf, "MAX_ENCRYPTED_BYTES", ENCRYPTED_SCAN_BYTES)
    assert parse_ptr_pdf(encrypted_scan(), ref_for("9116421")).paper
    monkeypatch.setattr(house_pdf, "MAX_ENCRYPTED_BYTES", 1024 * 1024)
    at_limit = stream_object(bytes(128 * 1024), compress=False)  # without a filter nothing here decrypts it
    assert parse_ptr_pdf(encrypted_scan(at_limit, b"(" + b"a" * 4096 + b")"), ref_for("9116421")).paper
    monkeypatch.setattr(house_pdf, "MAX_ENCRYPTED_BYTES", 0)  # a file that is not encrypted is not counted
    assert parse_ptr_pdf(scan_pdf(1), ref_for("9116421")).paper


def test_syntax_within_the_bounds_is_accepted():
    house_pdf._check_before_opening(build_pdf([text_content(["one page"])], objects=[b"[" * 16 + b"]" * 16]))
    house_pdf._check_before_opening(
        build_pdf([text_content(["one page"])], objects=[b"(" + b"a" * 50_000 + b")"])
    )


def test_the_trailer_and_the_end_of_the_file_are_read_with_bounds_before_the_pdf_is_opened(monkeypatch):
    not_opened(monkeypatch)
    deep = build_pdf([text_content(["one page"])], trailer=b"/X " + b"[" * 17 + b"]" * 17 + b" ")
    with pytest.raises(
        HouseParseError, match=r"cross-reference section at byte [\d,]+ of the PDF nests arrays"
    ):
        parse_ptr_pdf(deep, ref_for("9116421"))
    far = tiny_pdf([["one page"]]).replace(b"%%EOF\n", b"%" + b"x" * 1100 + b"\n%%EOF\n")
    with pytest.raises(HouseParseError, match="it has no startxref line in its last 1,024 bytes"):
        parse_ptr_pdf(far, ref_for("9116421"))


@pytest.mark.parametrize(
    "extra, problem",
    [
        (
            b" " + b"[" * 17 + b"]" * 17,
            "object stream 5 of the PDF nests arrays and dictionaries more than 16 deep",
        ),
        (
            b" << /Length 0 >> stream\n\nendstream",
            "object stream 5 of the PDF holds a stream, which an object",
        ),
    ],
)
def test_the_objects_of_an_object_stream_are_read_with_bounds_before_the_pdf_is_opened(
    monkeypatch, extra, problem
):
    not_opened(monkeypatch)
    with pytest.raises(HouseParseError, match=problem):
        parse_ptr_pdf(xref_stream_pdf(objstm_extra=extra), ref_for("9116421"))


def test_the_tokens_and_bytes_of_syntax_are_counted_over_the_whole_document(monkeypatch):
    """Objects may overlap in a file: the bytes one object may read times 2,000 objects would be 128 MiB."""
    not_opened(monkeypatch)
    monkeypatch.setattr(house_pdf, "MAX_SYNTAX_TOKENS", 500)
    with pytest.raises(HouseParseError, match="holds more than 500 tokens of PDF syntax outside its streams"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))
    monkeypatch.setattr(house_pdf, "MAX_SYNTAX_TOKENS", 100_000)
    monkeypatch.setattr(house_pdf, "MAX_SYNTAX_BYTES", 20_000)
    with pytest.raises(HouseParseError, match="take more than 20,000 bytes of reading"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))


# --- cells that cannot be read: the row stays, the field is None, a warning says why ----------------
def test_a_date_that_is_not_a_date_leaves_the_field_empty_and_keeps_the_row(monkeypatch):
    def spoil_first_date(page_number, lines):
        line = next(line for line in lines if is_row_line(line))
        next(w for w in line.words if DATE_WORD.fullmatch(w["text"]))["text"] = "11/31/2026"

    edit_lines(monkeypatch, spoil_first_date)
    report = parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))
    (row,) = report.rows
    assert row.tx_date is None and row.notified_date == "2026-11-17"
    assert report.warnings == ["row 1 (page 1): transaction date not understood: '11/31/2026'"]
    expected = golden("20036867")["transactions"][0]
    assert {k: v for k, v in row_as_golden(row).items() if k != "transaction_date"} == {
        k: v for k, v in expected.items() if k != "transaction_date"
    }


@pytest.mark.parametrize(
    "old, new, field, raw",
    [
        ("S", "X", "transaction type", "'X (partial)'"),
        ("$50,001", "50,001", "amount", "'50,001 - $100,000'"),
        ("$50,001", "$50,001,", "amount", None),
        ("11/17/2026", "11/17/26", "date", "'11/17/26'"),
        ("SP", "XX", "owner code", "'XX'"),
    ],
)
def test_a_cell_outside_the_verified_values_is_reported_with_its_raw_text(monkeypatch, old, new, field, raw):
    def spoil(page_number, lines):
        line = next(line for line in lines if is_row_line(line))
        for word in line.words:
            if word["text"] == old:
                word["text"] = new

    edit_lines(monkeypatch, spoil)
    report = parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))
    (row,) = report.rows
    assert report.warnings and all(w.startswith("row 1 (page 1): ") and field in w for w in report.warnings)
    if raw is not None:
        assert all(raw in w for w in report.warnings)
    if field == "transaction type":
        assert row.tx_type is None and row.tx_type_raw == "X (partial)"
    elif field == "amount":
        assert (row.amount_min, row.amount_max) == (None, None) and row.amount_raw.endswith("- $100,000")
        assert row.details["amount_kind"] is None
    elif field == "date":
        assert (row.tx_date, row.notified_date) == (None, None) and len(report.warnings) == 2
    else:
        assert row.owner is None and row.owner_raw == "XX"


def test_a_row_without_type_and_dates_is_still_its_own_row_and_is_not_merged(monkeypatch):
    """Four rows on two pages; the second row loses its type and both dates."""

    def blank_second_row(page_number, lines):
        starts = [line for line in lines if is_row_line(line)]
        if page_number == 1 and len(starts) >= 2:
            line = starts[1]
            first_date = next(i for i, w in enumerate(line.words) if DATE_WORD.fullmatch(w["text"]))
            del line.words[first_date - 1 : first_date + 2]  # the type letter and the two dates

    edit_lines(monkeypatch, blank_second_row)
    report = parse_ptr_pdf(pdf_bytes("20038015"), ref_for("20038015"))
    expected = golden("20038015")["transactions"]
    assert len(report.rows) == 4
    assert [row_as_golden(report.rows[i]) for i in (0, 2, 3)] == [expected[i] for i in (0, 2, 3)]
    broken = report.rows[1]
    assert (broken.tx_type, broken.tx_date, broken.notified_date) == (None, None, None)
    assert broken.asset_name == expected[1]["asset_name"] and broken.amount_raw == expected[1]["amount_raw"]
    assert sorted(w.split(": ")[1] for w in report.warnings) == [
        "notification date not understood",
        "transaction date not understood",
        "transaction type not understood",
    ]
    assert all(w.startswith("row 2 (page 1): ") and w.endswith(": ''") for w in report.warnings)


def test_two_status_labels_under_one_row_mean_a_missed_row_and_are_an_error(monkeypatch):
    def repeat_status(page_number, lines):
        at = next(i for i, line in enumerate(lines) if is_status_line(line))
        return lines[: at + 1] + [lines[at]] + lines[at + 1 :]

    edit_lines(monkeypatch, repeat_status)
    with pytest.raises(HouseParseError, match="row 1 .* has two filing-status labels"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))


def test_a_row_without_its_status_label_is_an_error(monkeypatch):
    def drop_first_status(page_number, lines):
        at = next((i for i, line in enumerate(lines) if is_status_line(line)), None)
        return lines if at is None or page_number != 1 else lines[:at] + lines[at + 1 :]

    edit_lines(monkeypatch, drop_first_status)
    with pytest.raises(HouseParseError, match="row 1 .* has no filing-status label before the next row"):
        parse_ptr_pdf(pdf_bytes("20038015"), ref_for("20038015"))
    with pytest.raises(HouseParseError, match="row 1 .* the last of the table, has no filing-status label"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))


def test_a_missing_signature_line_is_a_warning_and_the_header_is_checked_against_the_index(monkeypatch):
    def drop_signature(page_number, lines):
        return [line for line in lines if not line.text.startswith("Digitally Signed:")]

    edit_lines(monkeypatch, drop_signature)
    header = last_modified_of("20037958")
    report = parse_ptr_pdf(pdf_bytes("20037958"), ref_for("20037958"), last_modified=header)
    assert report.warnings == ["the report has no signature line that can be read"]
    assert report.extra["signed_date"] is None and report.extra["signed_name"] is None
    assert (report.filed_at, report.filed_precision) == ("2026-12-04T03:48:32Z", "minute")

    unlisted = parse_ptr_pdf(
        pdf_bytes("20037958"), ref_for("20037958", filing_date=None), last_modified=header
    )
    assert (unlisted.filed_at, unlisted.filed_precision) == ("2026-12-04T03:48:32Z", "minute")
    assert any("no printed date to check it against" in w for w in unlisted.warnings)

    nothing = parse_ptr_pdf(pdf_bytes("20037958"), ref_for("20037958", filing_date=None))
    assert (nothing.filed_at, nothing.filed_precision) == (None, "date")
    assert any("no filing time is known" in w for w in nothing.warnings)

    indexed = parse_ptr_pdf(pdf_bytes("20037958"), ref_for("20037958"))  # no header: the index date stands
    assert (indexed.filed_at, indexed.filed_precision) == ("2026-12-03T05:00:00Z", "date")
    assert indexed.warnings == [
        "the report has no signature line that can be read",
        "the filing time shown is the filing date of the index, 2026-12-03, at 00:00 Eastern: the report "
        "prints no signature date that can be read and no Last-Modified header was used",
    ]


def test_a_table_that_never_ends_is_not_the_verified_layout(monkeypatch):
    def drop_footnote(page_number, lines):
        return [line for line in lines if not line.text.startswith("* For the complete list")]

    edit_lines(monkeypatch, drop_footnote)
    with pytest.raises(HouseParseError, match="missing the footnote that ends the table"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))


# --- a line in the table that has nowhere to go is an error, so that nothing is dropped unseen -------
def insert_after(lines, find, make):
    """``lines`` with ``make(copy of the first line for which find(line) is true)`` inserted after it."""
    at = next(i for i, line in enumerate(lines) if find(line))
    return lines[: at + 1] + [make(copy.deepcopy(lines[at]))] + lines[at + 1 :]


def unknown_small_caps(line):
    line.words[0]["text"], line.words[1]["text"] = "Q" + "\x00" * 3, "Z" + "\x00" * 4 + ":"
    return line


def larger(line):
    line.size = 10.0
    return line


def word_in_owner_column(line):
    line.words.insert(0, dict(line.words[0], text="XX", x0=66.0))
    return line


@pytest.mark.parametrize(
    "find, make, problem",
    [
        (is_status_line, unknown_small_caps, "an unknown small-caps line in the table"),
        (is_row_line, larger, r"an unexpected line in the table \(size 10.0\)"),
        (
            lambda line: line.text.startswith("Stock (STT)"),
            word_in_owner_column,
            "words outside the asset and",
        ),
    ],
)
def test_a_table_line_that_fits_nowhere_is_an_error(monkeypatch, find, make, problem):
    edit_lines(monkeypatch, lambda page_number, lines: insert_after(lines, find, make))
    with pytest.raises(HouseParseError, match=problem):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))


def test_a_label_before_the_first_row_is_an_error(monkeypatch):
    def status_first(page_number, lines):
        row = next(i for i, line in enumerate(lines) if is_row_line(line))
        status = next(i for i, line in enumerate(lines) if is_status_line(line))
        return (
            lines[:row] + [lines[status]] + [line for i, line in enumerate(lines[row:], row) if i != status]
        )

    edit_lines(monkeypatch, status_first)
    with pytest.raises(HouseParseError, match="a label before any row"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))


def test_a_table_line_before_the_column_header_is_an_error(monkeypatch):
    def drop_header(page_number, lines):
        return [line for line in lines if tuple(w["text"] for w in line.words) != house_pdf.HEADER_WORDS]

    edit_lines(monkeypatch, drop_header)
    with pytest.raises(HouseParseError, match="a table line before any column header"):
        parse_ptr_pdf(pdf_bytes("20036867"), ref_for("20036867"))


def test_a_table_page_without_its_column_header_reuses_the_columns_and_says_so(monkeypatch):
    def drop_page_2_header(page_number, lines):
        if page_number != 2:
            return None
        top = next(
            line.top for line in lines if tuple(w["text"] for w in line.words) == house_pdf.HEADER_WORDS
        )
        return [line for line in lines if not top - 1 <= line.top <= top + house_pdf.HEADER_DEPTH]

    edit_lines(monkeypatch, drop_page_2_header)
    report = parse_ptr_pdf(pdf_bytes("20033725"), ref_for("20033725"))
    expected = golden("20033725")
    expected.pop("source")
    assert golden_differences(report, expected) == []
    assert report.warnings == [
        "page 2: the table continues without its column header; the columns of the previous page are used"
    ]


def test_a_second_label_of_the_same_name_keeps_both_values(monkeypatch):
    def second_description(line):
        line.words[1:] = [dict(line.words[1], text="Second"), dict(line.words[2], text="value")]
        return line

    def is_description(line):
        return line.text.startswith(key_text("D10") + ":")

    edit_lines(
        monkeypatch, lambda page_number, lines: insert_after(lines, is_description, second_description)
    )
    report = parse_ptr_pdf(pdf_bytes("20037958"), ref_for("20037958"))
    (row,) = report.rows
    assert row.details["description"] == row.comment == "Maturity Date: 12/03/46 Second value"
    assert report.warnings == ["row 1 (page 1): a second description label; both values are kept"]


# --- small helpers -----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "doc_id, expected",
    [
        ("20038015", True),
        ("20019182", True),
        ("9116421", False),
        ("8221321", False),
        ("10084321", False),
        ("30028542", False),
        ("8163", False),
        ("200380150", False),
        ("2003801", False),
        ("２００３８０１５", False),
        ("", False),
    ],
)
def test_is_efiled(doc_id: str, expected: bool):
    assert is_efiled(doc_id) is expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("12/10/2026", "2026-12-10"),
        ("6/12/2026", "2026-06-12"),
        ("1/1/2026", "2026-01-01"),
        ("11/31/2026", None),
        ("11/17/26", None),
        ("2026-11-17", None),
        ("", None),
        (None, None),
    ],
)
def test_us_date_takes_four_digit_years_only(text, expected):
    assert us_date(text) == expected


@pytest.mark.parametrize(
    "printed, bounds",
    [
        ("$1,001 - $15,000", (1001.0, 15000.0)),
        ("$15,001 - $50,000", (15001.0, 50000.0)),
        ("$50,001 - $100,000", (50001.0, 100000.0)),
        ("$100,001 - $250,000", (100001.0, 250000.0)),
        ("$250,001 - $500,000", (250001.0, 500000.0)),
        ("$500,001 - $1,000,000", (500001.0, 1000000.0)),
        ("$1,000,001 - $5,000,000", (1000001.0, 5000000.0)),
        ("$5,000,001 - $25,000,000", (5000001.0, 25000000.0)),
        ("Spouse/DC Over $1,000,000", (1000001.0, None)),
        ("$15.00", (15.0, 15.0)),
        ("$344.99", (344.99, 344.99)),
    ],
)
def test_every_amount_string_of_the_notes_is_read_by_the_shared_parser(printed: str, bounds):
    """docs/sources/house.md section 4.6: the eleven strings seen in 1,220 rows."""
    assert parse_amount(printed) == bounds
    kind, low, high, exact = house_pdf._read_amount(printed)
    assert (low, high) == bounds
    assert kind == ("over" if high is None else "exact" if low == high else "range")
    assert exact == (printed[1:] if kind == "exact" else None)


@pytest.mark.parametrize(
    "printed",
    ["", "$50,001 -", "$1,001 - $15,000 $100,000", "about $5,000", "$15,000 - $1,001", "Over", "$", "N/A"],
)
def test_an_amount_cell_that_is_not_one_of_the_three_shapes_is_not_read(printed: str):
    assert house_pdf._read_amount(printed) == (None, None, None, None)
