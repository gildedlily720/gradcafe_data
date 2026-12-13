"""The Form 4 code against real EDGAR documents.

Every file under ``tests/fixtures/sec/real`` holds a document EDGAR published, copied byte for byte
from a public GitHub repository that keeps it as test data (``MANIFEST.md`` there says which
repository, and at which commit where that could be resolved). None was fetched from sec.gov by this
project.

Every expected value in this module was read off the raw XML text of the file (and, for the
submission files, off the SGML header) by a person, with a throwaway regular-expression script that
does not import insiderdesk. The verdicts of the kill rules are what a careful reader of the document
expects, stated before the code was run. A case where the code disagrees with a document is marked
``xfail(strict=True)`` with the reason in one sentence; the expectation is not bent to fit the code.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from functools import cache
from typing import Any

import pytest
import yaml

from helpers import FIXTURES
from insiderdesk.config import Settings
from insiderdesk.form4_rules import Evaluation, Form4Context, evaluate
from insiderdesk.models import DIR_BUY, DIR_OTHER, DIR_SELL, KEPT, KILL_REASONS, KILLED
from insiderdesk.sources.edgar import EdgarError, Submission, parse_submission
from insiderdesk.sources.form4_xml import (
    TABLE_DERIVATIVE,
    TABLE_NON_DERIVATIVE,
    Form4Doc,
    Form4Holding,
    Form4Row,
    ReportingOwner,
    best_role,
    clean_symbol,
    is_entity_name,
    parse_form4,
    role_class,
    role_title,
)

REAL = FIXTURES / "sec" / "real"
MANIFEST = REAL / "MANIFEST.md"
EMAIL = re.compile(rb"[\w.+-]+@[\w-]+\.[\w.-]+")

ND, D = TABLE_NON_DERIVATIVE, TABLE_DERIVATIVE

# What the kill rules should do with a row: keep it, or kill it for one of these reasons.
GRANT = "f4_grant_award"
SALE = "f4_sale"
EXERCISE = "f4_option_exercise"  # codes M, X, C, O: exercises and conversions
GIFT = "f4_gift"
DERIVATIVE = "f4_derivative"
PLAN = "f4_plan_10b5_1"
NOT_OPEN_MARKET = "f4_not_open_market"
BELOW = "f4_below_threshold"
NO_TRANSACTIONS = "f4_no_transactions"

# The default threshold. Every verdict below holds for any threshold above 16,793.80 dollars, the
# total of the one filing here with valid purchases: no open-market purchase in these documents is
# large enough to be kept.
DEFAULT_MIN_USD = Settings.load(environ={}, use_files=False).form4_min_usd


# --- what a person read in each document ------------------------------------------------------------
@dataclass(frozen=True)
class Owner:
    """A reporting owner as filed, and how a person reads it.

    ``role`` is the class a person gives the owner after reading the title (and the remarks when the
    title points there), ``shown`` the title a person would print, ``entity`` whether the name is a
    fund, company or trust rather than a person.
    """

    cik: str
    name: str
    director: bool = False
    officer: bool = False
    ten_percent: bool = False
    other: bool = False
    title: str | None = None
    other_text: str | None = None
    role: str = ""
    shown: str = ""
    entity: bool = False


@dataclass(frozen=True)
class Row:
    """One transaction line: table, security title, date, code, shares, price, acquired (A) or
    disposed (D), shares owned afterwards, direct (D) or indirect (I), the footnote ids the line
    refers to, and what the kill rules should do with it.

    ``tx_notes`` is given when only some of those footnotes sit on the transaction side of the line
    (title, date, coding, amounts) and the others on the amount-owned or ownership-form columns.
    The last five belong to derivative lines: exercise or conversion price, underlying shares and
    title, date exercisable and expiration date. ``None`` where the document leaves the field empty
    or puts only a footnote reference in it.
    """

    table: str
    title: str
    date: str | None
    code: str
    shares: float | None
    price: float | None
    ad: str | None
    after: float | None
    own: str | None
    notes: tuple[str, ...]
    verdict: str
    tx_notes: tuple[str, ...] | None = None
    nature: str | None = None
    conv: float | None = None
    under: float | None = None
    under_title: str | None = None
    exercisable: str | None = None
    expires: str | None = None


# A holding line: table, security title, shares owned, direct or indirect, nature, footnote ids.
Holding = tuple[str, str, float, str, "str | None", tuple[str, ...]]


@dataclass(frozen=True)
class Doc:
    """One real ownership document. ``notes`` holds, word for word, the footnotes that decide what
    happens to a row (or that a reader would cite for it); ``footnotes`` is the count of all of them.
    ``best`` is the index of the owner ``best_role`` should name."""

    file: str
    doc_type: str
    schema: str
    period: str
    issuer_cik: str
    issuer_name: str
    symbol: str | None  # issuerTradingSymbol as filed
    clean: str | None  # what clean_symbol should make of it
    owners: tuple[Owner, ...]
    rows: tuple[Row, ...] = ()
    holdings: tuple[Holding, ...] = ()
    aff10b5_one: bool | None = None
    footnotes: int = 0
    notes: dict[str, str] = field(default_factory=dict)
    remarks: str = ""
    original: str | None = None
    not_subject_to_section16: bool = False
    best: int = 0
    accession: str | None = None  # when the file or its repository names it
    signatures: tuple[tuple[str, str], ...] = ()  # (signature name, signature date) as filed


# --- reading the files ------------------------------------------------------------------------------
def recorded_body(cassette: bytes, uri_end: str) -> bytes:
    """The response body a VCR cassette recorded for the request whose URI ends with ``uri_end``."""
    for item in yaml.safe_load(cassette)["interactions"]:
        if item["request"]["uri"].endswith(uri_end):
            body = item["response"]["body"]["string"]
            return body.encode("utf-8") if isinstance(body, str) else body
    raise AssertionError(f"the cassette recorded no request ending in {uri_end}")


@cache
def raw(file: str) -> bytes:
    """The document as EDGAR published it: gzip undone, a cassette's recorded text file taken out."""
    data = (REAL / file).read_bytes()
    if file.endswith(".gz"):
        return gzip.decompress(data)
    if file.endswith(".yaml"):
        return recorded_body(data, ".txt")
    return data


@cache
def parsed(file: str) -> Form4Doc:
    return parse_form4(raw(file))


# --- the documents ----------------------------------------------------------------------------------
# fmt: off
DOCS: tuple[Doc, ...] = (
    # A grant reported in both tables, price 0. The option line says 757,756 owned after a grant of
    # 757,576: as filed (the filer's figures), not a reading error.
    Doc(
        "edgartools/374WaterForm4.xml",
        doc_type="4", schema="X0508", period="2025-04-30",
        issuer_cik="0000933972", issuer_name="374Water Inc.", symbol="SCWO", clean="SCWO",
        aff10b5_one=False,
        owners=(
            Owner(
                "0002064133", "Melkote Rajesh Ramaswamy", officer=True, title="Chief Technology Officer",
                role="officer", shown="Chief Technology Officer",
            ),
        ),
        rows=(
            Row(ND, "Common Stock (restricted stock units)", "2025-04-30", "A", 757756, 0, "A", 757756, "D",
                ("F1",), GRANT),
            Row(D, "Stock options (right to buy)", "2025-04-30", "A", 757576, 0, "A", 757756, "D", ("F1",),
                DERIVATIVE, conv=0.33, under=757576, under_title="Common Stock", exercisable=None,
                expires="2035-04-29"),
        ),
        footnotes=1,
        notes={
            "F1": (
                "Vesting commencement date is March 31, 2025. 25% of the shares vest and become exercisable "
                "on the first annual anniversary of the vesting commencement date and the balance vest and "
                "become exercisable equally on the last day of every month thereafter over the following 36 "
                "months, subject to the Reporting Person's continuous service through each vesting date."
            ),
        },
        signatures=(("/s/ Rajesh Melkote", "2025-05-02"),),
    ),
    # Schema X0306 (2022, before the 10b5-1 box): an option exercise with its derivative line, the
    # sales that follow at weighted-average prices, and eight indirect holding lines. Not EDGAR's
    # bytes: no XML declaration, footnotes wrapped and indented as an editor leaves them; the figures
    # agree with each other (the five sales add up to the 200,000 shares exercised).
    Doc(
        "edgartools/form4.snow.xml",
        doc_type="4", schema="X0306", period="2022-12-13",
        issuer_cik="0001640147", issuer_name="Snowflake Inc.", symbol="SNOW", clean="SNOW",
        aff10b5_one=None,
        owners=(
            Owner(
                "0001402349", "Scarpelli Michael", officer=True, title="Chief Financial Officer",
                role="cfo", shown="Chief Financial Officer",
            ),
        ),
        rows=(
            Row(ND, "Class A Common Stock", "2022-12-13", "M", 200000, 8.88, "A", 301097, "D", ("F1",),
                EXERCISE, tx_notes=()),
            Row(ND, "Class A Common Stock", "2022-12-13", "S", 73170, 150.841, "D", 227927, "D", ("F2", "F3"),
                SALE),
            Row(ND, "Class A Common Stock", "2022-12-13", "S", 74907, 151.814, "D", 153020, "D", ("F2", "F4"),
                SALE),
            Row(ND, "Class A Common Stock", "2022-12-13", "S", 41986, 152.655, "D", 111034, "D", ("F2", "F5"),
                SALE),
            Row(ND, "Class A Common Stock", "2022-12-13", "S", 5496, 153.872, "D", 105538, "D", ("F2", "F6"),
                SALE),
            Row(ND, "Class A Common Stock", "2022-12-13", "S", 4441, 154.76, "D", 101097, "D", ("F2", "F7"),
                SALE),
            Row(D, "Stock Option (Right to Buy)", "2022-12-13", "M", 200000, 0, "A", 2219299, "D", ("F16",),
                DERIVATIVE, conv=8.88, under=200000, under_title="Class A Common Stock", exercisable=None,
                expires="2029-08-26"),
        ),
        holdings=(
            (ND, "Class A Common Stock", 577218, "I", "Trust", ("F8",)),
            (ND, "Class A Common Stock", 178947, "I", "Trust", ("F9",)),
            (ND, "Class A Common Stock", 9686, "I", "Trust", ("F10",)),
            (ND, "Class A Common Stock", 2755, "I", "Trust", ("F11",)),
            (ND, "Class A Common Stock", 9686, "I", "Trust", ("F12",)),
            (ND, "Class A Common Stock", 2755, "I", "Trust", ("F13",)),
            (ND, "Class A Common Stock", 9686, "I", "Trust", ("F14",)),
            (ND, "Class A Common Stock", 2755, "I", "Trust", ("F15",)),
        ),
        footnotes=16,
        notes={
            "F2": "The sales reported in this Form 4 were effected for financial and tax planning purposes.",
            "F4": (
                "The price reported in Column 4 is a weighted-average price. The shares were sold in "
                "multiple transactions ranging from $151.300 to $152.295, inclusive."
            ),
        },
        signatures=(("/s/ Travis Shrout, Attorney-in-Fact", "2022-12-14"),),
    ),
    # A director's gift, a holding line held by the director's spouse, and an automatic RSU grant (Table II).
    Doc(
        "rust-sec-fetcher/AAPL_form4_levinson.xml.gz",
        doc_type="4", schema="X0508", period="2026-02-24",
        issuer_cik="0000320193", issuer_name="Apple Inc.", symbol="AAPL", clean="AAPL",
        aff10b5_one=False,
        owners=(Owner("0001214128", "LEVINSON ARTHUR D", director=True, role="director", shown="Director"),),
        rows=(
            Row(ND, "Common Stock", "2026-02-26", "G", 1113, 0, "D", 4069576, "D", (), GIFT),
            Row(D, "Restricted Stock Unit", "2026-02-24", "A", 1011, 0, "A", 1011, "D", ("F1", "F2", "F3"),
                DERIVATIVE, conv=None, under=1011, under_title="Common Stock", exercisable="2027-02-01",
                expires="2027-02-01"),
        ),
        holdings=((ND, "Common Stock", 56000, "I", "By Spouse", ()),),
        footnotes=3,
        notes={
            "F1": (
                "Automatic grant pursuant to the Apple Inc. Non-Employee Director Stock Plan, as Amended and "
                "Restated."
            ),
        },
        accession="0001214128-26-000004",
        signatures=(("/s/ Sam Whittington, Attorney-in-Fact for Arthur D. Levinson", "2026-02-26"),),
    ),
    # A single sale at a weighted-average price; complete submission text file with an EX-24.
    Doc(
        "edgartools/0001127602-25-001055.txt",
        doc_type="4", schema="X0508", period="2025-01-10",
        issuer_cik="0000001750", issuer_name="AAR CORP", symbol="AIR", clean="AIR",
        aff10b5_one=False,
        owners=(
            Owner(
                "0001806647", "Garascia Jessica A.", officer=True, title="Senior VP, GC, CAO & Secretary",
                role="officer", shown="Senior VP, GC, CAO & Secretary",
            ),
        ),
        rows=(Row(ND, "Common Stock", "2025-01-10", "S", 1500, 66.903, "D", 37565, "D", ("F1",), SALE),),
        footnotes=1,
        notes={
            "F1": (
                "The price reported in Column 4 is a weighted average price. These shares were sold in "
                "multiple transactions at prices ranging from $66.8350 to $66.9800 inclusive. The reporting "
                "person undertakes to provide AAR CORP. any security holder of AAR CORP. or the staff of the "
                "Securities Exchange Commission upon request, full information regarding the number of "
                "shares sold at each separate price within the range set forth in this footnote."
            ),
        },
        accession="0001127602-25-001055",
        signatures=(("/s/ Katherine Kwiat, power of attorney", "2025-01-10"),),
    ),
    # EDGAR's dissemination format (<SUBMISSION>, no <SEC-HEADER>; the lines after the first end in a
    # bare carriage return, which may come from the repository that kept it rather than from EDGAR):
    # a grant in both tables, flags written true/false, amounts with two decimals, the title in the
    # remarks.
    Doc(
        "edgartools/0001562180-25-000280.nc",
        doc_type="4", schema="X0508", period="2025-01-06",
        issuer_cik="0001860782", issuer_name="2seventy bio, Inc.", symbol="TSVT", clean="TSVT",
        aff10b5_one=False,
        owners=(
            Owner(
                "0002009134", "Snow Jessica", officer=True, title="See Remarks",
                role="officer", shown="Senior Vice President of Quality and Enabling Functions",
            ),
        ),
        rows=(
            Row(ND, "Common Stock", "2025-01-06", "A", 106150, 0, "A", 253329, "D", ("F1",), GRANT),
            Row(D, "Stock Option (Right to buy)", "2025-01-06", "A", 70750, 0, "A", 70750, "D", ("F2",),
                DERIVATIVE, conv=2.64, under=70750, under_title="Common Stock", exercisable=None,
                expires="2035-01-06"),
        ),
        footnotes=2,
        notes={
            "F1": (
                "This restricted stock unit award vests ratably over a four-year period in annual "
                "installments with the first installment vesting on January 2, 2026, subject to the "
                "Reporting Person's continued service through the applicable vesting date."
            ),
        },
        remarks="Title: Senior Vice President of Quality and Enabling Functions",
        accession="0001562180-25-000280",
        signatures=(("/s/ Iya Kessler, Attorney-in-Fact", "2025-01-08"),),
    ),
    # Recorded by another project's test suite: schema X0306 (2022), seven sales under a Rule 10b5-1
    # plan that only a footnote states (the form had no box for it yet).
    Doc(
        "edgartools/test_problem2_full_footnote_fallback_on_real_pre_checkbox_filing.yaml",
        doc_type="4", schema="X0306", period="2022-05-04",
        issuer_cik="0000320193", issuer_name="Apple Inc.", symbol="AAPL", clean="AAPL",
        aff10b5_one=None,
        owners=(
            Owner(
                "0001462356", "Adams Katherine L.", officer=True, title="SVP, GC and Secretary",
                role="officer", shown="SVP, GC and Secretary",
            ),
        ),
        rows=(
            Row(ND, "Common Stock", "2022-05-04", "S", 9136, 159.94, "D", 468198, "D", ("F1", "F2"), SALE),
            Row(ND, "Common Stock", "2022-05-04", "S", 5316, 160.82, "D", 462882, "D", ("F1", "F3"), SALE),
            Row(ND, "Common Stock", "2022-05-04", "S", 4006, 161.93, "D", 458876, "D", ("F1", "F4"), SALE),
            Row(ND, "Common Stock", "2022-05-04", "S", 900, 162.77, "D", 457976, "D", ("F1", "F5"), SALE),
            Row(ND, "Common Stock", "2022-05-04", "S", 1550, 163.94, "D", 456426, "D", ("F1", "F6"), SALE),
            Row(ND, "Common Stock", "2022-05-04", "S", 1800, 165.06, "D", 454626, "D", ("F1", "F7"), SALE),
            Row(ND, "Common Stock", "2022-05-04", "S", 2292, 165.95, "D", 452334, "D", ("F1", "F8"), SALE),
        ),
        footnotes=8,
        notes={
            "F1": (
                "This transaction was made pursuant to a Rule 10b5-1 trading plan adopted by the reporting "
                "person on August 16, 2021."
            ),
            "F2": (
                "This transaction was executed in multiple trades at prices ranging from $159.42 to $160.41; "
                "the price reported above reflects the weighted average sale price. The reporting person "
                "hereby undertakes to provide full information regarding the number of shares and prices at "
                "which the transactions were effected upon request to the SEC staff, Apple, or a security "
                "holder of Apple."
            ),
        },
        accession="0000320193-22-000061",
        signatures=(("/s/ Sam Whittington, Attorney-in-Fact for Katherine L. Adams", "2022-05-06"),),
    ),
    # Restricted stock units vest (M) into common stock. The price of the common-stock line and the
    # conversion price of the unit line hold only a footnote reference instead of a value.
    Doc(
        "form4lens/0000882184-26-000174.txt",
        doc_type="4", schema="X0609", period="2026-11-20",
        issuer_cik="0000882184", issuer_name="HORTON D R INC /DE/", symbol="DHI", clean="DHI",
        aff10b5_one=False,
        owners=(Owner("0001197191", "ANDERSON BRADLEY S", director=True, role="director", shown="Director"),),
        rows=(
            Row(ND, "Common Stock", "2026-11-20", "M", 289, None, "A", 37376, "D", ("F1",), EXERCISE),
            Row(D, "Restricted Stock Unit", "2026-11-20", "M", 289, 0, "D", 867, "D", ("F1", "F2"),
                DERIVATIVE, conv=None, under=289, under_title="Common Stock", exercisable=None, expires=None),
        ),
        footnotes=2,
        notes={"F1": "Each restricted stock unit converts into one share of DHI common stock."},
        accession="0000882184-26-000174",
        signatures=(("/s/ Thomas B. Montano, Attorney-in-Fact", "2026-11-24"),),
    ),
    # An amendment (4/A) with the date of the original filing: a director's deferred-stock grant,
    # reported in Table II only.
    Doc(
        "form4lens/0001128928-26-000125.txt",
        doc_type="4/A", schema="X0609", period="2026-11-18",
        issuer_cik="0001128928", issuer_name="FLOWERS FOODS INC", symbol="FLO", clean="FLO",
        aff10b5_one=False,
        owners=(Owner("0001826410", "Plunk Ken Allen", director=True, role="director", shown="Director"),),
        rows=(
            Row(D, "Deferred Stock", "2026-11-18", "A", 18890, 0, "A", 18890, "D", ("F1", "F2", "F3"),
                DERIVATIVE, conv=0, under=18890, under_title="Common Stock", exercisable="2027-05-27",
                expires=None),
        ),
        footnotes=3,
        notes={
            "F2": (
                "In accordance with the terms of the Deferred Shares Agreement for Directors, the deferred "
                "shares awarded do not have a conversion or exercise price."
            ),
            "F3": "No expiration date.",
        },
        remarks=(
            "This amendment is being filed solely to add the confirming statement. Exhibit List: Exhibit 24 "
            "- Confirming Statement - Plunk"
        ),
        original="2026-11-20",
        accession="0001128928-26-000125",
        signatures=(("/s/ Stephanie B. Tillman, Agent", "2026-11-24"),),
    ),
    # A director and 10% owner buys on three days at weighted-average prices with the Rule 10b5-1 box
    # ticked: plan purchases, killed whatever their size (149,627.60 dollars in all). The price
    # footnote is attached to the amount-owned column, and a holding line sits next to the purchases.
    Doc(
        "form4lens/0001183010-26-000071.txt",
        doc_type="4", schema="X0609", period="2026-11-20",
        issuer_cik="0000058361", issuer_name="LEE ENTERPRISES, Inc", symbol="LEE", clean="LEE",
        aff10b5_one=True,
        owners=(
            Owner(
                "0002111899", "Hoffmann David Henry", director=True, ten_percent=True,
                role="director", shown="Director, 10% Owner",
            ),
        ),
        rows=(
            Row(ND, "Common Stock", "2026-11-20", "P", 6067, 6.61, "A", 11589028, "D", ("F1",), PLAN,
                tx_notes=()),
            Row(ND, "Common Stock", "2026-11-23", "P", 8741, 6.2, "A", 11597769, "D", ("F1",), PLAN,
                tx_notes=()),
            Row(ND, "Common Stock", "2026-11-24", "P", 8741, 6.33, "A", 11606510, "D", ("F1",), PLAN,
                tx_notes=()),
        ),
        holdings=((ND, "Common Stock", 618900, "I", "By Trust", ()),),
        footnotes=1,
        notes={
            "F1": (
                "This transaction was executed in multiple trades and the price reported reflects the "
                "weighted average purchase price. The reporting person hereby undertakes to provide, upon "
                "request, to the SEC staff, the issuer, or security holder of the issuer, full information "
                "regarding the number of shares and prices at which the transaction as effected."
            ),
        },
        accession="0001183010-26-000071",
        # A second signature, for a trust that is not a reporting owner of this filing.
        signatures=(
            ("/s/Timothy B. Gulbranson, Limited POA, Attorney-in-Fact", "2026-11-24"),
            (
                "/s/ Patricia Garinger-Strickland, Limited POA, Attorney-in-Fact for The Jerrilyn M. Hoffmann "
                "Revocable Trust dated May 30, 2001",
                "2026-11-24",
            ),
        ),
    ),
    # A fund manager (a company) files an "exit" Form 4 with no transaction at all: the box "no longer
    # subject to Section 16" is ticked and the remarks explain it.
    Doc(
        "form4lens/0001193125-26-475944.txt",
        doc_type="4", schema="X0609", period="2026-11-20",
        issuer_cik="0001739410", issuer_name="Avenzo Therapeutics, Inc.", symbol="AVZO", clean="AVZO",
        aff10b5_one=False,
        not_subject_to_section16=True,
        owners=(
            Owner(
                "0000315066", "FMR LLC", ten_percent=True, other=True, other_text="See Remark 1",
                role="ten_percent_owner", shown="10% Owner", entity=True,
            ),
        ),
        footnotes=0,
        remarks=(
            "Remark 1: Abigail P. Johnson is a Director, the Chairman and the Chief Executive Officer of FMR "
            "LLC. Members of the Johnson family, including Abigail P. Johnson, are the predominant "
            "owners,directly or through trusts, of Series B voting common shares of FMR LLC, representing "
            "49% of the voting power of FMR LLC. The Johnson family group and all other Series B "
            "shareholders haveentered into a shareholders' voting agreement under which all Series B voting "
            "common shares will be voted in accordance with the majority vote of Series B voting common "
            "shares. Accordingly,through their ownership of voting common shares and the execution of the "
            "shareholders' voting agreement, members of the Johnson family may be deemed, under the "
            "Investment Company Act of 1940,to form a controlling group with respect to FMR LLC. The address "
            "of Abigail P. Johnson is c/o FMR LLC, 245 Summer Street, Boston, MA 02110. Remark 2: This "
            '"exit" Form 4 is voluntarily filed solely to report that, effective as of November 20, 2026, '
            "the Reporting Person is no longer subject to Section 16."
        ),
        accession="0001193125-26-475944",
        signatures=(
            (
                "/s/ Stephanie J. Brown, Duly authorized under Powers of Attorney, by and on behalf of FMR LLC "
                "and its direct and indirect subsidiaries, and Abigail P. Johnson",
                "2026-11-24",
            ),
        ),
    ),
    # Five fund entities, all 10% owners, report one purchase, held indirectly, of shares of a trust
    # that has no trading symbol (filed as "NONE", "[NONE]" in the EX-99.1; the header's file number
    # 000-56723 is of the 12(g) kind, not an exchange listing): 585,480.0937 shares at 25.62 dollars,
    # 15,000,000.00 dollars to the cent. Four-decimal fractions of a share at a set price adding up to
    # a round sum are a subscription, not a trade on a market, so a reader expects the purchase to be
    # killed as not open-market. No footnote says so; the missing trading symbol is what kills it.
    Doc(
        "form4lens/0001193125-26-476417.txt",
        doc_type="4", schema="X0609", period="2026-11-20",
        issuer_cik="0002052153", issuer_name="Apollo Origination II (UL) Capital Trust",
        symbol="NONE", clean=None,
        aff10b5_one=False,
        owners=(
            Owner("0002011937", "Apollo Principal Holdings B GP, LLC", ten_percent=True,
                  role="ten_percent_owner", shown="10% Owner", entity=True),
            Owner("0002021690", "APH Holdings (DC), L.P.", ten_percent=True,
                  role="ten_percent_owner", shown="10% Owner", entity=True),
            Owner("0002063785", "Apollo Origination Partnership II (Unlevered AIV), L.P.", ten_percent=True,
                  role="ten_percent_owner", shown="10% Owner", entity=True),
            Owner("0002064631", "Apollo Origination Advisors II, L.P.", ten_percent=True,
                  role="ten_percent_owner", shown="10% Owner", entity=True),
            Owner("0002063728", "Apollo Origination Advisors II GP, LLC", ten_percent=True,
                  role="ten_percent_owner", shown="10% Owner", entity=True),
        ),
        rows=(
            Row(ND, "Common shares of beneficial interest", "2026-11-20", "P", 585480.0937, 25.62, "A",
                28654591.473, "I", ("F1", "F2"), NOT_OPEN_MARKET, tx_notes=(), nature="See Footnotes"),
        ),
        footnotes=2,
        notes={
            "F1": (
                "These securities are held directly by Apollo Direct Lending Fund II (Unlevered AIV), L.P. "
                "(formerly known as Apollo Origination Partnership II (Unlevered AIV), L.P.). Apollo Direct "
                "Lending Advisors II, L.P. (formerly known as Apollo Origination Advisors II, L.P.) is the "
                "general partner of Apollo Direct Lending Fund II (Unlevered AIV), L.P. Apollo Origination "
                "Advisors II GP, LLC is the general partner of Apollo Direct Lending Advisors II, L.P. The "
                "sole member of Apollo Origination Advisors II GP, LLC is APH Holdings (DC), L.P. Apollo "
                "Principal Holdings B GP, LLC is the general partner of APH Holdings (DC), L.P. Apollo "
                "Principal Holdings B GP, LLC is managed by a board of managers consisting of Marc Rowan, "
                "Scott Kleinman and James Zelter."
            ),
            "F2": (
                "(continued from footnote 1) Each of Apollo Direct Lending Advisors II, L.P., Apollo "
                "Origination Advisors II GP, LLC, APH Holdings (DC), L.P., Apollo Principal Holdings B GP, "
                "LLC and Messrs. Rowan, Kleinman and Zelter disclaims beneficial ownership of these "
                "securities, except to the extent of their pecuniary interest therein, if any, and the "
                "filing of this report shall not be construed as an admission that any such person or entity "
                "is the beneficial owner of any such securities for purposes of Section 13(d) or 13(g) of "
                "the Securities Exchange Act of 1934, as amended, or for any other purpose."
            ),
        },
        remarks="Exhibit List: Exhibit 99.1 Signatures",
        accession="0001193125-26-476417",
        signatures=(("/s/ See signatures attached as Exhibit 99.1", "2026-11-24"),),
    ),
    # The chief executive's units vest (M, price left to a footnote) and shares are sold to cover the
    # tax, under a 10b5-1 plan (coded S, not F); an indirect holding line through a family trust.
    Doc(
        "form4lens/0001213900-26-110428.txt",
        doc_type="4", schema="X0609", period="2026-10-15",
        issuer_cik="0002051380", issuer_name="GrabAGun Digital Holdings Inc.", symbol="PEW", clean="PEW",
        aff10b5_one=True,
        owners=(
            Owner(
                "0002060619", "Nemati Marc A.", director=True, officer=True, title="President and CEO",
                role="ceo", shown="President and CEO",
            ),
        ),
        rows=(
            Row(ND, "Common Stock", "2026-10-15", "M", 16667, None, "A", 2565151, "D", ("F1",), EXERCISE),
            Row(ND, "Common Stock", "2026-10-16", "S", 4108, 1.8502, "D", 2561043, "D", ("F2", "F3"), SALE),
            Row(D, "Restricted Stock Units", "2026-10-15", "M", 16667, 0, "D", 116667, "D", ("F1", "F4"),
                DERIVATIVE, conv=None, under=16667, under_title="Common Stock", exercisable=None,
                expires=None),
        ),
        holdings=((ND, "Common Stock", 120000, "I", "By Nemati Family Trust U/A DTD 01/22/2024", ()),),
        footnotes=4,
        notes={
            "F2": (
                "Represents the number of shares sold by the Reporting Person to cover tax withholding "
                "obligations in connection with the issuance of shares related to the restricted stock units "
                'that vested on October 15, 2026. The "sell to cover" transactions were effected pursuant to '
                "a Rule 10b5-1 trading plan and do not represent discretionary trades by the Reporting "
                "Person."
            ),
        },
        accession="0001213900-26-110428",
        signatures=(("/s/ Jonathan Wolens, as attorney-in-fact", "2026-10-16"),),
    ),
    # The chief executive buys American depositary shares through a company of their own on two days, with the
    # Rule 10b5-1 box ticked: plan purchases.
    Doc(
        "form4lens/0001493152-26-046736.txt",
        doc_type="4", schema="X0609", period="2026-10-09",
        issuer_cik="0001729173", issuer_name="Uxin Ltd", symbol="UXIN", clean="UXIN",
        aff10b5_one=True,
        owners=(
            Owner(
                "0001764279", "Dai Kun", director=True, officer=True, title="Chief Executive Officer",
                role="ceo", shown="Chief Executive Officer",
            ),
        ),
        rows=(
            Row(ND, "American depositary shares", "2026-10-09", "P", 9027, 1.1278, "A", 72629, "I", ("F1",),
                PLAN, nature="By Xin Gao Group Limited"),
            Row(ND, "American depositary shares", "2026-10-12", "P", 9800, 1.1495, "A", 82429, "I", ("F1",),
                PLAN, nature="By Xin Gao Group Limited"),
        ),
        footnotes=1,
        notes={"F1": "Each American depositary shares represents 300 Class A ordinary shares of the issuer."},
        accession="0001493152-26-046736",
        signatures=(("/s/ Dai Kun", "2026-10-13"),),
    ),
    # Two option exercises with their Table II lines, then a sale of the shares, all under a 10b5-1
    # plan (box ticked, and footnotes saying so).
    Doc(
        "form4lens/0001520262-26-000135.txt",
        doc_type="4", schema="X0609", period="2026-11-24",
        issuer_cik="0001520262", issuer_name="Alkermes plc.", symbol="ALKS", clean="ALKS",
        aff10b5_one=True,
        owners=(
            Owner(
                "0002010945", "Parisi Samuel Joseph", officer=True, title="VP, Finance & PAO",
                role="officer", shown="VP, Finance & PAO",
            ),
        ),
        rows=(
            Row(ND, "Ordinary Shares", "2026-11-24", "M", 3394, 20.03, "A", 11111, "D", ("F1",), EXERCISE),
            Row(ND, "Ordinary Shares", "2026-11-24", "M", 12826, 19.34, "A", 23937, "D", ("F1",), EXERCISE),
            Row(ND, "Ordinary Shares", "2026-11-24", "S", 16220, 50.02, "D", 7717, "D", ("F2", "F3"), SALE),
            Row(D, "Employee Stock Option (Right to Buy)", "2026-11-24", "M", 3394, 0, "D", 0, "D",
                ("F1", "F4"), DERIVATIVE, conv=20.03, under=3394, under_title="Ordinary Shares",
                exercisable=None, expires="2030-02-20"),
            Row(D, "Employee Stock Option (Right to Buy)", "2026-11-24", "M", 12826, 0, "D", 0, "D",
                ("F1", "F4"), DERIVATIVE, conv=19.34, under=12826, under_title="Ordinary Shares",
                exercisable=None, expires="2031-02-22"),
        ),
        footnotes=4,
        notes={
            "F1": (
                "This option exercise was effected pursuant to a Rule 10b5-1 trading plan adopted by the "
                "reporting person on 6/8/2026."
            ),
            "F2": (
                "This sale was effected pursuant to a Rule 10b5-1 trading plan adopted by the reporting "
                "person on 6/8/2026."
            ),
        },
        accession="0001520262-26-000135",
        signatures=(("/s/ Shantale Greenson, attorney-in-fact for Samuel Joseph Parisi", "2026-11-24"),),
    ),
    # A fund, its manager and the couple behind them (two companies, two people), all 10% owners,
    # report four small open-market purchases (16,793.80 dollars in all), held indirectly. The
    # security title is the ticker; the remarks, not footnotes, explain the holdings.
    Doc(
        "form4lens/0001536588-26-000050.txt",
        doc_type="4", schema="X0609", period="2026-11-20",
        issuer_cik="0000885307", issuer_name="JEWETT CAMERON TRADING CO LTD", symbol="JCTC", clean="JCTC",
        aff10b5_one=False,
        owners=(
            Owner("0001536588", "AJB Investment Fund II, LP", ten_percent=True,
                  role="ten_percent_owner", shown="10% Owner", entity=True),
            Owner("0002141914", "AJB Capital, LLC", ten_percent=True,
                  role="ten_percent_owner", shown="10% Owner", entity=True),
            Owner("0002141916", "Bradley Adam James", ten_percent=True,
                  role="ten_percent_owner", shown="10% Owner"),
            Owner("0002141919", "Bradley Melinda Hodges", ten_percent=True,
                  role="ten_percent_owner", shown="10% Owner"),
        ),
        rows=(
            Row(ND, "JCTC", "2026-11-20", "P", 500, 2.85, "A", 577321, "I", (), BELOW, nature="see footnote"),
            Row(ND, "JCTC", "2026-11-23", "P", 507, 2.6998, "A", 577828, "I", (), BELOW,
                nature="see footnote"),
            Row(ND, "JCTC", "2026-11-24", "P", 2000, 2.8, "A", 579828, "I", (), BELOW, nature="see footnote"),
            Row(ND, "JCTC", "2026-11-24", "P", 3000, 2.8, "A", 582828, "I", (), BELOW, nature="see footnote"),
        ),
        footnotes=0,
        remarks=(
            "(1) The transactions reported herein reflect open market purchases. The Reporting Persons "
            "undertake to provide full pricing information upon request. (2) Following the reported "
            "transactions, the aggregate beneficial ownership of the Reporting Persons consists of 582,828 "
            "shares, including: (a) 417,566 shares held by AIB Investment Fund II, LP; (b) 74,791 shares "
            "held individual retirement accounts for Adam J. Bradley; (c) 77,886 shares held in the "
            "individual retirement account for Melinda Bradley; (d) 12,585 shares held in accounts owned by "
            "the adult children of Adam J. Bradley and Melinda Bradley, over which Adam J. Bradley exercises "
            "investment discretion. (3) Adam J. Bradley may be deemed to beneficially own all 582,828 shares "
            "reported herein by virtue of his direct ownership, his control of AJB Capital, and his "
            "investment (4) Melinda Bradley may be deemed to beneficially own 495,452 shares, consisting of "
            "(i)417,566 shares held by AJB Investment Fund Il, LP, over which she shares voting and "
            "dispositive power as a managing member of AJB Capital, the fund's investment manager, and "
            "(ii)77,886 shares held in her individual retirement accounts. Melinda Bradley does not exercise "
            "investment discretion over the 12,585 shares held in accounts owned by the adult children and "
            "therefore is not deemed to beneficially own such securities. (5) Each Reporting Person "
            "disclaims beneficial ownership of all securities reported herein except to the extent of such "
            "person's pecuniary interest therein."
        ),
        accession="0001536588-26-000050",
        signatures=(
            ("/s/Adam Bradley, Manager of AJB Investment Fund II", "2026-11-24"),
            ("/s/Adam Bradley, Manager of AJB Capital", "2026-11-24"),
            ("/s/Adam Bradley", "2026-11-24"),
            ("/s/Melinda Bradley", "2026-11-24"),
        ),
    ),
    # A director's sales under a 10b5-1 plan (box ticked and a footnote), two at weighted averages.
    Doc(
        "form4lens/0001610717-26-000466.txt",
        doc_type="4", schema="X0609", period="2026-11-20",
        issuer_cik="0001770787", issuer_name="10x Genomics, Inc.", symbol="TXG", clean="TXG",
        aff10b5_one=True,
        owners=(Owner("0002030916", "Teichmann Sarah A.", director=True, role="director", shown="Director"),),
        rows=(
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 4000, 55.77, "D", 24058, "D", ("F1",), SALE),
            Row(ND, "Class A Common Stock", "2026-11-23", "S", 1260, 56.3575, "D", 22798, "D", ("F1", "F2"),
                SALE),
            Row(ND, "Class A Common Stock", "2026-11-23", "S", 660, 57.4606, "D", 22138, "D", ("F1", "F3"),
                SALE),
            Row(ND, "Class A Common Stock", "2026-11-23", "S", 80, 58.17, "D", 22058, "D", ("F1",), SALE),
        ),
        footnotes=3,
        notes={
            "F1": (
                "The sale was effected pursuant to the Reporting Person's Rule 10b5-1 trading plan, adopted "
                "on August 21, 2026."
            ),
            "F2": (
                "This transaction was executed in multiple trades at prices ranging from $55.890 to $56.875, "
                "inclusive. The price reported above reflects the weighted average sale price. The Reporting "
                "Person undertakes to provide upon request by the staff of the Securities and Exchange "
                "Commission, the Issuer, or a security holder of the Issuer, full information regarding the "
                "number of shares sold at each separate sale price."
            ),
        },
        accession="0001610717-26-000466",
        signatures=(("/s/ Randy Wu, as Attorney-in-Fact for Sarah A. Teichmann", "2026-11-24"),),
    ),
    # The chief executive, title in the remarks: units vest (M) into Class B stock, Class B is
    # converted (C) into Class A, which is sold to cover the tax under a 10b5-1 plan or given to
    # charity (G). Twenty sales at weighted-average prices; 24 Table I lines and 7 Table II lines.
    Doc(
        "form4lens/0001823951-26-000011.txt",
        doc_type="4", schema="X0609", period="2026-11-20",
        issuer_cik="0001321655", issuer_name="Palantir Technologies Inc.", symbol="PLTR", clean="PLTR",
        aff10b5_one=True,
        owners=(
            Owner(
                "0001823951", "Karp Alexander C.", director=True, officer=True, title="See Remarks",
                role="ceo", shown="Chief Executive Officer",
            ),
        ),
        rows=(
            Row(ND, "Class A Common Stock", "2026-11-20", "C", 163319, None, "A", 6595577, "D", ("F1", "F2"),
                EXERCISE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 11218, 142.9207, "D", 6584359, "D",
                ("F1", "F3"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 28159, 143.7137, "D", 6556200, "D",
                ("F1", "F4"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 13882, 144.8487, "D", 6542318, "D",
                ("F1", "F5"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 25096, 145.9835, "D", 6517222, "D",
                ("F1", "F6"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 20557, 146.9122, "D", 6496665, "D",
                ("F1", "F7"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 11453, 147.8727, "D", 6485212, "D",
                ("F1", "F8"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 16849, 149.0913, "D", 6468363, "D",
                ("F1", "F9"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 22876, 149.9579, "D", 6445487, "D",
                ("F1", "F10"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 7594, 150.7922, "D", 6437893, "D",
                ("F1", "F11"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 5635, 151.8751, "D", 6432258, "D",
                ("F1", "F12"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "C", 90000, None, "A", 6522258, "D", ("F13", "F2"),
                EXERCISE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 6300, 142.8957, "D", 6515958, "D",
                ("F13", "F14"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 9200, 143.7458, "D", 6506758, "D",
                ("F13", "F15"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 13300, 144.7802, "D", 6493458, "D",
                ("F13", "F16"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 15272, 145.9616, "D", 6478186, "D",
                ("F13", "F17"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 16328, 146.808, "D", 6461858, "D",
                ("F13", "F18"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 8980, 147.8251, "D", 6452878, "D",
                ("F13", "F19"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 5520, 148.742, "D", 6447358, "D",
                ("F13", "F20"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 5500, 149.7805, "D", 6441858, "D",
                ("F13", "F21"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 5200, 150.7059, "D", 6436658, "D",
                ("F13", "F22"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "S", 4400, 151.8445, "D", 6432258, "D",
                ("F13", "F23"), SALE),
            Row(ND, "Class A Common Stock", "2026-11-20", "C", 58562, None, "A", 6490820, "D", ("F24", "F2"),
                EXERCISE),
            Row(ND, "Class A Common Stock", "2026-11-20", "G", 58562, 0, "D", 6432258, "D", ("F24",), GIFT),
            Row(D, "Restricted Stock Units", "2026-11-20", "M", 877500, 0, "D", 15795000, "D",
                ("F25", "F1", "F26", "F2"), DERIVATIVE, conv=None, under=877500,
                under_title="Class B Common Stock", exercisable=None, expires="2031-05-20"),
            Row(D, "Class B Common Stock", "2026-11-20", "M", 877500, 0, "A", 53370401, "D", ("F2", "F1"),
                DERIVATIVE, conv=None, under=877500, under_title="Class A Common Stock", exercisable=None,
                expires=None),
            Row(D, "Restricted Stock Units", "2026-11-20", "M", 97500, 0, "D", 1755000, "D",
                ("F27", "F1", "F26", "F2"), DERIVATIVE, conv=None, under=97500,
                under_title="Class B Common Stock", exercisable=None, expires="2031-05-20"),
            Row(D, "Class B Common Stock", "2026-11-20", "M", 97500, 0, "A", 53467901, "D", ("F2", "F1"),
                DERIVATIVE, conv=None, under=97500, under_title="Class A Common Stock", exercisable=None,
                expires=None),
            Row(D, "Class B Common Stock", "2026-11-20", "C", 163319, 0, "D", 53304582, "D", ("F2", "F1"),
                DERIVATIVE, conv=None, under=163319, under_title="Class A Common Stock", exercisable=None,
                expires=None),
            Row(D, "Class B Common Stock", "2026-11-20", "C", 90000, 0, "D", 53214582, "D", ("F2", "F13"),
                DERIVATIVE, conv=None, under=90000, under_title="Class A Common Stock", exercisable=None,
                expires=None),
            Row(D, "Class B Common Stock", "2026-11-20", "C", 58562, 0, "D", 53156020, "D", ("F2", "F24"),
                DERIVATIVE, conv=None, under=58562, under_title="Class A Common Stock", exercisable=None,
                expires=None),
        ),
        footnotes=27,
        notes={
            "F1": (
                "This transaction is part of a related series of transactions. The Reporting Person acquired "
                "rights to 975,000 shares of Class B Common Stock upon incremental vesting of previously "
                'granted restricted stock units ("RSUs") on November 20, 2026, converted 163,319 shares of '
                "the Class B Common Stock to Class A Common Stock and immediately sold the resulting shares "
                "of Class A Common Stock on November 20, 2026 and then converted 239,944 shares of the Class "
                "B Common Stock to Class A Common Stock and immediately sold the resulting shares of Class A "
                "Common Stock on November 23, 2026. All sales were automatic sales of shares to cover "
                "required tax withholding obligations in connection with the vesting event on November 20, "
                "2026 and were conducted in compliance with the Reporting Person's Rule 10b5-1 trading plan. "
                "See additional Form 4 filed on November 24, 2026 on behalf of the Reporting Person for "
                "details of the November 23, 2026 sales."
            ),
            "F2": (
                "The Class B Common Stock is convertible into the Issuer's Class A Common Stock on a 1-for-1 "
                "basis and has no expiration date."
            ),
            "F13": (
                "This transaction is part of a related series of transactions undertaken on November 20, "
                "2026 pursuant to a preexisting Rule 10b5-1 trading plan, intended to satisfy the "
                "affirmative defense conditions of Rule 10b5-1(c), entered into on March 12, 2026. The "
                "Reporting Person converted 90,000 shares of Class B Common Stock to Class A Common Stock "
                "and immediately sold the resulting shares of Class A Common Stock in the open market."
            ),
            "F24": (
                "This transaction is part of a related series of transactions undertaken on November 20, "
                "2026. The Reporting Person converted 58,562 shares of Class B Common Stock to Class A "
                "Common Stock and immediately gifted the resulting shares of Class A Common Stock on "
                "November 20, 2026. This transaction represents a bona fide gift of shares by the Reporting "
                "Person to tax-exempt public charities under Section 501(c)(3) of the Internal Revenue Code, "
                "in compliance with, but not subject to, the Reporting Person's Rule 10b5-1 trading plan."
            ),
        },
        remarks=(
            "Officer title: Chief Executive Officer. This Form 4 has been compiled based on applicable "
            "requirements to reflect the specific transactions described herein and is not intended to "
            "disclose or describe all shares and/or other equity securities owned or beneficially held by "
            "the Reporting Person. For additional details regarding the Reporting Person's overall stock and "
            "equity holdings, please see the Issuer's Proxy Statement filed with the Securities and Exchange "
            'Commission on April 24, 2026, including under the heading "Security Ownership Of Certain '
            'Beneficial Owners And Management" (subject to the definitions, explanations, and time periods '
            "described therein). This Form 4 represents Form 1 of 2 filed for the Reporting Person on "
            "November 24, 2026."
        ),
        accession="0001823951-26-000011",
        signatures=(("/s/ Devon Klein, under power of attorney", "2026-11-24"),),
    ),
    # The chief financial officer's sales: one to cover the tax on vested units (coded S), one under a
    # 10b5-1 plan that only a footnote states (the box is not ticked). The footnote on the amount
    # owned afterwards is not a transaction footnote.
    Doc(
        "form4lens/0001920996-26-000008.txt",
        doc_type="4", schema="X0609", period="2026-11-23",
        issuer_cik="0001899287", issuer_name="Amprius Technologies, Inc.", symbol="AMPX", clean="AMPX",
        aff10b5_one=False,
        owners=(
            Owner(
                "0001920996", "RODRIGUEZ RICARDO C.", officer=True, title="Chief Financial Officer",
                role="cfo", shown="Chief Financial Officer",
            ),
        ),
        rows=(
            Row(ND, "Common stock", "2026-11-23", "S", 23246, 6.468, "D", 326754, "D", ("F1", "F2", "F3"),
                SALE, tx_notes=("F1", "F2")),
            Row(ND, "Common stock", "2026-11-24", "S", 13719, 5.7245, "D", 313035, "D", ("F4", "F5", "F3"),
                SALE, tx_notes=("F4", "F5")),
        ),
        footnotes=5,
        notes={
            "F1": (
                "This transaction was effected pursuant to non-discretionary, sell-to-cover arrangements "
                "mandated by the issuer to fund tax withholding obligations in connection with the vesting "
                "of restricted stock units."
            ),
            "F4": (
                "The exercises and sales reported in this Form 4 were effected pursuant to a Rule 10b5-1 "
                "trading plan adopted by the reporting person on August 10, 2026."
            ),
        },
        accession="0001920996-26-000008",
        signatures=(("/s/ Ricardo C. Rodriguez", "2026-11-24"),),
    ),
)
# fmt: on
DOC_IDS = [doc.file.split("/")[-1] for doc in DOCS]
BY_FILE = {doc.file: doc for doc in DOCS}


# --- the parser -------------------------------------------------------------------------------------
def owner_facts(owner: ReportingOwner) -> tuple[Any, ...]:
    return (
        owner.cik,
        owner.name,
        owner.is_director,
        owner.is_officer,
        owner.is_ten_percent_owner,
        owner.is_other,
        owner.officer_title,
        owner.other_text,
    )


def expected_owner(owner: Owner) -> tuple[Any, ...]:
    return (
        owner.cik,
        owner.name,
        owner.director,
        owner.officer,
        owner.ten_percent,
        owner.other,
        owner.title,
        owner.other_text,
    )


def row_facts(row: Form4Row) -> dict[str, Any]:
    return {
        "seq": row.seq,
        "table": row.table,
        "security title": row.security_title,
        "date": row.tx_date,
        "deemed execution date": row.deemed_execution_date,
        "form type": row.form_type,
        "code": row.code,
        "equity swap": row.equity_swap,
        "timeliness": row.timeliness,
        "shares": row.shares,
        "price": row.price,
        "acquired/disposed": row.acquired_disposed,
        "shares after": row.shares_after,
        "value after": row.value_after,
        "direct/indirect": row.ownership,
        "nature": row.nature_of_ownership,
        "footnotes": tuple(row.footnote_ids),
        "transaction footnotes": tuple(row.tx_footnote_ids),
        "conversion price": row.conversion_price,
        "underlying shares": row.underlying_shares,
        "underlying title": row.underlying_title,
        "date exercisable": row.exercise_date,
        "expiration date": row.expiration_date,
    }


def expected_row(seq: int, row: Row) -> dict[str, Any]:
    """Every line of these documents is on Form 4 (transactionFormType 4), involves no equity swap,
    states no timeliness and has no deemed execution date."""
    return {
        "seq": seq,
        "table": row.table,
        "security title": row.title,
        "date": row.date,
        "deemed execution date": None,
        "form type": "4",
        "code": row.code,
        "equity swap": False,
        "timeliness": "",
        "shares": row.shares,
        "price": row.price,
        "acquired/disposed": row.ad,
        "shares after": row.after,
        "value after": None,
        "direct/indirect": row.own,
        "nature": row.nature,
        "footnotes": row.notes,
        "transaction footnotes": row.notes if row.tx_notes is None else row.tx_notes,
        "conversion price": row.conv,
        "underlying shares": row.under,
        "underlying title": row.under_title,
        "date exercisable": row.exercisable,
        "expiration date": row.expires,
    }


def holding_facts(holding: Form4Holding) -> tuple[Any, ...]:
    return (
        holding.table,
        holding.security_title,
        holding.shares,
        holding.ownership,
        holding.nature_of_ownership,
        tuple(holding.footnote_ids),
        holding.value,
    )


def mismatches(doc: Doc, got: Form4Doc) -> list[str]:
    """Every place where the parsed document differs from what a person read in the file."""
    problems: list[str] = []

    def check(what: str, actual: object, expected: object) -> None:
        if actual != expected:
            problems.append(f"{what}: parsed {actual!r}, the document says {expected!r}")

    check("document type", got.document_type, doc.doc_type)
    check("schema version", got.schema_version, doc.schema)
    check("period of report", got.period_of_report, doc.period)
    check("date of original submission", got.date_of_original_submission, doc.original)
    check("not subject to Section 16", got.not_subject_to_section16, doc.not_subject_to_section16)
    check("Rule 10b5-1 box", got.aff10b5_one, doc.aff10b5_one)
    check("issuer CIK", got.issuer_cik, doc.issuer_cik)
    check("issuer name", got.issuer_name, doc.issuer_name)
    check("issuer symbol", got.issuer_symbol, doc.clean)
    check("owners", [owner_facts(o) for o in got.owners], [expected_owner(o) for o in doc.owners])
    check("number of transaction lines", len(got.rows), len(doc.rows))
    for seq, (row, want) in enumerate(zip(got.rows, doc.rows, strict=False), start=1):
        actual, expected = row_facts(row), expected_row(seq, want)
        for key in expected:
            check(f"line {seq} {key}", actual[key], expected[key])
    check(
        "holding lines",
        [holding_facts(h) for h in got.holdings],
        [(*holding, None) for holding in doc.holdings],
    )
    check("number of footnotes", len(got.footnotes), doc.footnotes)
    for note_id, text in doc.notes.items():
        check(f"footnote {note_id}", got.footnotes.get(note_id), text)
    # In each of these documents the lines refer to every footnote, and to no other.
    referenced = {i for line in (*got.rows, *got.holdings) for i in line.footnote_ids}
    check("footnotes the lines refer to", sorted(referenced), sorted(got.footnotes))
    check("remarks", got.remarks, doc.remarks)
    check("signatures", [(s["name"], s["date"]) for s in got.signatures], list(doc.signatures))
    return problems


@pytest.mark.parametrize("doc", DOCS, ids=DOC_IDS)
def test_parse_form4_reads_every_field_as_filed(doc: Doc) -> None:
    problems = mismatches(doc, parsed(doc.file))
    assert not problems, f"{doc.file} parsed differently from the document:\n  " + "\n  ".join(problems)


@pytest.mark.parametrize("doc", DOCS, ids=DOC_IDS)
def test_symbol_as_filed_and_cleaned(doc: Doc) -> None:
    filed = re.search(rb"<issuerTradingSymbol>\s*(.*?)\s*</issuerTradingSymbol>", raw(doc.file), re.S)
    assert filed is not None and filed.group(1).decode() == doc.symbol, f"{doc.file}: symbol as filed"
    assert clean_symbol(doc.symbol) == doc.clean, f"{doc.file}: clean_symbol({doc.symbol!r})"


# --- who the owners are -----------------------------------------------------------------------------
OWNERS = [(doc, index) for doc in DOCS for index in range(len(doc.owners))]
OWNER_IDS = [f"{doc.file.split('/')[-1]}:{doc.owners[index].name}" for doc, index in OWNERS]


@pytest.mark.parametrize(("doc", "index"), OWNERS, ids=OWNER_IDS)
def test_role_class_of_each_real_owner(doc: Doc, index: int) -> None:
    got = parsed(doc.file)
    owner, want = got.owners[index], doc.owners[index]
    assert role_class(owner, got.remarks) == want.role, f"{want.name} ({want.title or 'no title'})"


@pytest.mark.parametrize(("doc", "index"), OWNERS, ids=OWNER_IDS)
def test_role_title_of_each_real_owner(doc: Doc, index: int) -> None:
    got = parsed(doc.file)
    owner, want = got.owners[index], doc.owners[index]
    assert role_title(owner, got.remarks) == want.shown, f"{want.name} ({want.title or 'no title'})"


@pytest.mark.parametrize(("doc", "index"), OWNERS, ids=OWNER_IDS)
def test_is_entity_name_on_each_real_owner(doc: Doc, index: int) -> None:
    want = doc.owners[index]
    assert is_entity_name(want.name) is want.entity, want.name


@pytest.mark.parametrize("doc", DOCS, ids=DOC_IDS)
def test_best_role_names_the_owner_a_reader_would_lead_with(doc: Doc) -> None:
    role, owner = best_role(parsed(doc.file))
    want = doc.owners[doc.best]
    assert (role, owner.cik) == (want.role, want.cik), doc.file


# --- what the header of each complete submission says -----------------------------------------------
@dataclass(frozen=True)
class Header:
    """Read off the SGML header: filing date, acceptance time (an Eastern wall-clock stamp, written
    here in UTC: daylight saving time until 1 November 2026, standard time after), the bracketed
    industry code of the issuer, the reporting-owner CIKs in header order, and the documents."""

    filed: str
    accepted: str
    sic: str | None
    owners: tuple[str, ...]
    documents: tuple[tuple[str, str], ...]


# fmt: off
HEADERS: dict[str, Header] = {
    "edgartools/0001127602-25-001055.txt": Header(
        "2025-01-10", "2025-01-10T21:07:30Z", "3720", ("0001806647",),
        (("4", "form4.xml"), ("EX-24", "doc1.htm")),
    ),
    "edgartools/test_problem2_full_footnote_fallback_on_real_pre_checkbox_filing.yaml": Header(
        "2022-05-06", "2022-05-06T22:30:57Z", "3571", ("0001462356",),
        (("4", "wf-form4_165187623819106.xml"),),
    ),
    "form4lens/0000882184-26-000174.txt": Header(
        "2026-11-24", "2026-11-24T21:52:39Z", "1531", ("0001197191",), (("4", "form4.xml"),)
    ),
    "form4lens/0001128928-26-000125.txt": Header(
        "2026-11-24", "2026-11-24T18:56:16Z", "2000", ("0001826410",),
        (("4/A", "form4a.xml"), ("EX-24", "doc1.txt")),
    ),
    "form4lens/0001183010-26-000071.txt": Header(
        "2026-11-24", "2026-11-25T02:31:14Z", "2711", ("0002111899",), (("4", "form4.xml"),)
    ),
    "form4lens/0001193125-26-475944.txt": Header(
        "2026-11-24", "2026-11-24T21:45:07Z", "2834", ("0000315066",), (("4", "ownership.xml"),)
    ),
    # The trust's header has no industry line at all, and lists the owners in another order.
    "form4lens/0001193125-26-476417.txt": Header(
        "2026-11-24", "2026-11-24T23:43:14Z", None,
        ("0002011937", "0002021690", "0002064631", "0002063728", "0002063785"),
        (("4", "ownership.xml"), ("EX-99.1", "none-ex99_1.htm")),
    ),
    "form4lens/0001213900-26-110428.txt": Header(
        "2026-10-16", "2026-10-17T01:20:01Z", "5940", ("0002060619",), (("4", "ownership.xml"),)
    ),
    "form4lens/0001493152-26-046736.txt": Header(
        "2026-10-13", "2026-10-13T12:00:06Z", "7389", ("0001764279",), (("4", "ownership.xml"),)
    ),
    "form4lens/0001520262-26-000135.txt": Header(
        "2026-11-24", "2026-11-25T02:16:12Z", "2834", ("0002010945",), (("4", "form4.xml"),)
    ),
    "form4lens/0001536588-26-000050.txt": Header(
        "2026-11-24", "2026-11-25T02:24:26Z", "5211",
        ("0002141914", "0001536588", "0002141919", "0002141916"),
        (("4", "primary_doc.xml"),),
    ),
    "form4lens/0001610717-26-000466.txt": Header(
        "2026-11-24", "2026-11-24T23:58:26Z", "3826", ("0002030916",), (("4", "form4.xml"),)
    ),
    "form4lens/0001823951-26-000011.txt": Header(
        "2026-11-24", "2026-11-25T01:04:41Z", "7372", ("0001823951",), (("4", "wk-form4_1795568677.xml"),)
    ),
    "form4lens/0001920996-26-000008.txt": Header(
        "2026-11-24", "2026-11-25T01:06:47Z", "3690", ("0001920996",), (("4", "wk-form4_1795568804.xml"),)
    ),
}
# fmt: on
HEADER_IDS = [file.split("/")[-1] for file in HEADERS]


# --- the kill rules, through the public entry point -------------------------------------------------
# What the filing as a whole is killed for (None: kept). docs/ARCHITECTURE.md gives the reason its
# lines share, or the most common one, and leaves ties open: six of these documents tie, and their
# expectation takes the earliest line's reason, the choice form4_rules.py makes. (On a tie
# form4_rules.py first prefers a reason that explains a purchase, which changes none of these.) An
# empty document has no transactions.
FILING_VERDICT: dict[str, str | None] = {
    "edgartools/374WaterForm4.xml": GRANT,
    "edgartools/form4.snow.xml": SALE,
    "rust-sec-fetcher/AAPL_form4_levinson.xml.gz": GIFT,
    "edgartools/0001127602-25-001055.txt": SALE,
    "edgartools/0001562180-25-000280.nc": GRANT,
    "edgartools/test_problem2_full_footnote_fallback_on_real_pre_checkbox_filing.yaml": SALE,
    "form4lens/0000882184-26-000174.txt": EXERCISE,
    "form4lens/0001128928-26-000125.txt": DERIVATIVE,
    "form4lens/0001183010-26-000071.txt": PLAN,
    "form4lens/0001193125-26-475944.txt": NO_TRANSACTIONS,
    "form4lens/0001193125-26-476417.txt": NOT_OPEN_MARKET,
    "form4lens/0001213900-26-110428.txt": EXERCISE,
    "form4lens/0001493152-26-046736.txt": PLAN,
    "form4lens/0001520262-26-000135.txt": EXERCISE,
    "form4lens/0001536588-26-000050.txt": BELOW,
    "form4lens/0001610717-26-000466.txt": SALE,
    "form4lens/0001823951-26-000011.txt": SALE,
    "form4lens/0001920996-26-000008.txt": SALE,
}
JCTC = "form4lens/0001536588-26-000050.txt"

# Where the code disagrees with a document, the reason in one sentence. The verdict tests of these
# documents are marked xfail(strict=True): the day the code agrees, the mark has to go. None is open:
# the Apollo trust's purchase (form4lens/0001193125-26-476417.txt) is killed since rule e reads the
# missing trading symbol.
CODE_DISAGREES: dict[str, str] = {}
VERDICT_CASES = [
    pytest.param(
        doc,
        id=doc_id,
        marks=[pytest.mark.xfail(strict=True, raises=AssertionError, reason=CODE_DISAGREES[doc.file])]
        if doc.file in CODE_DISAGREES
        else [],
    )
    for doc, doc_id in zip(DOCS, DOC_IDS, strict=True)
]


def index_url(doc: Doc) -> str:
    """The filing's index page on EDGAR, built from the issuer CIK and the accession number (only a
    string here: nothing is fetched)."""
    if doc.accession is None:
        return ""
    folder = doc.accession.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{int(doc.issuer_cik)}/{folder}/{doc.accession}-index.htm"


def context(doc: Doc) -> Form4Context:
    """What the feed would know about the filing: its header when the file has one."""
    header = HEADERS.get(doc.file)
    return Form4Context(
        accession=doc.accession or doc.file,
        index_url=index_url(doc),
        accepted_at=header.accepted if header else None,
        filed_date=header.filed if header else None,
        form_type=doc.doc_type,
        sic=header.sic if header else None,
    )


def evaluated(doc: Doc, min_usd: float = DEFAULT_MIN_USD) -> Evaluation:
    return evaluate(parsed(doc.file), context(doc), min_usd=min_usd)


def test_every_expected_verdict_is_a_known_kill_reason() -> None:
    verdicts = {row.verdict for doc in DOCS for row in doc.rows} | set(FILING_VERDICT.values())
    assert verdicts - {KEPT, None} <= set(KILL_REASONS)
    assert set(FILING_VERDICT) == set(BY_FILE)


@pytest.mark.parametrize("doc", VERDICT_CASES)
def test_every_line_gets_the_verdict_a_reader_expects(doc: Doc) -> None:
    result = evaluated(doc)
    got = [(tx.seq, tx.tx_code, tx.disposition, tx.kill_reason) for tx in result.filing.transactions]
    want = [
        (seq, row.code, KEPT, None) if row.verdict == KEPT else (seq, row.code, KILLED, row.verdict)
        for seq, row in enumerate(doc.rows, start=1)
    ]
    assert got == want, f"{doc.file}: line verdicts (seq, code, disposition, reason)"


@pytest.mark.parametrize("doc", VERDICT_CASES)
def test_the_filing_verdict_follows_from_its_lines(doc: Doc) -> None:
    result = evaluated(doc)
    reason = FILING_VERDICT[doc.file]
    want = (KEPT, None, True) if reason is None else (KILLED, reason, False)
    got = (result.filing.disposition, result.filing.kill_reason, result.signal is not None)
    assert got == want, f"{doc.file}: filing (disposition, reason, has a signal)"
    # A genuine open-market purchase, kept or only too small, is evidence about the issuer.
    valid = any(row.verdict in (KEPT, BELOW) for row in doc.rows)
    assert result.has_valid_purchase is valid, f"{doc.file}: has_valid_purchase"


def cents(shares: float | None, price: float | None) -> float | None:
    """Shares x price to the cent, worked out in decimal on the figures as written; None without both."""
    if shares is None or price is None:
        return None
    return float((Decimal(repr(shares)) * Decimal(repr(price))).quantize(Decimal("0.01"), ROUND_HALF_UP))


def direction(row: Row) -> str:
    """docs/ARCHITECTURE.md: ``buy`` for an acquisition with code P, ``sell`` for code S, else ``other``."""
    if row.code == "P" and row.ad != "D":
        return DIR_BUY
    return DIR_SELL if row.code == "S" else DIR_OTHER


@pytest.mark.parametrize("doc", DOCS, ids=DOC_IDS)
def test_every_line_carries_the_document_figures(doc: Doc) -> None:
    """Whatever its verdict, each stored line keeps the document's date, shares, price and form of
    ownership, with its value (585,480.0937 x 25.62 = 15,000,000.00 dollars for the trust), its
    direction, the owner a reader leads with and the cleaned symbol; the filing keeps the issuer and
    every owner."""
    result = evaluated(doc)
    lead = doc.owners[doc.best]
    got = [
        (tx.seq, tx.direction, tx.tx_date, tx.shares, tx.price, tx.value, tx.owner)
        + (tx.actor_id, tx.actor_role, tx.ticker, tx.asset_name)
        for tx in result.filing.transactions
    ]
    want = [
        (seq, direction(row), row.date, row.shares, row.price, cents(row.shares, row.price), row.own)
        + (lead.cik, lead.shown, doc.clean, row.title)
        for seq, row in enumerate(doc.rows, start=1)
    ]
    assert got == want, f"{doc.file}: (seq, direction, date, shares, price, value, ownership, lead, ...)"
    filing = result.filing
    assert (filing.subject, filing.subject_name, filing.actor, filing.actor_id, filing.form_type) == (
        doc.clean,
        doc.issuer_name,
        "; ".join(owner.name for owner in doc.owners),
        doc.owners[0].cik,
        doc.doc_type,
    ), doc.file


def test_a_small_open_market_purchase_is_kept_once_the_threshold_is_below_it() -> None:
    """The four purchases of 2026-11-20 to 2026-11-24 come to 16,793.80 dollars (the remarks call
    them open market purchases): killed as too small by default, kept with the document's figures
    by a threshold under that amount. The only real open-market purchases here, so the place to
    check the signal a kept purchase makes."""
    doc = BY_FILE[JCTC]
    result = evaluated(doc, min_usd=10_000.0)
    assert [tx.value for tx in result.filing.transactions] == [1425.0, 1368.8, 5600.0, 8400.0]
    signal = result.signal
    assert signal is not None and result.filing.disposition == KEPT
    expected = {
        "subject": "JCTC",
        "subject_name": "JEWETT CAMERON TRADING CO LTD",
        "actor": "AJB Investment Fund II, LP and 3 others",
        "actor_role": "10% Owner",
        "direction": DIR_BUY,
        "amount_usd": 16793.8,
        "quantity": 6007.0,
        "entry_price": 2.7957,
        "event_time": "2026-11-24",
        "published_at": "2026-11-25T02:24:26Z",
    }
    assert {key: getattr(signal, key) for key in expected} == expected
    details = {
        "issuer_cik": "0000885307",
        "accession": "0001536588-26-000050",
        "form_type": "4",
        "role_class": "ten_percent_owner",
        "is_entity": False,
        "rows": 4,
        "first_tx_date": "2026-11-20",
        "last_tx_date": "2026-11-24",
        "shares_after": 582828.0,
        "new_position": False,
        "business_days_to_file": 2,  # from the first purchase, 2026-11-20
        "late": False,
        "footnote_flags": ["indirect"],
        "sic": "5211",
        "sector": "consumer",
    }
    assert {key: signal.details[key] for key in details} == details
    # The fund leads, and the other owners follow in the order the document lists them.
    assert [owner["cik"] for owner in signal.details["owners"]] == [owner.cik for owner in doc.owners]
    # The amounts owned afterwards climb line by line: 6,007 bought on top of 576,821 held before.
    assert signal.details["holding_increase_pct"] == pytest.approx(1.0413975913, rel=1e-9)
    # What an amendment of this filing is checked against: lead owner, date, whole shares, price.
    assert result.purchase_signatures == [
        ("0001536588", "2026-11-20", 500, 2.85),
        ("0001536588", "2026-11-23", 507, 2.6998),
        ("0001536588", "2026-11-24", 2000, 2.8),
        ("0001536588", "2026-11-24", 3000, 2.8),
    ]


# --- complete submission text files -----------------------------------------------------------------
NC = "edgartools/0001562180-25-000280.nc"
CASSETTE = "edgartools/test_problem2_full_footnote_fallback_on_real_pre_checkbox_filing.yaml"


def header_facts(sub: Submission) -> tuple[Any, ...]:
    return (
        sub.accession,
        sub.form_type,
        sub.filed_date,
        sub.accepted_at,
        sub.period,
        sub.issuer_cik,
        sub.issuer_name,
        sub.issuer_sic,
        tuple(sub.owner_ciks),
        tuple((document["type"], document["filename"]) for document in sub.documents),
    )


@pytest.mark.parametrize("file", list(HEADERS), ids=HEADER_IDS)
def test_parse_submission_reads_the_header_as_filed(file: str) -> None:
    """The header repeats the XML's accession, form type, period and issuer (CIK and name) in all
    fourteen files; filing date, acceptance time, industry code, owner order and documents are its
    own."""
    doc, header = BY_FILE[file], HEADERS[file]
    assert set(header.owners) == {owner.cik for owner in doc.owners}, f"{file}: the same owners as the XML"
    want = (
        doc.accession,
        doc.doc_type,
        header.filed,
        header.accepted,
        doc.period,
        doc.issuer_cik,
        doc.issuer_name,
        header.sic,
        header.owners,
        header.documents,
    )
    assert header_facts(parse_submission(raw(file))) == want, file


@pytest.mark.parametrize("file", list(HEADERS), ids=HEADER_IDS)
def test_the_xml_inside_a_submission_parses_to_the_same_document(file: str) -> None:
    assert parse_form4(parse_submission(raw(file)).xml) == parsed(file), file


def test_the_acceptance_time_agrees_with_the_submissions_api_recorded_alongside() -> None:
    """The cassette recorded the submissions API answer next to the text file: its
    ``acceptanceDateTime`` is the header's Eastern stamp 2022-05-06 18:30:57 read as daylight time."""
    recent = json.loads(recorded_body((REAL / CASSETTE).read_bytes(), ".json"))["filings"]["recent"]
    index = recent["accessionNumber"].index("0000320193-22-000061")
    api = {key: recent[key][index] for key in ("acceptanceDateTime", "filingDate", "reportDate", "form")}
    assert api == {
        "acceptanceDateTime": "2022-05-06T22:30:57.000Z",
        "filingDate": "2022-05-06",
        "reportDate": "2022-05-04",
        "form": "4",
    }
    sub = parse_submission(raw(CASSETTE))
    assert (sub.accepted_at, sub.filed_date, sub.period, sub.form_type) == (
        "2022-05-06T22:30:57Z",
        "2022-05-06",
        "2022-05-04",
        "4",
    )


def test_the_dissemination_format_is_refused_by_parse_submission_but_its_xml_parses() -> None:
    """EDGAR's feed-archive format: ``<SUBMISSION>`` with ``<ACCESSION-NUMBER>`` and the like, no
    ``<SEC-HEADER>``. As the file is kept, the lines after the first end in a bare carriage return
    (whether EDGAR writes them so is not known). parse_submission says it reads another format; the
    ownership XML inside still parses (checked with the documents above)."""
    data = raw(NC)
    assert data.startswith(b"<SUBMISSION>\n<ACCESSION-NUMBER>0001562180-25-000280\r")
    assert b"<SEC-HEADER>" not in data and data.count(b"\n") == 1
    with pytest.raises(EdgarError, match="SEC-HEADER"):
        parse_submission(data)
    assert parsed(NC).issuer_symbol == "TSVT"


# --- the fixture folder -----------------------------------------------------------------------------
FIXTURE_FILES = sorted(path.relative_to(REAL).as_posix() for path in REAL.rglob("*") if path.is_file())
DOCUMENT_FILES = [file for file in FIXTURE_FILES if file != MANIFEST.name]


def test_every_fixture_file_is_a_tested_document() -> None:
    assert DOCUMENT_FILES == sorted(BY_FILE)


@pytest.mark.parametrize("file", DOCUMENT_FILES)
def test_the_manifest_pins_every_file_by_size_and_sha256(file: str) -> None:
    data = (REAL / file).read_bytes()
    lines = [line for line in MANIFEST.read_text(encoding="utf-8").splitlines() if f"| `{file}` |" in line]
    assert len(lines) == 1, f"{file}: one row in MANIFEST.md"
    assert f"| {len(data)} |" in lines[0], f"{file}: size {len(data)} in MANIFEST.md"
    assert f"`{hashlib.sha256(data).hexdigest()}`" in lines[0], f"{file}: SHA-256 in MANIFEST.md"


@pytest.mark.parametrize("file", FIXTURE_FILES)
def test_no_fixture_holds_an_email_address(file: str) -> None:
    data = (REAL / file).read_bytes()
    for text in (data, raw(file)) if file != MANIFEST.name else (data,):
        assert EMAIL.search(text) is None, file


def test_the_cassette_recorded_no_cookie_or_credential() -> None:
    for item in yaml.safe_load((REAL / CASSETTE).read_bytes())["interactions"]:
        names = {name.lower() for part in ("request", "response") for name in item[part].get("headers", {})}
        assert not names & {"cookie", "set-cookie", "authorization", "user-agent"}, names
