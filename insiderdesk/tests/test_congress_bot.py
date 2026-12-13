"""CONGRESS RADAR: every report ends in one disposition, every row in one rule, and only a trade
in a single company's stock or option, made by a legislator in office and reaching the minimum,
becomes a signal.

Everything here is offline. The two chambers' sources, the roster, the reference data and the
price helper are small fakes built in this file against the contracts in ``sources/ptr.py`` and
``sources/legislators.py``; the store is a real one on a temporary file and the clock is pinned
through ``Context.now``. Names, tickers and report ids are invented.
"""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
import respx

import insiderdesk.sources as sources_package
from helpers import FIXTURES, no_sleep, run
from insiderdesk.bots import congress, convergence
from insiderdesk.bots.base import Context
from insiderdesk.bots.congress import CongressRadar, RosterUnavailable
from insiderdesk.bots.convergence import Convergence
from insiderdesk.briefing import build_brief, plain
from insiderdesk.config import Settings
from insiderdesk.http import ConfigurationError, HostBlocked, Http, HTTPError
from insiderdesk.models import (
    BOT_CONGRESS,
    DIR_BUY,
    DIR_OTHER,
    DIR_SELL,
    ERROR,
    KEPT,
    KILL_REASONS,
    KILLED,
    KIND_CONGRESS_TRADE,
    SRC_HOUSE,
    SRC_SENATE,
    UNPARSED,
    RunStats,
)
from insiderdesk.sectors import SECTORS
from insiderdesk.sources import prices
from insiderdesk.sources.legislators import (
    CHAMBER_HOUSE,
    CHAMBER_SENATE,
    LEVEL_BROAD,
    LEVEL_SPECIFIC,
    MATCH_AMBIGUOUS,
    MATCH_FORMER,
    MATCH_SITTING,
    MATCH_UNKNOWN,
    Member,
    MemberMatch,
    Seat,
)
from insiderdesk.sources.ptr import (
    ASSET_OPTION,
    ASSET_OTHER,
    ASSET_STOCK,
    OWNER_JOINT,
    OWNER_SELF,
    OWNER_SPOUSE,
    PRECISION_DATE,
    PRECISION_MINUTE,
    TX_EXCHANGE,
    TX_PURCHASE,
    TX_SALE_FULL,
    TX_SALE_PARTIAL,
    PtrReport,
    PtrRow,
    ReportRef,
)
from insiderdesk.store import SIG_KILLED, SIG_NEW, SIG_PASSED, Store
from insiderdesk.timeutil import parse_date, parse_iso

# --- the invented world ------------------------------------------------------------------------------
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)  # a Thursday, 10:00 in Washington
T0 = "2026-12-10T15:00:00Z"
LIVE = "2026-12-09T19:30:00Z"  # filed 19.5 hours before NOW: inside ALERT_MAX_AGE_HOURS (48)
OLD = "2026-12-01T15:00:00Z"  # filed nine days before NOW: history at first sight
SENATE_OFF = "agreement not accepted"
SENATE_ID = "9f1c2d3e-0a1b-4c2d-8e3f-112233445566"
LOW, CAP = 1_001.0, 15_000.0  # the bracket under CONGRESS_MIN_USD (15,001)

ARMED = Seat("HSAS", "House Committee on Armed Services", title="Chair", side="majority", rank=1)
SEAPOWER = Seat("HSAS28", "Subcommittee on Seapower and Projection Forces", parent="HSAS", side="majority")
WAYS = Seat("HSWM", "House Committee on Ways and Means", side="majority", rank=12)
BANKING = Seat("SSBK", "Senate Committee on Banking", title="Ranking Member", side="minority", rank=1)

WHITFIELD = Member(
    bioguide="W000901",
    name="Dana Whitfield",
    first="Dana",
    last="Whitfield",
    chamber=CHAMBER_HOUSE,
    state="TX",
    district="7",
    party="R",
    seats=(ARMED, SEAPOWER, WAYS),
)
OKAFOR = Member(
    bioguide="O000902",
    name="James Okafor",
    first="James",
    last="Okafor",
    chamber=CHAMBER_SENATE,
    state="GA",
    party="D",
    seats=(BANKING,),
    leadership="Senate Majority Whip",
)
LINDQVIST = Member(  # left the House on 2026-11-15
    bioguide="L000903",
    name="Maren Lindqvist",
    first="Maren",
    last="Lindqvist",
    chamber=CHAMBER_HOUSE,
    state="AK",
    district="AL",
    party="R",
    seats=(WAYS,),
)
RAMAN = Member(  # sworn in after the roster snapshot was taken: unknown until a test adds her
    bioguide="R000904",
    name="Priya Raman",
    first="Priya",
    last="Raman",
    chamber=CHAMBER_HOUSE,
    state="NJ",
    district="11",
    party="D",
)

ISSUERS: dict[str, dict[str, Any]] = {
    "ACME": {
        "ticker": "ACME",
        "cik": "0000999001",
        "name": "Acme Robotics Inc",
        "sic": "3812",
        "sic_description": "Search, Detection, Navigation, Guidance Systems",
        "sector": "defense",
        "exchange": "NYSE",
    },
    "BOLT": {  # no sector on the row: the bot derives it from the SIC code
        "ticker": "BOLT",
        "cik": "0000999002",
        "name": "Bolt Savings Bancorp",
        "sic": "6022",
        "sic_description": "State Commercial Banks",
        "sector": None,
        "exchange": "Nasdaq",
    },
    "FNDX": {
        "ticker": "FNDX",
        "cik": "0000999003",
        "name": "Pooled Income Shares",
        "sic": "6726",
        "sic_description": "Unit Investment Trusts",
        "sector": None,
        "exchange": "NYSE",
    },
    "ODDX": {
        "ticker": "ODDX",
        "cik": "0000999004",
        "name": "Odd Lot Holdings",
        "sic": "9995",
        "sic_description": "Non-Operating Establishments",
        "sector": None,
        "exchange": None,
    },
}

ARMED_MATCH = {
    "level": LEVEL_SPECIFIC,
    "committee": "HSAS",
    "committee_name": "House Committee on Armed Services",
    "sector": "defense and aerospace",
    "why": "House Committee on Armed Services has jurisdiction over defense and aerospace",
    "chair_or_ranking": True,
    "title": "Chair",
}
NOT_IN_OFFICE = {"level": None, "why": "not in office any more: no committee seats"}
NO_ASSIGNMENTS = "Committee assignments for the 119th Congress are not published yet."  # the roster's words


class Clock:
    """The pinned clock handed to the bot as ``Context.now``."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **step: float) -> None:
        self.now += timedelta(**step)

    @property
    def stamp(self) -> str:
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeRoster:
    """The roster contract over four invented legislators. Filers are recognised by the name the
    source prints; terms are inclusive date ranges (no entry: in office on every day).

    Where the bot can tell, this behaves as ``legislators.Roster`` does: ``congress`` is always a
    number, ``in_office`` is False for an id it does not know and raises ValueError for a day that
    is not a date, a provisional answer is the roster module's own ``MemberMatch`` with
    ``provisional=True`` and status ``former``, and ``committee_match`` gives the same block with
    the same ``level``, ``sector`` and ``None`` fields for an unknown sector, a member without
    seats and a roster without committee assignments (its ``why`` sentences are shorter)."""

    def __init__(self, members: Iterable[Member] = (WHITFIELD, OKAFOR, LINDQVIST)) -> None:
        self.congress = 119
        self.as_of: str | None = "2026-12-10T12:00:00Z"
        self.has_committees = True
        self.today = NOW.date()
        self.people = {m.bioguide: m for m in members}
        self.printed = {
            "Hon. Dana Whitfield": "W000901",
            "James Okafor": "O000902",
            "Hon. Maren Lindqvist": "L000903",
            "Hon. Priya Raman": "R000904",
        }
        self.terms: dict[str, list[tuple[str, str]]] = {"L000903": [("2023-01-03", "2026-11-15")]}
        self.ambiguous: set[str] = set()
        self.provisional: set[str] = set()  # printed names whose current term is not published yet
        self.specific = {"HSAS": "defense", "SSBK": "financials"}
        self.broad = {"HSWM"}
        self.asked_about: list[str] = []

    def get(self, bioguide: str) -> Member | None:
        return self.people.get(bioguide)

    def members(self) -> list[Member]:
        return [m for m in self.people.values() if self.in_office(m.bioguide, self.today)]

    def in_office(self, bioguide: str, day: date | str) -> bool:
        when = day if isinstance(day, date) else parse_date(day)
        if when is None:
            raise ValueError(f"not a date: {day!r}")
        if bioguide not in self.people:
            return False
        text = when.isoformat()
        terms = self.terms.get(bioguide)
        return terms is None or any(start <= text <= end for start, end in terms)

    def match(self, ref: ReportRef, report: PtrReport | None = None) -> MemberMatch:
        self.asked_about.append(ref.report_id)
        name = (report.filer_name if report is not None else "") or ref.filer_name
        if name in self.ambiguous:
            return MemberMatch(MATCH_AMBIGUOUS, None, f"two legislators are called {name}")
        member = self.people.get(self.printed.get(name, ""))
        if member is None:
            return MemberMatch(MATCH_UNKNOWN, None, f"no legislator in the roster is called {name}")
        day = ref.filing_date or self.today.isoformat()
        if self.in_office(member.bioguide, day):
            return MemberMatch(
                MATCH_SITTING, member, f"the name {name} belongs to {member.bioguide}, in office on {day}"
            )
        how = f"the name {name} belongs to {member.bioguide}, not in office on {day}"
        if name in self.provisional:
            return MemberMatch(
                MATCH_FORMER, member, f"{how} by the published terms, but still listed", provisional=True
            )
        return MemberMatch(MATCH_FORMER, member, how)

    def committee_match(
        self, member: Member, *, sector: str | None, sic: str | None = None
    ) -> dict[str, Any]:
        nothing = {
            "level": None,
            "committee": None,
            "committee_name": None,
            "sector": SECTORS.get(sector or ""),
            "chair_or_ranking": False,
            "title": None,
        }
        if sector is None:
            return {**nothing, "why": "no sector was given"}
        if not self.has_committees:
            return {**nothing, "why": NO_ASSIGNMENTS}
        if not member.seats:
            return {**nothing, "why": f"the roster lists no committee seats for {member.name}"}
        label = SECTORS[sector]
        for seat in member.seats:
            if self.specific.get(seat.code) == sector:
                return {
                    "level": LEVEL_SPECIFIC,
                    "committee": seat.code,
                    "committee_name": seat.name,
                    "sector": label,
                    "why": f"{seat.name} has jurisdiction over {label}",
                    "chair_or_ranking": seat.title in ("Chair", "Ranking Member"),
                    "title": seat.title,
                }
        for seat in member.seats:
            if seat.code in self.broad:
                return {
                    "level": LEVEL_BROAD,
                    "committee": seat.code,
                    "committee_name": seat.name,
                    "sector": label,
                    "why": f"{seat.name} has economy-wide jurisdiction",
                    "chair_or_ranking": seat.title in ("Chair", "Ranking Member"),
                    "title": seat.title,
                }
        return {**nothing, "why": f"no committee of {member.name} oversees {label}"}

    def describe(self) -> dict[str, Any]:
        return {
            "congress": self.congress,
            "as_of": self.as_of,
            "members": len(self.members()),
            "with_committees": sum(1 for m in self.members() if m.seats),
            "source": "invented for the tests",
        }


class FakeSource:
    """A ``PtrSource`` whose listing and reports are set by the test."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.on: tuple[bool, str] = (True, "")
        self.listing: list[ReportRef] = []
        self.outcomes: dict[str, PtrReport | Exception] = {}
        self.discover_error: Exception | None = None
        self.pauses_on: set[str] = set()  # fetching one of these switches the source off, as a refusal does
        self.asked_since: list[date] = []
        self.fetched: list[str] = []

    def add(self, *reports: PtrReport) -> None:
        for item in reports:
            self.listing.append(item.ref)
            self.outcomes[item.ref.report_id] = item

    def break_report(self, of: ReportRef, error: Exception) -> None:
        if of not in self.listing:
            self.listing.append(of)
        self.outcomes[of.report_id] = error

    def enabled(self) -> tuple[bool, str]:
        return self.on

    async def discover(self, since: date) -> list[ReportRef]:
        self.asked_since.append(since)
        if self.discover_error is not None:
            raise self.discover_error
        return list(self.listing)

    async def fetch(self, ref: ReportRef) -> PtrReport:
        self.fetched.append(ref.report_id)
        if ref.report_id in self.pauses_on:
            self.on = (False, "paused for 30 minutes after a refusal")
        outcome = self.outcomes[ref.report_id]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeResolver:
    """Reference data: ``async (ticker) -> row | None``, counting what it is asked."""

    def __init__(self) -> None:
        self.known = dict(ISSUERS)
        self.error: Exception | None = None
        self.calls: list[str] = []

    async def __call__(self, ticker: str) -> dict[str, Any] | None:
        self.calls.append(ticker)
        if self.error is not None:
            raise self.error
        return self.known.get(ticker)


class FakePricer:
    """The price helper: ``async (ticker, trade date) -> answer | None``. A ticker without an entry
    gets a plain quote; an entry of ``None`` means "no price"."""

    def __init__(self) -> None:
        self.known: dict[str, dict[str, Any] | None] = {}
        self.error: Exception | None = None
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, ticker: str, tx_date: str) -> dict[str, Any] | None:
        self.calls.append((ticker, tx_date))
        if self.error is not None:
            raise self.error
        if ticker in self.known:
            return self.known[ticker]
        return {"date": tx_date, "close": 50.0, "last": 55.0, "source": "fake prices"}


class FakeLoader:
    """The roster loader: ``async () -> roster``, counting its calls."""

    def __init__(self, roster: FakeRoster, clock: Clock) -> None:
        self.roster = roster
        self.clock = clock
        self.error: Exception | None = None
        self.calls: list[datetime] = []

    async def __call__(self) -> FakeRoster:
        self.calls.append(self.clock.now)
        if self.error is not None:
            raise self.error
        return self.roster


@dataclass
class Desk:
    """One bot with everything it depends on replaced by the fakes above."""

    bot: CongressRadar
    clock: Clock
    store: Store
    http: Http
    house: FakeSource
    senate: FakeSource
    roster: FakeRoster
    loader: FakeLoader
    resolver: FakeResolver
    pricer: FakePricer

    def go(self) -> RunStats:
        return run(self.bot.run_once())

    def later(self, **step: float) -> RunStats:
        """Move the clock (by default past both poll intervals) and run again."""
        self.clock.advance(**(step or {"seconds": 900}))
        return self.go()

    def filing(self, report_id: str, source: str = SRC_HOUSE) -> dict[str, Any]:
        found = self.store.find_filing(source, report_id)
        assert found is not None, f"no filing stored for {source}:{report_id}"
        return found

    def rows(self, report_id: str, source: str = SRC_HOUSE) -> list[dict[str, Any]]:
        return self.store.filing_rows(self.filing(report_id, source)["id"])

    def signal(self, report_id: str, row_id: str = "1", source: str = SRC_HOUSE) -> dict[str, Any] | None:
        return self.store.find_signal(KIND_CONGRESS_TRADE, f"{source}:{report_id}:{row_id}")

    def score(self) -> RunStats:
        """Let CONVERGENCE score whatever is waiting, on this desk's clock."""
        return run(Convergence(self.bot.ctx).run_once())


def desk(
    settings: Settings,
    store: Store,
    *,
    senate: bool = False,
    own_resolver: bool = True,
    own_pricer: bool = False,
    now: datetime = NOW,
) -> Desk:
    """A bot over two fake chambers. The Senate is off unless asked for (as it is until its
    agreement is accepted); the price helper is used only with ``own_pricer``."""
    clock = Clock(now)
    house, upper = FakeSource(SRC_HOUSE), FakeSource(SRC_SENATE)
    if not senate:
        upper.on = (False, SENATE_OFF)
    roster, resolver, pricer = FakeRoster(), FakeResolver(), FakePricer()
    loader = FakeLoader(roster, clock)
    http = Http(settings, store, sleep=no_sleep, retries=0)
    bot = CongressRadar(
        Context(settings=settings, store=store, http=http, now=clock),
        sources=[house, upper],
        roster_loader=loader,
        resolver=resolver if own_resolver else None,
        pricer=pricer if own_pricer else None,
    )
    return Desk(bot, clock, store, http, house, upper, roster, loader, resolver, pricer)


def ref(
    report_id: str = "20039001",
    *,
    source: str = SRC_HOUSE,
    filer: str | None = None,
    filed: str | None = "2026-12-09",
    **more: Any,
) -> ReportRef:
    pages = {
        SRC_HOUSE: "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/{}.pdf",
        SRC_SENATE: "https://efdsearch.senate.gov/search/view/ptr/{}/",
    }
    printed = filer or ("Hon. Dana Whitfield" if source == SRC_HOUSE else "James Okafor")
    return ReportRef(
        source=source,
        report_id=report_id,
        url=pages[source].format(report_id),
        filer_name=printed,
        filing_date=filed,
        **more,
    )


def row(
    row_id: str = "1",
    *,
    ticker: str | None = "ACME",
    name: str = "Acme Robotics Inc - Common Stock",
    asset: str = ASSET_STOCK,
    raw: str = "ST",
    tx: str | None = TX_PURCHASE,
    on: str | None = "2026-12-03",
    low: float | None = 100_001.0,
    high: float | None = 250_000.0,
    owner: str | None = OWNER_SELF,
    notified: str | None = None,
    comment: str | None = None,
    details: dict[str, Any] | None = None,
) -> PtrRow:
    """One PTR line; the defaults describe a purchase that every rule lets through."""
    printed_type = {TX_PURCHASE: "P", TX_SALE_FULL: "S", TX_SALE_PARTIAL: "S (partial)", TX_EXCHANGE: "E"}
    printed_owner = {OWNER_SELF: "", OWNER_SPOUSE: "SP", OWNER_JOINT: "JT"}
    if low is None:
        amount = ""
    elif high is None:
        amount = f"Over ${low - 1:,.0f}"
    else:
        amount = f"${low:,.0f} - ${high:,.0f}"
    return PtrRow(
        row=row_id,
        tx_date=on,
        owner=owner,
        owner_raw=printed_owner.get(owner or "", ""),
        ticker=ticker,
        asset_name=name,
        asset_type=asset,
        asset_type_raw=raw,
        tx_type=tx,
        tx_type_raw=printed_type.get(tx or "", "?"),
        amount_min=low,
        amount_max=high,
        amount_raw=amount,
        notified_date=notified,
        comment=comment,
        details=dict(details or {}),
    )


def report(
    of: ReportRef,
    rows: list[PtrRow] | None = None,
    *,
    filed_at: str | None = LIVE,
    precision: str = PRECISION_MINUTE,
    **more: Any,
) -> PtrReport:
    return PtrReport(
        ref=of,
        filer_name=of.filer_name,
        filed_at=filed_at,
        filed_precision=precision,
        rows=list(rows or []),
        **more,
    )


def by_senator(report_id: str = SENATE_ID, **more: Any) -> ReportRef:
    return ref(report_id, source=SRC_SENATE, **more)


def plant(monkeypatch: pytest.MonkeyPatch, name: str, module: types.ModuleType | None) -> None:
    """Make ``insiderdesk.sources.<name>`` be ``module`` for one test; ``None`` makes importing it
    fail. The tests therefore do not depend on which optional source modules exist."""
    monkeypatch.setitem(sys.modules, f"insiderdesk.sources.{name}", module)
    if module is None:
        monkeypatch.delattr(sources_package, name, raising=False)
    else:
        monkeypatch.setattr(sources_package, name, module, raising=False)


def module(name: str, **attributes: Any) -> types.ModuleType:
    made = types.ModuleType(f"insiderdesk.sources.{name}")
    for key, value in attributes.items():
        setattr(made, key, value)
    return made


def counts(stats: RunStats) -> tuple[int, int, int, int, int, int]:
    return stats.scanned, stats.kept, stats.killed, stats.unparsed, stats.errors, stats.signals


def snapshot(store: Store) -> dict[str, Any]:
    """Everything a second pass over the same data must leave alone."""
    funnel = store.funnel()
    return {
        "filings": store.query(
            "SELECT id, source, ext_id, disposition, kill_reason, is_backfill, n_rows, n_kept, payload "
            "FROM filings ORDER BY id"
        ),
        "rows": store.query(
            "SELECT id, filing_id, seq, disposition, kill_reason FROM transactions ORDER BY id"
        ),
        "signals": store.query(
            "SELECT id, key, status, rescore, is_backfill, filing_ids, details FROM signals ORDER BY id"
        ),
        "funnel": {key: funnel[key] for key in ("scanned", "kept", "killed", "unparsed", "errors")},
    }


# --- a kept row, end to end --------------------------------------------------------------------------
def test_a_purchase_by_a_sitting_member_becomes_one_signal_shaped_as_the_contract_says(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    house_extra = {"year": 2026, "prefix": "Hon", "suffix": "", "in_index": True, "in_search": True}
    listed = ref("20039001", state_district="TX07", extra={**house_extra, "office": "TX07"})
    d.house.add(
        report(
            listed,
            [row(notified="2026-12-04", details={"filing_status": "New", "page": 1})],
            warnings=["row 1: the owner cell is blank"],
            extra={"page_count": 1, "sha256": "ab" * 32, "filer": {"name": "Hon. Dana Whitfield"}},
        )
    )
    stats = d.go()

    assert counts(stats) == (1, 1, 0, 0, 0, 1)
    assert stats.kill_reasons == {} and stats.requests == 0
    assert stats.note == "House: 1 new report, 1 kept; Senate: off (agreement not accepted)"
    assert d.bot.ctx.wake.is_set()  # CONVERGENCE is woken at once
    assert d.house.asked_since == [date(2026, 10, 26)]  # CONGRESS_BACKFILL_DAYS (45) before today
    assert store.kv_get("congress:house_ptr:listed") == {"at": T0, "ids": ["20039001"], "since": "2026-10-26"}

    filing = d.filing("20039001")
    assert {k: v for k, v in filing.items() if k not in ("id", "observed_at", "payload")} == {
        "source": SRC_HOUSE,
        "ext_id": "20039001",
        "url": listed.url,
        "actor": "Dana Whitfield",
        "actor_id": "W000901",
        "subject": None,
        "subject_name": None,
        "form_type": "PTR",
        "published_at": LIVE,
        "disposition": KEPT,
        "kill_reason": None,
        "is_backfill": 0,
        "n_rows": 1,
        "n_kept": 1,
    }
    assert filing["payload"] == {
        "filing_date": "2026-12-09",
        "published_precision": PRECISION_MINUTE,
        "visible_at": None,
        "first_seen_at": T0,
        "state_district": "TX07",
        "match": {
            "status": MATCH_SITTING,
            "how": "the name Hon. Dana Whitfield belongs to W000901, in office on 2026-12-09",
        },
        "warnings": ["row 1: the owner cell is blank"],
        "amendment": 0,
        "paper": False,
        # scalars only: the nested "filer" of the report's extra is left out
        "source_extra": {**house_extra, "office": "TX07", "page_count": 1, "sha256": "ab" * 32},
    }

    (tx,) = d.rows("20039001")
    assert {k: v for k, v in tx.items() if k not in ("id", "filing_id")} == {
        "source": SRC_HOUSE,
        "seq": 1,
        "tx_code": TX_PURCHASE,
        "direction": DIR_BUY,
        "disposition": KEPT,
        "kill_reason": None,
        "actor": "Dana Whitfield",
        "actor_id": "W000901",
        "actor_role": "Rep. TX-7 (R)",
        "ticker": "ACME",
        "issuer_cik": "0000999001",
        "asset_name": "Acme Robotics Inc - Common Stock",
        "asset_type": "ST",
        "tx_date": "2026-12-03",
        "shares": None,
        "price": None,
        "value": None,
        "amount_min": 100_001.0,
        "amount_max": 250_000.0,
        "owner": OWNER_SELF,
        "details": {
            "row": "1",
            "bioguide": "W000901",
            "asset_type": ASSET_STOCK,
            "tx_type_raw": "P",
            "amount_raw": "$100,001 - $250,000",
            "comment": None,
            "notified_date": "2026-12-04",
            "filing_status": "New",
            "committee_match": ARMED_MATCH,
            "issuer_cik": "0000999001",
            "sic": "3812",
            "sector": "defense",
            "lag_days": 6,
            "owner_raw": "",
            "source_details": {"page": 1},
        },
    }

    signal = d.signal("20039001")
    assert signal is not None
    assert {k: v for k, v in signal.items() if k not in ("id", "created_at", "updated_at")} == {
        "kind": KIND_CONGRESS_TRADE,
        "key": "house_ptr:20039001:1",
        "bot": BOT_CONGRESS,
        "subject": "ACME",
        "subject_name": "Acme Robotics Inc - Common Stock",
        "actor": "Dana Whitfield",
        "actor_role": "Rep. TX-7 (R)",
        "direction": DIR_BUY,
        "amount_usd": None,
        "amount_min": 100_001.0,
        "amount_max": 250_000.0,
        "quantity": None,
        "entry_price": None,
        "event_time": "2026-12-03",
        "published_at": LIVE,
        "official_url": listed.url,
        "is_backfill": 0,
        "filing_ids": [filing["id"]],
        "status": SIG_NEW,
        "rescore": 0,
        "score": None,
        "score_detail": None,
        "scored_at": None,
        "kill_reason": None,
        "details": {
            "chamber": CHAMBER_HOUSE,
            "bioguide": "W000901",
            "member": {
                "name": "Dana Whitfield",
                "party": "R",
                "state": "TX",
                "district": "7",
                "chamber": CHAMBER_HOUSE,
            },
            "owner": OWNER_SELF,
            "asset_type": ASSET_STOCK,
            "asset_type_raw": "ST",
            "tx_type": TX_PURCHASE,
            "report_id": "20039001",
            "row": "1",
            "filing_date": "2026-12-09",
            "lag_days": 6,
            "notified_date": "2026-12-04",
            "comment": None,
            "issuer_cik": "0000999001",
            "sic": "3812",
            "sector": "defense",
            "committees": ["HSAS", "HSAS28", "HSWM"],
            "committee_match": ARMED_MATCH,
            "leadership": None,
            "published_precision": PRECISION_MINUTE,
        },
    }


def test_the_scorer_and_the_brief_accept_the_signal_as_emitted(settings: Settings, store: Store) -> None:
    d = desk(settings, store, own_pricer=True)
    d.pricer.known["ACME"] = {"date": "2026-12-03", "close": 100.0, "last": 110.0, "source": "fake prices"}
    listed = ref("20039001")
    d.house.add(report(listed, [row()]))
    d.go()
    scored = d.score()

    signal = d.signal("20039001")
    assert signal is not None and (scored.scanned, scored.kept, scored.errors) == (1, 1, 0)
    assert signal["status"] == SIG_PASSED and signal["kill_reason"] is None
    parts = signal["score_detail"]["components"]
    assert [c["code"] for c in parts] == [
        "base",
        "amount",
        "committee",
        "committee_rank",
        "freshness",
        "owner",
    ]
    assert signal["score"] == sum(c["points"] for c in parts) >= signal["score_detail"]["threshold"]
    assert [m["name"] for m in signal["score_detail"]["evidence"]["cluster"]] == ["Dana Whitfield"]

    brief = plain(build_brief(signal))
    title, who, size, why, link = brief.split("\n")
    assert title.startswith("CONGRESS BUY · ACME - Acme Robotics Inc - Common Stock")
    assert "Dana Whitfield (Rep. TX-7 (R))" in who and "House Committee on Armed Services" in who
    assert "defense and aerospace" in who and "owner: self" in who
    assert "$100,001" in size and "$250,000" in size and "$100.00 close on 2026-12-03" in size
    assert "traded 2026-12-03, disclosed 2026-12-09 (6 days after)" in why
    assert listed.url in link
    assert "None" not in brief and "n/a" not in brief  # nothing the brief needs is missing


def test_sales_and_options_reported_to_the_senate_carry_the_senators_seat_and_leadership(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store, senate=True)
    listed = by_senator()
    d.senate.add(
        report(
            listed,
            [
                row(
                    "7",
                    ticker="BOLT",
                    name="Bolt Savings Bancorp",
                    raw="Stock",
                    tx=TX_SALE_PARTIAL,
                    low=50_000_001.0,
                    high=None,
                    owner=OWNER_SPOUSE,
                    comment="Sold to rebalance",
                ),
                row("8", raw="Stock", tx=TX_SALE_FULL, owner=OWNER_JOINT),
                row("9", raw="Stock Option", asset=ASSET_OPTION, name="Acme Robotics Inc - Call Option"),
            ],
            filed_at=None,  # the Senate page gave no stamp: the listed filing date stands in
            precision=PRECISION_DATE,
        )
    )
    stats = d.go()

    assert counts(stats) == (1, 1, 0, 0, 0, 3)
    assert stats.note == "House: nothing new; Senate: 1 new report, 1 kept"
    sale = d.signal(SENATE_ID, "7", SRC_SENATE)
    assert sale is not None and sale["key"] == f"senate_ptr:{SENATE_ID}:7"
    assert (sale["direction"], sale["amount_min"], sale["amount_max"]) == (DIR_SELL, 50_000_001.0, None)
    assert (sale["actor"], sale["actor_role"], sale["official_url"]) == (
        "James Okafor",
        "Sen. GA (D)",
        listed.url,
    )
    assert sale["published_at"] == "2026-12-09T05:00:00Z"  # the filing date at 00:00 in Washington
    details = sale["details"]
    assert details["member"] == {
        "name": "James Okafor",
        "party": "D",
        "state": "GA",
        "district": None,
        "chamber": CHAMBER_SENATE,
    }
    assert (details["chamber"], details["tx_type"], details["owner"]) == (
        CHAMBER_SENATE,
        TX_SALE_PARTIAL,
        OWNER_SPOUSE,
    )
    assert details["published_precision"] == PRECISION_DATE and details["comment"] == "Sold to rebalance"
    assert (details["sic"], details["sector"]) == ("6022", "financials")  # sector derived from the SIC code
    assert details["committees"] == ["SSBK"] and details["leadership"] == "Senate Majority Whip"
    match = details["committee_match"]
    assert (match["level"], match["committee"], match["chair_or_ranking"], match["title"]) == (
        LEVEL_SPECIFIC,
        "SSBK",
        True,
        "Ranking Member",
    )

    full, option = d.signal(SENATE_ID, "8", SRC_SENATE), d.signal(SENATE_ID, "9", SRC_SENATE)
    assert full is not None and option is not None
    assert (full["direction"], full["details"]["tx_type"]) == (DIR_SELL, TX_SALE_FULL)
    assert full["details"]["committee_match"]["level"] is None  # banking does not oversee defense
    assert (option["direction"], option["details"]["asset_type"]) == (DIR_BUY, ASSET_OPTION)
    assert option["details"]["asset_type_raw"] == "Stock Option"
    assert [(t["tx_code"], t["direction"]) for t in d.rows(SENATE_ID, SRC_SENATE)] == [
        (TX_SALE_PARTIAL, DIR_SELL),
        (TX_SALE_FULL, DIR_SELL),
        (TX_PURCHASE, DIR_BUY),
    ]


# --- the row rules -----------------------------------------------------------------------------------
BELOW = {"low": LOW, "high": CAP}
TREASURY = {"asset": ASSET_OTHER, "raw": "GS", "ticker": None, "name": "US Treasury Bill"}

ROW_RULES = [
    # one rule each
    ("type not understood", {"tx": None}, "ptr_unreadable_row"),
    ("type outside the vocabulary", {"tx": "gift"}, "ptr_unreadable_row"),
    ("no date", {"on": None}, "ptr_unreadable_row"),
    ("date that is not a date", {"on": "12/03/2026"}, "ptr_unreadable_row"),
    ("no amount", {"low": None, "high": None}, "ptr_unreadable_row"),
    ("range upside down", {"low": 50_001.0, "high": 15_000.0}, "ptr_unreadable_row"),
    ("exchange", {"tx": TX_EXCHANGE}, "ptr_exchange"),
    ("government security", TREASURY, "ptr_non_equity_asset"),
    ("corporate bond with a ticker", {"asset": ASSET_OTHER, "raw": "CS"}, "ptr_non_equity_asset"),
    ("fund by its type", {"asset": ASSET_OTHER, "raw": "EF", "ticker": "SPDX"}, "ptr_fund_or_etf"),
    ("fund by its name", {"name": "Short Term Corporate Bond ETF", "ticker": "STCB"}, "ptr_fund_or_etf"),
    ("no ticker", {"ticker": None}, "ptr_no_ticker"),
    ("placeholder ticker", {"ticker": "--"}, "ptr_no_ticker"),
    (
        "ticker hinted in the name only",
        {"ticker": None, "details": {"ticker_in_name": "ACME"}},
        "ptr_no_ticker",
    ),
    ("below the minimum", BELOW, "ptr_below_min_amount"),
    # two rules at once: the earlier one decides
    ("unreadable before exchange", {"tx": TX_EXCHANGE, "low": None, "high": None}, "ptr_unreadable_row"),
    ("exchange before non-equity", {**TREASURY, "tx": TX_EXCHANGE}, "ptr_exchange"),
    ("fund instead of non-equity", {"asset": ASSET_OTHER, "raw": "MF", "ticker": None}, "ptr_fund_or_etf"),
    ("fund before no ticker", {"ticker": None, "name": "Total Market Index Fund"}, "ptr_fund_or_etf"),
    ("fund before below the minimum", {**BELOW, "name": "Prime Money Market Reserve"}, "ptr_fund_or_etf"),
    ("non-equity before below the minimum", {**TREASURY, **BELOW}, "ptr_non_equity_asset"),
    ("no ticker before below the minimum", {**BELOW, "ticker": None}, "ptr_no_ticker"),
]


@pytest.mark.parametrize(
    "changes, reason", [case[1:] for case in ROW_RULES], ids=[case[0] for case in ROW_RULES]
)
def test_each_row_rule_kills_its_row_and_the_first_that_fires_decides(
    settings: Settings, store: Store, changes: dict[str, Any], reason: str
) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039001"), [row(**changes)]))
    stats = d.go()

    (tx,) = d.rows("20039001")
    assert (tx["disposition"], tx["kill_reason"]) == (KILLED, reason) and reason in KILL_REASONS
    filing = d.filing("20039001")
    assert (filing["disposition"], filing["kill_reason"], filing["n_kept"]) == (KILLED, reason, 0)
    assert counts(stats) == (1, 0, 1, 0, 0, 0) and stats.kill_reasons == {reason: 1}
    assert store.signals() == [] and not d.bot.ctx.wake.is_set()


def test_a_row_dated_outside_the_filers_time_in_office_is_not_a_members_trade(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    left_office = ref("20039030", filer="Hon. Maren Lindqvist", state_district="AK00")
    d.house.add(
        report(
            left_office,
            [
                row("1", on="2026-11-10"),  # still in office: counts
                row("2", on="2026-11-20"),  # five days after leaving
                row("3", on=None),  # no date: judged on the filing date, and that rule comes first
            ],
        )
    )
    stats = d.go()

    filing = d.filing("20039030")
    assert (filing["disposition"], filing["actor"], filing["actor_id"]) == (
        KEPT,
        "Maren Lindqvist",
        "L000903",
    )
    assert filing["payload"]["match"]["status"] == MATCH_FORMER
    inside, outside, undated = d.rows("20039030")
    assert [t["kill_reason"] for t in (inside, outside, undated)] == [
        None,
        "ptr_not_member",
        "ptr_not_member",
    ]
    assert {t["actor_role"] for t in (inside, outside, undated)} == {"former Rep. AK-AL (R)"}
    assert inside["details"]["committee_match"] == NOT_IN_OFFICE
    assert (inside["details"]["sector"], inside["details"]["lag_days"]) == ("defense", 29)
    assert outside["details"]["committee_match"] is None and outside["details"]["sector"] is None

    signal = d.signal("20039030")
    assert signal is not None and d.signal("20039030", "2") is None
    assert (signal["actor"], signal["actor_role"]) == ("Maren Lindqvist", "former Rep. AK-AL (R)")
    assert signal["details"]["committee_match"] == NOT_IN_OFFICE
    assert signal["details"]["committees"] == [] and signal["details"]["leadership"] is None
    assert signal["details"]["member"]["district"] == "AL"
    assert counts(stats) == (1, 1, 0, 0, 0, 1)


@pytest.mark.parametrize(
    "source, changes, why",
    [
        (
            SRC_HOUSE,
            {"asset": ASSET_OTHER, "raw": "EF", "ticker": "SPDX", "name": "Broad Market Shares"},
            "the report's asset type is EF (Exchange Traded Funds (ETF))",
        ),
        (
            SRC_HOUSE,
            {"asset": ASSET_OTHER, "raw": "MF", "ticker": None, "name": "Growth Portfolio Class A"},
            "the report's asset type is MF (Mutual Funds)",
        ),
        (
            SRC_HOUSE,
            {"asset": ASSET_OTHER, "raw": "EF", "ticker": "STCB", "name": "Short Term Corporate Bond ETF"},
            "the report's asset type is EF (Exchange Traded Funds (ETF)); the asset name contains 'ETF'",
        ),
        (
            SRC_SENATE,
            {"raw": "Stock", "ticker": "STCB", "name": "Short Term Corporate Bond ETF"},
            "the asset name contains 'ETF'",
        ),
        (
            SRC_SENATE,
            {"asset": ASSET_OTHER, "raw": "Mutual Fund", "ticker": None, "name": "Balanced Portfolio"},
            "the report's asset type is 'Mutual Fund'",
        ),
        (
            SRC_HOUSE,
            {"ticker": "FNDX", "name": "Pooled Income Shares"},
            "SEC's industry code for the issuer of FNDX is 6726 (Unit Investment Trusts)",
        ),
    ],
    ids=["house ETF code", "house fund code", "code and name", "name only", "senate label", "reference data"],
)
def test_a_fund_is_recorded_with_what_gave_it_away(
    settings: Settings, store: Store, source: str, changes: dict[str, Any], why: str
) -> None:
    d = desk(settings, store, senate=True)
    chamber = d.house if source == SRC_HOUSE else d.senate
    chamber.add(report(ref("20039001", source=source), [row(**changes)]))
    d.go()

    (tx,) = d.rows("20039001", source)
    assert tx["kill_reason"] == "ptr_fund_or_etf" and tx["details"]["fund_why"] == why


def test_the_fund_words_are_narrow_on_purpose() -> None:
    def evidence(name: str, ticker: str | None = "XXXX", raw: str = "ST", **details: Any) -> list[str]:
        return congress.fund_evidence(SRC_HOUSE, row(name=name, ticker=ticker, raw=raw, details=details))

    for not_a_fund in (
        "Harbor Trust Bancorp",  # "Trust" alone is in the names of operating companies
        "Fundamental Holdings Inc",
        "Index Fundamentals Corp",  # "Index Fund" must end at a word boundary
        "Evergreen Fund Services Inc",  # "Fund" alone is not enough
        "Marketplace Lending Corp",
    ):
        assert evidence(not_a_fund) == []
    assert evidence("Ultra Short Volatility ETN") == ["the asset name contains 'ETN'"]
    assert evidence("total market index  fund") == ["the asset name contains 'index fund'"]
    assert evidence("Prime Money Market Portfolio", None) == ["the asset name contains 'Money Market'"]
    # A word that is the row's own ticker says nothing about the asset.
    assert evidence("Eton Industrial plc (ETN)", "ETN") == []
    assert evidence("Eton Industrial plc ETN", None, ticker_in_name="ETN") == []
    # The tables are per chamber: a House code means nothing on a Senate row.
    assert congress.fund_evidence(SRC_SENATE, row(raw="EF", asset=ASSET_OTHER)) == []
    assert set(congress.FUND_TYPES[SRC_HOUSE]) == {"EF", "HE", "HN", "MF"}
    assert congress.FUND_TYPES[SRC_SENATE] == {}
    # An exchange-traded note is debt: its code is not a fund's, so rule 4 (non-equity) takes it.
    note = row(name="Ultra Short Volatility Notes", ticker="XXXX", raw="ET", asset=ASSET_OTHER)
    assert congress.fund_evidence(SRC_HOUSE, note) == []
    # Closed-end funds filed as stocks, named as in tests/fixtures/house/ptr/20035491.pdf.
    assert evidence("Brookfield Real Assets Income Fund Inc. Common Stock", "RA") == [
        "the asset name ends in 'Fund Inc. Common Stock', the name of a fund"
    ]
    assert evidence(
        "Virtus Artificial Intelligence & Technology Opportunities Fund Common Shares of Beneficial Interest",
        "AIO",
    ) == ["the asset name ends in 'Fund Common Shares of Beneficial Interest', the name of a fund"]
    assert evidence("The Pacific Basin Fund", "PBF") == ["the asset name ends in 'Fund', the name of a fund"]
    # The shape of a fund's name counts on a stock row only: a bond's issuer may be a "... Fund".
    bond = row(name="STATE REVOLVING FUND", ticker=None, raw="GS", asset=ASSET_OTHER)
    assert congress.fund_evidence(SRC_HOUSE, bond) == []


def test_price_data_that_lists_the_ticker_as_a_fund_kills_the_row(settings: Settings, store: Store) -> None:
    d = desk(settings, store, own_pricer=True)
    d.pricer.known["RNWX"] = {
        "date": "2026-12-03",
        "close": 81.5,
        "last": 82.0,
        "source": "fake prices",
        "is_fund": True,
        "instrument_type": "MUTUALFUND",
    }
    d.house.add(report(ref("20039001"), [row(ticker="RNWX", name="New World Growth Class F")]))
    stats = d.go()

    (tx,) = d.rows("20039001")
    assert tx["kill_reason"] == "ptr_fund_or_etf"
    assert tx["details"]["fund_why"] == "the price data (fake prices) lists RNWX as MUTUALFUND"
    assert stats.kill_reasons == {"ptr_fund_or_etf": 1} and stats.signals == 0


def test_a_non_equity_row_is_called_a_fund_when_the_issuer_already_on_file_is_one(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*_args: Any) -> None:
        raise AssertionError("no reference request is spent on a row that is not a stock or option")

    plant(monkeypatch, "edgar", module("edgar", lookup_ticker=never, EdgarError=RuntimeError))
    store.put_entities([{k: v for k, v in ISSUERS["FNDX"].items() if v is not None}])
    d = desk(settings, store, own_resolver=False)
    fund = row("1", asset=ASSET_OTHER, raw="OT", ticker="FNDX", name="Pooled Income Shares")
    d.house.add(report(ref("20039001"), [fund, row("2", asset=ASSET_OTHER, raw="OT", ticker="ZZZZ")]))
    d.go()

    known, unknown = d.rows("20039001")
    assert known["kill_reason"] == "ptr_fund_or_etf" and known["details"]["sic"] == "6726"
    assert known["details"]["fund_why"] == (
        "SEC's industry code for the issuer of FNDX is 6726 (Unit Investment Trusts)"
    )
    assert unknown["kill_reason"] == "ptr_non_equity_asset" and "fund_why" not in unknown["details"]


# --- reports as a whole ------------------------------------------------------------------------------
def test_a_report_is_kept_when_a_row_is_and_otherwise_killed_for_the_reason_its_rows_share(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    bond = {"asset": ASSET_OTHER, "raw": "CS", "ticker": None}
    d.house.add(
        report(ref("20039001"), [row("1"), row("2", **BELOW), row("3", tx=TX_EXCHANGE)]),
        report(ref("20039002"), [row("1", **BELOW), row("2", **BELOW)]),
        report(ref("20039003"), [row("1", **bond), row("2", **BELOW), row("3", **bond)]),
        report(ref("20039004"), [row("1", **BELOW), row("2", tx=TX_EXCHANGE)]),
    )
    stats = d.go()

    outcome = {i: (d.filing(i)["disposition"], d.filing(i)["kill_reason"]) for i in d.house.outcomes}
    assert outcome == {
        "20039001": (KEPT, None),  # one row survives
        "20039002": (KILLED, "ptr_below_min_amount"),  # the reason every row shares
        "20039003": (KILLED, "ptr_non_equity_asset"),  # the most common reason
        "20039004": (KILLED, "ptr_exchange"),  # a tie: the rule that is applied first
    }
    kept = d.filing("20039001")
    assert (kept["n_rows"], kept["n_kept"]) == (3, 1)
    assert [t["kill_reason"] for t in d.rows("20039001")] == [None, "ptr_below_min_amount", "ptr_exchange"]
    assert counts(stats) == (4, 1, 3, 0, 0, 1)
    assert stats.kill_reasons == {"ptr_below_min_amount": 1, "ptr_non_equity_asset": 1, "ptr_exchange": 1}
    assert stats.note == "House: 4 new reports, 1 kept; Senate: off (agreement not accepted)"


def test_the_shared_reason_of_a_report() -> None:
    assert congress.shared_reason(["ptr_no_ticker"] * 3) == "ptr_no_ticker"
    assert congress.shared_reason(["ptr_no_ticker", "ptr_exchange", "ptr_no_ticker"]) == "ptr_no_ticker"
    tie = ["ptr_below_min_amount", "ptr_not_member", "ptr_no_ticker"]
    assert congress.shared_reason(tie) == "ptr_not_member" == congress.shared_reason(reversed(tie))
    assert congress.RULES == (
        "ptr_not_member",
        "ptr_unreadable_row",
        "ptr_exchange",
        "ptr_non_equity_asset",
        "ptr_fund_or_etf",
        "ptr_no_ticker",
        "ptr_below_min_amount",
        "ptr_amendment_duplicate",
    )
    assert set(congress.RULES) <= set(KILL_REASONS)


def test_a_scanned_paper_report_is_unparsed_and_names_the_member_when_the_roster_can(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    scan = {"paper": True, "filed_at": None, "precision": PRECISION_DATE}
    d.house.add(
        report(ref("8220001", paper=True), **scan),
        report(ref("8220002", filer="Hon. Priya Raman", paper=True), **scan),
    )
    stats = d.go()

    known, unknown = d.filing("8220001"), d.filing("8220002")
    for filing in (known, unknown):
        assert (filing["disposition"], filing["kill_reason"]) == (UNPARSED, "ptr_paper_unparsed")
        assert (filing["form_type"], filing["n_rows"], filing["payload"]["paper"]) == ("PTR-paper", 0, True)
        assert filing["published_at"] == "2026-12-09T05:00:00Z"
    assert (known["actor"], known["actor_id"]) == ("Dana Whitfield", "W000901")
    assert (unknown["actor"], unknown["actor_id"]) == (
        "Hon. Priya Raman",
        None,
    )  # as printed: nobody is guessed
    assert unknown["payload"]["match"]["status"] == MATCH_UNKNOWN
    assert counts(stats) == (2, 0, 0, 2, 0, 0) and stats.kill_reasons == {}
    assert stats.note.startswith("House: 2 new reports, 0 kept;")


def test_a_parsed_report_without_rows_is_killed_as_having_no_transactions(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039002"), []))
    stats = d.go()

    filing = d.filing("20039002")
    assert (filing["disposition"], filing["kill_reason"], filing["form_type"]) == (
        KILLED,
        "ptr_no_transactions",
        "PTR",
    )
    assert counts(stats) == (1, 0, 1, 0, 0, 0) and stats.kill_reasons == {"ptr_no_transactions": 1}


def test_rows_without_usable_ids_are_numbered_by_position_and_the_report_says_so(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.add(
        report(ref("20039001"), [row("3"), row("3", ticker="BOLT")]),
        report(ref("20039002"), [row("a"), row("b", ticker="BOLT")]),
    )
    d.go()

    assert [t["details"]["row"] for t in d.rows("20039001")] == ["1", "2"]
    assert d.signal("20039001", "1") is not None and d.signal("20039001", "2") is not None
    assert d.filing("20039001")["payload"]["warnings"] == [
        "the report's row ids are missing or repeated: its rows are numbered by position instead"
    ]
    assert [t["details"]["row"] for t in d.rows("20039002")] == ["a", "b"]  # the source's own ids
    assert d.signal("20039002", "b") is not None and d.filing("20039002")["payload"]["warnings"] == []
    assert congress.row_ids([row("1"), row(" ")])[0] == ["1", "2"]


def test_a_report_listed_twice_is_read_once(settings: Settings, store: Store) -> None:
    d = desk(settings, store)
    listed = ref("20039001")
    d.house.add(report(listed, [row()]))
    d.house.listing.append(listed)
    stats = d.go()

    assert d.house.fetched == ["20039001"] and counts(stats) == (1, 1, 0, 0, 0, 1)
    assert store.kv_get("congress:house_ptr:listed")["ids"] == ["20039001"]


# --- who filed ---------------------------------------------------------------------------------------
def test_a_filer_the_roster_cannot_place_is_asked_about_again_and_closed_after_five_days(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039050", filer="Hon. Priya Raman", state_district="NJ11"), [row(), row("2")]))
    first = d.go()

    assert counts(first) == (0, 0, 0, 0, 1, 0)
    assert first.note.startswith("House: 1 filed by someone the roster does not know yet;")
    held = d.filing("20039050")
    assert (held["disposition"], held["actor"], held["actor_id"]) == (ERROR, "Hon. Priya Raman", None)
    assert held["payload"]["match"] == {
        "status": MATCH_UNKNOWN,
        "how": "no legislator in the roster is called Hon. Priya Raman",
    }
    assert "until 2026-12-15T15:00:00Z" in held["payload"]["error"] and d.rows("20039050") == []

    # The same roster snapshot would give the same answer: the report is not fetched again.
    second = d.later()
    assert d.house.fetched == ["20039050"] and counts(second) == (0, 0, 0, 0, 0, 0)
    assert second.note.startswith("House: 1 not asked for again yet;")

    # A newer snapshot that still does not know the filer: read again, still open.
    d.roster.as_of = "2026-12-10T18:00:00Z"
    third = d.later()
    assert d.house.fetched == ["20039050"] * 2 and third.errors == 1
    assert d.filing("20039050")["disposition"] == ERROR

    # Five days after first sight the case is closed with what the roster said.
    d.clock.now = NOW + timedelta(days=5)
    closed = d.go()
    final = d.filing("20039050")
    assert (final["disposition"], final["kill_reason"], final["actor_id"]) == (KILLED, "ptr_not_member", None)
    assert final["payload"]["match"]["how"] == "no legislator in the roster is called Hon. Priya Raman"
    assert final["payload"]["first_seen_at"] == T0 and "error" not in final["payload"]
    assert [t["kill_reason"] for t in d.rows("20039050")] == ["ptr_not_member"] * 2
    assert [(t["actor"], t["actor_id"], t["actor_role"]) for t in d.rows("20039050")] == [
        ("Hon. Priya Raman", None, None)
    ] * 2
    # By now the report is old news: stored as history, outside the funnel.
    assert final["is_backfill"] == 1 and counts(closed) == (0, 0, 0, 0, 0, 0)
    assert closed.note.startswith("House: 1 older stored as history;")
    assert store.scalar("SELECT COUNT(*) FROM filings") == 1


def test_a_filer_the_roster_learns_about_is_kept_and_counted_once(settings: Settings, store: Store) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039050", filer="Hon. Priya Raman", state_district="NJ11"), [row()]))
    assert counts(d.go()) == (0, 0, 0, 0, 1, 0)

    d.roster.people["R000904"] = RAMAN  # the next snapshot has the new member
    d.roster.as_of = "2026-12-10T15:10:00Z"
    stats = d.later()

    assert counts(stats) == (1, 1, 0, 0, 0, 1)
    filing = d.filing("20039050")
    assert (filing["disposition"], filing["actor"], filing["actor_id"]) == (KEPT, "Priya Raman", "R000904")
    assert filing["payload"]["first_seen_at"] == T0 and filing["payload"]["match"]["status"] == MATCH_SITTING
    signal = d.signal("20039050")
    assert signal is not None and signal["actor_role"] == "Rep. NJ-11 (D)"
    assert store.scalar("SELECT COUNT(*) FROM filings") == 1
    assert counts(d.later()) == (0, 0, 0, 0, 0, 0)


def test_two_legislators_with_the_printed_name_are_not_told_apart_by_guessing(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.roster.ambiguous.add("Hon. Dana Whitfield")
    d.house.add(report(ref("20039001"), [row()]))
    first = d.go()

    held = d.filing("20039001")
    assert (held["disposition"], held["actor_id"], first.errors) == (ERROR, None, 1)
    assert held["payload"]["match"]["status"] == MATCH_AMBIGUOUS
    assert "(ambiguous): two legislators are called Hon. Dana Whitfield" in held["payload"]["error"]

    d.clock.now = NOW + timedelta(days=5, minutes=1)
    d.go()
    final = d.filing("20039001")
    assert (final["disposition"], final["kill_reason"]) == (KILLED, "ptr_not_member")
    assert final["payload"]["match"] == {
        "status": MATCH_AMBIGUOUS,
        "how": "two legislators are called Hon. Dana Whitfield",
    }
    assert store.signals() == []


def test_a_roster_snapshot_without_a_date_is_asked_on_every_pass(settings: Settings, store: Store) -> None:
    d = desk(settings, store)
    d.roster.as_of = None
    d.house.add(report(ref("20039050", filer="Hon. Priya Raman"), [row()]))
    d.go()
    d.later()

    assert d.house.fetched == ["20039050"] * 2  # nothing says the snapshot is the same one


def unconfirmed_whitfield(d: Desk) -> None:
    """The roster still lists Whitfield as serving, but her new term is not published: its last
    published term ended on 2026-12-01, so on the filing date it can only say "former"."""
    d.roster.terms["W000901"] = [("2025-01-03", "2026-12-01")]
    d.roster.provisional.add("Hon. Dana Whitfield")
    d.house.add(report(ref("20039001"), [row("1", on="2026-11-20"), row("2")]))


def test_a_provisional_answer_of_the_roster_waits_like_an_unknown_filer_until_the_term_is_published(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    unconfirmed_whitfield(d)
    first = d.go()

    assert counts(first) == (0, 0, 0, 0, 1, 0)
    assert first.note.startswith(
        "House: 1 filed by a legislator whose current term the roster does not show yet;"
    )
    held = d.filing("20039001")
    assert (held["disposition"], held["actor"], held["actor_id"]) == (ERROR, "Dana Whitfield", "W000901")
    assert held["payload"]["match"]["status"] == MATCH_FORMER
    assert held["payload"]["match"]["provisional"] is True
    assert "(former, provisional)" in held["payload"]["error"] and d.rows("20039001") == []

    # The same snapshot is not asked again; the next one publishes the term and both trades count.
    assert counts(d.later()) == (0, 0, 0, 0, 0, 0) and d.house.fetched == ["20039001"]
    d.roster.terms["W000901"] = [("2025-01-03", "2027-01-03")]
    d.roster.provisional.clear()
    d.roster.as_of = "2026-12-10T18:00:00Z"
    stats = d.later()

    assert counts(stats) == (1, 1, 0, 0, 0, 2)
    filing = d.filing("20039001")
    assert filing["payload"]["match"]["status"] == MATCH_SITTING
    assert "provisional" not in filing["payload"]["match"]
    assert {t["actor_role"] for t in d.rows("20039001")} == {"Rep. TX-7 (R)"}


def test_a_provisional_answer_still_standing_after_five_days_is_judged_on_the_published_terms(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    unconfirmed_whitfield(d)
    d.go()

    d.clock.now = NOW + timedelta(days=5)
    closed = d.go()

    final = d.filing("20039001")
    assert (final["disposition"], final["actor_id"], final["is_backfill"]) == (KEPT, "W000901", 1)
    assert final["payload"]["match"]["provisional"] is True and "error" not in final["payload"]
    inside, after = d.rows("20039001")
    assert (inside["kill_reason"], after["kill_reason"]) == (None, "ptr_not_member")
    assert {t["actor_role"] for t in (inside, after)} == {"former Rep. TX-7 (R)"}
    assert inside["details"]["committee_match"] == NOT_IN_OFFICE
    assert counts(closed) == (0, 0, 0, 0, 0, 1)  # old news by now: history, kept as context


# --- history, live, seen to appear -------------------------------------------------------------------
def test_old_reports_are_history_recent_ones_are_live_and_one_seen_to_appear_is_live_whatever_its_stamp(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.add(
        report(ref("20038001", filed="2026-12-01"), [row(on="2026-11-25")], filed_at=OLD),
        report(ref("20039001"), [row()]),
    )
    first = d.go()

    # First sync: nothing was seen to appear; the age of the filing stamp decides.
    old, recent = d.filing("20038001"), d.filing("20039001")
    assert (old["is_backfill"], old["disposition"], old["payload"]["visible_at"]) == (1, KEPT, None)
    assert (recent["is_backfill"], recent["payload"]["visible_at"]) == (0, None)
    assert counts(first) == (1, 1, 0, 0, 0, 2)  # history is stored and emitted, but not in the funnel
    assert first.note.startswith("House: 1 new report, 1 kept, 1 older stored as history;")
    context = d.signal("20038001")
    assert context is not None and context["is_backfill"] == 1 and "visible_at" not in context["details"]
    assert store.funnel()["scanned"] == 1 and store.history_counts()["records"] == 1

    # Fifteen minutes later a report with a six-day-old stamp shows up in the list.
    d.house.add(
        report(ref("20038500", filed="2026-12-04"), [row(on="2026-11-30")], filed_at="2026-12-04T15:00:00Z")
    )
    second = d.later()
    seen = d.clock.stamp
    surfaced = d.filing("20038500")
    assert (surfaced["is_backfill"], surfaced["payload"]["visible_at"]) == (0, seen)
    assert surfaced["payload"]["first_seen_at"] == seen and surfaced["published_at"] == "2026-12-04T15:00:00Z"
    assert counts(second) == (1, 1, 0, 0, 0, 1)
    late = d.signal("20038500")
    assert late is not None and late["is_backfill"] == 0 and late["details"]["visible_at"] == seen
    assert store.visibility_stats(SRC_HOUSE) is not None  # the terminal's delay figures read these payloads

    # CONVERGENCE counts the age of that one from the moment it appeared.
    d.score()
    assert {
        key: (s["status"], s["kill_reason"])
        for key, s in (
            ("old", d.signal("20038001")),
            ("recent", d.signal("20039001")),
            ("late", d.signal("20038500")),
        )
        if s is not None
    } == {
        "old": (SIG_KILLED, "stale_at_first_sight"),
        "recent": (SIG_PASSED, None),
        "late": (SIG_PASSED, None),
    }

    # After a gap longer than ALERT_MAX_AGE_HOURS the previous list proves nothing any more.
    d.house.add(
        report(ref("20038600", filed="2026-12-05"), [row(on="2026-12-01")], filed_at="2026-12-05T15:00:00Z")
    )
    third = d.later(hours=49)
    after_gap = d.filing("20038600")
    assert (after_gap["is_backfill"], after_gap["payload"]["visible_at"]) == (1, None)
    assert counts(third) == (0, 0, 0, 0, 0, 1)

    # With polls close together again, the next one to appear is seen appearing.
    d.house.add(
        report(ref("20038700", filed="2026-12-06"), [row(on="2026-12-02")], filed_at="2026-12-06T15:00:00Z")
    )
    d.later()
    assert d.filing("20038700")["payload"]["visible_at"] == d.clock.stamp


def test_reports_left_over_by_the_per_run_cap_are_not_taken_for_new_arrivals(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(congress, "MAX_REPORTS_PER_SOURCE", 2)
    d = desk(settings, store)
    d.house.add(
        report(ref("20038001", filed="2026-12-01"), [row(on="2026-11-25")], filed_at=OLD),
        report(ref("20039002", filed="2026-12-09"), [row()]),
        report(ref("20039001", filed="2026-12-08"), [row()], filed_at="2026-12-08T20:00:00Z"),
        report(ref("20038002", filed="2026-12-02"), [row(on="2026-11-26")], filed_at="2026-12-02T15:00:00Z"),
    )
    first = d.go()

    assert d.house.fetched == ["20039002", "20039001"]  # newest first, two per run
    assert first.note.startswith("House: 2 new reports, 2 kept, 2 more waiting for the next run;")
    assert store.kv_get("congress:house_ptr:listed")["ids"] == [
        "20038001",
        "20039002",
        "20039001",
        "20038002",
    ]

    second = d.later()
    assert d.house.fetched[2:] == ["20038002", "20038001"]
    for leftover in ("20038001", "20038002"):
        filing = d.filing(leftover)
        assert (filing["is_backfill"], filing["payload"]["visible_at"]) == (1, None)
    assert counts(second) == (0, 0, 0, 0, 0, 2)
    assert second.note.startswith("House: 2 older stored as history;")
    assert d.bot.describe()["max_reports_per_source"] == 2


def test_reports_older_than_the_previous_listings_window_are_not_seen_to_appear(
    settings: Settings, store: Store
) -> None:
    settings.congress_backfill_days = 5
    d = desk(settings, store)
    d.house.add(report(ref("20039001"), [row()]))
    d.go()
    assert store.kv_get("congress:house_ptr:listed")["since"] == "2026-12-05"

    settings.congress_backfill_days = 45  # the operator widens the look-back between two polls
    d.house.add(
        report(ref("20038001", filed="2026-11-20"), [row(on="2026-11-15")], filed_at="2026-11-20T16:00:00Z"),
        report(ref("20038900", filed="2026-12-06"), [row(on="2026-12-01")], filed_at="2026-12-06T16:00:00Z"),
    )
    d.later()

    widened, appeared = d.filing("20038001"), d.filing("20038900")
    assert (widened["is_backfill"], widened["payload"]["visible_at"]) == (
        1,
        None,
    )  # the old list never looked there
    assert (appeared["is_backfill"], appeared["payload"]["visible_at"]) == (0, d.clock.stamp)


def test_without_an_age_limit_nothing_is_history(settings: Settings, store: Store) -> None:
    settings.alert_max_age_hours = 0
    d = desk(settings, store)
    d.house.add(report(ref("20038001", filed="2026-12-01"), [row(on="2026-11-25")], filed_at=OLD))
    stats = d.go()

    assert d.filing("20038001")["is_backfill"] == 0 and counts(stats) == (1, 1, 0, 0, 0, 1)
    d.house.add(
        report(ref("20038002", filed="2026-12-02"), [row(on="2026-11-26")], filed_at="2026-12-02T15:00:00Z")
    )
    d.later(days=30)  # no limit: the previous list still counts however old it is
    assert d.filing("20038002")["payload"]["visible_at"] == d.clock.stamp


# The report of each case is filed on 2026-12-08; with no stamp of its own it stands at 00:00 in
# Washington (05:00 UTC). ALERT_MAX_AGE_HOURS is 48; a stamp that is only a date gets CONVERGENCE's
# day of slack on top (72 hours in all).
AGE_LIMIT = [
    # (case, the report's own stamp, its precision, the moment of the poll, history)
    ("date, exactly 72 h", None, PRECISION_DATE, "2026-12-11T05:00:00Z", False),
    ("date, 72 h and a second", None, PRECISION_DATE, "2026-12-11T05:00:01Z", True),
    ("date, 58 h: inside the slack", None, PRECISION_DATE, "2026-12-10T15:00:00Z", False),
    # The Senate source writes a date as midnight UTC: it is still that date at 00:00 in Washington.
    (
        "date written at midnight UTC, exactly 72 h",
        "2026-12-08T00:00:00Z",
        PRECISION_DATE,
        "2026-12-11T05:00:00Z",
        False,
    ),
    (
        "date written at midnight UTC, a second more",
        "2026-12-08T00:00:00Z",
        PRECISION_DATE,
        "2026-12-11T05:00:01Z",
        True,
    ),
    ("minute, exactly 48 h", "2026-12-08T05:00:00Z", PRECISION_MINUTE, "2026-12-10T05:00:00Z", False),
    ("minute, 48 h and a second", "2026-12-08T05:00:00Z", PRECISION_MINUTE, "2026-12-10T05:00:01Z", True),
]


@pytest.mark.parametrize(
    "filed_at, precision, polled, history",
    [case[1:] for case in AGE_LIMIT],
    ids=[case[0] for case in AGE_LIMIT],
)
def test_history_follows_the_age_rule_convergence_applies_with_its_day_of_slack_for_dates(
    settings: Settings, store: Store, filed_at: str | None, precision: str, polled: str, history: bool
) -> None:
    moment = parse_iso(polled)
    assert moment is not None
    d = desk(settings, store, now=moment)
    d.house.add(report(ref("20039001", filed="2026-12-08"), [row()], filed_at=filed_at, precision=precision))
    stats = d.go()

    filing, signal = d.filing("20039001"), d.signal("20039001")
    assert signal is not None and signal["details"]["published_precision"] == precision
    if precision == PRECISION_DATE:
        assert filing["published_at"] == signal["published_at"] == "2026-12-08T05:00:00Z"
    assert (filing["is_backfill"], signal["is_backfill"]) == (int(history), int(history))
    assert counts(stats) == ((0, 0, 0, 0, 0, 1) if history else (1, 1, 0, 0, 0, 1))
    # CONVERGENCE, at the same moment, reaches the same verdict from the age alone ...
    assert Convergence(d.bot.ctx)._is_stale({**signal, "is_backfill": 0}) is history
    # ... so a live report is never killed there for its age, and history always is.
    d.score()
    scored = d.signal("20039001")
    assert scored is not None
    assert (scored["status"], scored["kill_reason"]) == (
        (SIG_KILLED, "stale_at_first_sight") if history else (SIG_PASSED, None)
    )
    # The slack is CONVERGENCE's own number, imported rather than copied.
    assert congress.DATE_PRECISION_SLACK_HOURS is convergence.DATE_PRECISION_SLACK_HOURS


def test_a_report_listed_without_a_filing_date_takes_the_day_of_its_stamp_and_is_read_first(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.add(
        report(ref("20039001"), [row()]),
        report(ref("20039099", filed=None), [row(on="2026-12-08")], filed_at="2026-12-10T01:30:00Z"),
    )
    d.go()

    assert d.house.fetched == ["20039099", "20039001"]
    undated = d.filing("20039099")
    assert undated["payload"]["filing_date"] == "2026-12-09"  # 01:30 UTC is the evening before in Washington
    signal = d.signal("20039099")
    assert signal is not None and (signal["details"]["filing_date"], signal["details"]["lag_days"]) == (
        "2026-12-09",
        1,
    )


def test_a_trade_dated_after_the_filing_is_reported_as_written_and_flagged(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039001"), [row(on="2026-12-12")]))
    stats = d.go()

    problem = (
        "the transaction date 2026-12-12 is after the filing date 2026-12-09: "
        "the report's own dates contradict each other"
    )
    (tx,) = d.rows("20039001")
    assert (tx["disposition"], tx["tx_date"]) == (KEPT, "2026-12-12")  # judged by the rules, date untouched
    assert tx["details"]["lag_days"] is None and tx["details"]["date_problem"] == problem
    signal = d.signal("20039001")
    assert signal is not None and signal["event_time"] == "2026-12-12"
    assert signal["details"]["lag_days"] is None and signal["details"]["date_problem"] == problem
    assert counts(stats) == (1, 1, 0, 0, 0, 1)
    d.score()
    scored = d.signal("20039001")
    assert scored is not None and "dates as written" in build_brief(scored)
    assert "freshness" not in [c["code"] for c in scored["score_detail"]["components"]]


# --- amendments --------------------------------------------------------------------------------------
def test_an_amendment_repeating_a_stored_row_is_a_duplicate_and_a_corrected_row_is_a_new_fact(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store, senate=True)
    original = by_senator("aaaa1111-0000-4000-8000-000000000001", filed="2026-12-08")
    d.senate.add(report(original, [row("1", raw="Stock"), row("2", raw="Stock", ticker="BOLT")]))
    assert counts(d.go()) == (1, 1, 0, 0, 0, 2)

    amended = by_senator(
        "aaaa1111-0000-4000-8000-000000000002", amendment=1, original_report_date="2026-12-08"
    )
    d.senate.add(
        report(
            amended,
            [
                row("1", raw="Stock"),  # said again, unchanged
                row("2", raw="Stock", ticker="BOLT", low=250_001.0, high=500_000.0),  # the amount corrected
                row("3", raw="Stock", **BELOW),  # below the minimum: that rule comes first
            ],
        )
    )
    stats = d.later()

    filing = d.filing(amended.report_id, SRC_SENATE)
    assert (filing["form_type"], filing["disposition"], filing["payload"]["amendment"]) == ("PTR/A", KEPT, 1)
    repeat, corrected, small = d.rows(amended.report_id, SRC_SENATE)
    assert repeat["kill_reason"] == "ptr_amendment_duplicate"
    assert repeat["details"]["duplicate_of"] == f"senate_ptr:{original.report_id}"
    assert repeat["details"]["committee_match"]["level"] is None and repeat["details"]["sector"] == "defense"
    assert corrected["kill_reason"] is None and small["kill_reason"] == "ptr_below_min_amount"
    assert d.signal(amended.report_id, "1", SRC_SENATE) is None
    fact = d.signal(amended.report_id, "2", SRC_SENATE)
    assert fact is not None and (fact["amount_min"], fact["details"]["amendment"]) == (250_001.0, 1)
    assert "amendment" not in (d.signal(original.report_id, "1", SRC_SENATE) or {})["details"]
    assert counts(stats) == (1, 1, 0, 0, 0, 1)
    d.score()
    assert "in an amended report" in build_brief(d.signal(amended.report_id, "2", SRC_SENATE) or {})


def test_a_row_the_house_marks_amended_is_compared_the_same_way(settings: Settings, store: Store) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039001", filed="2026-12-08"), [row("1"), row("2", ticker="BOLT")]))
    d.go()

    marked = {"filing_status": "Amended", "amended_id": "20039001"}
    d.house.add(
        report(
            ref("20039002"),
            [
                row("1", details=marked),  # the same trade again
                row("2", ticker="BOLT", on="2026-12-04", details=marked),  # the date corrected
                row(
                    "3", details={"filing_status": "New"}
                ),  # not marked: a second trade, as far as anyone knows
            ],
        )
    )
    stats = d.later()

    filing = d.filing("20039002")
    assert (filing["form_type"], filing["payload"]["amendment"]) == ("PTR/A", 0)
    assert [t["kill_reason"] for t in d.rows("20039002")] == ["ptr_amendment_duplicate", None, None]
    assert d.rows("20039002")[0]["details"]["duplicate_of"] == "house_ptr:20039001"
    corrected = d.signal("20039002", "2")
    assert corrected is not None and "amendment" not in corrected["details"]  # the listing gave no number
    assert corrected["details"]["filing_status"] == "Amended"  # what the report prints under the row
    unmarked = d.signal("20039002", "3")
    assert unmarked is not None and "filing_status" not in unmarked["details"]
    assert counts(stats) == (1, 1, 0, 0, 0, 2)


def test_an_amendment_read_before_the_report_it_repeats_still_leaves_one_kept_row(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.add(
        report(ref("20039001", filed="2026-12-08"), [row("1")]),
        report(ref("20039002", filed="2026-12-09"), [row("1", details={"filing_status": "Amended"})]),
    )
    stats = d.go()

    # Newest first: the House marks amendments on the rows only, so the amended copy is read first.
    assert d.house.fetched == ["20039002", "20039001"]
    assert d.rows("20039002")[0]["kill_reason"] is None
    earlier = d.rows("20039001")[0]
    assert earlier["kill_reason"] == "ptr_amendment_duplicate"
    assert earlier["details"]["duplicate_of"] == "house_ptr:20039002"
    assert [s["key"] for s in store.signals()] == ["house_ptr:20039002:1"] and stats.signals == 1


def test_reports_the_listing_numbers_as_amendments_are_read_after_the_others(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store, senate=True)
    amended = by_senator("aaaa1111-0000-4000-8000-000000000002", amendment=1)
    original = by_senator("aaaa1111-0000-4000-8000-000000000001", filed="2026-12-08")
    d.senate.add(report(amended, [row("1", raw="Stock")]), report(original, [row("1", raw="Stock")]))
    d.go()

    assert d.senate.fetched == [original.report_id, amended.report_id]
    assert d.rows(original.report_id, SRC_SENATE)[0]["kill_reason"] is None
    assert d.rows(amended.report_id, SRC_SENATE)[0]["kill_reason"] == "ptr_amendment_duplicate"
    assert d.filing(amended.report_id, SRC_SENATE)["kill_reason"] == "ptr_amendment_duplicate"


def test_identical_rows_of_two_ordinary_reports_are_both_kept(settings: Settings, store: Store) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039001", filed="2026-12-08"), [row()]), report(ref("20039002"), [row()]))
    stats = d.go()

    assert counts(stats) == (2, 2, 0, 0, 0, 2)  # neither is an amendment: nothing says they are one trade


# --- running again -----------------------------------------------------------------------------------
def test_running_again_over_the_same_data_changes_nothing(settings: Settings, store: Store) -> None:
    def listings(target: Desk) -> None:
        target.house.add(
            report(ref("20039001"), [row(), row("2", **BELOW)]),
            report(ref("20039002"), [row(**BELOW)]),
            report(ref("8220001", paper=True), paper=True),
            report(ref("20038001", filed="2026-12-01"), [row(on="2026-11-25")], filed_at=OLD),
        )
        target.senate.add(report(by_senator(), [row(raw="Stock", ticker="BOLT")]))

    d = desk(settings, store, senate=True)
    listings(d)
    first = d.go()
    assert counts(first) == (4, 2, 1, 1, 0, 3)
    d.score()
    before = snapshot(store)

    again = d.later()
    assert counts(again) == (0, 0, 0, 0, 0, 0) and again.note == "House: nothing new; Senate: nothing new"
    assert len(d.house.fetched) == 4 and len(d.senate.fetched) == 1  # nothing was fetched a second time
    assert snapshot(store) == before and store.signals_to_score() == []

    # A restart: a new bot over the same store reads and counts nothing again either.
    restarted = desk(settings, store, senate=True, now=d.clock.now + timedelta(minutes=1))
    listings(restarted)
    assert counts(restarted.go()) == (0, 0, 0, 0, 0, 0)
    assert restarted.house.fetched == [] and restarted.loader.calls == []
    assert snapshot(store) == before and store.signals_to_score() == []


def test_a_kept_row_emitted_again_keeps_its_key(settings: Settings, store: Store) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039001"), [row()]))
    d.go()
    before = d.signal("20039001")
    assert before is not None

    store.execute("DELETE FROM filings")  # the filing has to be read again; its signal is still on file
    again = desk(settings, store, now=NOW + timedelta(minutes=10))
    again.house.add(report(ref("20039001"), [row()]))
    stats = again.go()

    after = again.signal("20039001")
    assert after is not None and (after["id"], after["key"]) == (before["id"], before["key"])
    assert after["filing_ids"] == [again.filing("20039001")["id"]]
    assert stats.signals == 0 and len(store.signals()) == 1  # refreshed, not emitted a second time


# --- one chamber must not stop the other -------------------------------------------------------------
def test_a_chamber_that_fails_does_not_stop_the_other(settings: Settings, store: Store) -> None:
    d = desk(settings, store, senate=True)
    d.house.discover_error = HTTPError(503, "https://disclosures-clerk.house.gov/FinancialDisclosure", "down")
    d.senate.add(report(by_senator(), [row(raw="Stock", ticker="BOLT")]))
    stats = d.go()

    assert counts(stats) == (1, 1, 0, 0, 1, 1)
    assert stats.note.startswith("House: failed (HTTPError: HTTP 503 for ")
    assert stats.note.endswith("; Senate: 1 new report, 1 kept")
    assert store.kv_get("congress:house_ptr:listed") is None  # only a successful listing is remembered
    assert store.kv_get("congress:senate_ptr:listed")["ids"] == [SENATE_ID]
    about = d.bot.describe()["sources"]
    assert about[SRC_HOUSE]["last_error"].startswith("2026-12-10T15:00:00Z HTTPError: HTTP 503 for ")
    assert (about[SRC_HOUSE]["last_ok_at"], about[SRC_SENATE]["last_error"]) == (None, None)
    assert about[SRC_SENATE]["last_ok_at"] == T0

    d.house.discover_error = None
    d.house.add(report(ref("20039001"), [row()]))
    recovered = d.later()
    assert counts(recovered) == (1, 1, 0, 0, 0, 1)
    assert d.bot.describe()["sources"][SRC_HOUSE]["last_error"] is None


def test_the_pass_fails_with_the_last_error_when_every_chamber_polled_failed(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store, senate=True)
    d.house.discover_error = RuntimeError("the index could not be read")
    d.senate.discover_error = HTTPError(500, "https://efdsearch.senate.gov/search/", "oops")
    with pytest.raises(HTTPError) as caught:
        d.go()
    assert caught.value.status == 500

    # One chamber off and the other failing is a failed pass as well.
    d.senate.on = (False, SENATE_OFF)
    d.clock.advance(seconds=900)
    with pytest.raises(RuntimeError, match="the index could not be read"):
        d.go()


@pytest.mark.parametrize(
    "refusal",
    [
        HostBlocked(403, "https://disclosures-clerk.house.gov/x.pdf", 1800.0, "Access Denied"),
        ConfigurationError("no contact declared for this host"),
    ],
    ids=["HostBlocked", "ConfigurationError"],
)
def test_a_refusal_stops_that_chamber_for_the_pass_and_stores_no_placeholders(
    settings: Settings, store: Store, refusal: Exception
) -> None:
    d = desk(settings, store, senate=True)
    newest, refused, oldest = (
        ref("20039003"),
        ref("20039002", filed="2026-12-08"),
        ref("20039001", filed="2026-12-07"),
    )
    d.house.add(report(newest, [row()]))
    d.house.break_report(refused, refusal)
    d.house.add(report(oldest, [row()], filed_at="2026-12-08T22:00:00Z"))
    d.senate.add(report(by_senator(), [row(raw="Stock", ticker="BOLT")]))
    stats = d.go()

    assert d.house.fetched == ["20039003", "20039002"]  # the third report was not asked for
    assert store.known_filing_ids(SRC_HOUSE, ["20039003", "20039002", "20039001"], include_errors=True) == {
        "20039003"
    }
    assert store.kv_get("congress:house_ptr:listed") is None
    assert f"House: failed ({type(refusal).__name__}: " in stats.note
    assert "after 1 new report, 1 kept; Senate: 1 new report, 1 kept" in stats.note
    assert counts(stats) == (2, 2, 0, 0, 1, 2)  # what was read before the refusal stays read

    d.house.outcomes["20039002"] = report(refused, [row()], filed_at="2026-12-08T21:00:00Z")
    nxt = d.later()
    assert d.house.fetched[2:] == ["20039002", "20039001"] and counts(nxt) == (2, 2, 0, 0, 0, 2)
    assert d.filing("20039002")["payload"]["visible_at"] is None  # no list had been remembered yet


def test_a_refusal_is_the_failure_of_the_pass_when_no_other_chamber_was_polled(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039002"), [row()]))
    d.house.break_report(
        ref("20039001", filed="2026-12-08"),
        HostBlocked(403, "https://disclosures-clerk.house.gov/x.pdf", 1800.0, "Access Denied"),
    )
    with pytest.raises(HostBlocked):
        d.go()

    assert d.filing("20039002")["disposition"] == KEPT and d.signal("20039002") is not None
    assert d.bot.ctx.wake.is_set()  # the signal emitted before the refusal still wakes CONVERGENCE
    assert store.find_filing(SRC_HOUSE, "20039001") is None


def test_a_source_that_switches_itself_off_mid_pass_is_treated_as_refused(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.break_report(ref("20039002"), RuntimeError("the search form answered with a block page"))
    d.house.pauses_on.add("20039002")
    d.house.add(report(ref("20039001", filed="2026-12-08"), [row()]))
    with pytest.raises(RuntimeError, match="block page"):
        d.go()

    assert d.house.fetched == ["20039002"] and store.scalar("SELECT COUNT(*) FROM filings") == 0
    off = d.later()
    assert (
        off.note == "House: off (paused for 30 minutes after a refusal); Senate: off (agreement not accepted)"
    )


# --- placeholders ------------------------------------------------------------------------------------
def test_a_report_that_cannot_be_read_waits_as_a_placeholder_and_counts_once_when_it_reads(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    target = ref("20039001")
    d.house.break_report(target, ValueError("the PDF could not be read"))
    first = d.go()

    assert counts(first) == (0, 0, 0, 0, 1, 0)
    assert first.note.startswith("House: 1 could not be read (asked for again later);")
    held = d.filing("20039001")
    assert (held["disposition"], held["n_rows"], held["actor"], held["actor_id"]) == (
        ERROR,
        0,
        "Hon. Dana Whitfield",
        None,
    )
    assert held["payload"]["error"] == "ValueError: the PDF could not be read"
    assert held["payload"]["match"] is None and held["payload"]["first_seen_at"] == T0
    assert (
        held["published_at"] == "2026-12-09T05:00:00Z"
    )  # the listed date: there is no report to read a stamp from
    assert store.kv_get("congress:house_ptr:listed")["ids"] == ["20039001"]  # the listing itself went through

    d.house.outcomes["20039001"] = report(target, [row()])
    second = d.later(seconds=600)
    assert counts(second) == (1, 1, 0, 0, 0, 1)
    done = d.filing("20039001")
    assert (done["disposition"], done["published_at"]) == (KEPT, LIVE)
    assert done["payload"]["first_seen_at"] == T0 and "error" not in done["payload"]
    assert store.scalar("SELECT COUNT(*) FROM filings") == 1

    third = d.later(seconds=600)
    assert counts(third) == (0, 0, 0, 0, 0, 0) and len(d.house.fetched) == 2


def test_a_report_that_keeps_failing_is_asked_for_less_and_less_often(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.break_report(ref("20039001"), ValueError("unreadable"))
    d.go()  # fails: asked for again at the next poll
    d.later(seconds=600)  # fails again: now two poll intervals are waited
    assert len(d.house.fetched) == 2

    resting = d.later(seconds=600)
    assert len(d.house.fetched) == 2 and counts(resting) == (0, 0, 0, 0, 0, 0)
    assert resting.note.startswith("House: 1 not asked for again yet;")
    d.later(seconds=600)
    assert len(d.house.fetched) == 3
    assert store.scalar("SELECT COUNT(*) FROM filings") == 1


def test_a_placeholder_keeps_the_moment_the_report_was_first_seen(settings: Settings, store: Store) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039001"), [row()]))
    d.go()

    late = ref("20038500", filed="2026-12-02")
    d.house.break_report(late, ValueError("unreadable"))
    d.later()  # appears between two polls, but cannot be read yet
    seen = d.clock.stamp
    held = d.filing("20038500")
    assert (held["payload"]["visible_at"], held["payload"]["first_seen_at"]) == (seen, seen)

    d.house.outcomes["20038500"] = report(late, [row(on="2026-11-28")], filed_at="2026-12-02T16:00:00Z")
    stats = d.later()
    done = d.filing("20038500")
    assert (done["payload"]["visible_at"], done["payload"]["first_seen_at"]) == (seen, seen)
    assert done["is_backfill"] == 0 and counts(stats) == (1, 1, 0, 0, 0, 1)
    signal = d.signal("20038500")
    assert signal is not None and signal["details"]["visible_at"] == seen


# --- reference data ----------------------------------------------------------------------------------
def test_an_issuer_the_reference_data_cannot_classify_is_kept_and_the_match_says_what_is_missing(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.add(
        report(ref("20039001"), [row("1", ticker="ZZZZ", name="Zeta Holdings"), row("2", ticker="ODDX")])
    )
    stats = d.go()

    unknown, unmapped = d.signal("20039001", "1"), d.signal("20039001", "2")
    assert unknown is not None and unmapped is not None and counts(stats) == (1, 1, 0, 0, 0, 2)
    details = unknown["details"]
    assert (details["issuer_cik"], details["sic"], details["sector"]) == (None, None, None)
    assert details["committee_match"] == {
        "level": None,
        "committee": None,
        "committee_name": None,
        "sector": None,
        "why": "the reference data has no issuer for the ticker ZZZZ",
        "chair_or_ranking": False,
        "title": None,
    }
    assert (unmapped["details"]["issuer_cik"], unmapped["details"]["sic"]) == ("0000999004", "9995")
    assert unmapped["details"]["sector"] is None
    assert unmapped["details"]["committee_match"]["why"] == (
        "SIC code 9995 is not mapped to one of the desk's sectors"
    )
    assert d.resolver.calls == ["ZZZZ", "ODDX"]


def test_a_roster_without_committee_assignments_is_named_next_to_a_missing_sector(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.roster.has_committees = False
    d.house.add(report(ref("20039001"), [row("1", ticker="ZZZZ"), row("2")]))
    d.go()

    unknown, known = d.signal("20039001", "1"), d.signal("20039001", "2")
    assert unknown is not None and known is not None
    assert unknown["details"]["committee_match"]["why"] == (
        "the reference data has no issuer for the ticker ZZZZ; the roster has no committee assignments either"
    )
    assert known["details"]["committee_match"]["why"] == NO_ASSIGNMENTS
    assert known["details"]["committee_match"]["level"] is None and known["details"]["sector"] == "defense"


def test_without_an_sec_contact_only_the_store_is_asked_and_the_match_says_why(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*_args: Any) -> None:
        raise AssertionError("EDGAR must not be asked while no SEC contact is declared")

    plant(monkeypatch, "edgar", module("edgar", lookup_ticker=never, EdgarError=RuntimeError))
    settings.sec_user_agent = ""
    store.put_entities([{k: v for k, v in ISSUERS["BOLT"].items() if v is not None}])
    d = desk(settings, store, own_resolver=False)
    d.house.add(report(ref("20039001"), [row("1", ticker="ZZZZ"), row("2", ticker="BOLT")]))
    stats = d.go()

    unknown, on_file = d.signal("20039001", "1"), d.signal("20039001", "2")
    assert unknown is not None and on_file is not None and counts(stats) == (1, 1, 0, 0, 0, 2)
    assert unknown["details"]["committee_match"]["level"] is None
    assert unknown["details"]["committee_match"]["why"] == congress.NO_SEC_CONTACT
    assert "SEC_USER_AGENT" in congress.NO_SEC_CONTACT and "industry" in congress.NO_SEC_CONTACT
    assert (on_file["details"]["issuer_cik"], on_file["details"]["sic"], on_file["details"]["sector"]) == (
        "0000999002",
        "6022",
        "financials",
    )
    assert on_file["details"]["committee_match"]["level"] == LEVEL_BROAD  # Ways and Means: economy-wide
    assert "reference data" not in stats.note  # nothing failed: there was simply nobody to ask


def test_the_default_resolver_asks_edgar_only_for_what_the_store_lacks_and_only_for_rows_it_would_keep(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[Any, Any, str]] = []

    async def lookup_ticker(http: Any, store_: Any, ticker: str) -> dict[str, Any] | None:
        asked.append((http, store_, ticker))
        return ISSUERS.get(ticker)

    plant(monkeypatch, "edgar", module("edgar", lookup_ticker=lookup_ticker, EdgarError=RuntimeError))
    store.put_entities([{k: v for k, v in ISSUERS["BOLT"].items() if v is not None}])
    d = desk(settings, store, own_resolver=False)  # the test settings declare an SEC contact
    d.house.add(
        report(
            ref("20039001"),
            [
                row("1"),  # not on file: looked up
                row("2", ticker="BOLT"),  # on file with its SIC code: no request
                row("3", ticker="ZZZZ", **BELOW),  # dies anyway: no request
                row("4", on="2026-12-02"),  # the same ticker again: asked once per pass
            ],
        )
    )
    stats = d.go()

    assert asked == [(d.http, store, "ACME")]
    looked_up, stored, small, repeat = d.rows("20039001")
    assert (looked_up["details"]["sector"], stored["details"]["sector"]) == ("defense", "financials")
    assert repeat["details"]["sector"] == "defense" and small["kill_reason"] == "ptr_below_min_amount"
    assert small["details"]["committee_match"]["why"] == (
        "not looked up: the row is not kept, so no reference request was spent on it"
    )
    assert counts(stats) == (1, 1, 0, 0, 0, 3)


class LookupFailed(RuntimeError):
    """Stands in for ``edgar.EdgarError`` in the planted module."""


@pytest.mark.parametrize(
    "failure, stops_asking",
    [
        (LookupFailed("EDGAR has no such filer"), False),
        (HTTPError(500, "https://data.example.test/submissions", "oops"), False),
        (HostBlocked(403, "https://data.example.test/submissions", 600.0, "blocked"), True),
        (ConfigurationError("no SEC contact declared"), True),
        (None, True),  # the module itself cannot be imported
    ],
    ids=["EdgarError", "HTTPError", "HostBlocked", "ConfigurationError", "ImportError"],
)
def test_reference_data_that_cannot_answer_means_unknown_for_now_and_never_a_failed_pass(
    settings: Settings,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception | None,
    stops_asking: bool,
) -> None:
    asked: list[str] = []

    async def lookup_ticker(_http: Any, _store: Any, ticker: str) -> dict[str, Any] | None:
        asked.append(ticker)
        assert failure is not None
        raise failure

    planted = (
        None if failure is None else module("edgar", lookup_ticker=lookup_ticker, EdgarError=LookupFailed)
    )
    plant(monkeypatch, "edgar", planted)
    d = desk(settings, store, own_resolver=False)
    d.house.add(report(ref("20039001"), [row("1"), row("2", ticker="BOLT")]))
    with caplog.at_level("WARNING", logger="insiderdesk.bots.congress"):
        stats = d.go()

    kind = "ModuleNotFoundError" if failure is None else type(failure).__name__
    assert counts(stats) == (1, 1, 0, 0, 0, 2)  # both rows are still kept
    for row_id in ("1", "2"):
        signal = d.signal("20039001", row_id)
        assert signal is not None and signal["details"]["sector"] is None
        assert signal["details"]["committee_match"]["why"] == (
            f"the reference data could not answer during this run ({kind}): unknown for now"
        )
    assert asked == ([] if failure is None else ["ACME"] if stops_asking else ["ACME", "BOLT"])
    assert f"reference data: 2 tickers unknown for now ({kind}: " in stats.note
    warnings = [r for r in caplog.records if "reference lookup failed" in r.getMessage()]
    assert len(warnings) == 1  # one warning per run, however many tickers are affected


def test_an_injected_resolver_that_is_refused_is_not_asked_again_in_the_pass(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.resolver.error = HostBlocked(429, "https://data.example.test/submissions", 600.0, "slow down")
    d.house.add(report(ref("20039001"), [row("1"), row("2", ticker="BOLT")]))
    stats = d.go()

    assert d.resolver.calls == ["ACME"] and counts(stats) == (1, 1, 0, 0, 0, 2)
    d.resolver.error = None
    d.house.add(report(ref("20039002"), [row("1", ticker="BOLT")]))
    d.later()
    assert d.resolver.calls == ["ACME", "BOLT"]  # the next pass asks again
    fresh = d.signal("20039002")
    assert fresh is not None and fresh["details"]["sector"] == "financials"


def test_at_most_forty_reference_lookups_per_pass_ten_of_them_reserved_for_live_rows(
    settings: Settings, store: Store
) -> None:
    def many(prefix: str, n: int) -> list[PtrRow]:
        return [
            row(str(i), ticker=f"{prefix}{i:02d}", name=f"Company {prefix}{i:02d}") for i in range(1, n + 1)
        ]

    d = desk(settings, store)
    d.house.add(report(ref("20039001"), many("L", 45)))
    live = d.go()

    assert len(d.resolver.calls) == congress.RESOLVER_BUDGET == 40 and live.signals == 45
    left_out = [
        t for t in d.rows("20039001") if t["details"]["committee_match"]["why"].startswith("not looked up")
    ]
    assert [t["ticker"] for t in left_out] == ["L41", "L42", "L43", "L44", "L45"]
    assert left_out[0]["details"]["committee_match"]["why"] == (
        "not looked up: the limit of 40 reference lookups per run was reached"
    )
    assert "reference data: the limit of 40 lookups per run was reached, 5 tickers not looked up" in live.note

    # History may use what is left after the reserve: 30 of the 40. The poll comes after a gap
    # longer than ALERT_MAX_AGE_HOURS, so the report is not seen to appear: its old stamp decides.
    d.resolver.calls.clear()
    d.house.add(report(ref("20038001", filed="2026-12-01"), many("H", 35), filed_at=OLD))
    history = d.later(hours=49)
    assert d.filing("20038001")["is_backfill"] == 1
    assert len(d.resolver.calls) == congress.RESOLVER_BUDGET - congress.LIVE_RESERVE == 30
    assert "5 tickers not looked up" in history.note

    # Live rows are read first and may use the whole budget; history then stops at 30 in all.
    # Again after a gap, so that each report's own stamp decides (now: 2026-12-14T17:00Z).
    d.resolver.calls.clear()
    d.house.add(
        report(ref("20039002", filed="2026-12-14"), many("M", 12), filed_at="2026-12-14T15:00:00Z"),
        report(ref("20038002", filed="2026-12-02"), many("N", 35), filed_at="2026-12-02T15:00:00Z"),
    )
    mixed = d.later(hours=49)
    assert (d.filing("20039002")["is_backfill"], d.filing("20038002")["is_backfill"]) == (0, 1)
    assert [c[0] for c in d.resolver.calls].count("M") == 12 and [c[0] for c in d.resolver.calls].count(
        "N"
    ) == 18
    assert "17 tickers not looked up" in mixed.note

    # A report seen to appear between two close polls is live whatever its stamp: the full budget.
    d.resolver.calls.clear()
    d.house.add(report(ref("20038003", filed="2026-12-03"), many("S", 35), filed_at="2026-12-03T15:00:00Z"))
    surfaced = d.later()
    assert d.filing("20038003")["payload"]["visible_at"] == d.clock.stamp
    assert len(d.resolver.calls) == 35 and "not looked up" not in surfaced.note


# --- prices ------------------------------------------------------------------------------------------
def test_prices_are_context_for_kept_live_rows_only_at_most_ten_per_pass(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store, own_pricer=True)
    d.pricer.known["P03"] = None  # the helper has no price for this one
    d.pricer.known["P04"] = {"date": None, "close": None, "last": 12.0, "source": "fake prices"}
    d.house.add(
        report(
            ref("20039001"),
            [row(str(i), ticker=f"P{i:02d}", name=f"Company P{i:02d}") for i in range(1, 13)]
            + [row("13", ticker="P01"), row("14", ticker="P13", **BELOW)],
        ),
        report(ref("20038001", filed="2026-12-01"), [row(ticker="OLDX", on="2026-11-25")], filed_at=OLD),
    )
    stats = d.go()

    # Ten lookups, for kept rows of the live report only.
    assert [c[0] for c in d.pricer.calls] == [f"P{i:02d}" for i in range(1, 11)]
    assert d.pricer.calls[0] == ("P01", "2026-12-03")
    by_row = {t["details"]["row"]: d.signal("20039001", t["details"]["row"]) for t in d.rows("20039001")}
    quoted = {"date": "2026-12-03", "close": 50.0, "last": 55.0, "source": "fake prices"}
    assert (by_row["1"] or {})["details"]["ref_price"] == quoted  # exactly the four keys of the contract
    assert (by_row["13"] or {})["details"]["ref_price"] == quoted  # same ticker and date: asked once
    for without in ("3", "4", "11", "12"):  # no answer, no close, and two beyond the limit
        assert "ref_price" not in (by_row[without] or {})["details"]
    assert by_row["14"] is None  # below the minimum: never priced
    context = d.signal("20038001")
    assert context is not None and "ref_price" not in context["details"]  # history is never priced
    assert counts(stats) == (1, 1, 0, 0, 0, 14)


def test_a_price_helper_that_fails_never_costs_a_row(settings: Settings, store: Store) -> None:
    d = desk(settings, store, own_pricer=True)
    d.pricer.error = RuntimeError("price service unreachable")
    d.house.add(report(ref("20039001"), [row()]))
    stats = d.go()

    signal = d.signal("20039001")
    assert signal is not None and "ref_price" not in signal["details"] and counts(stats) == (1, 1, 0, 0, 0, 1)
    assert d.pricer.calls == [("ACME", "2026-12-03")]


def test_no_price_is_looked_up_when_the_price_provider_is_off(settings: Settings, store: Store) -> None:
    assert settings.price_provider == "none"
    d = desk(settings, store)  # no pricer injected: the default one follows PRICE_PROVIDER
    d.house.add(report(ref("20039001"), [row()]))
    stats = d.go()

    signal = d.signal("20039001")
    assert signal is not None and "ref_price" not in signal["details"] and stats.requests == 0


@respx.mock
def test_the_default_pricer_takes_the_close_of_the_trade_date_from_the_price_helper(
    settings: Settings, store: Store
) -> None:
    settings.price_provider = "yahoo"
    chart = json.loads((FIXTURES / "prices" / "yahoo_chart_AAPL.json").read_text())
    route = respx.get(prices.CHART_URL.format(symbol="AAPL")).mock(
        return_value=httpx.Response(200, json=chart)
    )
    unknown = respx.get(prices.CHART_URL.format(symbol="NOPE")).mock(return_value=httpx.Response(500))
    d = desk(settings, store, now=datetime(2026, 12, 11, 22, 0, tzinfo=timezone.utc))
    d.house.add(
        report(
            ref("20039001", filed="2026-12-11"),
            [row("1", ticker="AAPL", name="Apple Inc. - Common Stock"), row("2", ticker="NOPE")],
            filed_at="2026-12-11T16:00:00Z",
        )
    )
    stats = d.go()

    quote, bars = prices.parse_chart(chart)
    close = next(bar.close for bar in bars if bar.day == "2026-12-03")
    priced, unpriced = d.signal("20039001", "1"), d.signal("20039001", "2")
    assert priced is not None and unpriced is not None
    assert priced["details"]["ref_price"] == {
        "date": "2026-12-03",
        "close": close,
        "last": quote.price,
        "source": "yahoo",
    }
    assert "ref_price" not in unpriced["details"]  # the helper failed: the row is kept without a price
    assert route.call_count == 1 and unknown.call_count >= 1
    assert stats.requests == route.call_count + unknown.call_count
    asked_from = datetime.fromtimestamp(int(route.calls.last.request.url.params["period1"]), tz=timezone.utc)
    assert asked_from.date() == date(2026, 11, 26)  # a week before the trade, for weekends and holidays


@respx.mock
def test_the_default_pricer_lets_the_price_data_name_a_fund(settings: Settings, store: Store) -> None:
    settings.price_provider = "yahoo"
    chart = json.loads((FIXTURES / "prices" / "yahoo_chart_AAPL.json").read_text())
    chart["chart"]["result"][0]["meta"]["instrumentType"] = "ETF"
    respx.get(prices.CHART_URL.format(symbol="AAPL")).mock(return_value=httpx.Response(200, json=chart))
    d = desk(settings, store, now=datetime(2026, 12, 11, 22, 0, tzinfo=timezone.utc))
    d.house.add(
        report(ref("20039001", filed="2026-12-11"), [row(ticker="AAPL")], filed_at="2026-12-11T16:00:00Z")
    )
    d.go()

    (tx,) = d.rows("20039001")
    assert tx["kill_reason"] == "ptr_fund_or_etf"
    assert tx["details"]["fund_why"] == "the price data (yahoo) lists AAPL as ETF"


# --- clusters ----------------------------------------------------------------------------------------
def test_a_new_trade_sends_earlier_signals_on_the_ticker_back_to_be_scored_with_the_larger_cluster(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store, senate=True)
    d.house.add(
        report(ref("20039001"), [row()]),
        report(ref("20039002"), [row(ticker="BOLT")]),
        report(ref("20037001", filed="2026-10-30"), [row(on="2026-10-28")], filed_at="2026-10-30T15:00:00Z"),
    )
    d.go()
    d.score()
    first, other, long_ago = d.signal("20039001"), d.signal("20039002"), d.signal("20037001")
    assert first is not None and other is not None and long_ago is not None
    assert store.signals_to_score() == [] and first["score_detail"]["evidence"]["cluster"] != []
    before = first["score"]

    d.senate.listing.clear()
    d.senate.add(report(by_senator(), [row(raw="Stock", on="2026-12-05")]))  # a senator buys ACME too
    stats = d.later()
    second = d.signal(SENATE_ID, "1", SRC_SENATE)
    assert second is not None and stats.signals == 1

    waiting = {s["id"] for s in store.signals_to_score()}
    assert waiting == {first["id"], second["id"]}  # not the other ticker, not the one outside the window
    d.score()
    rescored = d.signal("20039001")
    assert rescored is not None and rescored["score"] > before
    assert sorted(m["name"] for m in rescored["score_detail"]["evidence"]["cluster"]) == [
        "Dana Whitfield",
        "James Okafor",
    ]
    assert (d.signal("20037001") or {})["rescore"] == 0 and (d.signal("20039002") or {})["rescore"] == 0


# --- the numbers of a pass ---------------------------------------------------------------------------
def test_the_numbers_and_the_note_of_a_mixed_pass(settings: Settings, store: Store) -> None:
    d = desk(settings, store, senate=True)
    d.house.add(
        report(ref("20039001"), [row(), row("2", ticker="BOLT")]),
        report(ref("20039002"), [row(**BELOW)]),
        report(ref("20039003"), [row(**TREASURY)]),
        report(ref("20039004"), []),
        report(ref("8220001", paper=True), paper=True),
        report(ref("20039005", filer="Hon. Priya Raman"), [row()]),
        report(ref("20038001", filed="2026-12-01"), [row(on="2026-11-25")], filed_at=OLD),
    )
    d.house.break_report(ref("20039006"), ValueError("unreadable"))
    d.senate.discover_error = HTTPError(503, "https://efdsearch.senate.gov/search/", "maintenance")
    stats = d.go()

    assert (stats.scanned, stats.kept, stats.killed, stats.unparsed) == (5, 1, 3, 1)
    assert stats.errors == 3  # one unreadable report, one filer not placed yet, one chamber down
    assert stats.signals == 3  # two live rows and one row of history
    assert stats.kill_reasons == {
        "ptr_below_min_amount": 1,
        "ptr_non_equity_asset": 1,
        "ptr_no_transactions": 1,
    }
    assert stats.requests == 0
    house, senate = stats.note.split("; ")
    assert house == (
        "House: 5 new reports, 1 kept, 1 older stored as history, "
        "1 could not be read (asked for again later), 1 filed by someone the roster does not know yet"
    )
    assert senate.startswith("Senate: failed (HTTPError: HTTP 503 for ")
    lower = store.funnel()["by_source"][SRC_HOUSE]
    assert (lower["scanned"], lower[KEPT], lower[KILLED], lower[UNPARSED], lower[ERROR]) == (7, 1, 3, 1, 2)
    assert store.history_counts()["by_source"][SRC_HOUSE] == 1


@respx.mock
def test_requests_made_during_a_pass_are_counted(settings: Settings, store: Store) -> None:
    page = respx.get("https://reports.example.test/20039001").mock(
        return_value=httpx.Response(200, text="ok")
    )
    d = desk(settings, store)

    class Fetching(FakeSource):
        async def fetch(self, ref: ReportRef) -> PtrReport:
            await d.http.get_text(f"https://reports.example.test/{ref.report_id}")
            return await super().fetch(ref)

    source = Fetching(SRC_HOUSE)
    source.add(report(ref("20039001"), [row()]))
    bot = CongressRadar(d.bot.ctx, sources=[source], roster_loader=d.loader, resolver=d.resolver)
    stats = run(bot.run_once())

    assert page.call_count == 1 and stats.requests == 1 and counts(stats) == (1, 1, 0, 0, 0, 1)


# --- enabled, interval, describe, doctor -------------------------------------------------------------
def test_the_bot_is_on_while_one_chamber_is_and_says_why_when_none_is(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store, senate=True)
    assert d.bot.enabled() == (True, "") and d.bot.interval() == 600.0  # the shorter of 600 and 900

    d.house.on = (False, "paused for 25 minutes after a refusal")
    assert d.bot.enabled() == (True, "") and d.bot.interval() == 900.0
    d.senate.on = (False, SENATE_OFF)
    assert d.bot.enabled() == (
        False,
        "House: paused for 25 minutes after a refusal; Senate: agreement not accepted",
    )
    stats = d.go()  # nothing to poll is not a failure
    assert counts(stats) == (0, 0, 0, 0, 0, 0)
    assert (
        stats.note
        == "House: off (paused for 25 minutes after a refusal); Senate: off (agreement not accepted)"
    )
    assert d.house.asked_since == [] and d.senate.asked_since == []

    d.house.on = (True, "")
    settings.house_poll_seconds = 5
    assert d.bot.interval() == 60.0  # never under a minute


def test_each_chamber_is_polled_at_its_own_interval_and_a_new_process_polls_at_once(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store, senate=True)

    def polls() -> tuple[int, int]:
        return len(d.house.asked_since), len(d.senate.asked_since)

    d.go()
    assert polls() == (1, 1)
    early = d.later(seconds=300)
    assert polls() == (1, 1) and early.note == "House: next poll in 300 s; Senate: next poll in 600 s"
    on_time = d.later(seconds=300)  # ten minutes after the first pass: the House is due
    assert polls() == (2, 1) and on_time.note == "House: nothing new; Senate: next poll in 300 s"
    d.later(seconds=299.5)  # the engine's timer is not exact: half a second early still counts
    assert polls() == (2, 2)

    restarted = desk(settings, store, senate=True, now=d.clock.now + timedelta(seconds=1))
    restarted.go()
    assert (len(restarted.house.asked_since), len(restarted.senate.asked_since)) == (1, 1)


def test_describe_gives_thresholds_each_source_and_the_roster(settings: Settings, store: Store) -> None:
    d = desk(settings, store)
    d.house.state = lambda: {"mode": "index and search", "paused_until": None}  # type: ignore[attr-defined]
    assert d.bot.describe() == {
        "min_usd": 15_001.0,
        "cluster_days": 30,
        "backfill_days": 45,
        "max_reports_per_source": 120,
        "sources": {
            SRC_HOUSE: {
                "label": "House PTR",
                "enabled": True,
                "reason": "",
                "poll_seconds": 600.0,
                "last_ok_at": None,
                "last_error": None,
                "state": {"mode": "index and search", "paused_until": None},
            },
            SRC_SENATE: {
                "label": "Senate PTR",
                "enabled": False,
                "reason": SENATE_OFF,
                "poll_seconds": 900.0,
                "last_ok_at": None,
                "last_error": None,
            },
        },
    }

    d.house.add(report(ref("20039001"), [row()]))
    d.go()
    about = d.bot.describe()
    assert about["sources"][SRC_HOUSE]["last_ok_at"] == T0  # type: ignore[index]
    assert about["roster"] == {
        "congress": 119,
        "as_of": "2026-12-10T12:00:00Z",
        "members": 2,
        "with_committees": 2,
        "source": "invented for the tests",
    }


def test_doctor_reports_on_sources_roster_and_reference_data_without_asking_either_chamber(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant(monkeypatch, "house", module("house", USE_NOTICE="It is unlawful to use these statements for ..."))
    d = desk(settings, store)
    d.house.add(report(ref("20039001"), [row()]))
    checks = run(d.bot.doctor())

    assert [(c.name, c.ok) for c in checks] == [
        ("House PTR", True),
        ("Senate PTR", None),
        ("roster", True),
        ("House use notice", None),
        ("reference data", True),
    ]
    detail = {c.name: c.detail for c in checks}
    assert detail["House PTR"] == "on - polled every 600 s"
    assert detail["Senate PTR"] == "off - agreement not accepted"
    assert detail["roster"] == "Congress 119, 2 members, 3.0 h old, committee assignments present"
    assert detail["House use notice"] == "It is unlawful to use these statements for ..."
    assert detail["reference data"] == "tickers are resolved to industries by the resolver in use"
    assert all(len(c.name) <= 18 for c in checks)  # the CLI prints names in an 18-character column
    # Nothing was listed, fetched or stored; the roster loaded for the check is kept for the next pass.
    assert d.house.asked_since == [] and d.house.fetched == [] and d.senate.asked_since == []
    assert store.scalar("SELECT COUNT(*) FROM filings") == 0 and len(d.loader.calls) == 1
    d.go()
    assert len(d.loader.calls) == 1


def test_doctor_names_what_is_missing(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant(monkeypatch, "house", None)
    plant(monkeypatch, "senate", None)
    settings.sec_user_agent = ""
    clock = Clock()

    async def no_roster() -> FakeRoster:
        raise RuntimeError("the roster data could not be fetched")

    http = Http(settings, store, sleep=no_sleep, retries=0)
    bot = CongressRadar(
        Context(settings=settings, store=store, http=http, now=clock), roster_loader=no_roster
    )

    on, why = bot.enabled()
    assert on is False
    assert "House: the House source could not be loaded (" in why
    assert "Senate: the Senate source could not be loaded (" in why
    checks = run(bot.doctor())
    assert [(c.name, c.ok) for c in checks] == [
        ("House PTR", False),
        ("Senate PTR", False),
        ("roster", False),
        ("reference data", None),  # no "House use notice": that module cannot be imported here
    ]
    detail = {c.name: c.detail for c in checks}
    assert "the roster data could not be fetched" in detail["roster"]
    assert detail["reference data"].startswith("SEC_USER_AGENT is not set")
    assert run(bot.run_once()).note.startswith("House: off (the House source could not be loaded")

    d = desk(settings, store, own_resolver=False)
    d.roster.has_committees, d.roster.as_of = False, None
    roster_check = next(c for c in run(d.bot.doctor()) if c.name == "roster")
    assert (roster_check.ok, roster_check.detail) == (
        True,
        "Congress 119, 2 members, age unknown, committee assignments not published yet",
    )


def test_the_default_sources_are_the_two_chambers_clients_built_on_first_use(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[tuple[str, tuple[Any, ...]]] = []

    class Client:
        source = ""
        answer: tuple[bool, str] = (True, "")

        def __init__(self, *args: Any) -> None:
            built.append((type(self).__name__, args))

        def enabled(self) -> tuple[bool, str]:
            return self.answer

        async def discover(self, since: date) -> list[ReportRef]:
            return []

    class HouseClerk(Client):
        source = SRC_HOUSE

    class SenateEFD(Client):
        source = SRC_SENATE
        answer = (False, "Senate feed is off. Read the agreement and set the switch to accept it.")

    plant(monkeypatch, "house", module("house", HouseClerk=HouseClerk, USE_NOTICE="notice"))
    plant(monkeypatch, "senate", module("senate", SenateEFD=SenateEFD))
    clock = Clock()
    http = Http(settings, store, sleep=no_sleep, retries=0)
    bot = CongressRadar(Context(settings=settings, store=store, http=http, now=clock))

    assert built == []  # nothing is imported or built at start-up
    assert bot.enabled() == (True, "") and bot.interval() == 600.0
    assert built == [
        ("HouseClerk", (http, settings, store, clock)),
        ("SenateEFD", (http, settings, store, clock)),
    ]
    stats = run(bot.run_once())
    assert stats.note == "House: nothing new; Senate: off (Senate feed is off)"
    assert len(built) == 2  # built once, kept


def test_the_default_roster_loader_is_load_roster_with_the_desks_http_store_and_clock(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Any, ...]] = []
    roster = FakeRoster()

    async def load_roster(http: Any, store_: Any, *, now: Any, max_age_hours: float = 24.0) -> FakeRoster:
        seen.append((http, store_, now, max_age_hours))
        return roster

    monkeypatch.setattr(congress.legislators, "load_roster", load_roster)
    clock = Clock()
    http = Http(settings, store, sleep=no_sleep, retries=0)
    house = FakeSource(SRC_HOUSE)
    house.add(report(ref("20039001"), [row()]))
    bot = CongressRadar(
        Context(settings=settings, store=store, http=http, now=clock),
        sources=[house],
        resolver=FakeResolver(),
    )
    stats = run(bot.run_once())

    assert seen == [(http, store, clock, 24.0)] and counts(stats) == (1, 1, 0, 0, 0, 1)


# --- the roster --------------------------------------------------------------------------------------
def test_the_roster_is_loaded_once_per_pass_kept_between_passes_and_loaded_again_after_six_hours(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039001"), [row()]), report(ref("20039002"), [row()]))
    d.go()
    assert len(d.loader.calls) == 1

    d.house.add(report(ref("20039003"), [row()]))
    d.later(hours=5)
    assert len(d.loader.calls) == 1  # still fresh
    d.house.add(report(ref("20039004"), [row()]))
    d.later(hours=1)
    assert len(d.loader.calls) == 2  # six hours old: loaded again
    d.later(hours=7)
    assert len(d.loader.calls) == 2  # nothing to read: nothing to load


def test_a_pass_without_any_roster_fails_and_leaves_the_reports_for_the_next_one(
    settings: Settings, store: Store
) -> None:
    d = desk(settings, store)
    d.loader.error = RuntimeError("the roster data could not be fetched")
    d.house.add(report(ref("20039001"), [row()]))
    with pytest.raises(RosterUnavailable, match="the roster data could not be fetched"):
        d.go()
    assert store.scalar("SELECT COUNT(*) FROM filings") == 0  # nothing is judged blind
    assert store.kv_get("congress:house_ptr:listed") is None

    d.loader.error = None
    stats = d.later()
    assert counts(stats) == (1, 1, 0, 0, 0, 1)


def test_a_roster_that_cannot_be_refreshed_keeps_the_one_in_memory(settings: Settings, store: Store) -> None:
    d = desk(settings, store)
    d.house.add(report(ref("20039001"), [row()]))
    d.go()

    d.loader.error = RuntimeError("the roster data could not be fetched")
    d.house.add(report(ref("20039002"), [row()]))
    stats = d.later(hours=7)
    assert len(d.loader.calls) == 2 and counts(stats) == (1, 1, 0, 0, 0, 1)


# --- small pure helpers ------------------------------------------------------------------------------
def test_small_helpers() -> None:
    assert congress.display_name("Acme Robotics Inc - Common Stock (ACME) [ST]", "ACME") == (
        "Acme Robotics Inc - Common Stock"
    )
    assert congress.display_name("  Acme   Robotics Inc  ", "ACME") == "Acme Robotics Inc"
    assert congress.display_name("", "ACME") == "ACME"
    types_and_directions = {
        TX_PURCHASE: DIR_BUY,
        TX_SALE_FULL: DIR_SELL,
        TX_SALE_PARTIAL: DIR_SELL,
        TX_EXCHANGE: DIR_OTHER,
        None: DIR_OTHER,
    }
    for tx_type, direction in types_and_directions.items():
        assert congress.direction_of(tx_type) == direction
    # Filing stamps: midnight UTC names the day itself, any other time is read in Washington.
    assert congress.eastern_day("2026-12-09T00:00:00Z") == "2026-12-09"
    assert congress.eastern_day("2026-12-10T01:30:00Z") == "2026-12-09"
    assert congress.eastern_day(None) is None and congress.eastern_day("not a stamp") is None
    extra = {
        "pages": 3,
        "encrypted": False,
        "etag": None,
        "ratio": 0.5,
        "title": "Periodic Transaction Report",
        "blob": "x" * 201,
        "filer": {"name": "nested"},
        "labels": ["New", "Amended"],
        "long": list(range(13)),
        "nested": [["a"]],
    }
    assert congress.plain_values(extra) == {
        "pages": 3,
        "encrypted": False,
        "etag": None,
        "ratio": 0.5,
        "title": "Periodic Transaction Report",
    }
    assert congress.plain_values(extra, skip=("pages",), lists=True) == {
        "encrypted": False,
        "etag": None,
        "ratio": 0.5,
        "title": "Periodic Transaction Report",
        "labels": ["New", "Amended"],
    }
    assert congress.plain_values(None) == {} and congress.plain_values(["not", "a", "dict"]) == {}
