"""CONGRESS RADAR end to end, offline, from captured official records.

The whole chain runs as in production; only the network is replaced by replays of what the sites
answered on 2026-12-13 (``tests/fixtures``):

    House Clerk replay -> HouseClerk --.
    Senate eFD replay  -> SenateEFD ---+-> CongressRadar.run_once -> filings, rows, signals
    roster replay      -> load_roster -'                          -> CONVERGENCE -> brief text

What the replays serve:

* House: the member search answer for 2026, cut to the ``<tr>`` blocks of the fixture documents and
  framed by the site's own empty answer; the yearly index ZIPs, rebuilt in memory from the fixture
  TXT's lines of the same documents; the fixture PDFs with the Last-Modified and ETag the site sent
  for them. The 2025 search answer was not captured, so 2025 gets the site's empty table and only
  the index lists the two 2025 documents (a gap the client is built for).
* Senate: the agreement page and the agreement step as tests/test_senate.py replays them, the search
  JSON rebuilt from the golden search rows in the frame of a captured answer, the report pages.
* Roster: the four files of tests/fixtures/legislators at the data set's address.

Choices of this test, not facts of any fixture, each named where it is coded: the clock and the
look-back window (T1, BACKFILL_DAYS); one Senate report left out of the first listing and listed
from the second poll on (HELD_BACK), so that a report is seen to appear; and the reference data, a
resolver answering from SIC_TEST_INPUTS, a table typed for this test.

Every expectation is derived here from the golden files and the roster files by the rules written
in this module (the row rules of docs/ARCHITECTURE.md applied to the goldens' own fields, the roster
rules of docs/sources/legislators.md applied to the roster files), never by calling the bot.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
import yaml

from helpers import FIXTURES, no_sleep, run
from insiderdesk.bots.base import Context
from insiderdesk.bots.congress import CongressRadar
from insiderdesk.bots.convergence import Convergence
from insiderdesk.briefing import MAX_LINE, build_brief, plain, top_reasons
from insiderdesk.config import Settings
from insiderdesk.http import Http
from insiderdesk.models import (
    DIR_BUY,
    DIR_OTHER,
    DIR_SELL,
    KEPT,
    KILLED,
    KIND_CONGRESS_TRADE,
    SRC_HOUSE,
    SRC_SENATE,
    UNPARSED,
    RunStats,
)
from insiderdesk.sectors import SECTORS, sector_for_sic
from insiderdesk.sources import house, legislators, senate
from insiderdesk.sources.legislators import CHAMBER_HOUSE, CHAMBER_SENATE, LEVEL_BROAD, LEVEL_SPECIFIC, Roster
from insiderdesk.sources.ptr import (
    OWNER_CHILD,
    OWNER_JOINT,
    OWNER_SELF,
    OWNER_SPOUSE,
    PRECISION_DATE,
    PRECISION_MINUTE,
    TX_EXCHANGE,
    TX_PURCHASE,
    TX_SALE_FULL,
    TX_SALE_PARTIAL,
)
from insiderdesk.store import SIG_KILLED, Store

HOUSE = FIXTURES / "house"
SENATE = FIXTURES / "senate"
ROSTER = FIXTURES / "legislators"
EASTERN = ZoneInfo("America/New_York")

# --- choices of this test ------------------------------------------------------------------------
T1 = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)  # Friday 10:00 in Washington: the first poll
T2 = T1 + timedelta(minutes=20)  # second poll in the same process: both chambers are due again
T3 = T1 + timedelta(minutes=40)  # a new process: new HTTP layer, new chamber clients, new bots
PASSES = {"pass 1": T1, "pass 2": T2, "pass 3": T3}
BACKFILL_DAYS = 730  # the window opens on 2024-12-11, before the oldest fixture report (2025-01-01)
USER_AGENT = "insiderdesk-test/0 (end-to-end test)"
HELD_BACK = "ptr_courtesy_title_ms"  # left out of the first Senate listing, listed from pass 2 on

# TEST INPUTS, NOT FIXTURE FACTS. The fixtures hold no industry code for any ticker; these SIC codes
# were typed for this test so that a few rows have a known sector. The resolver answers "no issuer"
# for every other ticker, which is a legal answer of reference data and is recorded as such.
SIC_TEST_INPUTS = {
    "STT": "6022",
    "PODD": "3841",
    "DXCM": "3841",
    "BRK.B": "6331",
    "NVDA": "3674",
    "AAPL": "3571",
    "MSFT": "7372",
    "XOM": "2911",
    "LMT": "3812",
    "JNJ": "2834",
}

# Made-up cookie values for the replayed Senate gate (no real value was ever captured or kept).
CSRF_VALUE = "csrf-made-up-for-this-test"
SESSION_VALUE = "session-made-up-for-this-test"

# --- the contract's row rules (docs/ARCHITECTURE.md, in their order) -------------------------------
NOT_MEMBER = "ptr_not_member"
UNREADABLE = "ptr_unreadable_row"
EXCHANGE = "ptr_exchange"
NON_EQUITY = "ptr_non_equity_asset"
FUND = "ptr_fund_or_etf"
NO_TICKER = "ptr_no_ticker"
BELOW_MIN = "ptr_below_min_amount"
BUDGET_WHY = "not looked up: the limit of 40 reference lookups per run was reached"

# Rows the goldens show to be funds, read by hand among the rows typed as a stock: listed closed-end
# funds filed as ST stock, and ETFs filed as Senate "Stock". The value is the golden text that says
# so (words of the asset name). A row typed as neither a stock nor an option is a non-equity asset
# before any fund rule (docs/ARCHITECTURE.md orders the two so, and models.KILL_REASONS defines a
# non-equity asset as "not a stock or option"): row 1 of 20020055, typed HN ("Hedge Funds & Private
# Equity Funds (non-EIF)" in the Clerk's code list), and row 2 of 20034579, "Audax Senior Loan Fund
# ST LP", typed OT (other) and described as a "Pooled Investment Fund".
FUND_ROWS = {
    ("20035491", "10"): "Income Fund Inc. Common Stock",
    ("20035491", "31"): "Opportunities Fund Common Shares of Beneficial Interest",
    ("20035491", "94"): "Opportunities Fund Common Shares of Beneficial Interest",
    ("20035491", "95"): "Opportunities Fund Common Shares of Beneficial Interest",
    ("20035491", "96"): "Opportunities Fund Common Shares of Beneficial Interest",
    ("ptr_amendment_1", "4"): "ETF",
    ("ptr_treasury_bills_and_bond_etfs", "5"): "ETF",
    ("ptr_treasury_bills_and_bond_etfs", "3"): "ETF",
    ("ptr_treasury_bills_and_bond_etfs", "2"): "ETF",
}

HOUSE_TX = {
    "P": (TX_PURCHASE, DIR_BUY),
    "S": (TX_SALE_FULL, DIR_SELL),
    "S (partial)": (TX_SALE_PARTIAL, DIR_SELL),
    "E": (TX_EXCHANGE, DIR_OTHER),
}
HOUSE_OWNERS = {None: OWNER_SELF, "SP": OWNER_SPOUSE, "JT": OWNER_JOINT, "DC": OWNER_CHILD}
SENATE_DIRECTIONS = {
    TX_PURCHASE: DIR_BUY,
    TX_SALE_FULL: DIR_SELL,
    TX_SALE_PARTIAL: DIR_SELL,
    TX_EXCHANGE: DIR_OTHER,
}
PARTY_LETTERS = {"Democrat": "D", "Republican": "R", "Independent": "I"}
TERM_CHAMBERS = {"rep": CHAMBER_HOUSE, "sen": CHAMBER_SENATE}
# docs/sources/legislators.md section 7: only these posts count as chamber leadership.
LEADERSHIP_TITLE = re.compile(r"^(Speaker of the House|(House|Senate) (Majority|Minority) (Leader|Whip))$")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def verbatim(path: Path) -> str:
    """A captured HTML answer as the site sent it, line ends included."""
    return path.read_bytes().decode("utf-8")


def header_of(dump: str, name: str) -> str:
    """One header of a response the House site sent on 2026-12-13 (tests/fixtures/house/headers)."""
    found = re.search(rf"(?mi)^{name}: (.+?)\s*$", (HOUSE / "headers" / dump).read_text(encoding="utf-8"))
    assert found is not None, (dump, name)
    return found.group(1)


def utc_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def eastern_midnight(day: str) -> str:
    """00:00 in Washington on ``day``: the contract's stamp for a filing known only by its date."""
    return utc_iso(datetime.combine(date.fromisoformat(day), time.min, tzinfo=EASTERN))


def money(value: float | None) -> str:
    assert value is not None
    return f"${value:,.0f}"


# --- the golden facts, in one shape for both chambers ------------------------------------------------
@dataclass(frozen=True)
class GoldenRow:
    """One transaction as the golden file of its report states it."""

    row: str
    ticker: str | None
    tx_type: str
    direction: str
    equity: bool  # the report types it as a stock or an option
    option: bool
    tx_date: str | None
    amount_min: float | None
    amount_max: float | None
    owner: str
    asset_name: str
    asset_type_raw: str
    amended: bool  # House: the row is marked "Amended"


@dataclass(frozen=True)
class GoldenReport:
    """One report: what its golden file, the chamber's listing and the roster goldens say."""

    source: str
    name: str  # the House DocID, or the stem of the Senate fixture
    report_id: str
    url: str
    filing_date: str
    bioguide: str
    match_rules: tuple[str, ...]
    paper: bool
    amendment: int
    published_at: str  # the filing stamp docs/ARCHITECTURE.md asks for
    precision: str
    rows: tuple[GoldenRow, ...]
    document: Path  # what the replay serves for it
    search_row: tuple[str, ...] = ()  # Senate: its row of the search answer
    index_year: int = 0  # House: the year of the index that lists it

    @property
    def chamber(self) -> str:
        return CHAMBER_HOUSE if self.source == SRC_HOUSE else CHAMBER_SENATE


def house_amounts(t: dict[str, Any]) -> tuple[float | None, float | None]:
    """A House amount: a range as printed, an exact amount in both bounds (the golden's
    ``amount_exact``; its whole-dollar bounds are a rounding), "Over $X" without a top."""
    if t["amount_kind"] == "exact":
        return float(t["amount_exact"]), float(t["amount_exact"])
    top = t["amount_max"]
    return float(t["amount_min"]), None if top is None else float(top)


def house_row(t: dict[str, Any]) -> GoldenRow:
    tx_type, direction = HOUSE_TX[t["transaction_type"]]
    low, high = house_amounts(t)
    return GoldenRow(
        row=str(t["n"]),
        ticker=t["ticker"],
        tx_type=tx_type,
        direction=direction,
        equity=t["asset_type"] in ("ST", "OP"),
        option=t["asset_type"] == "OP",
        tx_date=t["transaction_date"],
        amount_min=low,
        amount_max=high,
        owner=HOUSE_OWNERS[t["owner"]],
        asset_name=t["asset_name"],
        asset_type_raw=t["asset_type"],
        amended=t["filing_status"] == "Amended",
    )


def senate_row(r: dict[str, Any]) -> GoldenRow:
    return GoldenRow(
        row=r["row"],
        ticker=r["ticker"],
        tx_type=r["tx_type"],
        direction=SENATE_DIRECTIONS[r["tx_type"]],
        equity=r["asset_type"] in ("stock", "option"),
        option=r["asset_type"] == "option",
        tx_date=r["tx_date"],
        amount_min=r["amount_min"],
        amount_max=r["amount_max"],
        owner=r["owner"],
        asset_name=r["asset_name"],
        asset_type_raw=r["asset_type_raw"],
        amended=False,
    )


def house_reports() -> list[GoldenReport]:
    matches = load_json(ROSTER / "expected" / "house_index_matches.json")["rows"]
    out = []
    for folder, paper in (("ptr", False), ("ptr_paper", True)):
        for path in sorted((HOUSE / "expected" / folder).glob("*.json")):
            golden = load_json(path)
            doc, listed = golden["doc_id"], golden["source"]
            if paper:  # a scan: only the index's filing date is known
                published_at, precision = eastern_midnight(listed["index_filing_date"]), PRECISION_DATE
            else:  # an e-filing: its Last-Modified is the filing instant (docs/sources/house.md)
                modified = parsedate_to_datetime(
                    header_of(f"ptr_{doc}.pdf.GET.200.headers.txt", "last-modified")
                )
                published_at, precision = utc_iso(modified), PRECISION_MINUTE
            out.append(
                GoldenReport(
                    source=SRC_HOUSE,
                    name=doc,
                    report_id=doc,
                    url=listed["url"],
                    filing_date=listed["index_filing_date"],
                    bioguide=matches[doc]["bioguide"],
                    match_rules=tuple(matches[doc].get("rules", ())),
                    paper=paper,
                    amendment=0,
                    published_at=published_at,
                    precision=precision,
                    rows=tuple(house_row(t) for t in golden.get("transactions") or []),
                    document=HOUSE / listed["pdf"],
                    index_year=listed["index_year"],
                )
            )
    return out


def senate_reports() -> list[GoldenReport]:
    matches = load_json(ROSTER / "expected" / "senate_search_matches.json")["rows"]
    out = []
    for path in sorted((SENATE / "expected").glob("p*.json")):  # ptr_* and paper_*: the report pages
        golden = load_json(path)
        ref, report = golden["ref"], golden["report"]
        if report["filed_precision"] == PRECISION_MINUTE:
            published_at = report["filed_at"]
        else:
            published_at = eastern_midnight(report["filed_at"][:10])
        out.append(
            GoldenReport(
                source=SRC_SENATE,
                name=path.stem,
                report_id=golden["report_id"],
                url=ref["url"],
                filing_date=ref["filing_date"],
                bioguide=matches[golden["report_id"]]["bioguide"],
                match_rules=tuple(matches[golden["report_id"]].get("rules", ())),
                paper=ref["paper"],
                amendment=ref["amendment"],
                published_at=published_at,
                precision=report["filed_precision"],
                rows=tuple(senate_row(r) for r in report["rows"]),
                document=SENATE / golden["fixture"],
                search_row=tuple(golden["search_row"]),
            )
        )
    return out


REPORTS = house_reports() + senate_reports()
BY_NAME = {report.name: report for report in REPORTS}
BY_ID = {(report.source, report.report_id): report for report in REPORTS}


# --- the roster files, read directly --------------------------------------------------------------
CURRENT = load_json(ROSTER / "legislators-current.json")
HISTORICAL = load_json(ROSTER / "legislators-historical.json")
COMMITTEE_FILE = load_json(ROSTER / "committees-current.json")
MEMBERSHIP = load_json(ROSTER / "committee-membership-current.json")
PEOPLE = {record["id"]["bioguide"]: record for record in CURRENT + HISTORICAL}
ROSTER_DAY = T1.astimezone(EASTERN).date().isoformat()  # the roster's "today" in every pass


def term_on(bioguide: str, day: str, chamber: str | None = None) -> dict[str, Any]:
    """The published term covering ``day`` (first and last day in office); on a hand-over day
    the one in ``chamber`` wins."""
    covering = [t for t in PEOPLE[bioguide]["terms"] if t["start"] <= day <= t["end"]]
    assert covering, (bioguide, day)
    return max(covering, key=lambda t: (TERM_CHAMBERS[t["type"]] == chamber, t["start"]))


def in_office(bioguide: str, day: str) -> bool:
    return any(t["start"] <= day <= t["end"] for t in PEOPLE[bioguide]["terms"])


def official_name(bioguide: str) -> str:
    return PEOPLE[bioguide]["name"]["official_full"]


def district_of(term: dict[str, Any]) -> str | None:
    if term["type"] == "sen":
        return None
    return "AL" if not term["district"] else str(term["district"])


def role_of(term: dict[str, Any]) -> str:
    """``Rep. MA-4 (D)`` or ``Sen. MN (D)`` from the term's own fields (every fixture filer sits
    for a state: the titles of the Delegates and the Resident Commissioner do not occur)."""
    party = PARTY_LETTERS.get(term["party"], term["party"])
    if term["type"] == "sen":
        return f"Sen. {term['state']} ({party})"
    return f"Rep. {term['state']}-{district_of(term)} ({party})"


def member_detail(bioguide: str, term: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": official_name(bioguide),
        "party": PARTY_LETTERS.get(term["party"], term["party"]),
        "state": term["state"],
        "district": district_of(term),
        "chamber": TERM_CHAMBERS[term["type"]],
    }


def expected_leadership(bioguide: str, chamber: str, day: str) -> str | None:
    for role in PEOPLE[bioguide].get("leadership_roles") or []:
        covers = role["start"] <= day <= (role.get("end") or "9999-12-31")
        if role["chamber"] == chamber and covers and LEADERSHIP_TITLE.match(role["title"]):
            return role["title"]
    return None


@cache
def committee_records() -> dict[str, tuple[str, str]]:
    """Committee and subcommittee code -> (chamber it seats, display name). A subcommittee takes
    its parent's chamber and is shown as "<committee>, Subcommittee on <name>"."""
    out = {}
    for committee in COMMITTEE_FILE:
        out[committee["thomas_id"]] = (committee["type"], committee["name"])
        for sub in committee.get("subcommittees") or []:
            label = sub["name"] if "subcommittee" in sub["name"].lower() else f"Subcommittee on {sub['name']}"
            out[committee["thomas_id"] + sub["thomas_id"]] = (
                committee["type"],
                f"{committee['name']}, {label}",
            )
    return out


def seat_chamber(code: str) -> str:
    known = committee_records().get(code)
    return known[0] if known else {"H": CHAMBER_HOUSE, "S": CHAMBER_SENATE}.get(code[:1], "joint")


def expected_committees(bioguide: str, chamber: str) -> set[str]:
    """The seats the committee file gives this legislator in ``chamber`` and on joint committees.
    The file describes today only, so none count when the legislator sits in the other chamber
    today (Kevin Hern: a House report of September, in the Senate since 2026-11-30)."""
    if not in_office(bioguide, ROSTER_DAY) or TERM_CHAMBERS[term_on(bioguide, ROSTER_DAY)["type"]] != chamber:
        return set()
    return {
        code
        for code, seats in MEMBERSHIP.items()
        if any(seat["bioguide"] == bioguide for seat in seats) and seat_chamber(code) in (chamber, "joint")
    }


@cache
def reference_roster() -> Roster:
    """A roster built straight from the four fixture files (the bot builds its own through
    load_roster and the store)."""
    stamp = utc_iso(T1)
    return Roster.from_upstream(
        CURRENT, HISTORICAL, COMMITTEE_FILE, MEMBERSHIP, as_of=stamp, clock=lambda: T1, committees_seen=stamp
    )


@cache
def committee_map() -> dict[str, dict[str, Any]]:
    text = Path(legislators.COMMITTEE_MAP_PATH).read_text(encoding="utf-8")
    return {entry["code"]: entry for entry in yaml.safe_load(text)["committees"]}


# --- the expected outcome of every row and report -------------------------------------------------
def lag_of(report: GoldenReport, row: GoldenRow) -> int | None:
    """Days from the trade to the filing date; None when the report dates the trade later."""
    if row.tx_date is None:
        return None
    days = (date.fromisoformat(report.filing_date) - date.fromisoformat(row.tx_date)).days
    return days if days >= 0 else None


def expected_reason(report: GoldenReport, row: GoldenRow, min_usd: float) -> str | None:
    """The first of the contract's rules that fires for the golden facts of ``row``; None: kept.
    The eighth rule (an amendment repeating a stored row) has no case among these reports."""
    if not in_office(report.bioguide, row.tx_date or report.filing_date):
        return NOT_MEMBER
    if row.tx_date is None or row.amount_min is None:
        return UNREADABLE
    if row.amount_max is not None and row.amount_max < row.amount_min:
        return UNREADABLE
    if row.tx_type == TX_EXCHANGE:
        return EXCHANGE
    if not row.equity:
        return NON_EQUITY
    if (report.name, row.row) in FUND_ROWS:
        return FUND
    if not row.ticker:
        return NO_TICKER
    if row.amount_max is not None and row.amount_max < min_usd:
        return BELOW_MIN
    return None


def expected_outcome(report: GoldenReport, min_usd: float) -> tuple[str, str | None, str]:
    """(disposition, kill reason, form type). A killed report takes the reason most of its rows
    share; no killed report of this set has a tie, so the tie-break never decides here."""
    if report.paper and not report.rows:
        return UNPARSED, "ptr_paper_unparsed", "PTR-paper"
    form = "PTR/A" if report.amendment > 0 or any(row.amended for row in report.rows) else "PTR"
    reasons = Counter(expected_reason(report, row, min_usd) for row in report.rows)
    if reasons[None]:
        return KEPT, None, form
    (first, n), *rest = reasons.most_common()
    assert not rest or rest[0][1] < n, f"{report.name}: a tie between kill reasons"
    return KILLED, first, form


def expected_live(report: GoldenReport, max_age_hours: float) -> bool:
    """Live: seen to appear between two polls, or stamped within the age limit when first seen
    (a day more for a stamp that is only a date). Everything else is history."""
    if report.name == HELD_BACK:
        return True
    limit = timedelta(hours=max_age_hours + (24 if report.precision == PRECISION_DATE else 0))
    return T1 - datetime.fromisoformat(report.published_at.replace("Z", "+00:00")) <= limit


def display_name(row: GoldenRow) -> str:
    """The asset name the brief shows: as reported, without a trailing ``[XX]`` code or ``(TICKER)``."""
    name = re.sub(r"\s*\[[A-Z0-9]{2}\]\s*$", "", " ".join(row.asset_name.split()))
    suffix = f"({row.ticker})"
    return name[: -len(suffix)].rstrip() if name.upper().endswith(suffix.upper()) else name


# --- the replays ------------------------------------------------------------------------------------
@dataclass
class Call:
    phase: str
    label: str
    url: str
    body: str
    headers: dict[str, str]


def search_answer(doc_ids: set[str]) -> bytes:
    """The House search answer listing exactly ``doc_ids``: their ``<tr>`` blocks of the 2026
    answer, verbatim and in the site's order, inside the frame of the site's empty answer."""
    rows = re.findall(
        r'[ \t]*<tr role="row">\s*<td.*?</tr>\r?\n', verbatim(HOUSE / "search" / "member_2026_all.html"), re.S
    )
    kept = [block for block in rows if re.search(r"/(\d+)\.pdf", block).group(1) in doc_ids]
    assert len(kept) == len(doc_ids)
    head, tail = verbatim(HOUSE / "search" / "member_2027_empty.html").split("<tbody>\r\n")
    return (head + "<tbody>\r\n" + "".join(kept) + tail).encode("utf-8")


def index_answer(year: int, doc_ids: set[str]) -> bytes:
    """The index ZIP of ``year`` holding the fixture TXT's header and its lines of ``doc_ids``."""
    text = house.read_index_zip((HOUSE / "index" / f"{year}FD.zip").read_bytes(), year)
    header, *lines = text.split(b"\r\n")
    kept = [line for line in lines if line and line.rsplit(b"\t", 1)[1].decode() in doc_ids]
    assert len(kept) == len(doc_ids)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{year}FD.txt", b"\r\n".join([header, *kept]) + b"\r\n")
    return out.getvalue()


def senate_answer(names: list[str]) -> bytes:
    """The Senate search JSON listing these reports, newest first, in the frame of a captured answer."""
    frame = load_json(SENATE / "search_30d_newest_first.json")
    rows = sorted(
        (list(BY_NAME[name].search_row) for name in names),
        key=lambda row: datetime.strptime(row[4], "%m/%d/%Y"),
        reverse=True,
    )
    frame.update(recordsTotal=len(rows), recordsFiltered=len(rows), data=rows)
    return json.dumps(frame).encode("utf-8")


def cookies_of(request: httpx.Request) -> dict[str, str]:
    return dict(pair.split("=", 1) for pair in request.headers.get("cookie", "").split("; ") if pair)


def html(status: int, body: bytes = b"", *cookies: str, **headers: str) -> httpx.Response:
    lines = [("Content-Type", "text/html; charset=utf-8"), *headers.items()]
    lines += [("Set-Cookie", cookie) for cookie in cookies]
    return httpx.Response(status, headers=lines, content=body)


class Sites:
    """The House Clerk, the Senate eFD gate and the roster files, replayed. Every request is logged
    with the pass it belongs to; a request to anything else is logged as unexpected."""

    def __init__(self, router: respx.MockRouter) -> None:
        self.phase = ""
        self.calls: list[Call] = []
        self.unexpected: list[str] = []
        house_docs: dict[int, set[str]] = {}
        for report in REPORTS:
            if report.source == SRC_HOUSE:
                house_docs.setdefault(report.index_year, set()).add(report.name)
        assert sorted(house_docs) == [2025, 2026]
        self.house_search = {2026: search_answer(house_docs[2026])}
        self.house_index = {year: index_answer(year, docs) for year, docs in house_docs.items()}
        self.index_modified = {
            year: header_of(f"{year}FD.zip.GET.200.headers.txt", "last-modified") for year in house_docs
        }
        self.pdfs = {(r.index_year, r.name): r.document for r in REPORTS if r.source == SRC_HOUSE}
        senate_names = [r.name for r in REPORTS if r.source == SRC_SENATE]
        self.senate_listing = {
            "first": senate_answer([name for name in senate_names if name != HELD_BACK]),
            "full": senate_answer(senate_names),
        }
        self.listing = "first"
        self.pages = {r.report_id: r.document for r in REPORTS if r.source == SRC_SENATE}
        self.sessions: set[str] = set()

        clerk = r"^https://disclosures-clerk\.house\.gov/public_disc/"
        router.post(house.SEARCH_URL).mock(side_effect=self._house_search)
        router.get(url__regex=clerk + r"financial-pdfs/(?P<year>\d{4})FD\.zip$").mock(
            side_effect=self._house_index
        )
        router.get(url__regex=clerk + r"ptr-pdfs/(?P<year>\d{4})/(?P<doc>\d+)\.pdf$").mock(
            side_effect=self._house_pdf
        )
        router.get(senate.HOME_URL).mock(side_effect=self._senate_home)
        router.post(senate.HOME_URL).mock(side_effect=self._senate_accept)
        router.get(senate.SEARCH_URL).mock(side_effect=self._senate_search_page)
        router.post(senate.DATA_URL).mock(side_effect=self._senate_data)
        router.get(
            url__regex=r"^https://efdsearch\.senate\.gov/search/view/(?:ptr|paper)/(?P<report_id>[^/]+)/$"
        ).mock(side_effect=self._senate_report)
        for name in legislators.SOURCE_FILES:
            router.get(legislators.BASE_URL + name).mock(side_effect=self._roster_file)
        router.route().mock(side_effect=self._anything_else)

    def _log(self, label: str, request: httpx.Request) -> None:
        headers = {name: value for name, value in request.headers.items() if name.lower() != "cookie"}
        self.calls.append(
            Call(self.phase, label, str(request.url), request.content.decode("utf-8", "replace"), headers)
        )

    # -- House Clerk ------------------------------------------------------------------------------------
    def _house_search(self, request: httpx.Request) -> httpx.Response:
        form = dict(parse_qsl(request.content.decode(), keep_blank_values=True))
        assert list(form) == ["FilingYear"], form  # the only field the client may send
        year = int(form["FilingYear"])
        self._log(f"house search {year}", request)
        return html(
            200, self.house_search.get(year) or (HOUSE / "search" / "member_2027_empty.html").read_bytes()
        )

    def _house_index(self, request: httpx.Request, year: str) -> httpx.Response:
        modified = self.index_modified[int(year)]
        since = request.headers.get("if-modified-since")
        if since is not None and parsedate_to_datetime(since) >= parsedate_to_datetime(modified):
            self._log(f"house index {year} (304)", request)
            return httpx.Response(304, headers={"Last-Modified": modified})
        self._log(f"house index {year}", request)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/x-zip-compressed", "Last-Modified": modified},
            content=self.house_index[int(year)],
        )

    def _house_pdf(self, request: httpx.Request, year: str, doc: str) -> httpx.Response:
        self._log(f"house pdf {doc}", request)
        dump = f"ptr_{doc}.pdf.GET.200.headers.txt"
        headers = {
            "Content-Type": "application/pdf",
            "Last-Modified": header_of(dump, "last-modified"),
            "ETag": header_of(dump, "etag"),
        }
        return httpx.Response(200, headers=headers, content=self.pdfs[(int(year), doc)].read_bytes())

    # -- Senate eFD (the gate as tests/test_senate.py replays it) ------------------------------------
    def _senate_home(self, request: httpx.Request) -> httpx.Response:
        self._log("senate agreement page", request)
        page = (SENATE / "home_agreement.html").read_bytes()
        return html(200, page, f"csrftoken={CSRF_VALUE}; Max-Age=31449600; Path=/; SameSite=Lax; Secure")

    def _senate_accept(self, request: httpx.Request) -> httpx.Response:
        self._log("senate agreement form", request)
        form = dict(parse_qsl(request.content.decode(), keep_blank_values=True))
        as_verified = (
            form
            == {"prohibition_agreement": "1", "csrfmiddlewaretoken": "x" * 64}  # the fixture page's token
            and request.headers.get("referer") == senate.HOME_URL
            and cookies_of(request).get("csrftoken") == CSRF_VALUE
        )
        if not as_verified:
            return html(403, (SENATE / "data_403_csrf_failed.html").read_bytes())
        self.sessions.add(SESSION_VALUE)
        session = f"sessionid={SESSION_VALUE}; HttpOnly; Path=/; SameSite=Strict; Secure"
        return html(302, b"", session, Location="/search/")

    def _senate_search_page(self, request: httpx.Request) -> httpx.Response:
        self._log("senate search page", request)
        if cookies_of(request).get("sessionid") not in self.sessions:
            return html(302, b"", Location="/search/home/")
        page = (SENATE / "search_form_page.html").read_bytes()
        return html(200, page, f"csrftoken={CSRF_VALUE}; Max-Age=31449600; Path=/; SameSite=Lax; Secure")

    def _senate_data(self, request: httpx.Request) -> httpx.Response:
        self._log("senate search", request)
        cookies = cookies_of(request)
        csrf_passes = (
            request.headers.get("referer", "").startswith(senate.BASE_URL + "/")
            and cookies.get("csrftoken") == CSRF_VALUE
            and request.headers.get("x-csrftoken") == CSRF_VALUE
        )
        if not csrf_passes:
            return html(403, (SENATE / "data_403_csrf_failed.html").read_bytes())
        if cookies.get("sessionid") not in self.sessions:
            return html(403, (SENATE / "data_403_agreement_required.txt").read_bytes())
        form = dict(parse_qsl(request.content.decode(), keep_blank_values=True))
        assert (form["start"], form["first_name"], form["last_name"]) == ("0", "", ""), form
        listing = self.senate_listing[self.listing]
        return httpx.Response(200, headers={"Content-Type": "application/json"}, content=listing)

    def _senate_report(self, request: httpx.Request, report_id: str) -> httpx.Response:
        self._log(f"senate report {report_id}", request)
        if cookies_of(request).get("sessionid") not in self.sessions:
            return html(302, b"", Location="/search/home/")
        if report_id not in self.pages:
            return html(302, b"", Location="/search/")
        return html(200, self.pages[report_id].read_bytes())

    # -- the roster, and anything else ------------------------------------------------------------------
    def _roster_file(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[1]
        self._log(f"roster {name}", request)
        headers = {"Content-Type": "application/json; charset=utf-8"}
        return httpx.Response(200, headers=headers, content=(ROSTER / name).read_bytes())

    def _anything_else(self, request: httpx.Request) -> httpx.Response:
        self.unexpected.append(f"{request.method} {request.url}")
        return httpx.Response(404, content=b"not replayed")


class Resolver:
    """Reference data answering from SIC_TEST_INPUTS (test inputs); notes what each pass asked."""

    def __init__(self) -> None:
        self.phase = ""
        self.asked: dict[str, list[str]] = {}

    async def __call__(self, ticker: str) -> dict[str, Any] | None:
        self.asked.setdefault(self.phase, []).append(ticker)
        sic = SIC_TEST_INPUTS.get(ticker)
        return None if sic is None else {"ticker": ticker, "sic": sic}


class Clock:
    def __init__(self) -> None:
        self.now = T1

    def __call__(self) -> datetime:
        return self.now


# --- the chain ---------------------------------------------------------------------------------------
@dataclass
class Chain:
    settings: Settings
    store: Store
    sites: Sites
    resolver: Resolver
    radar: dict[str, RunStats] = field(default_factory=dict)
    scored: dict[str, RunStats] = field(default_factory=dict)
    first: dict[str, Any] = field(default_factory=dict)  # every record after the first process
    second: dict[str, Any] = field(default_factory=dict)  # every record after the second process


def snapshot(store: Store) -> dict[str, Any]:
    """Every stored record of the chain (filings, rows, signals with their scores, alerts) and the
    two counts the terminal shows."""
    return {
        "filings": store.query("SELECT * FROM filings ORDER BY id"),
        "transactions": store.query("SELECT * FROM transactions ORDER BY id"),
        "signals": store.query("SELECT * FROM signals ORDER BY id"),
        "alerts": store.query("SELECT * FROM alerts ORDER BY id"),
        "funnel": store.funnel(),
        "history": store.history_counts(),
    }


async def one_process(chain: Chain, clock: Clock, phases: tuple[str, ...]) -> None:
    """One process of the desk: one HTTP layer, the bot with its default chamber clients and the
    real roster loader, and CONVERGENCE after every poll."""
    async with Http(chain.settings, chain.store, sleep=no_sleep) as http:
        ctx = Context(chain.settings, chain.store, http, now=clock)
        radar = CongressRadar(ctx, resolver=chain.resolver)
        scorer = Convergence(ctx)
        for phase in phases:
            clock.now = PASSES[phase]
            chain.sites.phase = chain.resolver.phase = phase
            chain.sites.listing = "first" if phase == "pass 1" else "full"
            chain.radar[phase] = await radar.run_once()
            chain.scored[phase] = await scorer.run_once()


@pytest.fixture(scope="module")
def chain(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Chain]:
    settings = Settings(
        user_agent=USER_AGENT,
        db_path=tmp_path_factory.mktemp("congress-e2e") / "desk.db",
        price_provider="none",
        congress_backfill_days=BACKFILL_DAYS,
        senate_accept_agreement=True,
    )
    store = Store(settings.db_path)
    clock = Clock()
    with respx.mock(assert_all_called=False) as router:
        built = Chain(settings=settings, store=store, sites=Sites(router), resolver=Resolver())
        run(one_process(built, clock, ("pass 1", "pass 2")))
        built.first = snapshot(store)
        run(one_process(built, clock, ("pass 3",)))
        built.second = snapshot(store)
    yield built
    store.close()


def stored_rows(chain: Chain) -> dict[int, list[dict[str, Any]]]:
    rows: dict[int, list[dict[str, Any]]] = {}
    for row in chain.second["transactions"]:
        rows.setdefault(row["filing_id"], []).append(row)
    return {filing_id: sorted(found, key=lambda r: r["seq"]) for filing_id, found in rows.items()}


def filing_of(chain: Chain, report: GoldenReport) -> dict[str, Any]:
    found = [
        f for f in chain.second["filings"] if (f["source"], f["ext_id"]) == (report.source, report.report_id)
    ]
    assert len(found) == 1, report.name
    return found[0]


def signal_sources(chain: Chain, signal: dict[str, Any]) -> tuple[GoldenReport, GoldenRow]:
    """The report and the golden row a stored signal comes from."""
    filing = next(f for f in chain.second["filings"] if f["id"] == signal["filing_ids"][0])
    report = BY_ID[(filing["source"], filing["ext_id"])]
    return report, next(row for row in report.rows if row.row == signal["details"]["row"])


# --- reports -----------------------------------------------------------------------------------------
@pytest.mark.senate_parser
def test_every_report_is_stored_once_with_the_outcome_its_golden_implies(chain: Chain) -> None:
    min_usd = chain.settings.congress_min_usd
    assert (min_usd, chain.settings.alert_max_age_hours) == (15_001.0, 48.0)
    assert len(chain.second["filings"]) == len(REPORTS) == 33  # 17 House, 16 Senate

    outcomes: Counter[tuple[str, str | None]] = Counter()
    for report in REPORTS:
        filing = filing_of(chain, report)
        payload = filing["payload"]
        disposition, reason, form_type = expected_outcome(report, min_usd)
        outcomes[(disposition, reason)] += 1
        assert (filing["disposition"], filing["kill_reason"], filing["form_type"]) == (
            disposition,
            reason,
            form_type,
        ), report.name
        assert (filing["actor_id"], filing["actor"]) == (report.bioguide, official_name(report.bioguide))
        match = payload["match"]
        assert (match["status"], tuple(match.get("rules", ())), "provisional" in match) == (
            "sitting",
            report.match_rules,
            False,
        ), report.name
        assert filing["url"] == report.url
        assert (filing["published_at"], payload["published_precision"]) == (
            report.published_at,
            report.precision,
        )
        assert (payload["filing_date"], payload["amendment"], payload["paper"]) == (
            report.filing_date,
            report.amendment,
            report.paper,
        ), report.name
        assert filing["n_rows"] == len(report.rows)
        assert filing["n_kept"] == sum(expected_reason(report, row, min_usd) is None for row in report.rows)
        if report.paper and report.source == SRC_HOUSE:
            # The golden says the scan has no text layer; the record says so instead of guessing rows.
            assert len(payload["warnings"]) == 1 and "no text layer" in payload["warnings"][0], report.name
        else:
            assert payload["warnings"] == [], report.name

    # The same counts written out; they follow from the goldens through the rules above.
    assert outcomes == {
        (KEPT, None): 7,
        (UNPARSED, "ptr_paper_unparsed"): 3,
        (KILLED, NON_EQUITY): 15,
        (KILLED, BELOW_MIN): 4,
        (KILLED, FUND): 1,
        (KILLED, NO_TICKER): 2,
        (KILLED, EXCHANGE): 1,
    }


@pytest.mark.senate_parser
def test_date_only_stamps_of_both_chambers_are_written_at_midnight_in_washington(chain: Chain) -> None:
    """docs/ARCHITECTURE.md: a filing known only by its date is stamped 00:00 U.S. Eastern. The House
    source writes that already; the Senate source writes midnight UTC and the bot rewrites it."""
    stamps = {r.name: filing_of(chain, r)["published_at"] for r in REPORTS if r.precision == PRECISION_DATE}
    assert stamps == {
        "8221321": "2026-02-09T05:00:00Z",  # EST
        "9116421": "2026-12-03T05:00:00Z",
        "paper_scanned_4_pages": "2026-08-21T04:00:00Z",  # EDT; the search lists it on 08/21/2026
    }


# --- rows -----------------------------------------------------------------------------------------
@pytest.mark.senate_parser
def test_every_row_carries_the_reason_the_rules_give_its_golden(chain: Chain) -> None:
    min_usd = chain.settings.congress_min_usd
    rows = stored_rows(chain)
    reasons: Counter[str | None] = Counter()
    for report in REPORTS:
        stored = rows.get(filing_of(chain, report)["id"], [])
        assert [row["details"]["row"] for row in stored] == [golden.row for golden in report.rows], (
            report.name
        )
        role = role_of(term_on(report.bioguide, report.filing_date, report.chamber))
        for row, golden in zip(stored, report.rows, strict=True):
            where = f"{report.name} row {golden.row}"
            reason = expected_reason(report, golden, min_usd)
            reasons[reason] += 1
            details = row["details"]
            assert (row["disposition"], row["kill_reason"]) == (KEPT if reason is None else KILLED, reason), (
                where
            )
            assert (row["tx_code"], row["direction"]) == (golden.tx_type, golden.direction), where
            assert row["ticker"] == (golden.ticker.upper() if golden.ticker else None), where
            assert (row["tx_date"], row["amount_min"], row["amount_max"]) == (
                golden.tx_date,
                golden.amount_min,
                golden.amount_max,
            ), where
            assert (row["owner"], row["asset_name"], row["asset_type"]) == (
                golden.owner,
                golden.asset_name,
                golden.asset_type_raw,
            ), where
            assert (row["actor_id"], row["actor"], row["actor_role"]) == (
                report.bioguide,
                official_name(report.bioguide),
                role,
            ), where
            assert (details["filing_status"] == "Amended") is golden.amended, where
            assert ("fund_why" in details) is (reason == FUND), where
            if reason == FUND:
                evidence = FUND_ROWS[(report.name, golden.row)]
                assert evidence == golden.asset_type_raw or evidence in golden.asset_name, where
            lag = lag_of(report, golden)
            assert details["lag_days"] == lag, where
            # A trade dated after the filing date: the report contradicts itself, and the row says so.
            assert ("date_problem" in details) is (lag is None and golden.tx_date is not None), where

    assert reasons == {None: 101, NON_EQUITY: 114, BELOW_MIN: 76, NO_TICKER: 10, FUND: 9, EXCHANGE: 4}
    assert sum(reasons.values()) == 314  # 223 House rows, 91 Senate rows


def test_the_one_self_contradicting_date_is_kept_as_written_and_named(chain: Chain) -> None:
    report = BY_NAME["20035563"]  # filed 2026-10-27; its row 32 is dated 2026-10-28
    row = stored_rows(chain)[filing_of(chain, report)["id"]][31]
    assert (row["details"]["row"], row["tx_date"], row["kill_reason"]) == ("32", "2026-10-28", BELOW_MIN)
    assert row["details"]["date_problem"] == (
        "the transaction date 2026-10-28 is after the filing date 2026-10-27: "
        "the report's own dates contradict each other"
    )


# --- history and live ------------------------------------------------------------------------------------
LIVE = {"20036867", "20038015", "ptr_municipal_bonds_self_and_spouse", HELD_BACK}


@pytest.mark.senate_parser
def test_live_reports_and_history_are_kept_apart_from_the_first_poll_on(chain: Chain) -> None:
    assert {r.name for r in REPORTS if expected_live(r, chain.settings.alert_max_age_hours)} == LIVE
    for report in REPORTS:
        filing = filing_of(chain, report)
        payload = filing["payload"]
        assert filing["is_backfill"] == (0 if report.name in LIVE else 1), report.name
        assert payload["first_seen_at"] == utc_iso(T2 if report.name == HELD_BACK else T1), report.name
        # Only the report a listing showed for the first time was seen to appear.
        assert payload["visible_at"] == (utc_iso(T2) if report.name == HELD_BACK else None), report.name

    funnel = chain.second["funnel"]
    assert (funnel["scanned"], funnel["kept"], funnel["killed"], funnel["unparsed"], funnel["errors"]) == (
        4,
        2,
        2,
        0,
        0,
    )
    assert funnel["kill_reasons"] == {BELOW_MIN: 1, NON_EQUITY: 1}
    for source in (SRC_HOUSE, SRC_SENATE):
        counted = funnel["by_source"][source]
        assert (counted["scanned"], counted[KEPT], counted[KILLED]) == (2, 1, 1)
    assert (funnel["signals"]["total"], funnel["signals"][SIG_KILLED], funnel["alerts"]["total"]) == (5, 5, 0)
    history = chain.second["history"]
    assert (history["by_source"][SRC_HOUSE], history["by_source"][SRC_SENATE]) == (15, 14)
    assert history["signals"] == 96  # 101 kept rows, of which 5 are in live reports

    first, second, third = (chain.radar[phase] for phase in PASSES)
    assert (first.scanned, first.kept, first.killed, first.unparsed, first.errors) == (3, 1, 2, 0, 0)
    assert first.kill_reasons == {BELOW_MIN: 1, NON_EQUITY: 1}
    assert first.signals == 97  # every kept row read in pass 1, history included
    assert (second.scanned, second.kept, second.killed, second.errors, second.signals) == (1, 1, 0, 0, 4)
    assert (third.scanned, third.errors, third.signals) == (0, 0, 0)
    assert first.note.startswith(
        "House: 2 new reports, 1 kept, 15 older stored as history; "
        "Senate: 1 new report, 0 kept, 14 older stored as history; "
    )
    assert second.note == "House: nothing new; Senate: 1 new report, 1 kept"
    assert third.note == "House: nothing new; Senate: nothing new"


@pytest.mark.senate_parser
def test_convergence_scores_live_signals_on_merit_and_calls_history_stale(chain: Chain) -> None:
    signals = chain.second["signals"]
    by_key = {signal["key"]: signal for signal in signals}
    assert len(signals) == 101
    live = []
    for signal in signals:
        report, _golden = signal_sources(chain, signal)
        assert signal["kind"] == KIND_CONGRESS_TRADE
        assert signal["is_backfill"] == (0 if report.name in LIVE else 1), signal["key"]
        assert (signal["status"], signal["rescore"]) == (SIG_KILLED, 0) and signal["score"] is not None
        if signal["is_backfill"]:
            assert signal["kill_reason"] == "stale_at_first_sight", signal["key"]
        else:
            live.append(signal["key"])
            assert signal["kill_reason"] == "score_below_threshold" and signal["score"] < 80, signal["key"]
    stt = f"{SRC_HOUSE}:20036867:1"
    smith = [f"{SRC_SENATE}:{BY_NAME[HELD_BACK].report_id}:{row}" for row in ("4", "3", "2", "1")]
    assert sorted(live) == sorted([stt, *smith])
    assert by_key[stt]["published_at"] == "2026-12-10T23:44:04Z"  # the PDF's Last-Modified
    assert all(by_key[key]["details"]["visible_at"] == utc_iso(T2) for key in smith)

    one, two, three = (chain.scored[phase] for phase in PASSES)
    assert (one.scanned, one.kept, one.killed) == (97, 0, 97)
    assert one.kill_reasons == {"stale_at_first_sight": 96, "score_below_threshold": 1}
    assert (two.scanned, two.kept, two.killed, two.kill_reasons) == (4, 0, 4, {"score_below_threshold": 4})
    assert three.scanned == 0
    assert chain.second["alerts"] == []


# --- the kept rows against the roster -----------------------------------------------------------------
@pytest.mark.senate_parser
def test_every_kept_row_names_the_member_role_committees_and_match_the_roster_implies(chain: Chain) -> None:
    roster = reference_roster()
    levels: Counter[str | None] = Counter()
    for signal in chain.second["signals"]:
        report, golden = signal_sources(chain, signal)
        details, where = signal["details"], signal["key"]
        term = term_on(report.bioguide, report.filing_date, report.chamber)

        assert (signal["actor"], signal["actor_role"]) == (official_name(report.bioguide), role_of(term)), (
            where
        )
        assert (details["bioguide"], details["chamber"]) == (report.bioguide, report.chamber), where
        assert details["member"] == member_detail(report.bioguide, term), where
        committees = expected_committees(report.bioguide, report.chamber)
        assert len(details["committees"]) == len(committees) and set(details["committees"]) == committees, (
            where
        )
        assert details["leadership"] == expected_leadership(
            report.bioguide, report.chamber, report.filing_date
        )

        assert (signal["subject"], signal["subject_name"], signal["direction"]) == (
            golden.ticker,
            display_name(golden),
            golden.direction,
        ), where
        assert (signal["amount_min"], signal["amount_max"], signal["event_time"]) == (
            golden.amount_min,
            golden.amount_max,
            golden.tx_date,
        ), where
        assert (signal["official_url"], signal["published_at"]) == (report.url, report.published_at), where
        assert (details["owner"], details["filing_date"], details["lag_days"]) == (
            golden.owner,
            report.filing_date,
            lag_of(report, golden),
        ), where

        # The sector: from the test's table when the resolver was asked for the ticker in the pass
        # that read the report, else unknown, with the reason the record gives.
        phase = "pass 2" if report.name == HELD_BACK else "pass 1"
        match = details["committee_match"]
        if golden.ticker in chain.resolver.asked.get(phase, []):
            sic = SIC_TEST_INPUTS.get(golden.ticker)
            assert (details["sic"], details["sector"]) == (sic, sector_for_sic(sic)), where
            missing = None if sic else f"the reference data has no issuer for the ticker {golden.ticker}"
        else:
            assert (details["sic"], details["sector"]) == (None, None), where
            missing = BUDGET_WHY
        if missing is not None:
            assert (match["level"], match["committee"], match["why"]) == (None, None, missing), where
            levels["sector unknown"] += 1
            continue

        # The roster's answer, asked here of a roster built straight from the fixture files, for the
        # seats the committee file gives this legislator in this chamber.
        member = roster.get(report.bioguide)
        assert member is not None
        seats = tuple(seat for seat in member.seats if seat.code in committees)
        expected = roster.committee_match(
            replace(member, chamber=report.chamber, seats=seats), sector=details["sector"], sic=details["sic"]
        )
        assert match == expected, where
        levels[match["level"]] += 1
        assert match["sector"] == SECTORS[details["sector"]]
        if match["level"] is not None:
            entry = committee_map()[match["committee"]]
            assert match["committee"] in committees and match["level"] == entry["level"], where
            assert match["committee_name"] == committee_records()[match["committee"]][1], where
            if match["level"] == LEVEL_SPECIFIC:
                assert details["sector"] in entry["sectors"], where

    # Every kind of answer occurs: a committee with jurisdiction over the sector, an economy-wide one,
    # seats without jurisdiction, and an unknown sector.
    assert levels[LEVEL_SPECIFIC] and levels[LEVEL_BROAD] and levels[None] and levels["sector unknown"], (
        levels
    )
    asked = chain.resolver.asked
    # Pass 1 asks 30 times: the one live ticker (STT), then history up to the 30 lookups history may
    # use (40 per pass, 10 of them kept back for live rows). Pass 2 asks for the two tickers it reads.
    assert len(asked["pass 1"]) == len(set(asked["pass 1"])) == 30 and asked["pass 1"][0] == "STT"
    assert sorted(asked["pass 2"]) == ["DXCM", "PODD"] and "pass 3" not in asked


@pytest.mark.senate_parser
def test_the_lookups_left_out_are_counted_in_the_run_note(chain: Chain) -> None:
    left_out = {
        signal["subject"]
        for signal in chain.second["signals"]
        if signal["details"]["committee_match"]["why"] == BUDGET_WHY
    }
    # A symbol printed in front of the asset name of a row without a ticker is looked up under the
    # same limit before it may be taken as the ticker.
    hinted = {
        row["details"]["source_details"]["ticker_in_name"]
        for row in chain.second["transactions"]
        if str(row["details"].get("ticker_why", "")).endswith(BUDGET_WHY)
    }
    assert left_out and hinted  # the first pass reads 96 kept rows of history, more tickers than the budget
    assert chain.radar["pass 1"].note.endswith(
        f"reference data: the limit of 40 lookups per run was reached, {len(left_out | hinted)} tickers not "
        "looked up"
    )


@pytest.mark.senate_parser
def test_a_symbol_printed_in_front_of_an_asset_name_is_looked_up_and_the_row_says_why_it_was_not_taken(
    chain: Chain,
) -> None:
    """docs/sources/senate.md 6.3: four Senate stock rows print the symbol in front of the name and
    leave the ticker column empty; the Senate source offers it as ``ticker_in_name``. The bot takes
    it as the ticker only when the reference data confirms it under a registered name that agrees
    with the rest of the name. This test's reference data answers with industry codes only
    (SIC_TEST_INPUTS), so no symbol is confirmed, and every such row says why."""
    why = {
        row["details"]["source_details"]["ticker_in_name"]: (row["kill_reason"], row["details"]["ticker_why"])
        for row in chain.second["transactions"]
        if "ticker_in_name" in (row["details"].get("source_details") or {})
    }
    start = "the asset name begins with {0}, which the reference data does not confirm as a ticker: "
    assert why == {
        "ORCL": (
            NO_TICKER,
            start.format("ORCL") + "not looked up: the row is not kept, so no reference "
            "request was spent on it",
        ),  # below the minimum
        "GOOGL": (NO_TICKER, start.format("GOOGL") + BUDGET_WHY),
        "AAPL": (
            NO_TICKER,
            start.format("AAPL") + "its answer for AAPL names no registrant (no CIK, no registered name)",
        ),
        "EA": (NO_TICKER, start.format("EA") + BUDGET_WHY),
    }


@pytest.mark.senate_parser
def test_the_rows_of_an_amendment_whose_original_is_not_on_file_are_never_alerted(chain: Chain) -> None:
    """ptr_amendment_2 amends a report the look-back window does not reach (docs/sources/senate.md:
    most Senate amendments do): its rows cannot be compared with the original, so they are kept as
    history whatever the clock says."""
    report = BY_NAME["ptr_amendment_2"]
    assert report.amendment > 0
    kept = [row for row in stored_rows(chain)[filing_of(chain, report)["id"]] if row["disposition"] == KEPT]
    assert kept and {row["details"]["history_why"] for row in kept} == {
        "a row of an amendment that matches no kept row on file: whether it is a new trade cannot be "
        "told, so it is kept as history and never alerted"
    }
    keys = {f"{SRC_SENATE}:{report.report_id}:{row['details']['row']}" for row in kept}
    signals = [signal for signal in chain.second["signals"] if signal["key"] in keys]
    assert len(signals) == len(kept) and {signal["is_backfill"] for signal in signals} == {1}


# --- briefs --------------------------------------------------------------------------------------------
def expected_lines(signal: dict[str, Any], report: GoldenReport, golden: GoldenRow) -> list[str]:
    """The five lines of the brief, plain text, from the source documents; only the score and its
    reasons are computed values, read from the stored score."""
    term = term_on(report.bioguide, report.filing_date, report.chamber)
    match = signal["details"]["committee_match"]
    who = f"WHO: {official_name(report.bioguide)} ({role_of(term)})"
    if match["level"] == LEVEL_SPECIFIC:
        jurisdiction = SECTORS[signal["details"]["sector"]]
        who += f" - {committee_records()[match['committee']][1]}, jurisdiction over {jurisdiction}"
    lag = lag_of(report, golden)
    verb = "BUY" if golden.direction == DIR_BUY else "SELL"
    return [
        f"CONGRESS {verb} · {golden.ticker} - {display_name(golden)} · score {float(signal['score']):g}/100",
        f"{who}; owner: {golden.owner}",
        f"SIZE: {money(golden.amount_min)} - {money(golden.amount_max)} (range as disclosed); "
        "entry price not disclosed in PTRs" + ("; option" if golden.option else ""),
        f"WHY: {plain(top_reasons(signal['score_detail']))} | traded {golden.tx_date}, disclosed "
        f"{report.filing_date} ({lag} day{'' if lag == 1 else 's'} after)",
        f"FILING: {report.url}",
    ]


@pytest.mark.senate_parser
def test_the_briefs_show_only_values_from_the_source_documents(chain: Chain) -> None:
    briefs: dict[str, list[str]] = {}
    clipped: set[tuple[str, int]] = set()
    for signal in chain.second["signals"]:
        if signal["is_backfill"]:
            continue
        report, golden = signal_sources(chain, signal)
        markdown = build_brief(chain.store.get_signal(signal["id"])).split("\n")
        shown = [plain(line) for line in markdown]
        briefs[signal["key"]] = shown
        lines = zip(shown, markdown, expected_lines(signal, report, golden), strict=True)
        for n, (line, raw, expected) in enumerate(lines):
            if raw.endswith("...") and len(expected) > len(line):  # cut at the brief's line limit
                assert len(raw) > MAX_LINE - 5 and expected.startswith(line[:-3]), (
                    signal["key"],
                    line,
                    expected,
                )
                clipped.add((signal["key"], n))
            else:
                assert line == expected, (signal["key"], line, expected)

        # Inside the computed reasons, every amount, day count and owner comes from the report.
        components = {c["code"]: c for c in signal["score_detail"]["components"]}
        assert set(components) <= {"base", "amount", "committee", "freshness", "owner"}, signal["key"]
        assert (
            components["amount"]["reason"]
            == f"disclosed range {money(golden.amount_min)}-{money(golden.amount_max)}"
        )
        assert components["freshness"]["reason"] == f"disclosed {lag_of(report, golden)} days after the trade"
        if "owner" in components:  # a component worth 0 points (a spouse's trade) is not listed
            assert components["owner"]["reason"] == f"owner: {golden.owner}"
        match = signal["details"]["committee_match"]
        if match["level"] == LEVEL_SPECIFIC:
            assert components["committee"]["reason"] == f"sits on {match['committee_name']}: {match['why']}"
        elif match["level"] == LEVEL_BROAD:
            assert (
                components["committee"]["reason"]
                == f"sits on {match['committee_name']} (economy-wide jurisdiction)"
            )
        else:
            assert "committee" not in components

    stt = briefs[f"{SRC_HOUSE}:20036867:1"]
    assert stt[1:3] == [
        "WHO: Jake Auchincloss (Rep. MA-4 (D)); owner: spouse",
        "SIZE: $50,001 - $100,000 (range as disclosed); entry price not disclosed in PTRs",
    ]
    assert stt[4] == "FILING: https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20036867.pdf"
    smith = briefs[f"{SRC_SENATE}:{BY_NAME[HELD_BACK].report_id}:4"]
    assert smith[1] == (
        "WHO: Tina Smith (Sen. MN (D)) - Senate Committee on Finance, Subcommittee on Health Care, "
        "jurisdiction over pharmaceuticals, biotech, medical devices and health services; owner: spouse"
    )
    # Only WHY lines are long enough to be cut, and only where a committee's sentence fills them.
    assert {n for _key, n in clipped} <= {3}
    assert {key for key, _n in clipped} <= {key for key in briefs if key.startswith(SRC_SENATE)}


# --- twice -------------------------------------------------------------------------------------------------
@pytest.mark.senate_parser
def test_a_second_process_over_the_same_answers_changes_nothing_and_asks_only_for_the_listings(
    chain: Chain,
) -> None:
    assert chain.second == chain.first
    # The House client keeps when it last asked for the index in the store and asks again only
    # when that answer is 12 hours old (sources/house.py, HouseClerk.discover), so a new process
    # 40 minutes on asks for the search alone.
    assert [call.label for call in chain.sites.calls if call.phase == "pass 3"] == [
        "house search 2026",
        "senate search",
    ]
    assert chain.radar["pass 3"].requests == 2


# --- requests ---------------------------------------------------------------------------------------------
@pytest.mark.senate_parser
def test_the_requests_are_the_listings_documents_and_roster_and_carry_no_name(chain: Chain) -> None:
    sites = chain.sites
    assert sites.unexpected == []
    first = Counter(" ".join(call.label.split(" ")[:2]) for call in sites.calls if call.phase == "pass 1")
    assert first == {
        "house search": 2,  # 2026, and 2025 (the previous year is looked at once a day)
        "house index": 2,
        "house pdf": 17,
        "senate agreement": 2,  # the page, then the form
        "senate search": 1,
        "senate report": 15,
        "roster legislators-current.json": 1,
        "roster legislators-historical.json": 1,
        "roster committees-current.json": 1,
        "roster committee-membership-current.json": 1,
    }
    assert chain.radar["pass 1"].requests == 43
    assert [call.label for call in sites.calls if call.phase == "pass 2"] == [
        "house search 2026",
        "senate search",
        f"senate report {BY_NAME[HELD_BACK].report_id}",
    ]
    assert chain.radar["pass 2"].requests == 3

    assert {call.headers.get("user-agent") for call in sites.calls} == {USER_AGENT}
    surnames = {PEOPLE[report.bioguide]["name"]["last"] for report in REPORTS}
    pattern = re.compile(r"\b(?:" + "|".join(re.escape(name) for name in surnames) + r")\b", re.IGNORECASE)
    for call in sites.calls:
        sent = " ".join([call.url, call.body, *call.headers.values()])
        assert not pattern.search(sent), call.label
