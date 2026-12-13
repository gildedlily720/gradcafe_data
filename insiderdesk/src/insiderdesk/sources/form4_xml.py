"""SEC ownership XML (Forms 3, 4 and 5) -> plain records, plus helpers that describe a reporting owner.

This module only parses. It fetches nothing and decides nothing: which rows live or die is
``insiderdesk.form4_rules``.

What is verified and what is not
--------------------------------
* The element names (``ownershipDocument``, ``nonDerivativeTransaction``, ``transactionCoding``,
  ``aff10b5One``, ...) are written from the published ownership schema; no document could be fetched
  from www.sec.gov while this module was written. The parser was afterwards run over 18 real EDGAR
  ownership documents taken from public GitHub mirrors (``tests/fixtures/sec/real/``: schemas X0306
  to X0609, bare XML and complete-submission text files). All of them parsed with the element shapes
  assumed here, and their remarks showed the labelled-title form that ``role_title`` reads. The tests
  in ``tests/test_form4_xml.py`` use hand-written synthetic documents (``tests/fixtures/sec/form4/``).
* Because of that the parser is defensive: every optional element may be missing, a ``<value>``
  may be empty or replaced by a footnote reference, numbers may carry thousands separators, flags
  may be ``1/0`` or ``true/false``, and element names may sit in an XML namespace.
* The ``<XML>`` wrapper of EDGAR's complete-submission text file is unwrapped when present. That
  layout was written from the published format; 15 of the 18 real documents above use it.
* The role and entity helpers classify free text typed by filers. They are judgement calls; each
  one lists the cases it was written for.

The XML comes from the network, so it is parsed with ``defusedxml`` (entity declarations and
external references are refused) and anything over ``MAX_DOCUMENT_BYTES`` is rejected unread.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeET

from ..timeutil import parse_date

__all__ = [
    "ROLE_ORDER",
    "Form4Doc",
    "Form4Error",
    "Form4Holding",
    "Form4Row",
    "ReportingOwner",
    "best_role",
    "clean_symbol",
    "footnote_text",
    "is_entity_name",
    "parse_form4",
    "role_class",
    "role_title",
]

MAX_DOCUMENT_BYTES = 16 * 1024 * 1024  # a Form 4 is a few kilobytes; hundreds of rows stay under 1 MB

TABLE_NON_DERIVATIVE = "non_derivative"
TABLE_DERIVATIVE = "derivative"

# Parts of a transaction row that describe what is held afterwards rather than the transaction.
_HOLDING_BLOCKS = ("postTransactionAmounts", "ownershipNature")


class Form4Error(ValueError):
    """The document is not a readable ownership document (or is not the form that was expected)."""


# --- records ----------------------------------------------------------------------------------------
@dataclass
class ReportingOwner:
    cik: str  # 10 digits, zero padded
    name: str  # as filed (EDGAR writes people as "LAST FIRST MIDDLE"); "" when absent
    is_director: bool = False
    is_officer: bool = False
    is_ten_percent_owner: bool = False
    is_other: bool = False
    officer_title: str | None = None
    other_text: str | None = None


@dataclass
class Form4Row:
    """One transaction line. ``seq`` runs over all rows: Table I in document order, then Table II."""

    seq: int
    table: str  # TABLE_NON_DERIVATIVE | TABLE_DERIVATIVE
    security_title: str
    tx_date: str | None  # YYYY-MM-DD
    deemed_execution_date: str | None
    form_type: str | None  # transactionFormType: the form the transaction belongs on ("4", "5")
    code: str  # transaction code, upper case; "" when absent
    equity_swap: bool
    timeliness: str  # "" on time, "E" early, "L" late (the filer's own statement)
    shares: float | None
    price: float | None
    acquired_disposed: str | None  # "A" | "D"
    shares_after: float | None
    value_after: float | None  # securities reported by value instead of by number
    ownership: str | None  # "D" direct | "I" indirect
    nature_of_ownership: str | None
    footnote_ids: list[str] = field(default_factory=list)  # every id referenced inside the row
    # The subset referenced from the parts that describe the transaction itself (title, date,
    # coding, amounts), i.e. not from the amount-owned and ownership-form columns.
    tx_footnote_ids: list[str] = field(default_factory=list)
    conversion_price: float | None = None  # derivative rows only, from here down
    exercise_date: str | None = None
    expiration_date: str | None = None
    underlying_title: str | None = None
    underlying_shares: float | None = None


@dataclass
class Form4Holding:
    """A holding line: securities owned with no transaction reported."""

    table: str
    security_title: str
    shares: float | None
    value: float | None
    ownership: str | None
    nature_of_ownership: str | None
    footnote_ids: list[str] = field(default_factory=list)


@dataclass
class Form4Doc:
    schema_version: str | None
    document_type: str  # "4", "4/A" (also "3", "3/A", "5", "5/A": the same schema serves all)
    period_of_report: str | None
    date_of_original_submission: str | None  # amendments only
    not_subject_to_section16: bool
    aff10b5_one: bool | None  # the Rule 10b5-1(c) box; None when the element is absent or blank
    issuer_cik: str  # 10 digits
    issuer_name: str
    issuer_symbol: str | None  # cleaned, upper case; None for blanks and placeholders
    owners: list[ReportingOwner]
    rows: list[Form4Row] = field(default_factory=list)
    holdings: list[Form4Holding] = field(default_factory=list)
    footnotes: dict[str, str] = field(default_factory=dict)  # id -> text, whitespace collapsed
    remarks: str = ""
    signatures: list[dict[str, str | None]] = field(default_factory=list)  # {"name", "date"}


# --- scalar readers ---------------------------------------------------------------------------------
_WS = re.compile(r"\s+")
_PLAIN_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_GROUPED_NUMBER = re.compile(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d*)?")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _clean(text: str | None) -> str:
    return _WS.sub(" ", text or "").strip()


def _text(el: Element | None) -> str | None:
    """The text of an element: its ``<value>`` child when it has one, otherwise its own text.

    Blank text, an empty ``<value/>`` and an element that only holds a ``<footnoteId>`` all read
    as ``None``.
    """
    if el is None:
        return None
    value = el.find("value")
    return _clean(value.text if value is not None else el.text) or None


def _number(text: str | None) -> float | None:
    """A plain decimal, optionally with thousands separators in the right places (``12,500.5``).

    Anything else (``1,00``, ``1e5``, ``NaN``, ``$5``) is ``None``: a number that cannot be read
    with certainty is treated as not disclosed rather than guessed.
    """
    if text is None:
        return None
    if _GROUPED_NUMBER.fullmatch(text):
        text = text.replace(",", "")
    elif not _PLAIN_NUMBER.fullmatch(text):
        return None
    value = float(text)
    return value if math.isfinite(value) else None


def _flag(text: str | None) -> bool | None:
    """``1`` / ``true`` -> True, ``0`` / ``false`` -> False (any case), anything else -> None."""
    key = (text or "").lower()
    if key in {"1", "true"}:
        return True
    if key in {"0", "false"}:
        return False
    return None


def _date(text: str | None) -> str | None:
    """``YYYY-MM-DD``, tolerating a trailing time-zone offset (``2005-03-31-05:00``)."""
    if not text or not _ISO_DATE.match(text):
        return None
    parsed = parse_date(text)
    return parsed.isoformat() if parsed else None


def _cik(text: str | None) -> str | None:
    digits = (text or "").strip()
    if not digits.isascii() or not digits.isdigit() or len(digits) > 10:
        return None
    return digits.zfill(10)


def _choice(text: str | None, allowed: tuple[str, ...]) -> str | None:
    value = (text or "").upper()
    return value if value in allowed else None


def _footnote_ids(*elements: Element | None) -> list[str]:
    ids: dict[str, None] = {}
    for el in elements:
        if el is None:
            continue
        for ref in el.iter("footnoteId"):
            ref_id = _clean(ref.get("id"))
            if ref_id:
                ids.setdefault(ref_id, None)
    return list(ids)


# Trading symbols are typed by the filer. Cases this cleaner was written for:
#   "acme" -> ACME      "NYSE: ACME" -> ACME      "(NASDAQ:ACME)" -> ACME      "ACME (NYSE)" -> ACME
#   "ACME, ACMEW" -> ACME (first class listed)    "BRK.B" / "BF-B" / "BRK/B" kept as typed
#   "", "NONE", "N/A", "NA", "N.A.", "--", "0", "Not Applicable", "ACME WS" -> None
# "NA" is treated as a placeholder as the contract asks, although a symbol spelled NA can exist;
# the cost is that such an issuer is tracked by CIK instead of by ticker.
_SYMBOL = re.compile(r"[A-Z0-9]{1,8}(?:[./-][A-Z0-9]{1,4})?")
_SYMBOL_PLACEHOLDERS = frozenset(
    {"NONE", "NA", "N/A", "N.A", "N-A", "NULL", "NIL", "TBD", "UNKNOWN", "PRIVATE", "UNLISTED"}
)
_TRAILING_PARENTHESES = re.compile(r"(?<=\S)\s*\([^()]*\)\s*$")


def clean_symbol(text: str | None) -> str | None:
    """The issuer's trading symbol in upper case, or ``None`` for a blank, a placeholder or
    anything that does not look like one symbol."""
    value = _TRAILING_PARENTHESES.sub("", _clean(text).upper())
    value = value.strip("\"'()[]{}<>*.,;: ")
    value = re.split(r"[,;]", value, maxsplit=1)[0].strip()
    if ":" in value:
        value = value.rsplit(":", 1)[1].strip()
    if value in _SYMBOL_PLACEHOLDERS or not _SYMBOL.fullmatch(value) or not value.strip("0./-"):
        return None
    return value


# --- parsing ----------------------------------------------------------------------------------------
def _unwrap(data: bytes | str) -> bytes | str:
    """Drop a byte-order mark and leading whitespace, and cut the ownership document out of
    EDGAR's complete-submission text file (``<XML> ... </XML>`` inside ``<TEXT>``) when present."""
    if isinstance(data, bytes):
        bom, root_open, wrap_open, wrap_close = b"\xef\xbb\xbf", b"<ownershipDocument", b"<XML>", b"</XML>"
    else:
        bom, root_open, wrap_open, wrap_close = "﻿", "<ownershipDocument", "<XML>", "</XML>"
    if data.startswith(bom):
        data = data[len(bom) :]
    data = data.lstrip()
    root_at = data.find(root_open)
    wrap_at = data.find(wrap_open, 0, max(root_at, 0))
    if root_at > 0 and wrap_at != -1:
        end = data.find(wrap_close, root_at)
        data = data[wrap_at + len(wrap_open) : end if end != -1 else len(data)].lstrip()
    return data


def _root(xml: bytes | str) -> Element:
    if isinstance(xml, (bytearray, memoryview)):
        xml = bytes(xml)
    if not isinstance(xml, (bytes, str)):
        raise Form4Error(f"expected the XML as bytes or str, got {type(xml).__name__}")
    if len(xml) > MAX_DOCUMENT_BYTES:
        raise Form4Error(f"document is larger than {MAX_DOCUMENT_BYTES} bytes")
    try:
        root = SafeET.fromstring(_unwrap(xml))
    except (ParseError, ValueError) as exc:  # defusedxml's refusals are ValueErrors
        raise Form4Error(f"not well-formed XML: {exc}") from exc
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.rsplit("}", 1)[1]  # tolerate a namespaced document
    if root.tag != "ownershipDocument":
        raise Form4Error(f"root element is <{root.tag}>, not <ownershipDocument>")
    return root


def _owner(el: Element) -> ReportingOwner:
    cik = _cik(_text(el.find("reportingOwnerId/rptOwnerCik")))
    if cik is None:
        raise Form4Error("a reporting owner has no usable CIK")
    relationship = el.find("reportingOwnerRelationship")

    def has(name: str) -> bool:
        return relationship is not None and _flag(_text(relationship.find(name))) is True

    def said(name: str) -> str | None:
        return _text(relationship.find(name)) if relationship is not None else None

    return ReportingOwner(
        cik=cik,
        name=_text(el.find("reportingOwnerId/rptOwnerName")) or "",
        is_director=has("isDirector"),
        is_officer=has("isOfficer"),
        is_ten_percent_owner=has("isTenPercentOwner"),
        is_other=has("isOther"),
        officer_title=said("officerTitle"),
        other_text=said("otherText"),
    )


def _row(el: Element, seq: int, table: str) -> Form4Row:
    tx_side = [child for child in el if child.tag not in _HOLDING_BLOCKS]
    return Form4Row(
        seq=seq,
        table=table,
        security_title=_text(el.find("securityTitle")) or "",
        tx_date=_date(_text(el.find("transactionDate"))),
        deemed_execution_date=_date(_text(el.find("deemedExecutionDate"))),
        form_type=_text(el.find("transactionCoding/transactionFormType")),
        code=(_text(el.find("transactionCoding/transactionCode")) or "").upper(),
        equity_swap=_flag(_text(el.find("transactionCoding/equitySwapInvolved"))) is True,
        timeliness=_choice(_text(el.find("transactionTimeliness")), ("E", "L")) or "",
        shares=_number(_text(el.find("transactionAmounts/transactionShares"))),
        price=_number(_text(el.find("transactionAmounts/transactionPricePerShare"))),
        acquired_disposed=_choice(
            _text(el.find("transactionAmounts/transactionAcquiredDisposedCode")), ("A", "D")
        ),
        shares_after=_number(_text(el.find("postTransactionAmounts/sharesOwnedFollowingTransaction"))),
        value_after=_number(_text(el.find("postTransactionAmounts/valueOwnedFollowingTransaction"))),
        ownership=_choice(_text(el.find("ownershipNature/directOrIndirectOwnership")), ("D", "I")),
        nature_of_ownership=_text(el.find("ownershipNature/natureOfOwnership")),
        footnote_ids=_footnote_ids(el),
        tx_footnote_ids=_footnote_ids(*tx_side),
        conversion_price=_number(_text(el.find("conversionOrExercisePrice"))),
        exercise_date=_date(_text(el.find("exerciseDate"))),
        expiration_date=_date(_text(el.find("expirationDate"))),
        underlying_title=_text(el.find("underlyingSecurity/underlyingSecurityTitle")),
        underlying_shares=_number(_text(el.find("underlyingSecurity/underlyingSecurityShares"))),
    )


def _holding(el: Element, table: str) -> Form4Holding:
    return Form4Holding(
        table=table,
        security_title=_text(el.find("securityTitle")) or "",
        shares=_number(_text(el.find("postTransactionAmounts/sharesOwnedFollowingTransaction"))),
        value=_number(_text(el.find("postTransactionAmounts/valueOwnedFollowingTransaction"))),
        ownership=_choice(_text(el.find("ownershipNature/directOrIndirectOwnership")), ("D", "I")),
        nature_of_ownership=_text(el.find("ownershipNature/natureOfOwnership")),
        footnote_ids=_footnote_ids(el),
    )


def parse_form4(xml: bytes | str) -> Form4Doc:
    """Parse one ownership document.

    Raises :class:`Form4Error` when the input is not XML, the root is not ``ownershipDocument``,
    the issuer CIK is missing, or there is no reporting owner with a CIK. Everything else is
    optional and reads as ``None`` / ``""`` / ``False`` when absent. The document type is reported
    as filed; rejecting Forms 3 and 5 is the caller's decision.
    """
    root = _root(xml)
    issuer_cik = _cik(_text(root.find("issuer/issuerCik")))
    if issuer_cik is None:
        raise Form4Error("no usable issuer CIK")
    owners = [_owner(el) for el in root.findall("reportingOwner")]
    if not owners:
        raise Form4Error("no reporting owner")

    rows: list[Form4Row] = []
    for path, table in (
        ("nonDerivativeTable/nonDerivativeTransaction", TABLE_NON_DERIVATIVE),
        ("derivativeTable/derivativeTransaction", TABLE_DERIVATIVE),
    ):
        for el in root.findall(path):
            rows.append(_row(el, len(rows) + 1, table))
    holdings = [
        _holding(el, TABLE_NON_DERIVATIVE) for el in root.findall("nonDerivativeTable/nonDerivativeHolding")
    ]
    holdings += [_holding(el, TABLE_DERIVATIVE) for el in root.findall("derivativeTable/derivativeHolding")]

    footnotes: dict[str, str] = {}
    for el in root.findall("footnotes/footnote"):
        note_id = _clean(el.get("id"))
        if note_id:
            footnotes[note_id] = _clean("".join(el.itertext()))
    remarks = root.find("remarks")
    return Form4Doc(
        schema_version=_text(root.find("schemaVersion")),
        document_type=(_text(root.find("documentType")) or "").upper(),
        period_of_report=_date(_text(root.find("periodOfReport"))),
        date_of_original_submission=_date(_text(root.find("dateOfOriginalSubmission"))),
        not_subject_to_section16=_flag(_text(root.find("notSubjectToSection16"))) is True,
        aff10b5_one=_flag(_text(root.find("aff10b5One"))),
        issuer_cik=issuer_cik,
        issuer_name=_text(root.find("issuer/issuerName")) or "",
        issuer_symbol=clean_symbol(_text(root.find("issuer/issuerTradingSymbol"))),
        owners=owners,
        rows=rows,
        holdings=holdings,
        footnotes=footnotes,
        remarks=_clean("".join(remarks.itertext())) if remarks is not None else "",
        signatures=[
            {"name": _text(el.find("signatureName")), "date": _date(_text(el.find("signatureDate")))}
            for el in root.findall("ownerSignature")
        ],
    )


def footnote_text(doc: Form4Doc, row: Form4Row) -> str:
    """The texts of every footnote the row refers to, one per line, in the row's own order.

    Footnote texts are whitespace-collapsed, so a newline never appears inside one and the rules
    can treat it as a hard boundary between footnotes. Unknown ids are skipped.
    """
    return "\n".join(doc.footnotes[i] for i in row.footnote_ids if doc.footnotes.get(i))


# --- who is the reporting owner ---------------------------------------------------------------------
ROLE_ORDER: tuple[str, ...] = (
    "ceo", "cfo", "chair", "president", "coo", "officer", "director", "ten_percent_owner", "other",
)  # fmt: skip

# Officer titles are free text. A title earns a chief class when it holds one of the phrases below
# and nothing in the title scopes the phrase to something smaller than the company or says the
# person does not (yet, or any longer) hold it. Cases this was written for:
#
#   ceo        Chief Executive Officer | President and CEO | Co-CEO | Interim CEO | C.E.O.
#              Principal Executive Officer | President (Principal Executive Officer)
#              Chief Executive Officer of the Company | CEO of the General Partner
#   cfo        EVP & CFO | Chief Financial Officer | VP Finance and CFO | Principal Financial Officer
#   chair      Executive Chairman | Chairman of the Board | Chair of the Board | Executive Chair
#   president  President | President and Director
#   coo        Chief Operating Officer | COO
#   officer    Vice Chairman | Vice President | Senior Vice President, Sales | General Counsel | ""
#              Chief Executive Officer (Retired)
#              Deputy CEO | Former CEO | Assistant to the President | Office of the CEO
#              Assistant to the President and CEO | Chief of Staff to the Chairman, President and CEO
#              Chairman Emeritus | CEO-Elect            (not the holder)
#              CEO, North America | President - Refining | President of Subsidiary | Division President
#              President and CEO, Acme Division       (scoped to a unit: the scope covers both titles)
#
# A bracket that only dates the office ("(effective December 1, 2026)", "(until 12/31/2026)", "(1)")
# and footnote marks ("*", "†") are dropped before the title is read; a bracket that names the office
# ("(Interim)", "(Principal Executive Officer)", "(Retired)") is read like the rest of the title.
#
# Known limits: "Group President" stays president (in some companies that is a unit head), and a
# title that names the registrant itself after "of" ("CEO of Acme Robotics Inc") reads as scoped,
# because the title alone does not say which company is the registrant. Unrecognised wording
# always falls back to plain "officer", never up to a chief class.
_CHIEF_PHRASES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ceo", re.compile(r"\b(?:CEO|CHIEF EXEC(?:UTIVE)?(?: OFFICER)?|PRINCIPAL EXECUTIVE OFFICER|PEO)\b")),
    (
        "cfo",
        re.compile(
            r"\b(?:CFO|CHIEF FIN(?:ANCIAL|ANCE)?(?: AND \w+)? OFFICER|"
            r"PRINCIPAL FINANCIAL(?: AND \w+)? OFFICER|PFO)\b"
        ),
    ),
    ("chair", re.compile(r"\b(?:CHAIRMAN|CHAIRWOMAN|CHAIRPERSON|CHAIR|COB)\b")),
    ("president", re.compile(r"\b(?:PRESIDENT|PRES)\b")),
    ("coo", re.compile(r"\b(?:COO|CHIEF OPERATING OFFICER|CHIEF OPERATIONS OFFICER)\b")),
)
# The word just before the phrase says somebody else holds the office, or scopes it to a unit.
_NOT_THE_HOLDER = frozenset(
    "VICE DEPUTY ASSISTANT ASST ASSOCIATE FORMER FORMERLY EX RETIRED PAST TO OF "
    "DIVISION DIVISIONAL SEGMENT SUBSIDIARY REGIONAL REGION AREA MARKET ZONE COUNTRY BRAND UNIT".split()
)
# Of those, the prepositions also reach the offices listed right after the first one ("to the
# Chairman, President and CEO"), while a modifier binds one word only ("Vice President and CFO" is a
# CFO). Listed means separated by nothing but these tokens.
_GOVERNING = frozenset({"TO", "OF"})
_COORDINATION = frozenset({"AND", ",", "THE"})
# The word just after the phrase says the office is not held now.
_NOT_NOW = frozenset("EMERITUS EMERITA ELECT DESIGNATE DESIGNEE".split())
# "of <these>" keeps the phrase at company level ("Chairman of the Board", "CEO of the General Partner").
_COMPANY_LEVEL = frozenset(
    "COMPANY BOARD REGISTRANT ISSUER CORPORATION CORP PARENT HOLDING GENERAL GP MANAGER ADVISER ADVISOR "
    "TRUST FUND PARTNERSHIP".split()
)
# Words that start another title, so a comma before them separates titles rather than adding a scope.
_TITLE_WORDS = frozenset(
    "CEO CFO COO CHIEF PRESIDENT PRES CHAIRMAN CHAIRWOMAN CHAIRPERSON CHAIR COB VICE EVP SVP VP EXECUTIVE "
    "EXEC SENIOR SR DIRECTOR SECRETARY TREASURER CONTROLLER COMPTROLLER FOUNDER COFOUNDER CO GENERAL "
    "PRINCIPAL PEO PFO PAO INTERIM ACTING MANAGING MEMBER TRUSTEE OFFICER CORPORATE ASSISTANT CAO CTO CIO "
    "CLO CMO CRO CSO CCO CHRO 10% TEN OWNER AND HEAD PARTNER PORTFOLIO COUNSEL NON LEAD INDEPENDENT".split()
)
_SEE_REMARKS = re.compile(r"\bSEE\b[^;,]{0,20}\bREMARKS?\b(?:\s+(?:BELOW|SECTION))?", re.I)
_DATING_NOTE = re.compile(
    r"\((?:[^()]*\d[^()]*|\s*(?:effective|until|through|thru|as of|since|from|starting|beginning|"
    r"commencing|appointed|elected)\b[^()]*)\)",
    re.I,
)
_MARKS = re.compile(r"[*\u2020\u2021#]+")
_ANY_TITLE_WORD = re.compile(
    r"\b(?:OFFICER|PRESIDENT|CHIEF|CHAIR\w*|CEO|CFO|COO|COUNSEL|SECRETARY|TREASURER|CONTROLLER|DIRECTOR|"
    r"[ES]?VP|FOUNDER|MANAGER|PARTNER)\b",
    re.I,
)
MAX_TITLE_FROM_REMARKS = 80
# Remarks that label the title, the way real filings do it (checked against two EDGAR documents in
# tests/fixtures/sec/real): "Officer title: Chief Executive Officer. This Form 4 has been compiled ..."
# and "Title: Senior Vice President of Quality and Enabling Functions". The label opens the remarks or
# follows a boundary (". ", ": ", "; ", " - "), so "Security title: Common Stock" is not one. The
# title runs to a semicolon, or to a period followed by a word that cannot continue a title:
#   "Title: Sr. Vice President, Sales. Exhibit 24 ..." -> Sr. Vice President, Sales
#   "Title: CEO. Exhibit 24 - Power of Attorney"     -> CEO
_TITLE_LABEL = re.compile(r"(?:^|[.;:)\]]\s*|\s[-–]\s*)(?:officer(?:'s)?\s+)?title\s*:\s*", re.I)
_TITLE_LABEL_STOP = re.compile(r";|\.(?:\s+(?P<word>[\w%]+)|\s*$)")


def _title_clauses(text: str) -> list[str]:
    """Upper-case clauses with punctuation reduced to `` , `` (a separator) and ``AND``; dating
    brackets and footnote marks are dropped first."""
    value = _MARKS.sub(" ", _DATING_NOTE.sub(" ", text)).upper()
    value = re.sub(r"(?<=[A-Z]{5})\.(?=\s|$)", " ; ", value)  # "... Officer. Exhibit 24" ends a clause
    value = value.replace(".", "")  # C.E.O. -> CEO, Sr. -> SR
    value = re.sub(r"[&+/]", " AND ", value)
    value = re.sub(r"(?<=[A-Z0-9])-(?=[A-Z0-9])", " ", value)  # Co-CEO, Vice-President
    value = re.sub(r"[,:()\[\]–—-]", " , ", value)
    return [clause for clause in (" ".join(part.split()) for part in value.split(";")) if clause]


def _after_phrase(tokens: list[str]) -> str:
    """What follows a chief phrase: ``ok``, ``anchored`` (company level, stated), ``scoped``
    (a unit of the company) or ``not_now``."""
    if not tokens:
        return "ok"
    if tokens[0] in {"OF", "FOR", "AT"}:
        qualifier = tokens[1 : tokens.index(",")] if "," in tokens else tokens[1:]
        return "anchored" if _COMPANY_LEVEL.intersection(qualifier) else "scoped"
    if tokens[0] == ",":
        rest = [t for t in tokens if t != ","]
        return "ok" if not rest or rest[0] in _TITLE_WORDS else "scoped"
    if tokens[0] in _NOT_NOW:
        return "not_now"
    return "ok" if tokens[0] in _TITLE_WORDS else "scoped"


def _clause_classes(clause: str) -> set[str]:
    phrases = sorted(
        (match.start(), match.end(), name)
        for name, pattern in _CHIEF_PHRASES
        for match in pattern.finditer(clause)
    )
    found: list[tuple[int, str, str]] = []
    governed_until = -1  # end of a phrase that a preposition gave to somebody else ("to the President")
    for start, end, name in phrases:
        if governed_until >= 0 and not set(clause[governed_until:start].split()) - _COORDINATION:
            governed_until = end  # "Assistant to the President and CEO": "to" reaches the CEO as well
            continue
        governed_until = -1
        before = clause[:start].split()
        while before and before[-1] == "THE":
            before.pop()
        if before and before[-1] in _NOT_THE_HOLDER:
            if before[-1] in _GOVERNING:
                governed_until = end
            continue
        found.append((start, name, _after_phrase(clause[end:].split())))
    scoped_at_the_end = bool(found) and found[-1][2] == "scoped"  # "President and CEO, Acme Division"
    return {
        name
        for _, name, verdict in found
        if verdict == "anchored" or (verdict == "ok" and not scoped_at_the_end)
    }


def _says_see_remarks(title: str | None) -> bool:
    return bool(title and _SEE_REMARKS.search(title))


def _labelled_title(remarks: str) -> str | None:
    """The title after a ``Title:`` / ``Officer title:`` label in the remarks, or None."""
    text = _clean(remarks)
    label = _TITLE_LABEL.search(text)
    if label is None:
        return None
    rest = text[label.end() :]
    end = len(rest)
    for stop in _TITLE_LABEL_STOP.finditer(rest):
        word = stop.group("word")
        if word is None or word.upper() not in _TITLE_WORDS:
            end = stop.start()
            break
    title = rest[:end].strip(" ,")
    if not title or len(title) > MAX_TITLE_FROM_REMARKS or not re.search(r"[A-Za-z]", title):
        return None
    return title


def _title_from_remarks(remarks: str) -> str | None:
    """What the remarks give as the title of an owner whose title field points at them: a labelled
    title, else the whole remarks when they are short and hold a title word, else None."""
    labelled = _labelled_title(remarks)
    if labelled is not None:
        return labelled
    text = _clean(remarks)
    if text and len(text) <= MAX_TITLE_FROM_REMARKS and _ANY_TITLE_WORD.search(text):
        return text
    return None


def _title_classes(title: str) -> set[str]:
    classes: set[str] = set()
    for clause in _title_clauses(title):
        classes |= _clause_classes(clause)
    return classes


def _other_text(owner: ReportingOwner) -> str:
    """The "other" relationship text when that box is ticked and the text does not just point at
    the remarks (remarks of joint filings often describe somebody else's offices)."""
    text = _clean(owner.other_text) if owner.is_other else ""
    return "" if _says_see_remarks(text) else text


def role_class(owner: ReportingOwner, remarks: str = "") -> str:
    """The owner's highest role, one of :data:`ROLE_ORDER`.

    An officer is classified from the officer title; a blank or unrecognised title is ``officer``.
    When the title says to see the remarks, a title labelled in the remarks is read on its own and
    otherwise all of the remarks are read. Without the officer box the title does not count: a chief
    office named in the "other" text counts ("Chairman of the Board" typed there by a director is
    ``chair``), else the relationship boxes decide: ``director``, then ``ten_percent_owner``, then
    ``other``.
    """
    if not owner.is_officer:
        chief = _title_classes(_other_text(owner)) - {"officer"}
        if chief:
            return next(name for name in ROLE_ORDER if name in chief)
        if owner.is_director:
            return "director"
        return "ten_percent_owner" if owner.is_ten_percent_owner else "other"
    title = owner.officer_title or ""
    if _says_see_remarks(title):
        title = _SEE_REMARKS.sub(" ", title) + " ; " + (_labelled_title(remarks) or remarks)
    classes = _title_classes(title)
    return next((name for name in ROLE_ORDER if name in classes), "officer")


def role_title(owner: ReportingOwner, remarks: str = "") -> str:
    """A title a person can read: the officer title of an officer when there is one, else
    ``Director``, ``Officer``, ``10% Owner`` for the ticked boxes followed by the "other" text (all
    joined by commas), else ``Insider``. An officer title without the officer box is not shown, as
    :func:`role_class` does not read it either.

    When the title only points at the remarks and ``remarks`` is given, the title the remarks give
    is returned instead: a labelled one (``Officer title: ...``), or short remarks that contain a
    title word. Long unlabelled or unrelated remarks leave the title as filed.
    """
    title = _clean(owner.officer_title) if owner.is_officer else ""
    if title:
        if _says_see_remarks(title):
            return _title_from_remarks(remarks) or title
        return title
    boxes = [
        label
        for ticked, label in (
            (owner.is_director, "Director"),
            (owner.is_officer, "Officer"),
            (owner.is_ten_percent_owner, "10% Owner"),
        )
        if ticked
    ]
    other = _other_text(owner) or ("" if boxes else _clean(owner.other_text))
    return ", ".join([*boxes, *([other] if other else [])]) or "Insider"


def best_role(doc: Form4Doc) -> tuple[str, ReportingOwner]:
    """The highest role among the reporting owners and the owner who holds it (first one on a tie)."""
    ranked = [(ROLE_ORDER.index(role_class(owner, doc.remarks)), i) for i, owner in enumerate(doc.owners)]
    rank, index = min(ranked)
    return ROLE_ORDER[rank], doc.owners[index]


# Entity names. EDGAR writes people as "LAST FIRST MIDDLE", so a surname that happens to be one of
# these words comes first and is not counted on its own ("BANK JANE Q", "HOLDING JANE Q", "CORP ALEX"),
# while "BANK OF EXAMPLE" is. Words are matched whole, so "TRUSTY JOHN" and "BANKS TYRA" are people.
#   entity: EXAMPLE CAPITAL PARTNERS LP | Example Ventures Fund II, L.P. | EXAMPLE HOLDINGS LLC
#           DOE FAMILY TRUST | EXAMPLE & CO | EXAMPLE AG | Example S.A. | EXAMPLE CORP /DE/
#           BOEING CO | US BANCORP \DE\ | Example S.p.A. | Example K.K. | Maersk A/S | Stichting X
#   person: DOE JANE Q | TRUSTY JOHN | BANKS TYRA | BANK JANE Q | DE SA JOAO | Lee Sa | Kim Ag
# A two-letter company suffix as the last word (AG, SA, NV, BV, SE) is also a name part in some
# languages, so in a name typed in mixed case it counts only when typed in capitals ("Example AG",
# not "Lee Sa"); in a name typed all in one case it always counts.
# Known limits: a person typed first-name-first whose surname is one of the words ("Jane Bank")
# reads as an entity, an all-capitals person name ending in one of the short suffixes ("ZHANG BV")
# reads as an entity, and an entity whose name holds none of the words ("EXAMPLE STANLEY") reads as
# a person.
_ENTITY_WORDS = frozenset(
    "LLC LLP LLLP LP INC INCORPORATED CORP CORPORATION LTD LIMITED PLC GMBH SARL TRUST FUND FUNDS PARTNERS "
    "PARTNERSHIP CAPITAL HOLDINGS HOLDING MANAGEMENT ADVISORS ADVISERS ASSOCIATES GROUP FOUNDATION "
    "INVESTMENTS INVESTMENT INVESTORS VENTURES BANK COMPANY ENTERPRISES ASSOCIATION UNIVERSITY".split()
)
_ENTITY_ANYWHERE = frozenset({"BANCORP", "BANCORPORATION", "BANCSHARES", "STICHTING"})  # never a surname
_ENTITY_LAST_WORDS = frozenset({"CO"})  # "BOEING CO"
_SHORT_SUFFIXES = frozenset({"AG", "SA", "NV", "BV", "SE"})  # also name parts: see the case rule above
_DOTTED_ENTITY = re.compile(
    r"\b(?:L\.L\.C|L\.L\.P|L\.P|S\.A\.R\.L|S\.P\.A|S\.A|N\.V|B\.V|A\.G|K\.K|P\.L\.C)(?![A-Z])"
    r"|(?<![A-Z])A/S(?![A-Z])",
    re.I,
)
_AND_CO = re.compile(r"&\s*CO\b", re.I)
_EDGAR_STATE_TAG = re.compile(r"\s*[/\\][A-Z]{1,4}[/\\]?\s*$", re.I)  # "EXAMPLE CORP /DE/", "US BANCORP \DE\"


def is_entity_name(name: str) -> bool:
    """True when the name reads as a fund, company, trust or partnership rather than a person."""
    cleaned = _clean(name)
    if _DOTTED_ENTITY.search(cleaned) or _AND_CO.search(cleaned):
        return True
    typed = re.sub(r"[^A-Za-z0-9 ]", " ", _EDGAR_STATE_TAG.sub("", cleaned).replace(".", "")).split()
    words = [word.upper() for word in typed]
    if len(words) < 2:
        return False
    if _ENTITY_ANYWHERE.intersection(words) or _ENTITY_WORDS.intersection(words[1:]):
        return True
    if words[-1] in _ENTITY_LAST_WORDS:
        return True
    one_case = cleaned in (cleaned.upper(), cleaned.lower())
    if words[-1] in _SHORT_SUFFIXES and (one_case or typed[-1].isupper()):
        return True
    return words[0] in _ENTITY_WORDS and words[1] in {"OF", "FOR"}
