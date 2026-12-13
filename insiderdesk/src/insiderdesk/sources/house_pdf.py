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
* The container (surveyed after the review of 2026-12-13, ``docs/sources/house.md`` 12.3): every
  e-filed PTR has a classic cross-reference table and a page tree whose ``/Count`` is the number of
  pages, and compresses every content stream and form with FlateDecode; each stream inflates to its
  end with no byte after it. The scans use a cross-reference stream with object streams and draw
  one image on each page.

Damage and cost are checked before pdfplumber lays out a page (:func:`_scan_pdf`): what pdfminer
reads to open the file is read first by a bounded copy of its own parser (:class:`_Syntax`), what
it would decrypt is counted first (:func:`_encrypted_bytes`), what pdfplumber and pdfminer
resolve in full is walked first with bounds (:class:`_Resolved`), the
fonts pdfminer would build are checked first (:class:`_Fonts`), and the content is first
interpreted with bounds (:class:`_Interpreter`), because pdfminer, outside its process-wide strict
mode, reads what it can and raises nothing, and neither library has a bound of its own: a file read
from recovered fragments, a page count that disagrees with the page tree, a stream that does not
inflate to its end, a filter no PTR uses, a reference to a missing object, an object that is
nothing but a reference, a font unlike those of the PTRs, and anything over the limits below raise
:class:`HouseParseError`, so a damaged document never comes back as a shorter one and a hostile
one costs little.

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
import types
import zlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, cast

import pdfplumber
from pdfminer.cmapdb import CMapParser, FileUnicodeMap
from pdfminer.pdfcolor import PDFColorSpace
from pdfminer.pdfdevice import PDFDevice
from pdfminer.pdfdocument import PDFBaseXRef, PDFDocument, PDFXRef, PDFXRefStream
from pdfminer.pdfexceptions import PDFObjectNotFound
from pdfminer.pdfinterp import (
    PDFContentParser,
    PDFGraphicState,
    PDFPageInterpreter,
    PDFResourceManager,
    PDFStackT,
    PDFTextState,
)
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pdfminer.pdftypes import PDFObjRef, PDFStream, resolve1
from pdfminer.psparser import KWD, PSEOF, PSBaseParserToken, PSKeyword, PSLiteral, literal_name
from pdfminer.utils import Matrix, PathSegment, Rect, choplist, nunpack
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
    "DOC_LIMITS",
    "LABEL_KEYS",
    "MAX_CMAP_BYTES",
    "MAX_CMAP_ENTRIES",
    "MAX_DOC_CONTENT",
    "MAX_ENCRYPTED_BYTES",
    "MAX_ENCRYPTED_STREAM",
    "MAX_ENCRYPTED_STRING",
    "MAX_FONTS",
    "MAX_INFLATED_BYTES",
    "MAX_NESTING",
    "MAX_OBJECTS",
    "MAX_OBJECT_SYNTAX",
    "MAX_OPERANDS",
    "MAX_PAGE_CONTENT",
    "MAX_PDF_BYTES",
    "MAX_PDF_PAGES",
    "MAX_RESOLVED",
    "MAX_STREAM_BYTES",
    "MAX_SYNTAX_BYTES",
    "MAX_SYNTAX_TOKENS",
    "MAX_WIDTH_ENTRIES",
    "MAX_XREF_SECTIONS",
    "PAGE_LIMITS",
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
# What one document may make the PDF libraries do. All of it is checked before pdfplumber lays out a
# single page, so that a small hostile file cannot take minutes or gigabytes (a 1 KB file whose one
# page shows 256 KB of text took 7 s and 590 MB before these limits). Measured on 2026-12-13 over the
# 39 PDFs (docs/sources/house.md 12.3): the largest stream inflates to 63,794 bytes and the streams of
# one document to 1,574,096; a page runs at most 63,794 bytes of content and a document 1,463,688; a
# page shows at most 3,392 bytes of text (73,082 in one document), paints at most 1,716 path segments
# (33,656 in one document) and draws at most 2 XObjects. A page may have about 4 times the most seen
# and a document about 3 times, the margin MAX_PDF_PAGES has over the 26 pages of the longest e-filed
# PTR. The costliest file that passes every limit took 20 to 24 s and 75 MiB of peak RSS to be refused
# for its layout, and the most an encrypted file may store took 4.3 s to decrypt; the 26-page PTR
# takes 3 to 4 s and 55 MiB. Every PDF has one cross-reference section listing at most 146 objects
# (a 28-page scan), and no stream has more than one filter.
MAX_STREAM_BYTES = 1024 * 1024  # one stream, inflated
MAX_INFLATED_BYTES = 16 * 1024 * 1024  # every compressed stream of the document, inflated
MAX_PAGE_CONTENT = 256 * 1024  # content one page runs, each form counted as often as it can be drawn
MAX_DOC_CONTENT = 4 * 1024 * 1024  # the same, summed over the pages
MAX_FORM_DEPTH = 4  # forms drawn inside forms; the PTRs nest one (the page 1 form)
MAX_XREF_SECTIONS = 8  # cross-reference sections (an incremental update adds one); every PTR has 1
MAX_OBJECTS = 2_000  # objects the cross-reference sections list
# PDF syntax outside the streams, read before pdfminer opens the file (_Syntax). Measured on the 39
# PDFs: at most 12,288 bytes read for one section or object, 627,220 for a document (4 KiB blocks,
# some read twice), 3,342 tokens, and arrays and dictionaries 3 deep.
MAX_OBJECT_SYNTAX = 64 * 1024  # bytes read for one cross-reference section or object, stream data aside
MAX_SYNTAX_BYTES = 8 * 1024 * 1024  # the same, over the document
MAX_SYNTAX_TOKENS = 100_000  # tokens of PDF syntax outside the streams, over the document
MAX_NESTING = 16  # arrays and dictionaries inside one another
# What pdfminer decrypts in an encrypted PDF, counted before it opens the file. pdfminer.six 20260107
# decrypts RC4 in pure Python and builds the result one byte at a time, so the time grows with the
# square of the length (64 KiB took 0.06 s, 256 KiB 1.2 s and 1 MiB 43 s on 2026-12-13), and the
# stream check decrypts every compressed stream: before these bounds a 2 MiB file took 165 s. It also
# runs RC4 20 times over /O, and the key derivation of AES-256 over 64 copies of /U, while it opens
# the file. The 24 encrypted PTRs (RC4, 128-bit key) store at most 31,072 bytes in one stream, 52 in
# one string and 244,696 in all the streams and strings of one document (the 26-page PTR).
MAX_ENCRYPTED_STREAM = 128 * 1024  # one stream of an encrypted PDF, as stored
MAX_ENCRYPTED_STRING = 4 * 1024  # one string of an encrypted PDF
MAX_ENCRYPTED_BYTES = 1024 * 1024  # every stream and string of an encrypted PDF, as stored
# What pdfminer builds for each font and holds while it reads content, checked before it does
# (_Fonts, _Interpreter). Measured on the 39 PDFs: every font a page names is a Type0 font with the
# encoding Identity-H and a ToUnicode map of at most 960 bytes that gives a text for at most 95
# codes, over a CID font that declares at most 116 widths; a document names at most 3 fonts, and its
# content nests arrays at most 1 deep and leaves at most 6 operands waiting for an operator. Before
# these bounds a 1,390-byte file took 19 s and 2.9 GB (one range of a ToUnicode map), a 1,285-byte
# one more than 90 s (the character map of an embedded font) and an 858-byte one 5.4 s (operands no
# operator took).
MAX_FONTS = 16  # fonts named by the resources of the pages and their forms, over the document
MAX_CMAP_BYTES = 64 * 1024  # one ToUnicode map
# Codes the ToUnicode maps give a text for and glyph widths the CID fonts declare, each range counted
# in full and each font counted alone (pdfminer builds a map for every font that uses it), over the
# document; the PTRs have at most 155 and 203. At these limits the fonts cost about 30 MB.
MAX_CMAP_ENTRIES = 65_536
MAX_WIDTH_ENTRIES = 65_536
MAX_OPERANDS = 64  # operands the interpreter holds at once
# Values pdfplumber and pdfminer resolve in full, every reference followed as often as it is met
# (_Resolved): the document information, the page label tree, the rotation and boxes of every page,
# the bounding box of every font and what pdfminer copies from every image it draws. Measured on the
# 39 PDFs: at most 276 in one document (the 26-page PTR), nested at most 1 deep; none has page labels.
# Before this bound a 2.7 KB file whose page /Rotate named a chain of 40 arrays, each naming the next
# twice, ran for more than 40 s.
MAX_RESOLVED = 10_000
PAGE_LIMITS: dict[str, int] = {"bytes of text": 16_384, "path segments": 8_000, "XObjects": 16}
DOC_LIMITS: dict[str, int] = {
    "bytes of text": 220_000,
    "path segments": 100_000,
    "XObjects": 2 * MAX_PDF_PAGES,
}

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
# A Do operator in a content stream: the two letters with PDF white space or a delimiter on both sides.
# Inside a string or a comment the count is too high, never too low, which is the safe side for a limit.
_NOT_DELIMITER = rb"[^\x00\t\n\x0c\r ()<>\[\]{}/%]"
_DO_OPERATOR = re.compile(rb"(?<!" + _NOT_DELIMITER + rb")Do(?!" + _NOT_DELIMITER + rb")")
_FLATE = ("FlateDecode", "Fl")
_KNOWN_FILTERS = frozenset({*_FLATE, "DCTDecode", "DCT", "CCITTFaxDecode", "CCF"})
_CID_FONTS = frozenset({"CIDFontType0", "CIDFontType2"})
_SIMPLE_FONTS = frozenset({"Type1", "MMType1", "TrueType", "Type3"})
_PAGE_VALUES = ("Rotate", "MediaBox", "CropBox", "TrimBox", "BleedBox", "ArtBox")  # pdfplumber's Page
_IMAGE_VALUES = (
    "W",
    "Width",
    "H",
    "Height",
    "IM",
    "ImageMask",
    "BPC",
    "BitsPerComponent",
    "CS",
    "ColorSpace",
)
_PDF_WHITESPACE = b"\x00\t\n\x0c\r "
_KEYWORD_OBJ = KWD(b"obj")
_KEYWORD_XREF = KWD(b"xref")
_ENDSTREAM = re.compile(rb"[\x00\t\n\x0c\r ]{0,32}endstream")  # after the data of a stream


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
        """One line inside the table. A line that is neither a row, a row continuation nor a label raises.

        Dropping such a line would drop whatever it holds without a trace; none of the 36 e-filed
        documents verified on 2026-12-13 has one, while damaged copies of them do.
        """
        text = line.text
        if self._columns is None:
            raise HouseParseError(
                f"page {page_no}: a table line before any column header: {_clip(text)!r}; "
                "the table is not in the verified layout"
            )
        cells: dict[str, list[str]] = {c: [] for c in COLUMNS}
        for word in line.words:
            cells[self._column_of(word["x0"])].append(word["text"])
        label = _read_label(text) if key is not None else None
        if label is not None:
            self._label_line(page_no, label, text)
        elif key is not None:
            raise HouseParseError(
                f"page {page_no}: an unknown small-caps line in the table: {_clip(text)!r}; "
                "the table is not in the verified layout"
            )
        elif abs(line.size - ROW_SIZE) <= SIZE_TOLERANCE:
            starts_row = bool(cells["type"] or cells["tdate"] or cells["ndate"])
            if starts_row or self._row is None or self._label is not None:
                self._start_row(page_no, line, cells, curves)
            else:
                self._continue_row(page_no, cells, text)
        elif line.size < LABEL_MAX_SIZE and self._row is not None and self._label is not None:
            self._row.labels[self._label] += " " + self._visible(text)  # the label value wrapped
        else:
            raise HouseParseError(
                f"page {page_no}: an unexpected line in the table (size {line.size}): {_clip(text)!r}; "
                "the table is not in the verified layout"
            )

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
        """A 9 pt line under a row and above its labels: more asset text and/or the rest of the amount.

        Words in any other column would have nowhere to go, so they raise instead of being dropped.
        """
        row = self._row
        if row is None:
            return
        if any(cells[c] for c in COLUMNS if c not in ("asset", "amount")):
            raise HouseParseError(
                f"row {row.number} (page {page_no}): a continuation line has words outside the asset and "
                f"amount columns: {_clip(text)!r}; the table is not in the verified layout"
            )
        if cells["asset"]:
            row.asset.append(self._visible(" ".join(cells["asset"])))
        if cells["amount"]:
            row.amount.append(self._visible(" ".join(cells["amount"])))

    def _label_line(self, page_no: int, label: tuple[str, str], text: str) -> None:
        name, value = label
        row = self._row
        if row is None:
            raise HouseParseError(
                f"page {page_no}: a label before any row: {_clip(text)!r}; the table is not in the verified "
                "layout"
            )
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


# --- the PDF itself, checked before pdfplumber lays out a page ---------------------------------------
def _clip(text: str, limit: int = 160) -> str:
    """At most ``limit`` characters of a text taken from the document or from a library message."""
    return text if len(text) <= limit else text[:limit] + "..."


def _inflate_checked(raw: bytes, objid: int) -> bytes:
    """Inflate one FlateDecode stream to its end and return it; damage or excess raises.

    zlib checks the Adler-32 sum that ends the stream, so a stream that inflates to its end is the one
    its generator wrote. pdfminer, outside its process-wide strict mode, instead keeps whatever
    inflates before a damaged byte, or nothing, and raises nothing (pdfminer.six 20260107,
    ``PDFStream.decode``): a damaged page then reads as a shorter page, and the self-check, which
    counts from the same characters, cannot see it. Verified 2026-12-13: every compressed stream of
    the 39 PDFs inflates to its end with no byte after it.
    """
    inflater = zlib.decompressobj()
    try:
        data = inflater.decompress(raw, MAX_STREAM_BYTES + 1)
    except zlib.error as exc:
        raise HouseParseError(
            f"stream object {objid} of the PDF is damaged: it does not inflate ({exc})"
        ) from exc
    if len(data) > MAX_STREAM_BYTES:
        raise HouseParseError(
            f"stream object {objid} of the PDF inflates to more than {MAX_STREAM_BYTES:,} bytes, "
            "the most this parser accepts for one stream"
        )
    if not inflater.eof:
        raise HouseParseError(
            f"stream object {objid} of the PDF is damaged or cut short: its compressed data stops before "
            "the end of the stream"
        )
    if inflater.unused_data.strip(_PDF_WHITESPACE):
        raise HouseParseError(
            f"stream object {objid} of the PDF is damaged: {len(inflater.unused_data):,} bytes follow the "
            "end of its compressed data"
        )
    return data


def _in_file(doc: PDFDocument, objid: int) -> bool:
    """True when the newest cross-reference entry of ``objid`` places it in the file itself.

    False for a free entry and for an object kept inside an object stream (which is never a stream).
    """
    for xref in doc.xrefs:
        try:
            strmid, _index, _genno = xref.get_pos(objid)
        except KeyError:
            continue
        return strmid is None
    return False


class _NoDocument:
    """What pdfminer's parser asks of the document before any is open: no decryption, no object found.

    An indirect reference then resolves to nothing, as it does in pdfminer while it is still reading
    the cross-reference sections.
    """

    decipher = None

    def getobj(self, objid: int) -> object:
        raise PDFObjectNotFound(objid)


class _SyntaxBudget:
    """What the parsers of one document have read: tokens and bytes of PDF syntax outside the streams.

    Against ``MAX_SYNTAX_TOKENS`` and ``MAX_SYNTAX_BYTES``: objects may overlap in the file, so the
    bytes one object may read (``MAX_OBJECT_SYNTAX``) times ``MAX_OBJECTS`` would allow 128 MiB.
    """

    def __init__(self) -> None:
        self.tokens = 0
        self.bytes = 0

    def token(self) -> None:
        self.tokens += 1
        if self.tokens > MAX_SYNTAX_TOKENS:
            raise HouseParseError(
                f"the PDF holds more than {MAX_SYNTAX_TOKENS:,} tokens of PDF syntax outside its streams, "
                "the most this parser accepts for one document"
            )

    def block(self, size: int) -> None:
        self.bytes += size
        if self.bytes > MAX_SYNTAX_BYTES:
            raise HouseParseError(
                f"the cross-reference sections and objects of the PDF take more than {MAX_SYNTAX_BYTES:,} "
                "bytes of reading, the most this parser accepts for one document"
            )


class _Syntax(PDFParser):
    """pdfminer's own parser, bounded, for everything that is read before pdfminer opens the file.

    pdfminer reads PDF syntax without any bound: a 1 MB object of opening brackets took 197 MB and
    a 20 MB string 27 s before this parser existed (each opening bracket keeps a list, and a long
    token or line is joined 4 KiB at a time). This parser counts every token and every 4 KiB block
    it reads against the budget of the document (:class:`_SyntaxBudget`), refuses arrays and
    dictionaries nested more than ``MAX_NESTING`` deep, and stops after ``limit`` bytes since
    :meth:`begin` (one cross-reference section or one object), which also bounds a single token or
    line; pdfminer later reads the same objects the same way. It takes a stream only when its
    ``/Length`` is a number in its dictionary and ``endstream`` follows that many bytes after at
    most a few line ends, so that pdfminer, which looks for ``endstream`` line by line when the
    length is wrong, never has to. With ``streams=False`` (the objects of an object stream, which
    are never streams) it refuses the ``stream`` keyword.
    """

    def __init__(self, data: bytes, budget: _SyntaxBudget, *, streams: bool = True) -> None:
        self.data = data
        self.budget = budget
        self.streams = streams
        self.what = "the PDF"
        self.limit = MAX_OBJECT_SYNTAX
        self.taken = 0
        super().__init__(io.BytesIO(data))
        self.set_document(cast(PDFDocument, _NoDocument()))

    def begin(self, what: str, limit: int = MAX_OBJECT_SYNTAX) -> None:
        """Start reading one section or object: its name for messages, and a fresh byte limit."""
        self.what, self.limit, self.taken = what, limit, 0

    def fillbuf(self) -> bool:
        if self.charpos < len(self.buf):
            return False
        refilled = super().fillbuf()
        self.taken += len(self.buf)
        if self.taken > self.limit:
            raise HouseParseError(
                f"{self.what} of the PDF runs to more than {self.limit:,} bytes of PDF syntax, the most "
                "this parser reads for one"
            )
        self.budget.block(len(self.buf))
        return refilled

    def nexttoken(self) -> tuple[int, PSBaseParserToken]:
        token = super().nexttoken()
        self.budget.token()
        return token

    def start_type(self, pos: int, type: str) -> None:  # the name pdfminer gives the parameter
        if len(self.context) >= MAX_NESTING:
            raise HouseParseError(
                f"{self.what} of the PDF nests arrays and dictionaries more than {MAX_NESTING} deep"
            )
        super().start_type(pos, type)

    def do_keyword(self, pos: int, token: PSKeyword) -> None:
        if token is not self.KEYWORD_STREAM:
            super().do_keyword(pos, token)
            return
        if not self.streams:
            raise HouseParseError(f"{self.what} of the PDF holds a stream, which an object stream cannot")
        entries = self.pop(1)
        attrs = entries[0][1] if entries else None
        length = attrs.get("Length") if isinstance(attrs, dict) else None
        if (
            not isinstance(attrs, dict)
            or not isinstance(length, int)
            or isinstance(length, bool)
            or length < 0
        ):
            raise HouseParseError(
                f"the PDF could not be read: {self.what} is a stream without a /Length number in its "
                "dictionary; every stream of the PTRs verified on 2026-12-13 has one"
            )
        self.seek(pos)
        _, line = self.nextline()  # the keyword and its line end, read as pdfminer reads them
        start = pos + len(line)
        end = _ENDSTREAM.match(self.data, start + length)
        if end is None:
            raise HouseParseError(
                f"{self.what} of the PDF is damaged: endstream does not follow the {length:,} bytes of data "
                "its /Length gives"
            )
        self.seek(end.end())
        self.push((pos, PDFStream(attrs, self.data[start : start + length])))


def _startxref(data: bytes) -> int:
    """The offset given after the last ``startxref`` line, found as pdfminer finds it, in the last 1 KiB.

    pdfminer searches the whole file backwards, joining 4 KiB blocks while a line goes on, which is
    quadratic in a file without line ends; every PTR has the line in its last 40 bytes.
    """
    tail = data[-1024:]
    lines = re.split(rb"[\r\n]", tail)
    if len(tail) < len(data):
        lines = lines[1:]  # the first line of the tail may be cut
    previous = b""
    for line in reversed(lines):
        line = line.strip()
        if line == b"startxref":
            if not previous.isdigit() or int(previous) >= 2**31:
                raise HouseParseError(
                    f"the PDF could not be read: its startxref value {_clip(repr(previous), 40)} is not an "
                    "offset"
                )
            return int(previous)
        if line:
            previous = line
    raise HouseParseError("the PDF could not be read: it has no startxref line in its last 1,024 bytes")


def _object_at(parser: _Syntax, pos: int, objid: int | None, what: str) -> tuple[int, object]:
    """The number and the value of the object that starts at byte ``pos`` (``N G obj``), streams not decoded.

    For ``objid`` not None, N must be ``objid``: pdfminer would look further on for an object that is
    not where its entry says, and what it found there could not be checked here.
    """
    parser.begin(what)
    parser.seek(pos)
    try:
        _, number = parser.nexttoken()
        parser.nexttoken()
        _, keyword = parser.nexttoken()
        if (
            keyword is not _KEYWORD_OBJ
            or not isinstance(number, int)
            or isinstance(number, bool)
            or (objid is not None and number != objid)
        ):
            raise HouseParseError(
                f"the PDF could not be read: {what} is not at byte {pos:,}, where it should start"
            )
        _, value = parser.nextobject()
    except PSEOF as exc:
        raise HouseParseError(f"the PDF could not be read: {what} runs past the end of the file") from exc
    return number, value


def _decode_checked(number: int, value: object, what: str) -> bytes:
    """Check a stream that pdfminer decodes while it opens the file, and return it decoded."""
    if not isinstance(value, PDFStream):
        raise HouseParseError(f"the PDF could not be read: {what} is not a stream")
    filters = [literal_name(f) for f, _params in value.get_filters()]
    if len(filters) > 1 or (filters and filters[0] not in _FLATE):
        raise HouseParseError(
            f"{what} of the PDF uses the filters {', '.join(_clip(name, 40) for name in filters)}; every PTR "
            "verified on 2026-12-13 compresses it with FlateDecode alone or not at all"
        )
    raw = value.rawdata or b""
    return _inflate_checked(raw, number) if filters else raw


def _count_entries(section: PDFXRefStream) -> int:
    """How many entries a decoded cross-reference stream declares; more than its data holds raises."""
    widths = (section.fl1, section.fl2, section.fl3)
    if (
        not all(isinstance(w, int) and not isinstance(w, bool) and 0 <= w <= 8 for w in widths)
        or not section.entlen
    ):
        raise HouseParseError(
            "the cross-reference stream of the PDF has field widths that are not 0 to 8 bytes: "
            f"{_clip(repr(widths), 40)}"
        )
    declared = 0
    for start, count in section.ranges:
        if not all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in (start, count)):
            raise HouseParseError(
                "the cross-reference stream of the PDF has an /Index that is not pairs of numbers"
            )
        declared += count
    held = len(section.data or b"") // section.entlen
    if declared > held:
        raise HouseParseError(
            f"the cross-reference stream of the PDF declares {declared:,} entries but holds {held:,}"
        )
    if declared > MAX_OBJECTS:
        raise HouseParseError(
            f"the cross-reference stream of the PDF declares {declared:,} entries, more than the "
            f"{MAX_OBJECTS:,} objects this parser accepts"
        )
    return declared


def _read_sections(parser: _Syntax) -> tuple[list[PDFBaseXRef], int]:
    """Every cross-reference section, read as pdfminer reads them; also the bytes their streams decode to.

    From the last ``startxref`` on, following ``/XRefStm`` and ``/Prev``. A cross-reference stream
    is checked (:func:`_decode_checked`) before pdfminer's own reader decodes it.
    """
    sections: list[PDFBaseXRef] = []
    decoded = 0
    pending = [_startxref(parser.data)]
    seen: set[int] = set()
    while pending:
        pos = pending.pop()
        if pos in seen:
            raise HouseParseError(
                "the PDF could not be read: its cross-reference sections point back to each other"
            )
        seen.add(pos)
        if len(seen) > MAX_XREF_SECTIONS:
            raise HouseParseError(
                f"the PDF has more than {MAX_XREF_SECTIONS} cross-reference sections, the most this "
                "parser accepts"
            )
        parser.begin(f"the cross-reference section at byte {pos:,}")
        parser.seek(pos)
        token_pos, token = parser.nexttoken()
        section: PDFBaseXRef
        if isinstance(token, int) and not isinstance(token, bool):
            what = f"the cross-reference stream at byte {token_pos:,}"
            number, value = _object_at(parser, token_pos, None, what)
            if not isinstance(value, PDFStream) or literal_name(value.get("Type")) != "XRef":
                raise HouseParseError(f"the PDF could not be read: {what} is not a cross-reference stream")
            decoded += len(_decode_checked(number, value, what))
            parser.seek(token_pos)
            section = PDFXRefStream()
            section.load(parser)
            _count_entries(section)
        else:
            if token is _KEYWORD_XREF:
                parser.nextline()
            section = PDFXRef()
            section.load(parser)
        sections.append(section)
        trailer = section.get_trailer()
        for key in ("Prev", "XRefStm"):  # the last pushed is read first: /XRefStm before /Prev, as pdfminer
            if key in trailer:
                offset = trailer[key]
                if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                    raise HouseParseError(
                        f"the PDF could not be read: the /{key} of a cross-reference section is not a "
                        "byte offset"
                    )
                pending.append(offset)
    return sections, decoded


def _read_object_stream(content: bytes, budget: _SyntaxBudget, what: str) -> None:
    """Read every object of a decoded object stream, as pdfminer does the first time it needs one of them.

    pdfminer reads the whole stream at once (``PDFDocument._get_objects``); this reads the same tokens
    with :class:`_Syntax`, against the budget of the document. The data is at most
    ``MAX_STREAM_BYTES`` (:func:`_inflate_checked`), which is the byte limit here.
    """
    parser = _Syntax(content, budget, streams=False)
    parser.begin(what, MAX_STREAM_BYTES + parser.BUFSIZ)
    try:
        while True:
            parser.nextobject()
    except PSEOF:
        return


def _encrypted_bytes(value: object, what: str) -> int:
    """The bytes pdfminer would decrypt in ``value``, one object of an encrypted PDF as it is stored.

    pdfminer decrypts every string of an object when it reads the object, and the data of a stream
    when it decodes the stream (RC4 in pure Python, in time that grows with the square of the
    length). Counted here: every string, those of a stream dictionary too, which raises when it is
    longer than ``MAX_ENCRYPTED_STRING``, and the stored data of every stream, which raises when it is
    longer than ``MAX_ENCRYPTED_STREAM``.
    """
    stored = 0
    pending: list[object] = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, bytes):
            if len(item) > MAX_ENCRYPTED_STRING:
                raise HouseParseError(
                    f"{what} of the encrypted PDF holds a string of {len(item):,} bytes, more than the "
                    f"{MAX_ENCRYPTED_STRING:,} this parser lets pdfminer decrypt at once"
                )
            stored += len(item)
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, PDFStream):
            data = len(item.rawdata or b"")
            if data > MAX_ENCRYPTED_STREAM:
                raise HouseParseError(
                    f"{what} of the encrypted PDF is a stream of {data:,} bytes, more than the "
                    f"{MAX_ENCRYPTED_STREAM:,} this parser lets pdfminer decrypt at once"
                )
            stored += data
            pending.extend(item.attrs.values())
    return stored


def _check_before_opening(data: bytes) -> int:
    """Read and check, before pdfminer opens the file, everything pdfminer reads to open it and its objects.

    pdfminer decodes a cross-reference stream in full while it opens a file, and an object stream
    in full the first time it reads an object kept in one; when the cross-reference data is unusable
    it decodes every object stream it can find, and it reads the syntax of any object without bound
    (:class:`_Syntax`). All of that happens before :func:`_check_streams` can run: a 262 KB file
    whose cross-reference stream inflates to 256 MiB took 547 MB, and a 616-byte one whose stream
    declares 2**31 entries took 2.3 GB, before these checks. So the cross-reference sections are
    read here first (:func:`_read_sections`), with pdfminer's own parser bounded, then the syntax of
    every object they place in the file, and every object stream they refer to is checked like a
    cross-reference stream and its objects read (:func:`_read_object_stream`). A file whose sections
    cannot be read raises, so pdfminer's recovery never runs. Also refused: more than
    ``MAX_OBJECTS`` objects or ``MAX_XREF_SECTIONS`` sections, an object that is not where its entry
    says, an object whose whole body is a reference to another one (pdfminer's ``resolve1`` follows
    such references with no guard, so an object that names itself, or two that name each other,
    hung it for good, measured on 2026-12-13), an encrypted file with a cross-reference stream,
    whose object streams pdfminer would decrypt and decode before they could be checked here, and an
    encrypted file that would make pdfminer decrypt a stream longer than ``MAX_ENCRYPTED_STREAM``, a
    string longer than ``MAX_ENCRYPTED_STRING`` or more than ``MAX_ENCRYPTED_BYTES`` in all
    (:func:`_encrypted_bytes`). An object kept in an object stream
    cannot be a bare reference: pdfminer reads the objects of the stream one token at a time, and a
    lone ``R`` there raises. Returns the number of sections read.

    Verified 2026-12-13: each of the 39 PDFs has one section. In the 36 e-filed PTRs (24 encrypted)
    it is a table of at most 76 objects, and nothing is decoded while they open; in the three scans
    it is a stream of at most 146 objects, and that stream and one object stream are decoded. No
    object of the 39 is a bare reference.
    """
    budget = _SyntaxBudget()
    parser = _Syntax(data, budget)
    try:
        sections, decoded = _read_sections(parser)
        if decoded > MAX_INFLATED_BYTES:
            raise HouseParseError(
                f"the streams pdfminer decodes while it opens the PDF inflate to more than "
                f"{MAX_INFLATED_BYTES:,} bytes, the most this parser accepts for one document"
            )
        listed = sum(sum(1 for _ in section.get_objids()) for section in sections)
        if listed > MAX_OBJECTS:
            raise HouseParseError(
                f"the cross-reference data of the PDF lists {listed:,} objects, more than the "
                f"{MAX_OBJECTS:,} this parser accepts"
            )
        streams = [section for section in sections if isinstance(section, PDFXRefStream)]
        encrypted = any("Encrypt" in section.get_trailer() for section in sections)
        if streams and encrypted:
            raise HouseParseError(
                "the PDF is encrypted and has a cross-reference stream: its object streams would be "
                "decrypted and decoded before they could be checked, and no PTR verified on 2026-12-13 "
                "is built this way"
            )
        holders: set[int] = set()
        for section in streams:
            for objid in section.get_objids():
                holder, _index, _generation = section.get_pos(objid)
                if holder is not None:
                    holders.add(holder)
        stored = 0  # what pdfminer would decrypt, when the file is encrypted
        for section in sections:
            for objid in section.get_objids():
                inside, pos, _generation = section.get_pos(objid)
                if inside is not None:  # kept in an object stream, read with it
                    continue
                what = f"object stream {objid}" if objid in holders else f"object {objid}"
                number, value = _object_at(parser, pos, objid, what)
                if isinstance(value, PDFObjRef):  # pdfminer's resolve1 would follow a loop of them forever
                    raise HouseParseError(
                        f"{what} of the PDF is nothing but a reference to object {value.objid}, which "
                        "pdfminer follows without looking for a loop; no object of the PTRs verified on "
                        "2026-12-13 is"
                    )
                if encrypted:
                    stored += _encrypted_bytes(value, what)
                    if stored > MAX_ENCRYPTED_BYTES:
                        raise HouseParseError(
                            "the streams and strings of the encrypted PDF hold more than "
                            f"{MAX_ENCRYPTED_BYTES:,} bytes, the most this parser lets pdfminer decrypt for "
                            "one document"
                        )
                if objid not in holders:
                    continue
                content = _decode_checked(number, value, what)
                decoded += len(content)
                if decoded > MAX_INFLATED_BYTES:
                    raise HouseParseError(
                        f"the streams pdfminer decodes while it opens the PDF inflate to more than "
                        f"{MAX_INFLATED_BYTES:,} bytes, the most this parser accepts for one document"
                    )
                _read_object_stream(content, budget, what)
        return len(sections)
    except HouseParseError:
        raise
    except Exception as exc:  # pdfminer raises many unrelated types on damaged input
        raise HouseParseError(
            f"the PDF could not be read: its cross-reference data is unusable ({type(exc).__name__}: "
            f"{_clip(str(exc))}); it is not read from recovered fragments"
        ) from exc


def _check_streams(doc: PDFDocument) -> set[int]:
    """Check every stream object of the file before pdfminer decodes it to read a page.

    Every object the cross-reference table places in the file must be readable, so that no
    reference silently resolves to nothing. Every stream must have at most one filter (none of the
    39 PDFs has more), one seen on 2026-12-13 (FlateDecode for content, fonts and object streams;
    DCTDecode and CCITTFaxDecode for images), which also keeps out the decoders that can be made to
    expand without limit. Every FlateDecode stream except images is inflated to its end
    (:func:`_inflate_checked`); images are skipped because nothing here decodes them. Returns the
    object numbers whose bytes were verified this way. The streams pdfminer decoded while it opened
    the file were checked before (:func:`_check_before_opening`); a cross-reference stream is not
    an object pdfminer can read again, so it is not in the result.
    """
    verified: set[int] = set()
    inflated = 0
    for objid in sorted({objid for xref in doc.xrefs for objid in xref.get_objids()}):
        if not _in_file(doc, objid):
            continue
        try:
            obj = doc.getobj(objid)
        except PDFObjectNotFound as exc:
            raise HouseParseError(
                f"object {objid}, listed in the cross-reference table of the PDF, cannot be read"
            ) from exc
        if not isinstance(obj, PDFStream) or obj.rawdata is None:
            continue
        filters = [literal_name(f) for f, _params in obj.get_filters()]
        if len(filters) > 1:
            raise HouseParseError(
                f"stream object {objid} of the PDF has {len(filters)} filters; no PTR verified on 2026-12-13 "
                "has more than one"
            )
        unknown = [name for name in filters if name not in _KNOWN_FILTERS]
        if unknown:
            raise HouseParseError(
                f"stream object {objid} of the PDF uses the {_clip(unknown[0], 40)} filter, which no PTR "
                "verified on 2026-12-13 uses"
            )
        if not filters or filters[0] not in _FLATE or literal_name(obj.get("Subtype")) == "Image":
            continue
        raw = obj.rawdata
        if obj.decipher is not None:
            raw = obj.decipher(objid, obj.genno or 0, raw, obj.attrs)
        inflated += len(_inflate_checked(raw, objid))
        if inflated > MAX_INFLATED_BYTES:
            raise HouseParseError(
                f"the streams of the PDF inflate to more than {MAX_INFLATED_BYTES:,} bytes, the most this "
                "parser accepts for one document"
            )
        verified.add(objid)
    return verified


def _declared_page_count(doc: PDFDocument) -> int | None:
    """The page count the page tree declares (``/Count`` of the root ``/Pages``), when it is a number."""
    pages = resolve1(doc.catalog.get("Pages"))
    count = resolve1(pages.get("Count")) if isinstance(pages, dict) else None
    return count if isinstance(count, int) and not isinstance(count, bool) else None


class _Resolved:
    """What pdfplumber and pdfminer resolve in full in one document, walked here first, with bounds.

    pdfplumber 0.11.11 resolves the values of the document information while it opens the file
    (``resolve_and_decode``), and the rotation and boxes of a page when it makes its ``Page``, and
    the size, mask, bits and colour space pdfminer copies from an image each time the image is drawn
    (``resolve_all``); pdfminer.six 20260107 resolves the bounding box of every font it builds
    (``resolve_all``) and reads the page label tree, every node its ``/Kids`` name, when it yields
    the first page (``NumberTree``). Each follows every reference every time it meets it, so an array
    that names the next one twice, 40 times over, is 2**40 values: a 2.8 KB file ran for more than
    40 s, and a 1.6 KB page label tree, 8 nodes deep, each naming the next 10 times, for more than
    30 s (measured on 2026-12-13). :meth:`walk` follows the same references, iteratively, and refuses
    the document once the values walked pass ``MAX_RESOLVED`` or arrays and dictionaries nest more
    than ``MAX_NESTING`` deep; it counts the items of an array or dictionary before it walks them, so
    its own cost stays within the bound. Streams are not walked into, as the libraries do not.
    """

    def __init__(self) -> None:
        self.values = 0

    def walk(self, value: object, what: str) -> None:
        """Walk ``value`` (``what`` names it in messages) as the libraries will resolve it."""
        self._count(1, what)
        # every value still to walk, with the number of arrays and dictionaries around it
        pending: list[tuple[object, int]] = [(value, 0)]
        while pending:
            item, depth = pending.pop()
            item = resolve1(item)
            if not isinstance(item, (list, dict)):
                continue
            if depth >= MAX_NESTING:
                raise HouseParseError(
                    f"{what} nests arrays and dictionaries more than {MAX_NESTING} deep once its references "
                    "are followed"
                )
            items = item if isinstance(item, list) else list(item.values())
            self._count(len(items), what)
            pending.extend((inner, depth + 1) for inner in items)

    def _count(self, values: int, what: str) -> None:
        self.values += values
        if self.values > MAX_RESOLVED:
            raise HouseParseError(
                f"{what} brings the values pdfplumber and pdfminer would resolve in full, references "
                f"followed, past {MAX_RESOLVED:,}, the most this parser accepts for one document"
            )


def _check_information(data: bytes, sections: int, resolved: _Resolved) -> None:
    """Open the PDF as pdfplumber will and walk the values of its document information (:class:`_Resolved`).

    pdfplumber resolves them in full while it opens the file, before anything else can be checked,
    so pdfminer opens the file here first, for this alone, with its recovery turned off; it must read
    the ``sections`` cross-reference sections :func:`_check_before_opening` read. When it does,
    pdfplumber, which opens the same bytes with the same code, reads them too and never recovers
    (pdfminer recovers only from a section it cannot read, and stops reading at it when recovery is
    off). Verified 2026-12-13: the document information of the 39 PDFs holds at most 4 values, none
    of them an array or a dictionary.
    """
    doc = PDFDocument(PDFParser(io.BytesIO(data)), fallback=False)
    if len(doc.xrefs) != sections:
        raise HouseParseError(
            "the PDF has no usable cross-reference table (damaged or truncated); it is not read from "
            "recovered fragments"
        )
    for info in doc.info:
        for key, value in info.items():
            resolved.walk(value, f"the document information entry /{_clip(str(key), 40)}")


class _MapSyntax(CMapParser):
    """pdfminer's parser of ToUnicode maps with bounds, run on a map before pdfminer builds the font.

    pdfminer adds the codes of a range one by one, so one range of 4-byte codes is 4 billion entries
    (a 1,390-byte file took 19 s and 2.9 GB before it failed). This parser counts every range and
    character as pdfminer would expand it, before pdfminer does, and refuses a map that gives a text
    for more than ``room`` codes (what is left of ``MAX_CMAP_ENTRIES`` for the document), arrays and
    dictionaries nested more than ``MAX_NESTING`` deep, and a map that includes another one by name
    (pdfminer would load that one from its own files and keep it for the life of the process).
    """

    def __init__(self, data: bytes, what: str, room: int) -> None:
        self.what = what
        self.room = room
        self.entries = 0
        super().__init__(FileUnicodeMap(), io.BytesIO(data))

    def start_type(self, pos: int, type: str) -> None:  # the name pdfminer gives the parameter
        if len(self.context) >= MAX_NESTING:
            raise HouseParseError(f"{self.what} nests arrays and dictionaries more than {MAX_NESTING} deep")
        super().start_type(pos, type)

    def do_keyword(self, pos: int, token: PSKeyword) -> None:
        if token is self.KEYWORD_USECMAP:
            raise HouseParseError(
                f"{self.what} includes another map by name (usecmap), which no map of the PTR fonts does"
            )
        if token is self.KEYWORD_ENDBFRANGE or token is self.KEYWORD_ENDCIDRANGE:
            for start, end, code in choplist(3, [obj for _pos, obj in self.curstack]):
                if isinstance(start, bytes) and isinstance(end, bytes) and len(start) == len(end):
                    if token is self.KEYWORD_ENDCIDRANGE:  # as pdfminer: the last 4 bytes vary
                        start, end = start[-4:], end[-4:]
                    size = max(0, nunpack(end) - nunpack(start) + 1)
                    self._add(min(size, len(code)) if isinstance(code, list) else size)
        elif token is self.KEYWORD_ENDBFCHAR or token is self.KEYWORD_ENDCIDCHAR:
            self._add(len(self.curstack) // 2)
        super().do_keyword(pos, token)

    def _add(self, entries: int) -> None:
        self.entries += entries
        if self.entries > self.room:
            raise _too_many_codes(self.what)


def _too_many_codes(what: str) -> HouseParseError:
    return HouseParseError(
        f"{what} gives a text for more codes than the {MAX_CMAP_ENTRIES:,} this parser accepts for all the "
        "fonts of one document"
    )


class _Fonts:
    """The fonts the pages and their forms name, each checked once before pdfminer builds it.

    pdfminer builds every font a resource dictionary names when it starts a page or a form, and some
    of what it reads to build one has no bound: every code of every range of a ToUnicode map, every
    glyph of every range of the widths of a CID font, the character map of an embedded TrueType
    program when there is no ToUnicode map (a 1,285-byte file ran for more than 90 s), the header
    of an embedded Type 1 program when the font has no encoding, and every width and the bounding
    box, resolved in full; pdfplumber then resolves the font name in full for every character.
    Verified on 2026-12-13: every font of the 36 e-filed PTRs is a Type0 font, an object of its own,
    with the encoding Identity-H and a ToUnicode map, over a CIDFontType2 font with an embedded
    TrueType program, whose descriptor names it with a name and whose widths are numbers; the scans
    name no font. So a font must be an object of its own (pdfminer builds one written into a resource
    dictionary again at every use), and at most ``MAX_FONTS`` are named; a Type0 or CID font must
    have the encoding Identity-H (another name makes pdfminer load a map from its own files and keep
    it) and a ToUnicode map; a Type 1 or TrueType font with an embedded Type 1 program must have an
    encoding; every ToUnicode map must have at most ``MAX_CMAP_BYTES`` and is read first by
    :class:`_MapSyntax`; the codes of the maps and the widths of the fonts are summed over the fonts,
    within ``MAX_CMAP_ENTRIES`` and ``MAX_WIDTH_ENTRIES``; every width must be a number and the font
    name must not be an array or a dictionary; and the bounding box is walked by :class:`_Resolved`.
    """

    def __init__(self, resolved: _Resolved) -> None:
        self.resolved = resolved
        self.fonts: set[int] = set()
        self.maps: dict[int, int] = {}  # the codes of each map read, by object number
        self.codes = 0
        self.widths = 0

    def check(self, value: object, name: str, where: str) -> None:
        """Check the font ``value`` that a resource dictionary of ``where`` names ``name``."""
        font = resolve1(value)
        if not isinstance(font, dict):
            raise HouseParseError(f"{where}: the font {_clip(name, 40)} it names is missing from the PDF")
        label = f"{where}: the font {_clip(name, 40)}"
        if not isinstance(value, PDFObjRef):
            raise HouseParseError(
                f"{label} is written into the resource dictionary instead of being an object of its own; "
                "every font of the PTRs verified on 2026-12-13 is an object of its own"
            )
        if value.objid in self.fonts:
            return
        self.fonts.add(value.objid)
        if len(self.fonts) > MAX_FONTS:
            raise HouseParseError(
                f"the pages of the PDF name more than {MAX_FONTS} fonts, the most this parser accepts for "
                "one document"
            )
        kind = literal_name(font.get("Subtype"))
        if kind == "Type0":
            descendants = resolve1(font.get("DescendantFonts"))
            first = resolve1(descendants[0]) if isinstance(descendants, list) and descendants else None
            if not isinstance(first, dict) or literal_name(first.get("Subtype")) not in _CID_FONTS:
                raise HouseParseError(f"{label} is a Type0 font whose first descendant is not a CID font")
            # pdfminer builds the descendant with the encoding and the ToUnicode map of the Type0 font
            self._cid_font(
                {**first, **{key: font[key] for key in ("Encoding", "ToUnicode") if key in font}}, label
            )
        elif kind in _CID_FONTS:
            self._cid_font(font, label)
        elif kind in _SIMPLE_FONTS:
            descriptor = resolve1(font.get("FontDescriptor"))
            if "Encoding" not in font and isinstance(descriptor, dict) and "FontFile" in descriptor:
                raise HouseParseError(
                    f"{label} has no /Encoding, so pdfminer would read one from its embedded Type 1 program "
                    "with a parser that has no bounds; no font of the PTRs verified on 2026-12-13 needs that"
                )
            if isinstance(resolve1(font.get("ToUnicode")), PDFStream):
                self._map(resolve1(font.get("ToUnicode")), label)
            widths = resolve1(font.get("Widths"))
            if isinstance(widths, list):
                self._add_widths(len(widths), label)
                self._numbers(widths, label)
            if kind == "Type3" and "FontDescriptor" not in font:  # pdfminer then reads the font's own box
                descriptor = {"FontBBox": font.get("FontBBox")}
            self._descriptor(descriptor, label)
        else:
            raise HouseParseError(f"{label} is of the kind {_clip(kind, 40)}, which pdfminer does not build")

    def _cid_font(self, spec: dict[str, Any], label: str) -> None:
        """Check what pdfminer reads to build a CID font: encoding, ToUnicode map, descriptor and widths."""
        encoding = resolve1(spec.get("Encoding"))
        if not isinstance(encoding, PSLiteral) or literal_name(encoding) != "Identity-H":
            shown = (
                _clip(literal_name(encoding), 40)
                if isinstance(encoding, PSLiteral)
                else "none"
                if encoding is None
                else "an embedded map"
            )
            raise HouseParseError(
                f"{label} has the encoding {shown}; every font of the PTRs verified on 2026-12-13 has "
                "Identity-H, the only one this parser accepts"
            )
        unicode_map = resolve1(spec.get("ToUnicode"))
        if not isinstance(unicode_map, PDFStream):
            raise HouseParseError(
                f"{label} has no ToUnicode map; every font of the PTRs verified on 2026-12-13 has one, and "
                "without one pdfminer may read the character map of the embedded font program, which has no "
                "bounds"
            )
        self._map(unicode_map, label)
        self._descriptor(resolve1(spec.get("FontDescriptor")), label)
        widths = resolve1(spec.get("W"))
        pending: list[object] = []
        for item in widths if isinstance(widths, list) else ():  # as pdfminer's get_widths reads them
            item = resolve1(item)
            if isinstance(item, list):
                if pending:
                    self._add_widths(len(item), label)
                    self._numbers(item, label)
                pending = []
            elif isinstance(item, (int, float)):
                pending.append(item)
                if len(pending) == 3:
                    first, last = pending[0], pending[1]
                    if isinstance(first, int) and isinstance(last, int):
                        self._add_widths(max(0, last - first + 1), label)
                    pending = []

    def _descriptor(self, descriptor: object, label: str) -> None:
        """Check what the libraries resolve in full from a font descriptor: its bounding box and name."""
        if not isinstance(descriptor, dict):
            return
        if "FontBBox" in descriptor:
            self.resolved.walk(descriptor["FontBBox"], f"{label}: its /FontBBox")
        if isinstance(resolve1(descriptor.get("FontName")), (list, dict)):
            raise HouseParseError(
                f"{label} has a /FontName that is an array or a dictionary, which pdfplumber would resolve "
                "in full for every character shown in the font; every font of the PTRs verified on "
                "2026-12-13 is named with a name"
            )

    def _add_widths(self, widths: int, label: str) -> None:
        self.widths += widths
        if self.widths > MAX_WIDTH_ENTRIES:
            raise HouseParseError(
                f"{label} declares more glyph widths than the {MAX_WIDTH_ENTRIES:,} this parser accepts for "
                "all the fonts of one document"
            )

    @staticmethod
    def _numbers(widths: list[object], label: str) -> None:
        if not all(isinstance(resolve1(width), (int, float)) for width in widths):
            raise HouseParseError(
                f"{label} declares a glyph width that is not a number, which pdfminer would resolve in full; "
                "every width of the PTR fonts verified on 2026-12-13 is a number"
            )

    def _map(self, stream: PDFStream, label: str) -> None:
        """Read a ToUnicode map with :class:`_MapSyntax` (once per stream object) and count its codes."""
        what = f"{label}: its ToUnicode map"
        codes = self.maps.get(stream.objid) if stream.objid is not None else None
        if codes is None:
            data = stream.get_data()
            if len(data) > MAX_CMAP_BYTES:
                raise HouseParseError(
                    f"{what} has {len(data):,} bytes, more than the {MAX_CMAP_BYTES:,} this parser accepts"
                )
            parser = _MapSyntax(data, what, MAX_CMAP_ENTRIES - self.codes)
            parser.run()
            codes = parser.entries
            if stream.objid is not None:
                self.maps[stream.objid] = codes
        if self.codes + codes > MAX_CMAP_ENTRIES:
            raise _too_many_codes(what)
        self.codes += codes


def _content_cost(
    stream: PDFStream,
    resources: object,
    where: str,
    run: set[int],
    fonts: _Fonts,
    memo: dict[tuple[int, int], int],
    depth: int,
) -> int:
    """How many bytes of content the interpreter can be made to read for one content stream or form.

    The stream itself, plus, for every ``Do`` operator in it, the costliest form its resources name,
    computed the same way. A form drawn 64 times costs 64 times its size, which is what the
    interpreter does with it (it has a guard against forms that draw themselves, none against
    repetition). Also checks every font named in the resources (:class:`_Fonts`) and that every
    XObject they name exists, and adds the object numbers of the streams to ``run``.
    """
    if stream.objid is not None:
        run.add(stream.objid)
    data = stream.get_data()
    names = resolve1(resources)
    names = names if isinstance(names, dict) else {}
    named = resolve1(names.get("Font"))
    for name, value in named.items() if isinstance(named, dict) else ():
        fonts.check(value, str(name), where)
    xobjects = resolve1(names.get("XObject"))
    forms: list[PDFStream] = []
    for name, value in xobjects.items() if isinstance(xobjects, dict) else ():
        xobject = resolve1(value)
        if not isinstance(xobject, PDFStream):
            raise HouseParseError(
                f"{where}: the XObject {_clip(str(name), 40)} it names is missing from the PDF"
            )
        if literal_name(xobject.get("Subtype")) == "Form":
            forms.append(xobject)
    calls = len(_DO_OPERATOR.findall(data))
    if not calls or not forms:
        return len(data)
    if depth >= MAX_FORM_DEPTH:
        raise HouseParseError(f"{where}: forms are drawn inside forms more than {MAX_FORM_DEPTH} deep")
    worst = 0
    for form in forms:
        own = form.get("Resources")
        inner = resolve1(own) if own else names  # as pdfminer: a form without resources uses its caller's
        key = (form.objid or 0, id(inner))
        if key not in memo:
            memo[key] = _content_cost(form, inner, where, run, fonts, memo, depth + 1)
        worst = max(worst, memo[key])
    return len(data) + calls * worst


def _page_cost(page: PDFPage, page_no: int, run: set[int], fonts: _Fonts) -> int:
    """The content cost of one page (:func:`_content_cost` over its content streams)."""
    where = f"page {page_no}"
    memo: dict[tuple[int, int], int] = {}
    cost = 0
    for item in page.contents:
        stream = resolve1(item)
        if not isinstance(stream, PDFStream):
            raise HouseParseError(f"{where}: a content stream it names is missing from the PDF")
        cost += _content_cost(stream, page.resources, where, run, fonts, memo, 0)
    return cost


class _Budget(PDFDevice):
    """A pdfminer device that draws nothing: it counts what the pages show and paint.

    It stops the interpreter with :class:`HouseParseError` as soon as one page passes
    ``PAGE_LIMITS`` or the document passes ``DOC_LIMITS``, and remembers whether the current page
    drew an image. Text is counted in bytes of the shown strings, which is at least the number of
    glyphs; a painted path counts its segments plus one. Every time an image is drawn, what pdfminer
    copies from its dictionary for pdfplumber is walked (:class:`_Resolved`), as pdfplumber resolves
    it in full each time.
    """

    def __init__(self, rsrcmgr: PDFResourceManager, resolved: _Resolved) -> None:
        super().__init__(rsrcmgr)
        self.resolved = resolved
        self.page_no = 0
        self.images = 0
        self.page = dict.fromkeys(PAGE_LIMITS, 0)
        self.document = dict.fromkeys(DOC_LIMITS, 0)

    def start(self, page_no: int) -> None:
        self.page_no, self.images = page_no, 0
        self.page = dict.fromkeys(PAGE_LIMITS, 0)

    def render_string(
        self,
        textstate: PDFTextState,
        seq: Iterable[int | float | bytes],
        ncs: PDFColorSpace,
        graphicstate: PDFGraphicState,
    ) -> None:
        self._count("bytes of text", sum(len(item) for item in seq if isinstance(item, bytes)))

    def paint_path(
        self,
        graphicstate: PDFGraphicState,
        stroke: bool,
        fill: bool,
        evenodd: bool,
        path: Sequence[PathSegment],
    ) -> None:
        self._count("path segments", len(path) + 1)

    def begin_figure(self, name: str, bbox: Rect, matrix: Matrix) -> None:
        self._count("XObjects", 1)

    def render_image(self, name: str, stream: PDFStream) -> None:
        self.images += 1
        for key in _IMAGE_VALUES:
            if key in stream.attrs:
                self.resolved.walk(
                    stream.attrs[key], f"page {self.page_no}: the image {_clip(name, 40)}: its /{key}"
                )

    def _count(self, what: str, amount: int) -> None:
        self.page[what] += amount
        self.document[what] += amount
        if self.page[what] > PAGE_LIMITS[what]:
            raise HouseParseError(
                f"page {self.page_no} draws more than {PAGE_LIMITS[what]:,} {what}, the most this parser "
                "accepts on one page"
            )
        if self.document[what] > DOC_LIMITS[what]:
            raise HouseParseError(
                f"the PDF draws more than {DOC_LIMITS[what]:,} {what}, the most this parser accepts in one "
                "document"
            )


class _ContentSyntax(PDFContentParser):
    """pdfminer's content parser, refusing arrays and dictionaries nested more than ``MAX_NESTING`` deep.

    pdfminer keeps every open array in memory until it is closed: 256 KiB of opening brackets on one
    page took 1.2 s and 96 MB (measured on 2026-12-13); the content of the PTRs nests at most 1 deep.
    """

    def start_type(self, pos: int, type: str) -> None:  # the name pdfminer gives the parameter
        if len(self.context) >= MAX_NESTING:
            raise HouseParseError(
                f"a content stream of the PDF nests arrays and dictionaries more than {MAX_NESTING} deep"
            )
        super().start_type(pos, type)


def _reading_content_with(parser: type[PDFContentParser]) -> Callable[..., None]:
    """pdfminer's own ``PDFPageInterpreter.execute``, reading content with ``parser``.

    The function is made from pdfminer's code object with ``PDFContentParser`` bound to ``parser`` in
    a copy of the names of its module: it runs pdfminer's code unchanged, and nothing changes for any
    other user of pdfminer in the process.
    """
    execute = PDFPageInterpreter.execute
    names = {**execute.__globals__, "PDFContentParser": parser}
    return types.FunctionType(
        execute.__code__, names, execute.__name__, execute.__defaults__, execute.__closure__
    )


class _Interpreter(PDFPageInterpreter):
    """pdfminer's interpreter with two bounds, for :func:`_check_drawing`.

    It reads content with :class:`_ContentSyntax`, and refuses to hold more than ``MAX_OPERANDS``
    operands: pdfminer keeps the operands no operator takes and copies them all at every operator, so
    an 858-byte file whose page gives 64 K numbers and then 32 K operators took 5.4 s (measured on
    2026-12-13; the PTRs hold at most 6). A form is read by an interpreter of the same class (pdfminer
    makes it with ``dup``). pdfplumber then lays the pages out with pdfminer's own interpreter, which
    reads the same content and so stays within the same bounds.
    """

    execute = _reading_content_with(_ContentSyntax)

    def push(self, obj: PDFStackT) -> None:
        if len(self.argstack) >= MAX_OPERANDS:
            raise HouseParseError(
                f"a content stream of the PDF leaves more than {MAX_OPERANDS} operands waiting for an "
                "operator, the most this parser accepts"
            )
        super().push(obj)


def _check_drawing(pages: list[PDFPage], resolved: _Resolved) -> list[int]:
    """Run pdfminer's interpreter over every page with :class:`_Budget`; return the pages without an image."""
    budget = _Budget(PDFResourceManager(caching=True), resolved)
    interpreter = _Interpreter(budget.rsrcmgr, budget)
    without_image: list[int] = []
    for page_no, page in enumerate(pages, start=1):
        budget.start(page_no)
        interpreter.process_page(page)
        if not budget.images:
            without_image.append(page_no)
    return without_image


def _scan_pdf(data: bytes) -> _Scan:
    """Open, check and read the PDF; any failure of the PDF libraries becomes a :class:`HouseParseError`.

    Checked before pdfminer opens the file: the cross-reference data, every stream decoded while
    it opens and every object (:func:`_check_before_opening`). Checked before pdfplumber opens it:
    the document information (:func:`_check_information`). Checked before pdfminer lists the pages:
    the page label tree (:class:`_Resolved`). Checked before pdfplumber makes a page or lays one
    out: the page count against the page tree, every stream (:func:`_check_streams`),
    the rotation and boxes of every page (:class:`_Resolved`), the references, fonts and content
    cost of every page (:func:`_page_cost`, :class:`_Fonts`), and what the pages draw, read with
    bounds (:class:`_Budget`, :class:`_Interpreter`).
    Checked after: the content of a document with text must all have been verified, and a document
    without text must show an image on every page, as the three scans verified on 2026-12-13 do (one
    image on each of 30 pages).
    """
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
    sections = _check_before_opening(data)
    reader = _Reader()
    resolved = _Resolved()
    try:
        _check_information(data, sections, resolved)
        # Closed only once every check has passed: PDF.close() makes a pdfplumber Page of every page,
        # which resolves its rotation and boxes in full. Until then it holds nothing but these bytes.
        pdf = pdfplumber.open(io.BytesIO(data))
        doc = pdf.doc
        if "PageLabels" in doc.catalog:  # pdfminer reads the tree when it yields the first page
            resolved.walk(doc.catalog["PageLabels"], "the page label tree of the PDF")
        pages: list[PDFPage] = []
        for page_obj in PDFPage.create_pages(doc):
            pages.append(page_obj)
            if len(pages) > MAX_PDF_PAGES:
                raise HouseParseError(f"the PDF has more than the {MAX_PDF_PAGES} pages this parser accepts")
        if not pages:
            raise HouseParseError("the PDF has no pages")
        declared = _declared_page_count(doc)
        if declared != len(pages):
            raise HouseParseError(
                f"the page tree of the PDF declares {declared} pages but {len(pages)} can be read"
            )
        verified = _check_streams(doc)
        run: set[int] = set()
        fonts = _Fonts(resolved)
        content = 0
        for page_no, page_obj in enumerate(pages, start=1):
            for key in _PAGE_VALUES:
                if key in page_obj.attrs:
                    resolved.walk(page_obj.attrs[key], f"the /{key} of page {page_no}")
            cost = _page_cost(page_obj, page_no, run, fonts)
            if cost > MAX_PAGE_CONTENT:
                raise HouseParseError(
                    f"page {page_no} can make the interpreter read {cost:,} bytes of content, more than "
                    f"the {MAX_PAGE_CONTENT:,} this parser accepts on one page"
                )
            content += cost
            if content > MAX_DOC_CONTENT:
                raise HouseParseError(
                    f"the pages of the PDF can make the interpreter read more than {MAX_DOC_CONTENT:,} "
                    "bytes of content, the most this parser accepts for one document"
                )
        without_image = _check_drawing(pages, resolved)
        with pdf:
            if len(pdf.pages) != len(pages):
                raise HouseParseError(
                    f"the PDF page tree was read twice and gave {len(pages)} and then {len(pdf.pages)} pages"
                )
            reader.scan.page_count = len(pages)
            reader.scan.encrypted = doc.encryption is not None
            for page_no, page in enumerate(pdf.pages, start=1):
                try:
                    lines = _page_lines(page)
                    curves = list(page.curves) if lines else []
                    flat = (page.extract_text() or "") if lines else ""
                finally:
                    page.close()
                reader.scan.anchors += count_status_anchors(flat)
                reader.feed(page_no, lines, curves)
    except HouseParseError:
        raise
    except Exception as exc:  # pdfminer and pdfplumber raise many unrelated types on damaged input
        raise HouseParseError(f"the PDF could not be read ({type(exc).__name__}: {_clip(str(exc))})") from exc
    scan = reader.finish()
    if scan.any_text:
        unchecked = sorted(run - verified)
        if unchecked:
            raise HouseParseError(
                f"the PDF has text, but its content stream object {unchecked[0]} is not "
                "FlateDecode-compressed, so it cannot be checked for damage; every e-filed PTR verified on "
                "2026-12-13 compresses all of its content"
            )
    elif without_image:
        raise HouseParseError(
            f"page {without_image[0]} of the PDF has neither text nor a scanned image: the PDF is neither an "
            "electronic filing nor a scan, and is not read as either"
        )
    return scan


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

    Synchronous and CPU-bound: about 0.15 s a page measured on 2026-12-13, a third of it the checks
    made before layout, 3 to 4 s for the 26-page PTR, and at most about 24 s for a file built to
    stay just under every limit (about 4 s more if it were also encrypted, inferred from the 4.3 s
    measured for the most an encrypted file may store). The client runs it in a worker thread.

    * E-filed (text) report: one ``PtrRow`` per transaction, numbered ``"1"``, ``"2"`` ... in
      document order. Identical rows are legitimate and are kept. ``filed_at`` is ``last_modified``
      when it agrees with the printed signature date, else that date at 00:00 U.S. Eastern.
    * Scan without a text layer: ``paper=True`` and no rows, with a warning; ``filed_at`` is
      ``ref.filing_date`` at 00:00 U.S. Eastern when the index gave one. The filer name is then the
      one of ``ref``, because the scan prints none that can be read.

    Raises :class:`HouseParseError` for input over ``MAX_PDF_BYTES`` or ``MAX_PDF_PAGES``; for a
    damaged or truncated PDF (cross-reference data that cannot be read as written or that loops, an
    object that is not where its entry says, a page count that disagrees with the page tree, an
    object or stream that cannot be read or does not inflate to its end, a stream whose ``/Length``
    is not a number followed by ``endstream``, a filter no PTR uses or more than one, text drawn by
    content that could not be checked, an object that is nothing but a reference); for an
    encrypted PDF with a cross-reference stream; for a font unlike those of the PTRs (written into a
    resource dictionary, of an unknown kind, a Type0 or CID font without the encoding Identity-H or
    without a ToUnicode map, a Type 1 or TrueType font that would take its encoding from an embedded
    Type 1 program, a ToUnicode map that includes another, a width that is not a number, a font name
    that is an array or a dictionary); for a document over the other limits (``MAX_XREF_SECTIONS``,
    ``MAX_OBJECTS``, ``MAX_OBJECT_SYNTAX``, ``MAX_SYNTAX_BYTES``, ``MAX_SYNTAX_TOKENS``,
    ``MAX_NESTING``, ``MAX_STREAM_BYTES``, ``MAX_INFLATED_BYTES``, ``MAX_PAGE_CONTENT``,
    ``MAX_DOC_CONTENT``, ``MAX_FONTS``, ``MAX_CMAP_BYTES``, ``MAX_CMAP_ENTRIES``,
    ``MAX_WIDTH_ENTRIES``, ``MAX_OPERANDS``, ``MAX_RESOLVED``, ``PAGE_LIMITS``, ``DOC_LIMITS``,
    forms nested deeper than ``MAX_FORM_DEPTH``); for a document without text that does not show an
    image on every page; for a text PDF that is not the verified layout, including a table line or a
    label it cannot place; and when the self-check fails: the rows found by position must be as many
    as the filing-status labels counted in the flat text. A partial result is never returned.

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
