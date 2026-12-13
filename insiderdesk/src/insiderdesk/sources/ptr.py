"""Shared shapes for congressional Periodic Transaction Reports (PTRs).

The House Clerk and the Senate eFD site publish the same legal form through very different
plumbing (PDFs listed in a yearly index vs. HTML pages behind a search form). Each source module
turns its plumbing into the records below; CONGRESS RADAR only ever sees these.

Nothing here applies business rules. A row keeps the raw strings it was read from next to the
normalised values, so every decision made later can be traced back to the document.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

# Normalised vocabularies ---------------------------------------------------------------------------
OWNER_SELF, OWNER_SPOUSE, OWNER_JOINT, OWNER_CHILD = "self", "spouse", "joint", "child"
OWNERS = (OWNER_SELF, OWNER_SPOUSE, OWNER_JOINT, OWNER_CHILD)

ASSET_STOCK, ASSET_OPTION, ASSET_OTHER = "stock", "option", "other"

TX_PURCHASE, TX_SALE_FULL, TX_SALE_PARTIAL, TX_EXCHANGE = "purchase", "sale_full", "sale_partial", "exchange"
TX_TYPES = (TX_PURCHASE, TX_SALE_FULL, TX_SALE_PARTIAL, TX_EXCHANGE)

PRECISION_MINUTE, PRECISION_DATE = "minute", "date"


@dataclass
class PtrRow:
    """One transaction line of a PTR."""

    row: str  # the line's own id inside the report (Senate '#' column, House running number)
    tx_date: str | None  # YYYY-MM-DD
    owner: str | None  # one of OWNERS, or None when the document does not say
    owner_raw: str
    ticker: str | None  # upper-case, as printed in the document; None when the document has none
    asset_name: str
    asset_type: str  # ASSET_STOCK | ASSET_OPTION | ASSET_OTHER
    asset_type_raw: str  # 'Stock', 'ST', 'Municipal Security', 'OP', ...
    tx_type: str | None  # one of TX_TYPES, or None when unrecognised
    tx_type_raw: str
    amount_min: float | None
    amount_max: float | None  # None with a known amount_min means an open-ended top bracket
    amount_raw: str
    notified_date: str | None = None  # House only: the date the member was notified of the trade
    comment: str | None = None
    details: dict[str, Any] = field(default_factory=dict)  # option terms, bond coupon, flags, ...


@dataclass
class ReportRef:
    """What a source's index or search says about a report, before the report itself is fetched."""

    source: str  # models.SRC_HOUSE | models.SRC_SENATE
    report_id: str  # House DocID / Senate report UUID: stable and unique within the source
    url: str  # the official document (PDF or report page)
    filer_name: str  # as displayed by the source
    filing_date: str | None  # YYYY-MM-DD, in US Eastern time
    first_name: str | None = None
    last_name: str | None = None
    state_district: str | None = None  # House: 'CA11'; Senate: None
    amendment: int = 0  # 0 = original report, N = Nth amendment
    original_report_date: str | None = None  # amendments: the date of the report being amended
    paper: bool = False  # a scanned document with no machine-readable rows
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class PtrReport:
    """A fetched and parsed report."""

    ref: ReportRef
    filer_name: str  # as printed on the report itself
    # ISO-8601 UTC. When only the date is known, the chambers differ: House reports write 00:00 U.S.
    # Eastern of that date (04:00Z or 05:00Z), Senate paper reports write midnight UTC.
    filed_at: str | None
    filed_precision: str  # PRECISION_MINUTE | PRECISION_DATE
    rows: list[PtrRow] = field(default_factory=list)
    paper: bool = False
    warnings: list[str] = field(default_factory=list)  # anything the parser was unsure about
    extra: dict[str, Any] = field(default_factory=dict)


class PtrSource(Protocol):
    """What CONGRESS RADAR needs from a source module."""

    source: str

    def enabled(self) -> tuple[bool, str]:
        """``(True, "")`` when the source may be polled, else ``(False, why)``."""

    async def discover(self, since: date) -> list[ReportRef]:
        """Every PTR filed on or after ``since`` (newest first). Must be cheap to call repeatedly."""

    async def fetch(self, ref: ReportRef) -> PtrReport:
        """Download and parse one report."""


# Amount ranges -------------------------------------------------------------------------------------
_MONEY = r"\$\s*([\d,]+(?:\.\d+)?)"
_RANGE = re.compile(rf"{_MONEY}\s*(?:-|–|—|to)\s*{_MONEY}", re.I)
_OVER = re.compile(rf"over\s+{_MONEY}", re.I)
_PLUS = re.compile(rf"{_MONEY}\s*\+")
_SINGLE = re.compile(rf"^{_MONEY}$")


def _number(text: str) -> float:
    return float(text.replace(",", ""))


def parse_amount(text: str | None) -> tuple[float | None, float | None]:
    """Turn a disclosed amount into ``(min, max)`` dollars.

    ``"$15,001 - $50,000"`` -> ``(15001, 50000)``; ``"Over $50,000,000"`` -> ``(50000001, None)``;
    ``"$50,000,001 +"`` -> ``(50000001, None)``; an exact ``"$1,234.56"`` -> ``(1234.56, 1234.56)``;
    anything unrecognised -> ``(None, None)``. PTRs disclose ranges, never exact trade sizes.
    """
    value = " ".join((text or "").split())
    if not value:
        return None, None
    m = _RANGE.search(value)
    if m:
        low, high = _number(m.group(1)), _number(m.group(2))
        return (low, high) if low <= high else (None, None)
    m = _OVER.search(value)
    if m:
        return _number(m.group(1)) + 1, None
    m = _PLUS.search(value)
    if m:
        return _number(m.group(1)), None
    m = _SINGLE.match(value)
    if m:
        exact = _number(m.group(1))
        return exact, exact
    return None, None


# Owners --------------------------------------------------------------------------------------------
_OWNER_ALIASES = {
    "self": OWNER_SELF,
    "filer": OWNER_SELF,
    "": None,
    "sp": OWNER_SPOUSE,
    "spouse": OWNER_SPOUSE,
    "jt": OWNER_JOINT,
    "joint": OWNER_JOINT,
    "dc": OWNER_CHILD,
    "child": OWNER_CHILD,
    "dependent child": OWNER_CHILD,
}


def normalize_owner(text: str | None, *, blank_means_self: bool = False) -> str | None:
    """Map a source's owner label to one of ``OWNERS``.

    The House form leaves the owner column blank for the member's own trades
    (``blank_means_self=True``); on the Senate form the owner is always spelled out.
    """
    key = " ".join((text or "").split()).lower()
    if key == "":
        return OWNER_SELF if blank_means_self else None
    return _OWNER_ALIASES.get(key)


# Tickers -------------------------------------------------------------------------------------------
_TICKER = re.compile(r"^[A-Z][A-Z0-9]{0,5}(?:[./-][A-Z0-9]{1,3})?$")


def clean_ticker(text: str | None) -> str | None:
    """Upper-case and validate a ticker as printed in a report; ``None`` for placeholders.

    Class separators are kept as printed (``BRK.B``, ``BRK/B``, ``BF-B``): mapping a printed
    symbol to an issuer is the reference data's job, not the parser's.
    """
    value = (text or "").strip().upper()
    if value in {"", "--", "-", "N/A", "NA", "NONE"}:
        return None
    return value if _TICKER.match(value) else None
