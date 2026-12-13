"""House Clerk PTR PDFs: the parser against the committed documents and their golden files.

Offline. The PDFs, their response headers and the goldens were captured on 2026-12-13
(``tests/fixtures/house/MANIFEST.md``); the goldens were read by eye against the documents.
Nothing here depends on the wall clock, the locale or the time zone of the machine.
"""

from __future__ import annotations

import functools
import json
import math
import re
import time

import pdfplumber
import pytest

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


def tiny_pdf(pages: list[list[str]]) -> bytes:
    """A minimal, valid text PDF (Helvetica 10 pt): one list of lines per page, no parentheses in them."""
    bodies: dict[int, bytes] = {3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"}
    kids: list[bytes] = []
    number = 4
    for lines in pages:
        shown = b" ".join(b"(" + line.encode("latin-1") + b") Tj T*" for line in lines)
        content = b"BT /F1 10 Tf 72 720 Td 14 TL " + shown + b" ET"
        bodies[number] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (number + 1)
        )
        bodies[number + 1] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content)
        kids.append(b"%d 0 R" % number)
        number += 2
    bodies[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    bodies[2] = b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % len(kids)
    out = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for n in sorted(bodies):
        offsets[n] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (n, bodies[n])
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(bodies) + 1)
    for n in sorted(bodies):
        out += b"%010d 00000 n \n" % offsets[n]
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(bodies) + 1, xref)
    return bytes(out)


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

    blank = parse_ptr_pdf(tiny_pdf([[]]), ref_for("9116421"))
    assert blank.paper and len(blank.warnings) == 1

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
    assert parse_ptr_pdf(tiny_pdf([[]] * 80), ref_for("9116421")).extra["page_count"] == 80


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
