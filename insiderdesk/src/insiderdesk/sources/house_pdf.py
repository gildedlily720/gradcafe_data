"""House Clerk Periodic Transaction Report PDFs: the bytes of one document in, one ``PtrReport`` out.

Pure parsing. Nothing in this module touches the network, the store or the clock, and no result
depends on the locale or the time zone of the process.

Verified on 2026-12-13 (``docs/sources/house.md`` sections 4 and 8; fixtures and goldens in
``tests/fixtures/house/``) on 36 electronically filed PTRs with 1,486 transaction rows (the recon's
32 and four more fetched live when this module was finished) and on three scanned paper PTRs, read
with pdfplumber 0.11.10 and 0.11.11, which give identical results:

* An e-filed PTR is a text PDF from one generator. Small-caps headings and labels reach the
  extractor as a capital followed by one NUL per small-cap glyph; the NUL counts are the same in
  every document and identify every heading and label (``SECTION_KEYS``, ``LABEL_KEYS``).
* The transaction table sits between a column header line and a footnote line. A transaction starts
  with a 9.0 pt line that carries the type and the two dates; 9.0 pt lines without them continue the
  asset text and the amount; 8.5 pt lines are labels and their wrapped values. Every transaction has
  exactly one filing-status label, and the number of those labels found in the flat text equals the
  number of rows in every document, which is what the self-check relies on.
* The cap-gains answer is a drawn checkbox and the IPO answer a drawn radio button; neither is text.
* Documents filed up to September 2026 are RC4-encrypted with an empty user password and open
  without one; later ones are not encrypted. Their page content is the same.
* A paper PTR is a scan: no text on any page.
* The ``Last-Modified`` header of an e-filed PDF is its filing instant: converted to U.S. Eastern
  time its date equals the filing date of the index for 444 of 444 documents.

Inferred, never observed: a per-row comments label (mapped like the document-level one), an IPO
answer of Yes (read from the position of the filled dot), amount brackets above
``$5,000,001 - $25,000,000`` (assumed to keep the three shapes seen), dates printed without zero
padding, a scan that carries a text layer, and every malformed cell. Anything outside the verified
layout becomes a warning naming the row and the raw text, or :class:`HouseParseError`; no field is
ever guessed.
"""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pdfplumber
from pdfminer.pdfdocument import PDFXRefFallback
from pdfminer.pdfpage import PDFPage
from pdfplumber.page import Page

from ..timeutil import UTC, eastern_to_utc_iso, from_us_date, iso, parse_date, to_eastern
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

__all__ = [
    "LABEL_KEYS",
    "MAX_PDF_BYTES",
    "MAX_PDF_PAGES",
    "SECTION_KEYS",
    "STATUS_LABEL_KEY",
    "HouseError",
    "HouseParseError",
    "count_status_anchors",
    "is_efiled",
    "key_text",
    "nul_key",
    "parse_http_date",
    "parse_ptr_pdf",
    "us_date",
]

# --- limits ------------------------------------------------------------------------------------------
# The largest PTR seen on 2026-12-13 is 1.5 MB (a scan) and 28 pages; the largest e-filed one has 26.
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 80

# --- the layout, as verified on 2026-12-13 -----------------------------------------------------------
NUL = "\x00"
UNMAPPED = "�"  # shown in place of a small-caps glyph found where a value was expected

# Small caps: a key is the capitals with the number of NULs that follow each of them, so
# "F" + 5 NUL + " S" + 5 NUL is "F5 S5". These few keys carry the whole document structure and live
# only here; tests/test_house_pdf.py asserts them on the fixtures so that a pdfplumber or pdfminer
# release that maps the glyphs differently fails loudly.
SECTION_KEYS: dict[str, str] = {
    "P7 T10 R5": "title",  # PERIODIC TRANSACTION REPORT
    "F4 I10": "filer",  # FILER INFORMATION
    "T11": "transactions",  # TRANSACTIONS
    "I9 V6 D6": "vehicles",  # INVESTMENT VEHICLE DETAILS
    "C7": "comments",  # COMMENTS (document level: a heading without a colon)
    "I6 P5 O8": "ipo",  # INITIAL PUBLIC OFFERINGS
    "C12 3 S8": "certification",  # CERTIFICATION AND SIGNATURE
}
LABEL_KEYS: dict[str, str] = {
    "F5 S5": "filing_status",  # FILING STATUS:
    "S9 O1": "subholding",  # SUBHOLDING OF:
    "L7": "location",  # LOCATION:
    "D10": "description",  # DESCRIPTION:
    "C7": "comments",  # COMMENTS: per row; never seen, mapped by analogy with the heading
}
STATUS_LABEL_KEY = "F5 S5"  # printed once under every transaction: the anchor of the self-check

HEADER_WORDS = ("ID", "Owner", "Asset", "Transaction", "Date", "Notification", "Amount", "Cap.")
HEADER_VOCABULARY = frozenset(HEADER_WORDS) | {"Type", "Gains", ">", "$200?"}
COLUMNS = ("id", "owner", "asset", "type", "tdate", "ndate", "amount", "cap")
FOOTNOTE = "* For the complete list of asset type abbreviations"

HEADING_MIN_SIZE = 11.0  # section headings are 12 pt, the title 21 pt
ROW_SIZE = 9.0  # the first line of a transaction and the lines that continue its asset and amount
LABEL_MAX_SIZE = 8.8  # label lines and their wrapped values are 8.5 pt
SIZE_TOLERANCE = 0.2
LINE_TOLERANCE = 2.0  # words whose tops differ by at most this many points are one line
COLUMN_MARGIN = 3.0  # a cell starts within 0.2 pt of its header word; the edge is put 3 pt to its left
HEADER_DEPTH = 26.0  # the three header lines end 26 pt below the top of the first one

EFILED_DOC_ID = re.compile(r"20\d{6}", re.ASCII)
STATUSES = ("New", "Amended")
OWNER_CODES = ("", "SP", "JT", "DC")
TX_TYPES = {"P": TX_PURCHASE, "S": TX_SALE_FULL, "S (partial)": TX_SALE_PARTIAL, "E": TX_EXCHANGE}
ASSET_TYPES = {"ST": ASSET_STOCK, "OP": ASSET_OPTION}

_FILING_ID = re.compile(r"Filing ID #(\d+)", re.ASCII)
_SIGNED = re.compile(r"Digitally Signed: (.*?)\s*, (\d{2}/\d{2}/\d{4})", re.ASCII)
_DATE = re.compile(r"\d{1,2}/\d{1,2}/\d{4}", re.ASCII)
_AMENDED_ID = re.compile(r"\d{10}", re.ASCII)
_TYPE_CODE = re.compile(r"\s*\[([A-Z0-9]{2})\]$")
_TICKER = re.compile(r"\s*\(([A-Z][A-Z0-9]{0,5}(?:[./-][A-Z0-9]{1,3})?)\)$")
_MONEY = r"(?:\d{1,3}(?:,\d{3})+|\d+)"  # 1,000,001 or 344: grouped by thousands, or no comma at all
_AMOUNT_RANGE = re.compile(rf"\${_MONEY} - \${_MONEY}", re.ASCII)
_AMOUNT_OVER = re.compile(rf"(?:Spouse/DC )?Over \${_MONEY}", re.ASCII)
_AMOUNT_EXACT = re.compile(rf"\$({_MONEY}(?:\.\d+)?)", re.ASCII)
_HTTP_DATE = re.compile(
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), (\d{2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (\d{4}) "
    r"(\d{2}):(\d{2}):(\d{2}) GMT",
    re.ASCII,
)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class HouseError(RuntimeError):
    """The House Clerk source could not do what was asked; the message says what and why."""


class HouseParseError(HouseError):
    """A document or an answer is not what this code was verified against, so nothing is returned."""


# --- small pure helpers ------------------------------------------------------------------------------
def is_efiled(doc_id: str) -> bool:
    """True for the DocID shape of an electronically filed PTR (eight digits starting with ``20``).

    Verified 2026-12-13: all 893 PTRs of that shape in the 2025 and 2026 indexes are text PDFs, and
    the 134 paper PTRs have seven digits.
    """
    return EFILED_DOC_ID.fullmatch(doc_id or "") is not None


def nul_key(text: str) -> str | None:
    """``"F" + 5 NUL + " S" + 5 NUL`` -> ``"F5 S5"``; ``None`` when the text has no NUL."""
    if NUL not in text:
        return None
    return re.sub(NUL + "+", lambda m: str(len(m.group(0))), text)


def key_text(key: str) -> str:
    """The inverse of :func:`nul_key`: ``"F5 S5"`` -> the characters the extractor returns."""
    return re.sub(r"\d+", lambda m: NUL * int(m.group(0)), key)


def count_status_anchors(page_text: str) -> int:
    """How many filing-status labels the flat text of a page contains.

    The self-check: this count comes from ``Page.extract_text()`` and a plain substring search,
    with no columns, font sizes or section tracking, and must equal the number of rows the
    coordinate parser found. Verified 2026-12-13: equal in all 36 documents (1,486 rows).
    """
    return page_text.count(key_text(STATUS_LABEL_KEY) + ":")


def parse_http_date(value: str | None) -> datetime | None:
    """An RFC 7231 ``IMF-fixdate`` (``Fri, 04 Dec 2026 03:48:32 GMT``) -> aware UTC datetime.

    The only form the site sends (verified 2026-12-13). Read with a fixed month table, so the
    process locale cannot change the answer. ``None`` for anything else.
    """
    m = _HTTP_DATE.fullmatch((value or "").strip())
    if m is None:
        return None
    day, month, year, hour, minute, second = m.groups()
    try:
        return datetime(
            int(year), _MONTHS.index(month) + 1, int(day), int(hour), int(minute), int(second), tzinfo=UTC
        )
    except ValueError:
        return None


def _squash(text: str) -> str:
    return " ".join(text.split())


def us_date(text: str | None) -> str | None:
    """``MM/DD/YYYY`` or ``M/D/YYYY`` with a four-digit year -> ``YYYY-MM-DD``; ``None`` unless it is a real date."""
    return from_us_date(text) if text and _DATE.fullmatch(text) else None


def _eastern_midnight(day: str | None) -> str | None:
    """``YYYY-MM-DD`` -> that day at 00:00 in Washington, as a UTC stamp."""
    parsed = parse_date(day)
    if parsed is None:
        return None
    return eastern_to_utc_iso(datetime(parsed.year, parsed.month, parsed.day))


# --- reading the pages -------------------------------------------------------------------------------
@dataclass
class _Line:
    top: float
    size: float
    text: str
    words: list[dict[str, Any]]


@dataclass
class _RawRow:
    """One transaction exactly as the cells print it, before any value is interpreted."""

    number: int
    page: int
    amended_id: str
    owner: str
    asset: list[str]
    tx_type: str
    tx_date: str
    notified: str
    amount: list[str]
    cap_gains: bool | None
    labels: dict[str, str] = field(default_factory=dict)


@dataclass
class _Scan:
    """Everything read from the document, with nothing decided yet."""

    page_count: int = 0
    encrypted: bool = False
    any_text: bool = False
    anchors: int = 0
    sections: list[str] = field(default_factory=list)
    header_seen: bool = False
    footnote_seen: bool = False
    filing_id: str | None = None
    name: str | None = None
    status: str | None = None
    state_district: str | None = None
    rows: list[_RawRow] = field(default_factory=list)
    comment_lines: list[str] = field(default_factory=list)
    ipo: bool | None = None
    ipo_line_seen: bool = False
    signed_name: str | None = None
    signed_date_raw: str | None = None
    unmapped_glyphs: int = 0
    warnings: list[str] = field(default_factory=list)


def _page_lines(page: Page) -> list[_Line]:
    """The words of a page grouped into lines, top to bottom, each line left to right."""
    grouped: list[list[dict[str, Any]]] = []
    for word in sorted(page.extract_words(extra_attrs=["size"]), key=lambda w: (w["top"], w["x0"])):
        if grouped and abs(word["top"] - grouped[-1][0]["top"]) <= LINE_TOLERANCE:
            grouped[-1].append(word)
        else:
            grouped.append([word])
    lines: list[_Line] = []
    for words in grouped:
        top = words[0]["top"]
        words.sort(key=lambda w: w["x0"])
        lines.append(
            _Line(
                top=top,
                size=round(max(w["size"] for w in words), 1),
                text=" ".join(w["text"] for w in words),
                words=words,
            )
        )
    return lines


def _read_label(text: str) -> tuple[str, str] | None:
    """``(field, value)`` when the line starts with one of the small-caps labels, else ``None``."""
    tokens = text.split(" ")
    for n in range(1, min(4, len(tokens)) + 1):
        if tokens[n - 1].endswith(":"):
            name = LABEL_KEYS.get(nul_key(" ".join(tokens[:n])[:-1]) or "")
            return (name, " ".join(tokens[n:])) if name else None
    return None


class _Reader:
    """Walks the lines of every page in document order and collects what the document prints."""

    def __init__(self) -> None:
        self.scan = _Scan()
        self._section: str | None = None
        self._columns: dict[str, float] | None = None
        self._row: _RawRow | None = None
        self._label: str | None = None  # the label of the current row whose value may wrap

    # -- pages -----------------------------------------------------------------------------------
    def feed(self, page_no: int, lines: list[_Line], curves: list[dict[str, Any]]) -> None:
        scan = self.scan
        scan.any_text = scan.any_text or bool(lines)
        header_top: float | None = None
        for line in lines:
            if tuple(w["text"] for w in line.words) == HEADER_WORDS:
                header_top = line.top
                self._columns = {c: w["x0"] - COLUMN_MARGIN for c, w in zip(COLUMNS, line.words, strict=True)}
                scan.header_seen = True
                break
        header_missing_noted = False
        for line in lines:
            text = line.text
            key = nul_key(text)
            if page_no == 1 and self._section in (None, "title", "filer") and self._front_matter(text):
                continue
            if key in SECTION_KEYS and line.size >= HEADING_MIN_SIZE:
                self._section, self._label = SECTION_KEYS[key], None
                scan.sections.append(self._section)
                continue
            if (
                header_top is not None
                and header_top - 1 <= line.top <= header_top + HEADER_DEPTH
                and all(w["text"] in HEADER_VOCABULARY for w in line.words)
            ):
                continue  # the three-line column header, repeated on every page of the table
            if text.startswith(FOOTNOTE):
                self._section, self._row, self._label = "after_table", None, None
                scan.footnote_seen = True
                continue
            if self._section == "transactions":
                if header_top is None and self._columns is not None and not header_missing_noted:
                    header_missing_noted = True
                    scan.warnings.append(
                        f"page {page_no}: the table continues without its column header; "
                        "the columns of the previous page are used"
                    )
                self._table_line(page_no, line, key, curves)
            elif self._section == "comments":
                scan.comment_lines.append(self._visible(text))
            elif self._section == "ipo":
                self._ipo_line(page_no, line, curves)
            elif self._section == "certification":
                m = _SIGNED.fullmatch(text)
                if m:
                    scan.signed_name, scan.signed_date_raw = self._visible(m.group(1)), m.group(2)

    def _front_matter(self, text: str) -> bool:
        """The prints above the table on page 1. True when the line was one of them."""
        scan = self.scan
        m = _FILING_ID.fullmatch(text)
        if m:
            scan.filing_id = m.group(1)
        elif text.startswith("Name: "):
            scan.name = self._visible(text[len("Name: ") :].strip())
        elif text.startswith("Status: "):
            scan.status = self._visible(text[len("Status: ") :].strip())
        elif text.startswith("State/District:"):
            scan.state_district = self._visible(text[len("State/District:") :].strip())
        else:
            return False
        return True

    def _visible(self, text: str) -> str:
        """A value as printed. A small-caps glyph inside it has no letter to show: it becomes U+FFFD."""
        if NUL not in text:
            return text
        self.scan.unmapped_glyphs += text.count(NUL)
        return text.replace(NUL, UNMAPPED)

    # -- the transaction table -------------------------------------------------------------------
    def _table_line(self, page_no: int, line: _Line, key: str | None, curves: list[dict[str, Any]]) -> None:
        warn = self.scan.warnings.append
        text = line.text
        if self._columns is None:
            warn(f"page {page_no}: table line before any column header: {text!r}")
            return
        cells: dict[str, list[str]] = {c: [] for c in COLUMNS}
        for word in line.words:
            cells[self._column_of(word["x0"])].append(word["text"])
        label = _read_label(text) if key is not None else None
        if label is not None:
            self._label_line(page_no, label, text)
        elif key is not None:
            warn(f"page {page_no}: unknown small-caps line in the table: {text!r}")
        elif abs(line.size - ROW_SIZE) <= SIZE_TOLERANCE:
            starts_row = bool(cells["type"] or cells["tdate"] or cells["ndate"])
            if starts_row or self._row is None or self._label is not None:
                self._start_row(page_no, line, cells, curves)
            else:
                self._continue_row(page_no, cells, text)
        elif line.size < LABEL_MAX_SIZE and self._row is not None and self._label is not None:
            self._row.labels[self._label] += " " + self._visible(text)  # the label value wrapped
        else:
            warn(f"page {page_no}: unexpected line in the table (size {line.size}): {text!r}")

    def _column_of(self, x0: float) -> str:
        """The rightmost column whose left edge is at or before ``x0``."""
        columns = self._columns or {}
        name = COLUMNS[0]
        for column in COLUMNS:
            if x0 >= columns[column]:
                name = column
        return name

    def _start_row(
        self, page_no: int, line: _Line, cells: dict[str, list[str]], curves: list[dict[str, Any]]
    ) -> None:
        scan = self.scan
        previous = self._row
        if previous is not None and "filing_status" not in previous.labels:
            raise HouseParseError(
                f"row {previous.number} (page {previous.page}) has no filing-status label before the next row "
                f"starts on page {page_no} with {line.text!r}: the table is not in the verified layout"
            )
        columns = self._columns or {}
        row = _RawRow(
            number=len(scan.rows) + 1,
            page=page_no,
            amended_id=self._visible(" ".join(cells["id"])),
            owner=self._visible(" ".join(cells["owner"])),
            asset=[self._visible(" ".join(cells["asset"]))],
            tx_type=self._visible(" ".join(cells["type"])),
            tx_date=self._visible(" ".join(cells["tdate"])),
            notified=self._visible(" ".join(cells["ndate"])),
            amount=[self._visible(" ".join(cells["amount"]))],
            cap_gains=None,
        )
        if cells["cap"]:
            scan.warnings.append(
                f"row {row.number} (page {page_no}): text in the cap-gains column: {' '.join(cells['cap'])!r}"
            )
        box = [c for c in curves if c["x0"] >= columns["cap"] and abs(c["top"] - (line.top + 1.1)) <= 4.5]
        if box:  # unchecked: three closed curves; checked: one more curve, a three-point tick
            row.cap_gains = any(len(c.get("pts", [])) == 3 for c in box)
        else:
            scan.warnings.append(
                f"row {row.number} (page {page_no}): no cap-gains checkbox is drawn beside the row; "
                "the answer is not known"
            )
        scan.rows.append(row)
        self._row, self._label = row, None

    def _continue_row(self, page_no: int, cells: dict[str, list[str]], text: str) -> None:
        """A 9 pt line under a row and above its labels: more asset text and/or the rest of the amount."""
        row = self._row
        if row is None:
            return
        if any(cells[c] for c in COLUMNS if c not in ("asset", "amount")):
            self.scan.warnings.append(
                f"row {row.number} (page {page_no}): a continuation line has words outside the asset and "
                f"amount columns, which are not used: {text!r}"
            )
        if cells["asset"]:
            row.asset.append(self._visible(" ".join(cells["asset"])))
        if cells["amount"]:
            row.amount.append(self._visible(" ".join(cells["amount"])))

    def _label_line(self, page_no: int, label: tuple[str, str], text: str) -> None:
        name, value = label
        row = self._row
        if row is None:
            self.scan.warnings.append(f"page {page_no}: label before any row: {text!r}")
            return
        value = self._visible(value)
        if name not in row.labels:
            row.labels[name] = value
        elif name == "filing_status":
            raise HouseParseError(
                f"row {row.number} (page {row.page}) has two filing-status labels (the second on page "
                f"{page_no}): the start of a row was not recognised"
            )
        else:
            self.scan.warnings.append(
                f"row {row.number} (page {page_no}): a second {name} label; both values are kept"
            )
            row.labels[name] += " " + value
        self._label = name

    # -- after the table -------------------------------------------------------------------------
    def _ipo_line(self, page_no: int, line: _Line, curves: list[dict[str, Any]]) -> None:
        if line.text != "Yes No":
            return
        self.scan.ipo_line_seen = True
        dots = [
            c
            for c in curves
            if c.get("fill") and 5 < c["x1"] - c["x0"] < 6.6 and abs(c["top"] - line.top) < 6
        ]
        if len(dots) == 1:
            yes_x, no_x = line.words[0]["x0"], line.words[1]["x0"]
            self.scan.ipo = abs(dots[0]["x0"] - yes_x) < abs(dots[0]["x0"] - no_x)
        else:
            self.scan.warnings.append(
                f"page {page_no}: {len(dots)} filled dots beside the IPO answer instead of one; "
                "the answer is not known"
            )

    def finish(self) -> _Scan:
        scan = self.scan
        last = scan.rows[-1] if scan.rows else None
        if last is not None and "filing_status" not in last.labels:
            raise HouseParseError(
                f"row {last.number} (page {last.page}), the last of the table, has no filing-status label: "
                "the table is not in the verified layout"
            )
        return scan


def _scan_pdf(data: bytes) -> _Scan:
    """Open the PDF and read every page. Any failure of the PDF libraries is a :class:`HouseParseError`."""
    if not data:
        raise HouseParseError("the document is empty (0 bytes)")
    if len(data) > MAX_PDF_BYTES:
        raise HouseParseError(
            f"the document has {len(data):,} bytes, more than the {MAX_PDF_BYTES:,} this parser accepts"
        )
    if b"%PDF-" not in data[:1024]:
        raise HouseParseError("the document is not a PDF (no %PDF- header)")
    if b"%%EOF" not in data[-1024:]:
        raise HouseParseError("the PDF is truncated (no %%EOF marker at its end)")
    reader = _Reader()
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            if any(isinstance(xref, PDFXRefFallback) for xref in pdf.doc.xrefs):
                raise HouseParseError(
                    "the PDF has no usable cross-reference table (damaged or truncated); "
                    "it is not read from recovered fragments"
                )
            counted = 0
            for _page in PDFPage.create_pages(pdf.doc):
                counted += 1
                if counted > MAX_PDF_PAGES:
                    raise HouseParseError(
                        f"the PDF has more than the {MAX_PDF_PAGES} pages this parser accepts"
                    )
            reader.scan.page_count = counted
            reader.scan.encrypted = pdf.doc.encryption is not None
            for page_no, page in enumerate(pdf.pages, start=1):
                if page_no > MAX_PDF_PAGES:
                    raise HouseParseError(
                        f"the PDF has more than the {MAX_PDF_PAGES} pages this parser accepts"
                    )
                try:
                    lines = _page_lines(page)
                    curves = list(page.curves) if lines else []
                    flat = (page.extract_text() or "") if lines else ""
                finally:
                    page.close()
                reader.scan.anchors += count_status_anchors(flat)
                reader.feed(page_no, lines, curves)
            if len(pdf.pages) != counted:
                raise HouseParseError(
                    f"the PDF page tree was read twice and gave {counted} and then {len(pdf.pages)} pages"
                )
    except HouseParseError:
        raise
    except Exception as exc:  # pdfminer and pdfplumber raise many unrelated types on damaged input
        raise HouseParseError(f"the PDF could not be read ({type(exc).__name__}: {exc})") from exc
    return reader.finish()


# --- turning what was read into the shared records ---------------------------------------------------
def _split_asset(asset: str) -> tuple[str, str | None, str | None]:
    """``"Name (TICK) [ST]"`` -> ``(name, ticker, type code)``. A CUSIP in parentheses is not a ticker."""
    name, ticker, code = asset, None, None
    m = _TYPE_CODE.search(name)
    if m:
        code, name = m.group(1), name[: m.start()].rstrip()
    m = _TICKER.search(name)
    if m:
        symbol = clean_ticker(m.group(1))
        if symbol is not None:
            ticker, name = symbol, name[: m.start()].rstrip()
    return name, ticker, code


def _read_amount(raw: str) -> tuple[str | None, float | None, float | None, str | None]:
    """``(kind, min, max, exact)`` for the three amount shapes seen; all ``None`` for anything else.

    The whole cell has to be one of the shapes: ``ptr.parse_amount`` alone would also accept an amount
    found somewhere inside a longer string, which here could only be two cells run together.
    """
    exact = _AMOUNT_EXACT.fullmatch(raw)
    if _AMOUNT_RANGE.fullmatch(raw):
        kind = "range"
    elif _AMOUNT_OVER.fullmatch(raw):
        kind = "over"
    elif exact:
        kind = "exact"
    else:
        return None, None, None, None
    low, high = parse_amount(raw)
    fits = {
        "range": low is not None and high is not None,
        "over": low is not None and high is None,
        "exact": low is not None and low == high,
    }[kind]
    if not fits:
        return None, None, None, None
    return kind, low, high, exact.group(1).replace(",", "") if exact else None


def _build_row(raw: _RawRow, warnings: list[str]) -> PtrRow:
    where = f"row {raw.number} (page {raw.page})"
    asset_raw = _squash(" ".join(raw.asset))
    amount_raw = _squash(" ".join(raw.amount))
    asset_name, ticker, code = _split_asset(asset_raw)
    if code is None:
        warnings.append(f"{where}: the asset text does not end with a [XX] type code: {asset_raw!r}")

    tx_type = TX_TYPES.get(raw.tx_type)
    if tx_type is None:
        warnings.append(f"{where}: transaction type not understood: {raw.tx_type!r}")
    tx_date = us_date(raw.tx_date)
    if tx_date is None:
        warnings.append(f"{where}: transaction date not understood: {raw.tx_date!r}")
    notified = us_date(raw.notified)
    if notified is None:
        warnings.append(f"{where}: notification date not understood: {raw.notified!r}")
    kind, amount_min, amount_max, exact = _read_amount(amount_raw)
    if kind is None:
        warnings.append(f"{where}: amount not understood: {amount_raw!r}")

    owner = normalize_owner(raw.owner, blank_means_self=True)
    if raw.owner not in OWNER_CODES:
        warnings.append(f"{where}: owner code never seen before: {raw.owner!r}")
    status = raw.labels.get("filing_status")
    if status not in STATUSES:
        warnings.append(f"{where}: filing status never seen before: {status!r}")
    if raw.amended_id and not _AMENDED_ID.fullmatch(raw.amended_id):
        warnings.append(f"{where}: the ID column does not hold a 10-digit id: {raw.amended_id!r}")

    description = raw.labels.get("description")
    comments = raw.labels.get("comments")
    return PtrRow(
        row=str(raw.number),
        tx_date=tx_date,
        owner=owner,
        owner_raw=raw.owner,
        ticker=ticker,
        asset_name=asset_name,
        asset_type=ASSET_TYPES.get(code or "", ASSET_OTHER),
        asset_type_raw=code or "",
        tx_type=tx_type,
        tx_type_raw=raw.tx_type,
        amount_min=amount_min,
        amount_max=amount_max,
        amount_raw=amount_raw,
        notified_date=notified,
        comment=description if description is not None else comments,
        details={
            "page": raw.page,
            "filing_status": status,
            "amended_id": raw.amended_id or None,
            "subholding": raw.labels.get("subholding"),
            "location": raw.labels.get("location"),
            "description": description,
            "comments": comments,
            "cap_gains_over_200": raw.cap_gains,
            "asset_raw": asset_raw,
            "amount_kind": kind,
            "amount_exact": exact,
        },
    )


def _filed_at(
    last_modified: str | None, signed_date: str | None, ref: ReportRef, warnings: list[str]
) -> tuple[str | None, str]:
    """When an e-filed report was filed, and how precisely that is known.

    ``Last-Modified`` is the filing instant (verified 2026-12-13 on 444 of 444 documents). It is
    used only when its U.S. Eastern date is the date printed on the signature line; otherwise the
    printed date stands, at 00:00 Eastern. When no signature date can be read, the filing date of
    the index takes its place (the two were equal in 36 of 36 documents), and a warning says so.
    """
    printed = signed_date or ref.filing_date
    printed_is = "the printed signature date" if signed_date else "the filing date of the index"
    instant = parse_http_date(last_modified)
    if last_modified and instant is None:
        warnings.append(f"the Last-Modified header is not an HTTP date and was not used: {last_modified!r}")
    if instant is not None:
        eastern_day = to_eastern(instant).date().isoformat()
        if printed is None:
            warnings.append(
                "the filing time is the Last-Modified header; there is no printed date to check it against"
            )
            return iso(instant), PRECISION_MINUTE
        if eastern_day == printed:
            return iso(instant), PRECISION_MINUTE
        warnings.append(
            f"Last-Modified ({last_modified}) is {eastern_day} in U.S. Eastern time but {printed_is} is "
            f"{printed}; the filing time shown is {printed} at 00:00 Eastern"
        )
    stamp = _eastern_midnight(printed)
    if stamp is None:
        warnings.append("no filing time is known: no Last-Modified header and no printed signature date")
    elif signed_date is None and instant is None:
        warnings.append(
            f"the filing time shown is the filing date of the index, {printed}, at 00:00 Eastern: the report "
            "prints no signature date that can be read and no Last-Modified header was used"
        )
    return stamp, PRECISION_DATE


def _paper_report(
    ref: ReportRef, scan: _Scan, extra: dict[str, Any], *, why: str, disagreement: str | None
) -> PtrReport:
    """A filing whose transactions cannot be read by machine: no rows, never an error."""
    warnings = list(scan.warnings)
    warnings.append(why)
    if disagreement:
        warnings.append(disagreement)
    filed_at = _eastern_midnight(ref.filing_date)
    if filed_at is None:
        warnings.append(
            "the filing date is not known: a scan prints none that can be read and the index has not listed it"
        )
    return PtrReport(
        ref=ref,
        filer_name=ref.filer_name,
        filed_at=filed_at,
        filed_precision=PRECISION_DATE,
        rows=[],
        paper=True,
        warnings=warnings,
        extra=extra,
    )


def _check_against_ref(ref: ReportRef, scan: _Scan, signed_date: str | None, warnings: list[str]) -> None:
    """Compare what the document prints with what the index or search said about it."""
    if scan.filing_id is None:
        warnings.append("the report prints no Filing ID line")
    elif scan.filing_id != ref.report_id:
        warnings.append(
            f"the report prints Filing ID {scan.filing_id} but was listed as DocID {ref.report_id}"
        )
    if scan.state_district and ref.state_district and scan.state_district != ref.state_district:
        warnings.append(
            f"the report prints State/District {scan.state_district} but was listed under {ref.state_district}"
        )
    if signed_date and ref.filing_date and signed_date != ref.filing_date:
        warnings.append(
            f"the signature line is dated {signed_date} but the index gives the filing date {ref.filing_date}"
        )


def parse_ptr_pdf(data: bytes, ref: ReportRef, *, last_modified: str | None = None) -> PtrReport:
    """Parse the bytes of one PTR PDF into a :class:`~insiderdesk.sources.ptr.PtrReport`.

    Synchronous and CPU-bound (about 75 ms a page): the client runs it in a worker thread.

    * E-filed (text) report: one ``PtrRow`` per transaction, numbered ``"1"``, ``"2"`` ... in
      document order. Identical rows are legitimate and are kept. ``filed_at`` is ``last_modified``
      when it agrees with the printed signature date, else that date at 00:00 U.S. Eastern.
    * Scan without a text layer: ``paper=True`` and no rows, with a warning; ``filed_at`` is
      ``ref.filing_date`` at 00:00 U.S. Eastern when the index gave one. The filer name is then the
      one of ``ref``, because the scan prints none that can be read.

    Raises :class:`HouseParseError` for input over ``MAX_PDF_BYTES`` or ``MAX_PDF_PAGES``, for a
    damaged or truncated PDF, for a text PDF that is not the verified layout, and when the
    self-check fails: the rows found by position must be as many as the filing-status labels
    counted in the flat text. A partial result is never returned.

    A cell that cannot be read leaves its field ``None`` and adds a warning naming the row, the
    field and the raw text; the row is kept.
    """
    scan = _scan_pdf(data)
    extra: dict[str, Any] = {
        "filing_id": scan.filing_id,
        "filer": {"name": scan.name, "status": scan.status, "state_district": scan.state_district},
        "signed_name": scan.signed_name,
        "signed_date": None,
        "page_count": scan.page_count,
        "encrypted": scan.encrypted,
        "ipo": scan.ipo,
        "document_comments": None,
        "status_labels": scan.anchors,
        "last_modified": last_modified,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    listed_as_efiled = is_efiled(ref.report_id)
    if not scan.any_text:
        return _paper_report(
            ref,
            scan,
            extra,
            why="scanned paper filing: the PDF has no text layer, so its transactions are not machine-readable",
            disagreement=(
                f"DocID {ref.report_id} has the shape of an electronic filing, but the PDF is a scan"
                if listed_as_efiled
                else None
            ),
        )
    if not scan.sections:
        if listed_as_efiled:
            raise HouseParseError(
                f"DocID {ref.report_id} is an electronic filing but its PDF shows none of the headings of the "
                "verified layout: nothing is read from it"
            )
        return _paper_report(
            ref,
            scan,
            extra,
            why=(
                "the PDF has a text layer but none of the headings of an electronic filing; it is treated as "
                "a paper filing and its text is not read"
            ),
            disagreement=None,
        )
    missing = [
        what
        for what, present in (
            ("the report title", "title" in scan.sections),
            ("the transactions heading", "transactions" in scan.sections),
            ("the column header of the table", scan.header_seen),
            ("the footnote that ends the table", scan.footnote_seen),
        )
        if not present
    ]
    if missing:
        raise HouseParseError(
            "the PDF is not the verified layout of an e-filed PTR: missing " + ", ".join(missing)
        )
    if scan.anchors != len(scan.rows):
        raise HouseParseError(
            f"self-check failed: {len(scan.rows)} transaction rows were read by position but the text "
            f"holds {scan.anchors} filing-status labels; nothing is returned"
        )

    warnings = list(scan.warnings)
    if not listed_as_efiled:
        warnings.append(
            f"DocID {ref.report_id} does not have the shape of an electronic filing, but the PDF is one; "
            "it was read as such"
        )
    if scan.unmapped_glyphs:
        warnings.append(
            f"{scan.unmapped_glyphs} small-caps glyphs without a letter were found inside values "
            f"and are shown as {UNMAPPED}"
        )
    rows = [_build_row(raw, warnings) for raw in scan.rows]
    if not rows:
        warnings.append("the report lists no transactions")

    signed_date: str | None = None
    if scan.signed_date_raw is None:
        warnings.append("the report has no signature line that can be read")
    else:
        signed_date = us_date(scan.signed_date_raw)
        if signed_date is None:
            warnings.append(f"the date on the signature line is not a date: {scan.signed_date_raw!r}")
    if not scan.ipo_line_seen:
        warnings.append("the IPO answer was not found")
    _check_against_ref(ref, scan, signed_date, warnings)
    filed_at, precision = _filed_at(last_modified, signed_date, ref, warnings)

    filer_name = scan.name
    if not filer_name:
        warnings.append("the report prints no Name line; the name of the listing is shown")
        filer_name = ref.filer_name
    extra["signed_date"] = signed_date
    extra["document_comments"] = " ".join(scan.comment_lines) or None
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
