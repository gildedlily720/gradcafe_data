"""Bot 2 - CONGRESS RADAR.

Reads the Periodic Transaction Reports (PTRs) that members of Congress file with the House Clerk
and with the Senate, judges every row of every report, and hands each row that survives to
CONVERGENCE as one ``congress_trade`` signal. A row survives when a legislator who was in office
on the day of the trade bought or sold the stock or an option of a single company, identified by a
ticker, in a disclosed range that reaches ``CONGRESS_MIN_USD``.

What is copied, what is computed, what is looked up and what is judged
-----------------------------------------------------------------------
* **Copied** from the report or from the chamber's list: names, dates, tickers, asset names and
  types, owners, amount ranges, comments, the filing stamp and the link.
* **Computed** from those and from stored records: the days between trade and filing, whether an
  amended row repeats a stored one, whether a report is history, the counts of a pass.
* **Looked up**, never guessed: who the filer is and whether they were in office (the roster), the
  issuer's SEC industry code (reference data), the committees that oversee that industry (the
  roster), a closing price for the context line (optional). When a lookup has no answer the record
  says what is missing (``why``, ``date_problem``, a warning) instead of filling the gap.
* **Judged here**, each explained where it is coded: which asset types and names mean "fund"
  (:data:`FUND_TYPES`, :data:`FUND_WORDS`, :data:`FUND_ISSUER`); when a report counts as "seen to appear"
  (:meth:`CongressRadar._first_sight`); how long and how often a filer the roster cannot place is
  asked about again (:data:`UNMATCHED_GRACE`, :meth:`CongressRadar._hold`), and that a roster
  answer it calls provisional (a sitting legislator whose new term is not published yet) waits in
  the same way instead of turning the rows into "not a member"; that requests for reference data
  are spent only on rows that reach the minimum amount (:meth:`CongressRadar._issuer`); that the
  age limit for history is CONVERGENCE's, slack included (:meth:`CongressRadar._max_age`); that
  an amendment's repeat of a row is recognised whichever of
  the two reports was read first (:meth:`CongressRadar._repeats_stored_row`); that committee seats
  and leadership count only for a legislator in office on the filing date.

The two chambers are polled independently: a failure or a refusal of one never stops the other.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any

from ..http import ConfigurationError, HostBlocked, HTTPError, scrub
from ..models import (
    BOT_CONGRESS,
    DIR_BUY,
    DIR_OTHER,
    DIR_SELL,
    ERROR,
    KEPT,
    KILLED,
    KIND_CONGRESS_TRADE,
    SOURCE_LABELS,
    SRC_HOUSE,
    SRC_SENATE,
    UNPARSED,
    Filing,
    RunStats,
    Signal,
    Transaction,
)
from ..sectors import SECTORS, sector_for_sic
from ..sources import legislators
from ..sources.legislators import MATCH_AMBIGUOUS, MATCH_SITTING, MATCH_UNKNOWN, Member, MemberMatch, Roster
from ..sources.ptr import (
    ASSET_OPTION,
    ASSET_STOCK,
    PRECISION_DATE,
    TX_EXCHANGE,
    TX_PURCHASE,
    TX_SALE_FULL,
    TX_SALE_PARTIAL,
    TX_TYPES,
    PtrReport,
    PtrRow,
    PtrSource,
    ReportRef,
    clean_ticker,
)
from ..timeutil import days_between, eastern_to_utc_iso, iso, parse_date, parse_iso, to_eastern
from .base import Bot, Check, Context
from .convergence import DATE_PRECISION_SLACK_HOURS

RosterLoader = Callable[[], Awaitable[Roster]]
Resolver = Callable[[str], Awaitable[dict[str, Any] | None]]
Pricer = Callable[[str, str], Awaitable[dict[str, Any] | None]]

MAX_REPORTS_PER_SOURCE = 120  # reports read per source in one pass; the rest wait for the next pass
RESOLVER_BUDGET = 40  # reference lookups per pass that may reach the network
LIVE_RESERVE = 10  # of those, the share kept back for rows of live reports (history uses the rest)
PRICER_BUDGET = 10  # price lookups per pass
PRICE_LOOKBACK_DAYS = 7  # how far before the trade the last close is looked for (weekends, holidays)
ROSTER_MAX_AGE = timedelta(hours=6)  # the roster held in memory is loaded again after this long
UNMATCHED_GRACE = timedelta(days=5)  # how long a filer the roster cannot place is asked about again
RETRY_CEILING = timedelta(hours=6)  # the longest wait before a report that keeps failing is read again
MIN_INTERVAL_SECONDS = 60.0
DUE_SLACK_SECONDS = 1.0  # a poll this close to due is made now: the engine's timer is not exact
MAX_EXTRA_CHARS = 200  # longer strings of a source's ``extra`` are left out of the stored payload
MAX_EXTRA_ITEMS = 12  # longer lists of a row's ``details`` are left out of the stored row

LISTED_KEY = "congress:{source}:listed"  # {"at": UTC ISO, "ids": [...], "since": "YYYY-MM-DD"}

# The order in which the row rules are applied; the first that fires decides. Also the tie-break
# for the reason of a filing whose rows were killed for different reasons.
RULES = (
    "ptr_not_member",
    "ptr_unreadable_row",
    "ptr_exchange",
    "ptr_non_equity_asset",
    "ptr_fund_or_etf",
    "ptr_no_ticker",
    "ptr_below_min_amount",
    "ptr_amendment_duplicate",
)

# --- when the report's own asset type says "fund" ----------------------------------------------------
# House: the two-letter code printed after every asset. The names are the Clerk's own, copied on
# 2026-12-13 from its list of asset type codes (fd.house.gov/reference/asset-type-codes.aspx, the
# page the footnote of every PTR points to; 48 codes). Chosen here, as a judgement: the codes whose
# official name is a pooled fund. A share of a fund is an ownership interest, so rule 4 (a
# non-equity asset) does not fire for it and rule 5 names it for what it is. Left out: ET (Exchange
# Traded Notes), because a note is debt and such a row is a non-equity asset under rule 4; and
# accounts, plans, trusts and REITs, which with any code but ST and OP are "not a stock or option"
# anyway. The 1,220 rows counted in docs/sources/house.md carry ST, GS, CS, OP, OT, HN, CT, PS, VA
# and AB; HN is the only code of this table among them.
# Senate: the "Asset Type" column. The 91 rows of the captured report pages (tests/fixtures/senate)
# and the 193 rows counted in docs/sources/senate.md say Stock, Other, Municipal Security,
# Corporate Bond or Non-Public Stock: no label names a fund, and funds are filed as "Stock" (four
# ETFs among the captured rows). The Senate table is therefore empty; that is what the captured
# pages show, not a list published by the Senate.
FUND_TYPES: dict[str, dict[str, str]] = {
    SRC_HOUSE: {
        "EF": "Exchange Traded Funds (ETF)",
        "HE": "Hedge Funds & Private Equity Funds (EIF)",
        "HN": "Hedge Funds & Private Equity Funds (non-EIF)",
        "MF": "Mutual Funds",
    },
    SRC_SENATE: {},
}

# Words that make an asset name (or a type label that is not in the tables above) a fund. Kept
# narrow on purpose: "Trust" and "Fund" alone are in the names of operating companies and of
# private partnerships, so they are not matched. A match that is the row's own ticker is ignored
# (ETN is the ticker of an industrial company).
FUND_WORDS = re.compile(r"\b(?:ETF|ETN|Index\s+Fund|Mutual\s+Fund|Money\s+Market)\b", re.IGNORECASE)

# A row the report types as a stock whose issuer is itself a fund: the name ends with the word
# "Fund", optionally followed by "Inc." and by the description of the shares. Listed closed-end
# funds are filed as ST stocks in this shape (in tests/fixtures/house: "Brookfield Real Assets Income
# Fund Inc. Common Stock", "Virtus Artificial Intelligence & Technology Opportunities Fund Common
# Shares of Beneficial Interest"). A judgement, applied to stock rows only: "Fund" followed by other
# words ("Evergreen Fund Services Inc") stays a company, and a bond of a "... Revolving Fund" is
# already a non-equity asset.
FUND_ISSUER = re.compile(
    r"\bFund(?:,?\s+Inc\.?)?(?:\s*-?\s*(?:Common\s+(?:Stock|Shares)|Shares\s+of\s+Beneficial\s+Interest)\b.*)?$",
    re.IGNORECASE,
)

FUND_SIC = "6726"  # SEC's industry code for investment trusts and closed-end funds
NO_SEC_CONTACT = "no SEC contact is configured (SEC_USER_AGENT), so tickers cannot be resolved to an industry"
NOT_IN_OFFICE = "not in office any more: no committee seats"

_TYPE_SUFFIX = re.compile(r"\s*\[[A-Z0-9]{2}\]\s*$")
_SHORT_NAMES = {SRC_HOUSE: "House", SRC_SENATE: "Senate"}


class RosterUnavailable(RuntimeError):
    """The roster of legislators could not be loaded and none is held from an earlier pass.

    Without it no filer can be identified, so the pass stops instead of judging rows blind.
    """


# --- small pure helpers ------------------------------------------------------------------------------
def fund_evidence(source: str, row: PtrRow) -> list[str]:
    """What the report itself says that makes ``row`` a fund; empty when nothing does.

    Verified: the type tables (see :data:`FUND_TYPES`). Judgement: the word pattern
    (:data:`FUND_WORDS`), applied to the asset name and to a type label the tables do not know,
    and for a row typed as a stock the shape of a fund's own name (:data:`FUND_ISSUER`).
    """
    found: list[str] = []
    label = " ".join((row.asset_type_raw or "").split())
    official = FUND_TYPES.get(source, {}).get(label.upper())
    if official is not None:
        found.append(f"the report's asset type is {label} ({official})")
    elif FUND_WORDS.search(label):
        found.append(f"the report's asset type is {label!r}")
    name = " ".join((row.asset_name or "").split())
    own_symbols = {str(s).upper() for s in (row.ticker, row.details.get("ticker_in_name")) if s}
    for hit in FUND_WORDS.finditer(name):
        if hit.group(0).upper() not in own_symbols:
            found.append(f"the asset name contains {' '.join(hit.group(0).split())!r}")
            return found
    issuer = FUND_ISSUER.search(name) if row.asset_type == ASSET_STOCK else None
    if issuer is not None:
        found.append(f"the asset name ends in {issuer.group(0)!r}, the name of a fund")
    return found


def display_name(asset_name: str, ticker: str) -> str:
    """The asset name as reported, without a trailing ``[XX]`` type code or ``(TICKER)``."""
    name = _TYPE_SUFFIX.sub("", " ".join((asset_name or "").split()))
    suffix = f"({ticker})"
    if name.upper().endswith(suffix.upper()):
        name = name[: -len(suffix)].rstrip()
    return name or ticker


def direction_of(tx_type: str | None) -> str:
    """``buy`` for a purchase, ``sell`` for a full or partial sale, ``other`` for anything else."""
    if tx_type == TX_PURCHASE:
        return DIR_BUY
    if tx_type in (TX_SALE_FULL, TX_SALE_PARTIAL):
        return DIR_SELL
    return DIR_OTHER


def shared_reason(reasons: Iterable[str]) -> str:
    """The reason of a filing whose rows were all killed: the one they share, else the most common
    one; a tie goes to the rule that is applied first (:data:`RULES`)."""
    counts = Counter(reasons)

    def weight(code: str) -> tuple[int, int]:
        return counts[code], -(RULES.index(code) if code in RULES else len(RULES))

    return max(counts, key=weight)


def row_ids(rows: Sequence[PtrRow]) -> tuple[list[str], str | None]:
    """The id of every row inside its report, and a warning when the source's ids cannot be used.

    A signal's key ends in this id, so it has to be unique in the report and the same on every
    read. The source's own ids are used when every row has one and no two are equal; otherwise all
    rows are numbered by position, which is just as repeatable, and the warning says so.
    """
    ids = [str(row.row).strip() for row in rows]
    if all(ids) and len(set(ids)) == len(ids):
        return ids, None
    return (
        [str(n) for n in range(1, len(rows) + 1)],
        "the report's row ids are missing or repeated: its rows are numbered by position instead",
    )


def plain_values(values: Any, *, skip: Iterable[str] = (), lists: bool = False) -> dict[str, Any]:
    """The small values of a source's free-form dict: numbers, flags, ``None`` and short strings
    (and, with ``lists``, short lists of those). Anything bulky or nested is left out."""

    def small(value: Any) -> bool:
        if value is None or isinstance(value, (bool, int, float)):
            return True
        return isinstance(value, str) and len(value) <= MAX_EXTRA_CHARS

    out: dict[str, Any] = {}
    if not isinstance(values, dict):
        return out
    left_out = set(skip)
    for key, value in values.items():
        if key in left_out:
            continue
        if small(value):
            out[str(key)] = value
        elif lists and isinstance(value, (list, tuple)) and len(value) <= MAX_EXTRA_ITEMS:
            if all(small(item) for item in value):
                out[str(key)] = list(value)
    return out


def eastern_day(stamp: str | None) -> str | None:
    """The U.S. Eastern calendar day of a filing stamp. A stamp at exactly midnight UTC is the
    sources' way of saying "only the date is known" and already names the day (the store reads
    stamps the same way)."""
    moment = parse_iso(stamp)
    if moment is None:
        return None
    if (moment.hour, moment.minute, moment.second) == (0, 0, 0):
        return moment.date().isoformat()
    return to_eastern(moment).date().isoformat()


def _short(text: object, limit: int = 90) -> str:
    """The first sentence of a reason, clipped: enough for one line of a run note."""
    first = " ".join(str(text).split()).split(". ")[0].rstrip(".")
    return first if len(first) <= limit else first[: limit - 3].rstrip() + "..."


def _error_text(exc: BaseException) -> str:
    """An exception as stored with a placeholder: its type and message, without credentials."""
    return scrub(f"{type(exc).__name__}: {exc}")[:300]


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _reference_errors() -> tuple[type[BaseException], ...]:
    """Failures of a reference lookup that mean "unknown for now" and never fail a pass: the module
    is missing, no SEC contact is declared, the host refused or is cooling down, any other HTTP
    failure, and EDGAR's own error when that module can be imported."""
    errors: tuple[type[BaseException], ...] = (ImportError, ConfigurationError, HTTPError)
    try:
        from ..sources.edgar import EdgarError
    except ImportError:
        return errors
    return (*errors, EdgarError)


# --- records of one pass -----------------------------------------------------------------------------
@dataclass(frozen=True)
class _Issuer:
    """What the reference data says about a ticker and, when it does not say, why not."""

    cik: str | None = None
    sic: str | None = None
    sic_description: str | None = None
    sector: str | None = None  # a key of sectors.SECTORS
    why: str | None = None  # why the sector is unknown; None when it is known
    final: bool = True  # False: no request was spent on it yet, a later row of this pass may spend one


@dataclass(frozen=True)
class _Stamp:
    """When a report was filed, when this desk first saw it, and whether it is history."""

    published_at: str | None
    precision: str
    filing_date: str | None
    visible_at: str | None
    first_seen_at: str
    is_backfill: bool


@dataclass(frozen=True)
class _Listing:
    """The previous successful listing of a source, when it is recent enough to compare with."""

    ids: frozenset[str]
    since: str | None  # the first filing date that listing covered


@dataclass
class _Tally:
    """What the poll of one source did; becomes that source's sentence in the run note."""

    new: int = 0  # live filings counted in the funnel
    kept: int = 0
    history: int = 0
    failed: int = 0  # stored as a placeholder because the report could not be read
    unmatched: int = 0  # stored as a placeholder because the roster cannot place the filer yet
    unconfirmed: int = 0  # stored as a placeholder because the roster's answer is provisional
    held: int = 0  # placeholders not read again in this pass (see CongressRadar._hold)
    left: int = 0  # beyond the per-pass cap

    def sentence(self) -> str:
        parts: list[str] = []
        if self.new:
            parts.append(f"{_plural(self.new, 'new report')}, {self.kept} kept")
        if self.history:
            parts.append(f"{self.history} older stored as history")
        if self.failed:
            parts.append(f"{self.failed} could not be read (asked for again later)")
        if self.unmatched:
            parts.append(f"{self.unmatched} filed by someone the roster does not know yet")
        if self.unconfirmed:
            parts.append(
                f"{self.unconfirmed} filed by a legislator whose current term the roster does not show yet"
            )
        if self.held:
            parts.append(f"{self.held} not asked for again yet")
        if self.left:
            parts.append(f"{self.left} more waiting for the next run")
        return ", ".join(parts) or "nothing new"


@dataclass
class _Run:
    """The state of one pass, shared by the sources polled in it."""

    now: datetime
    stats: RunStats
    roster: Roster | None = None
    issuers: dict[str, _Issuer] = field(default_factory=dict)
    lookups: int = 0  # reference lookups that may have reached the network
    not_looked_up: set[str] = field(default_factory=set)  # tickers left out because the limit was reached
    unanswered: set[str] = field(default_factory=set)  # tickers the reference data failed to answer for
    reference_down: str | None = None  # set when the reference data cannot answer for the rest of the pass
    reference_error: str | None = None  # the first failure, named once in the log and in the note
    prices: dict[tuple[str, str], dict[str, Any] | None] = field(default_factory=dict)
    price_calls: int = 0


@dataclass(frozen=True)
class _Case:
    """One report being read: who filed it and when it became public."""

    source: str
    ref: ReportRef
    roster: Roster
    member: Member | None  # None: the roster cannot place the filer
    sitting: bool  # in office on the filing date
    actor: str
    role: str | None
    stamp: _Stamp


@dataclass
class _Verdict:
    """The outcome of the row rules for one row. ``reason`` None means the row is kept."""

    reason: str | None = None
    ticker: str | None = None
    issuer: _Issuer = field(default_factory=_Issuer)
    committee_match: dict[str, Any] | None = None
    lag_days: int | None = None
    date_problem: str | None = None
    fund_why: str | None = None
    duplicate_of: str | None = None  # "source:report id" of the stored report this row repeats
    ref_price: dict[str, Any] | None = None

    def kill(self, reason: str) -> _Verdict:
        self.reason = reason
        return self


class _Unavailable:
    """Stands in for a source whose module could not be loaded: always off, and says why."""

    def __init__(self, source: str, reason: str) -> None:
        self.source = source
        self.reason = reason

    def enabled(self) -> tuple[bool, str]:
        return False, self.reason

    async def discover(self, since: date) -> list[ReportRef]:
        raise RuntimeError(self.reason)

    async def fetch(self, ref: ReportRef) -> PtrReport:
        raise RuntimeError(self.reason)


def _issuer_of(ticker: str, row: dict[str, Any] | None) -> _Issuer:
    """Read a reference-data row (``cik``, ``sic``, ``sic_description``, ``sector``). The sector is
    the row's own when it is one of the desk's sectors, else the one the SIC code maps to."""
    if not row:
        return _Issuer(why=f"the reference data has no issuer for the ticker {ticker}")

    def text(key: str) -> str | None:
        value = row.get(key)
        return str(value).strip() or None if value is not None else None

    sic = text("sic")
    sector = text("sector")
    if sector not in SECTORS:
        sector = sector_for_sic(sic)
    if sector is not None:
        why = None
    elif sic is None:
        why = f"the reference data has no industry code (SIC) for {ticker}"
    else:
        why = f"SIC code {sic} is not mapped to one of the desk's sectors"
    return _Issuer(cik=text("cik"), sic=sic, sic_description=text("sic_description"), sector=sector, why=why)


def _unresolved(known: _Issuer, why: str, *, final: bool) -> _Issuer:
    """``known`` as it stands, saying why nothing more was found out about the sector."""
    return replace(known, why=None if known.sector else why, final=final)


def _is_on(source: PtrSource) -> tuple[bool, str]:
    """``source.enabled()``, with a failure of that call read as "off" and named."""
    try:
        on, why = source.enabled()
    except Exception as exc:
        return False, _error_text(exc)
    return bool(on), str(why or "")


class CongressRadar(Bot):
    """Polls the PTR sources, stores every report with one disposition and emits the kept rows.

    Everything it depends on can be injected:

    * ``sources``: the PTR sources. Default: the House Clerk and the Senate eFD clients, built on
      first use; a client whose module cannot be imported becomes a source that is off and says so.
    * ``roster_loader``: ``async () -> Roster``. Default: ``legislators.load_roster``. Called at
      most once per pass; the roster is kept in memory and loaded again after six hours.
    * ``resolver``: ``async (ticker) -> reference-data row | None`` with ``cik``, ``sic``,
      ``sic_description`` and ``sector``. Default: the store's entities first and, for a ticker
      without an industry code, EDGAR when an SEC contact is declared.
    * ``pricer``: ``async (ticker, trade date) -> {"date", "close", "last", "source"} | None``; the
      answer may also carry ``"is_fund": True``. Default: the Yahoo helper when
      ``PRICE_PROVIDER=yahoo``. A price is context for the brief and never a filter, except that an
      instrument the price data lists as a fund is treated as one.
    """

    name = BOT_CONGRESS

    def __init__(
        self,
        ctx: Context,
        *,
        sources: Sequence[PtrSource] | None = None,
        roster_loader: RosterLoader | None = None,
        resolver: Resolver | None = None,
        pricer: Pricer | None = None,
    ) -> None:
        super().__init__(ctx)
        self._sources: list[PtrSource] | None = list(sources) if sources is not None else None
        self._roster_loader = roster_loader
        self._resolver = resolver
        self._pricer = pricer
        self._roster: Roster | None = None
        self._roster_at: datetime | None = None
        self._polled_at: dict[str, datetime] = {}  # in memory only: a new process polls at once
        self._last_error: dict[str, str] = {}
        # (source, report id) -> the roster snapshot that could not place the filer
        self._asked: dict[tuple[str, str], str | None] = {}
        # (source, report id) -> (failures in a row, not read again before)
        self._failed: dict[tuple[str, str], tuple[int, datetime]] = {}

    # -- sources -----------------------------------------------------------------------------------
    def _source_list(self) -> list[PtrSource]:
        if self._sources is None:
            self._sources = [self._default_source(SRC_HOUSE), self._default_source(SRC_SENATE)]
        return self._sources

    def _default_source(self, source: str) -> PtrSource:
        """The chamber's own client. Imported here, not at the top of the module, so that a client
        that cannot be loaded turns into a source that is off and says why, and the other chamber
        keeps working."""
        try:
            if source == SRC_HOUSE:
                from ..sources.house import HouseClerk

                return HouseClerk(self.http, self.settings, self.store, self.ctx.now)
            from ..sources.senate import SenateEFD

            return SenateEFD(self.http, self.settings, self.store, self.ctx.now)
        except Exception as exc:
            self.log.warning("%s source could not be loaded: %s", _SHORT_NAMES[source], _error_text(exc))
            return _Unavailable(
                source, f"the {_SHORT_NAMES[source]} source could not be loaded ({_error_text(exc)})"
            )

    def _poll_seconds(self, source: str) -> float:
        known = {SRC_HOUSE: self.settings.house_poll_seconds, SRC_SENATE: self.settings.senate_poll_seconds}
        return float(known.get(source, min(known.values())))

    def _max_age(self, precision: str | None = None) -> timedelta | None:
        """``ALERT_MAX_AGE_HOURS`` as a duration; ``None`` when the limit is switched off (0).

        For a filing stamp that is only a date (``precision`` :data:`PRECISION_DATE`) the limit
        gets CONVERGENCE's day of slack (``DATE_PRECISION_SLACK_HOURS``, imported from there), so
        that the two agree: what this bot stores as live is not stale for CONVERGENCE, and what
        it stores as history would be stale there too.
        """
        hours = float(self.settings.alert_max_age_hours)
        if hours <= 0:
            return None
        if precision == PRECISION_DATE:
            hours += DATE_PRECISION_SLACK_HOURS
        return timedelta(hours=hours)

    # -- the bot contract --------------------------------------------------------------------------
    def enabled(self) -> tuple[bool, str]:
        """On when at least one source may be polled; otherwise off, with every source's reason."""
        reasons: list[str] = []
        for source in self._source_list():
            on, why = _is_on(source)
            if on:
                return True, ""
            reasons.append(f"{_SHORT_NAMES.get(source.source, source.source)}: {why or 'off'}")
        return False, "; ".join(reasons) or "no PTR source is configured"

    def interval(self) -> float:
        """The smallest poll interval among the sources that are on, never under a minute. A source
        with a longer interval is polled on the first pass at which its own interval has passed."""
        sources = self._source_list()
        on = [self._poll_seconds(s.source) for s in sources if _is_on(s)[0]]
        every = on or [self._poll_seconds(s.source) for s in sources]
        return max(MIN_INTERVAL_SECONDS, min(every, default=MIN_INTERVAL_SECONDS))

    def describe(self) -> dict[str, object]:
        """Thresholds and, per source, whether it is on, its cadence and how its last polls went."""
        sources: dict[str, dict[str, Any]] = {}
        for source in self._source_list():
            on, why = _is_on(source)
            listed = self.store.kv_get(LISTED_KEY.format(source=source.source))
            about: dict[str, Any] = {
                "label": SOURCE_LABELS.get(source.source, source.source),
                "enabled": on,
                "reason": why,
                "poll_seconds": self._poll_seconds(source.source),
                "last_ok_at": listed.get("at") if isinstance(listed, dict) else None,
                "last_error": self._last_error.get(source.source),
            }
            state = getattr(source, "state", None)
            if callable(state):
                try:
                    about["state"] = state()
                except Exception as exc:
                    about["state"] = {"error": _error_text(exc)}
            sources[source.source] = about
        out: dict[str, object] = {
            "min_usd": self.settings.congress_min_usd,
            "cluster_days": self.settings.congress_cluster_days,
            "backfill_days": self.settings.congress_backfill_days,
            "max_reports_per_source": MAX_REPORTS_PER_SOURCE,
            "sources": sources,
        }
        if self._roster is not None:
            try:
                out["roster"] = self._roster.describe()
            except Exception as exc:
                out["roster"] = {"error": _error_text(exc)}
        return out

    async def doctor(self) -> list[Check]:
        """Checks that send nothing to either chamber: no form is submitted and no report is
        fetched. The only request this may cause is the roster refresh."""
        checks: list[Check] = []
        for source in self._source_list():
            label = SOURCE_LABELS.get(source.source, source.source)
            on, why = _is_on(source)
            if isinstance(source, _Unavailable):
                checks.append(Check(label, False, why))
            elif on:
                checks.append(
                    Check(label, True, f"on - polled every {self._poll_seconds(source.source):g} s")
                )
            else:
                checks.append(Check(label, None, f"off - {why}"))
        checks.append(await self._roster_check())
        try:
            from ..sources.house import USE_NOTICE
        except ImportError:
            pass  # the House check above already says that the module could not be loaded
        else:
            checks.append(Check("House use notice", None, USE_NOTICE))
        checks.append(self._reference_check())
        return checks

    async def _roster_check(self) -> Check:
        """The roster as loaded for a pass. ``Roster.congress`` is always a number (the roster
        contract says so: the given one, else the latest one its terms show, else the calendar's);
        ``as_of`` may be missing, and the age then says so."""
        now = self.ctx.now()
        try:
            roster = await self._load_roster(now)
        except RosterUnavailable as exc:
            return Check("roster", False, str(exc))
        taken = parse_iso(roster.as_of)
        age = "age unknown" if taken is None else f"{(now - taken).total_seconds() / 3600:.1f} h old"
        committees = "present" if roster.has_committees else "not published yet"
        return Check(
            "roster",
            True,
            f"Congress {roster.congress}, {_plural(len(roster.members()), 'member')}, {age}, "
            f"committee assignments {committees}",
        )

    def _reference_check(self) -> Check:
        if self._resolver is not None:
            return Check("reference data", True, "tickers are resolved to industries by the resolver in use")
        if self.settings.sec_contact_declared:
            return Check(
                "reference data",
                True,
                f"tickers are resolved to SEC industry codes through EDGAR ({self.store.entity_count()} "
                f"tickers on file, at most {RESOLVER_BUDGET} lookups per run)",
            )
        return Check(
            "reference data",
            None,
            "SEC_USER_AGENT is not set: tickers cannot be resolved to an industry, so committee "
            "jurisdiction is not evaluated",
        )

    # -- one pass ----------------------------------------------------------------------------------
    async def run_once(self) -> RunStats:
        """Poll every source that is on and due. Raises when every source polled failed as a whole
        (and when the roster cannot be loaded); a failure of one report is stored and counted."""
        stats = RunStats()
        run = _Run(now=self.ctx.now(), stats=stats)
        requests_before = self.http.total_requests
        notes: list[str] = []
        polled = 0
        failures: list[BaseException] = []
        try:
            for source in self._source_list():
                label = _SHORT_NAMES.get(source.source, source.source)
                on, why = _is_on(source)
                if not on:
                    notes.append(f"{label}: off ({_short(why or 'no reason given')})")
                    continue
                wait = self._seconds_until_due(source.source, run.now)
                if wait > 0:
                    notes.append(f"{label}: next poll in {wait:.0f} s")
                    continue
                self._polled_at[source.source] = run.now
                polled += 1
                tally = _Tally()
                try:
                    await self._poll(run, source, tally)
                except RosterUnavailable:
                    raise
                except Exception as exc:
                    failures.append(exc)
                    stats.errors += 1
                    self._last_error[source.source] = f"{iso(run.now)} {_error_text(exc)}"
                    self.log.warning("%s poll failed: %s", label, _error_text(exc))
                    done = tally.sentence()
                    notes.append(
                        f"{label}: failed ({_short(_error_text(exc))})"
                        + ("" if done == "nothing new" else f" after {done}")
                    )
                else:
                    self._last_error.pop(source.source, None)
                    notes.append(f"{label}: {tally.sentence()}")
        finally:
            stats.requests = self.http.total_requests - requests_before
            if stats.signals:
                self.ctx.notify()
        if run.reference_error is not None:
            notes.append(
                f"reference data: {_plural(len(run.unanswered), 'ticker')} unknown for now "
                f"({_short(run.reference_error)})"
            )
        if run.not_looked_up:
            notes.append(
                f"reference data: the limit of {RESOLVER_BUDGET} lookups per run was reached, "
                f"{_plural(len(run.not_looked_up), 'ticker')} not looked up"
            )
        stats.note = "; ".join(notes)
        if polled and len(failures) == polled:
            raise failures[-1]
        return stats

    def _seconds_until_due(self, source: str, now: datetime) -> float:
        last = self._polled_at.get(source)
        if last is None:
            return 0.0
        wait = self._poll_seconds(source) - (now - last).total_seconds()
        return wait if wait > DUE_SLACK_SECONDS else 0.0

    async def _poll(self, run: _Run, source: PtrSource, tally: _Tally) -> None:
        """List one source, read what is new and remember the listing.

        The listing is remembered only when everything went through, so the next pass compares
        with a list this desk has fully dealt with. Reports are read newest first; a reference
        without a filing date (a document the House search shows before the index does) goes to
        the front, as the newest ones do. One judgement added here: reports the listing numbers
        as amendments are read after the others, so that the report an amendment repeats is on
        file when the amendment's rows are compared with it.
        """
        sid = source.source
        since = to_eastern(run.now).date() - timedelta(days=max(0, int(self.settings.congress_backfill_days)))
        refs: dict[str, ReportRef] = {}
        for ref in await source.discover(since):
            refs.setdefault(ref.report_id, ref)
        ids = list(refs)
        listing = self._listing(sid, run.now)
        done = self.store.known_filing_ids(sid, ids)
        on_file = self.store.known_filing_ids(sid, ids, include_errors=True)
        todo = sorted(
            (ref for ref in refs.values() if ref.report_id not in done),
            key=lambda ref: (ref.amendment <= 0, ref.filing_date or "9999-99-99"),
            reverse=True,
        )
        batch: list[tuple[ReportRef, dict[str, Any] | None]] = []
        for ref in todo:
            placeholder = self.store.find_filing(sid, ref.report_id) if ref.report_id in on_file else None
            if placeholder is not None and await self._hold(run, sid, ref, placeholder):
                tally.held += 1
                continue
            batch.append((ref, placeholder))
        tally.left = max(0, len(batch) - MAX_REPORTS_PER_SOURCE)

        for ref, placeholder in batch[:MAX_REPORTS_PER_SOURCE]:
            key = (sid, ref.report_id)
            first_seen_at, visible_at = self._first_sight(run.now, ref, placeholder, listing)
            signals: list[Signal] = []
            try:
                report = await source.fetch(ref)
                stamp = self._stamp(run.now, ref, report, first_seen_at, visible_at)
                filing, signals = await self._read(run, sid, ref, report, stamp)
            except (RosterUnavailable, HostBlocked, ConfigurationError):
                raise  # not about this report: the pass (roster) or this source (the other two) stops
            except Exception as exc:
                if not _is_on(source)[0]:
                    raise  # the source switched itself off: a refusal, not a broken report
                self.log.warning("%s report %s could not be read: %s", sid, ref.report_id, _error_text(exc))
                stamp = self._stamp(run.now, ref, None, first_seen_at, visible_at)
                filing = self._filing(sid, ref, None, None, None, stamp)
                filing.disposition = ERROR
                filing.payload["error"] = _error_text(exc)
                self._note_failure(key, run.now)
            else:
                self._failed.pop(key, None)
            self._save(run, tally, filing, signals)

        self.store.kv_set(
            LISTED_KEY.format(source=sid),
            {"at": iso(self.ctx.now()), "ids": ids, "since": since.isoformat()},
        )

    def _listing(self, sid: str, now: datetime) -> _Listing | None:
        """The previous successful listing of ``sid`` when it finished at most
        ``ALERT_MAX_AGE_HOURS`` ago; ``None`` when there is none or it is older."""
        record = self.store.kv_get(LISTED_KEY.format(source=sid))
        if not isinstance(record, dict) or not isinstance(record.get("ids"), list):
            return None
        at = parse_iso(record.get("at"))
        limit = self._max_age()
        if at is None or (limit is not None and now - at > limit):
            return None
        since = record.get("since")
        return _Listing(
            ids=frozenset(str(i) for i in record["ids"]), since=since if isinstance(since, str) else None
        )

    def _first_sight(
        self, now: datetime, ref: ReportRef, placeholder: dict[str, Any] | None, listing: _Listing | None
    ) -> tuple[str, str | None]:
        """``(first_seen_at, visible_at)`` for a report about to be read.

        A report was *seen to appear* (``visible_at`` = now) when a recent listing exists, did not
        have it, and was looking at its filing date already: a listing that started later (the
        look-back window was widened since) says nothing about it. That last condition is a
        judgement added here. A report with a stored placeholder keeps what it was given at first
        sight.
        """
        if placeholder is not None:
            payload = placeholder.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            return payload.get("first_seen_at") or iso(now), payload.get("visible_at")
        appeared = (
            listing is not None
            and ref.report_id not in listing.ids
            and (listing.since is None or ref.filing_date is None or ref.filing_date >= listing.since)
        )
        return iso(now), iso(now) if appeared else None

    def _stamp(
        self,
        now: datetime,
        ref: ReportRef,
        report: PtrReport | None,
        first_seen_at: str,
        visible_at: str | None,
    ) -> _Stamp:
        """Filing stamp, filing date and whether the report is history.

        ``published_at`` is the report's own stamp when it is a moment. A stamp that is only a
        date is written as that date at 00:00 U.S. Eastern, as docs/ARCHITECTURE.md specifies,
        whichever way the source wrote it: the House source writes 00:00 Eastern, the Senate
        source midnight UTC (both name the same day, see :func:`eastern_day`). Without a stamp the
        listed filing date stands in, also at 00:00 Eastern. History: not seen to appear, and no
        stamp or a stamp older than ``ALERT_MAX_AGE_HOURS`` (plus CONVERGENCE's day of slack when
        the stamp is only a date, see :meth:`_max_age`): the same age rule CONVERGENCE applies when
        it scores.
        """
        published_at, precision = None, PRECISION_DATE
        if report is not None and report.filed_at:
            published_at, precision = report.filed_at, report.filed_precision
        if precision == PRECISION_DATE:
            day = parse_date(eastern_day(published_at) if published_at else ref.filing_date)
            published_at = eastern_to_utc_iso(datetime.combine(day, time.min)) if day else None
        filing_date = ref.filing_date if parse_date(ref.filing_date) else eastern_day(published_at)
        moment = parse_iso(published_at)
        limit = self._max_age(precision)
        old = moment is None or (limit is not None and now - moment > limit)
        return _Stamp(
            published_at=published_at,
            precision=precision,
            filing_date=filing_date,
            visible_at=visible_at,
            first_seen_at=first_seen_at,
            is_backfill=visible_at is None and old,
        )

    async def _hold(self, run: _Run, sid: str, ref: ReportRef, placeholder: dict[str, Any]) -> bool:
        """Whether a stored placeholder is left alone in this pass.

        Two judgements that spare the chamber's site requests which cannot change anything:

        * a report whose filer the roster could not place (or placed only provisionally) is read
          again only when the roster snapshot is another one than the one that was asked (or
          the five days are over, to close the case): the same snapshot gives the same answer.
          A snapshot that does not say when it was taken cannot be told from the next one, so
          it is asked every pass;
        * a report that failed is read again at the next poll, and after every further failure
          twice as long is waited, up to six hours.

        Both are remembered in memory only, so a restart reads each placeholder once.
        """
        key = (sid, ref.report_id)
        asked = self._asked.get(key)
        if asked is not None:
            payload = placeholder.get("payload")
            first_seen = parse_iso(payload.get("first_seen_at")) if isinstance(payload, dict) else None
            if first_seen is None or run.now - first_seen >= UNMATCHED_GRACE:
                return False
            return (await self._roster_for(run)).as_of == asked
        failed = self._failed.get(key)
        return failed is not None and run.now < failed[1]

    def _note_failure(self, key: tuple[str, str], now: datetime) -> None:
        count = self._failed.get(key, (0, now))[0] + 1
        wait = timedelta(seconds=self._poll_seconds(key[0])) * 2 ** min(count - 1, 10)
        self._failed[key] = (count, now + min(wait, RETRY_CEILING))

    def _save(self, run: _Run, tally: _Tally, filing: Filing, signals: list[Signal]) -> None:
        """Store one filing and emit its signals. Counted in the funnel once: when the filing is
        new (or replaces a placeholder) and is not history."""
        filing_id, created = self.store.save_filing(filing)
        if filing.disposition == ERROR:
            run.stats.errors += 1
            match = filing.payload.get("match")
            if isinstance(match, dict) and match.get("provisional"):
                tally.unconfirmed += 1
            elif match is not None:
                tally.unmatched += 1
            else:
                tally.failed += 1
            return
        if not created:
            return  # already on file from another pass: the stored copy stands
        if filing.is_backfill:
            tally.history += 1
        else:
            run.stats.count(filing)
            tally.new += 1
            if filing.disposition == KEPT:
                tally.kept += 1
        window = timedelta(days=max(0, int(self.settings.congress_cluster_days)))
        for signal in signals:
            signal.filing_ids = [filing_id]
            signal_id, new = self.store.upsert_signal(signal)
            if not new:
                continue
            run.stats.signals += 1
            traded = parse_date(signal.event_time)
            self.store.mark_rescore(
                KIND_CONGRESS_TRADE,
                signal.subject,
                since=(traded - window).isoformat() if traded else None,
                exclude_id=signal_id,
            )

    # -- from a report to records ------------------------------------------------------------------
    async def _read(
        self, run: _Run, sid: str, ref: ReportRef, report: PtrReport, stamp: _Stamp
    ) -> tuple[Filing, list[Signal]]:
        """Turn one fetched report into a filing with its rows, and the signals of its kept rows."""
        roster = await self._roster_for(run)
        match = roster.match(ref, report)
        member = match.member if match.status not in (MATCH_UNKNOWN, MATCH_AMBIGUOUS) else None
        unconfirmed = member is not None and match.provisional
        key = (sid, ref.report_id)
        filing = self._filing(sid, ref, report, match, member, stamp)

        if filing.payload["paper"] and not report.rows:
            self._asked.pop(key, None)
            filing.disposition, filing.kill_reason, filing.form_type = (
                UNPARSED,
                "ptr_paper_unparsed",
                "PTR-paper",
            )
            return filing, []
        if not report.rows:
            self._asked.pop(key, None)
            filing.disposition, filing.kill_reason = KILLED, "ptr_no_transactions"
            return filing, []
        first_seen = parse_iso(stamp.first_seen_at) or run.now
        if (member is None or unconfirmed) and run.now - first_seen < UNMATCHED_GRACE:
            # The roster may lag behind a swearing-in or a new term: keep the report open instead
            # of deciding now.
            self._asked[key] = roster.as_of
            filing.disposition = ERROR
            until = iso(first_seen + UNMATCHED_GRACE)
            if member is None:
                filing.payload["error"] = (
                    f"the roster cannot say who filed this report ({match.status}): {match.how}. It is "
                    f"asked again when the roster changes, until {until}; after that its rows are "
                    "recorded as not filed by a member."
                )
            else:
                filing.payload["error"] = (
                    f"the roster lists {member.name} as serving but shows no term covering the filing "
                    f"date yet ({match.status}, provisional): {match.how}. It is asked again when the "
                    f"roster changes, until {until}; after that each row is judged on the terms the "
                    "roster shows."
                )
            return filing, []
        self._asked.pop(key, None)

        sitting = member is not None and match.status == MATCH_SITTING
        case = _Case(
            source=sid,
            ref=ref,
            roster=roster,
            member=member,
            sitting=sitting,
            actor=filing.actor,
            role=None if member is None else member.role if sitting else f"former {member.role}",
            stamp=stamp,
        )
        ids, warning = row_ids(report.rows)
        if warning:
            filing.payload["warnings"].append(warning)
        signals: list[Signal] = []
        for seq, (row, row_id) in enumerate(zip(report.rows, ids, strict=True), start=1):
            verdict = await self._judge(run, case, row)
            filing.transactions.append(self._transaction(case, seq, row, row_id, verdict))
            if verdict.reason is None:
                signals.append(self._signal(case, row, row_id, verdict))
        if signals:
            filing.disposition = KEPT
        else:
            filing.disposition = KILLED
            filing.kill_reason = shared_reason(t.kill_reason or "" for t in filing.transactions)
        return filing, signals

    def _filing(
        self,
        sid: str,
        ref: ReportRef,
        report: PtrReport | None,
        match: MemberMatch | None,
        member: Member | None,
        stamp: _Stamp,
    ) -> Filing:
        """The filing record of a report, before its rows are judged (disposition still open).

        ``form_type`` is ``PTR/A`` when the listing numbers the report as an amendment or when one
        of its rows is marked "Amended" (the House marks amendments on the rows only).
        """
        rows = report.rows if report is not None else []
        amended = ref.amendment > 0 or any(_is_amended_row(row) for row in rows)
        printed = (report.filer_name if report is not None else "") or ref.filer_name or ""
        return Filing(
            source=sid,
            ext_id=ref.report_id,
            url=ref.url,
            actor=member.name if member is not None else printed,
            disposition=ERROR,
            actor_id=member.bioguide if member is not None else None,
            form_type="PTR/A" if amended else "PTR",
            published_at=stamp.published_at,
            is_backfill=stamp.is_backfill,
            payload={
                "filing_date": stamp.filing_date,
                "published_precision": stamp.precision,
                "visible_at": stamp.visible_at,
                "first_seen_at": stamp.first_seen_at,
                "state_district": ref.state_district,
                "match": _match_record(match),
                "warnings": list(report.warnings) if report is not None else [],
                "amendment": ref.amendment,
                "paper": bool(ref.paper or (report is not None and report.paper)),
                "source_extra": {
                    **plain_values(ref.extra),
                    **plain_values(report.extra if report is not None else None),
                },
            },
        )

    async def _judge(self, run: _Run, case: _Case, row: PtrRow) -> _Verdict:
        """Apply the row rules in the order of :data:`RULES`; the first that fires decides.

        Rule 5 (fund) fires on what is known when the row is judged: the report's own type and
        name always; the issuer's SEC industry code when the reference data has it (for a row
        that is not a stock or option: only when it is already on file); the price data's
        instrument type when a price was fetched. Requests for reference data are spent only on
        rows that reach the minimum amount: the rows to keep and the amendment repeats (see
        :meth:`_issuer`). So a fund that nothing in the report gives away, and whose amount is
        below the minimum, is recorded as below the minimum.
        """
        verdict = _Verdict()
        stamp = case.stamp
        lag = days_between(row.tx_date, stamp.filing_date)
        if lag is not None and lag < 0:
            verdict.date_problem = (
                f"the transaction date {row.tx_date} is after the filing date {stamp.filing_date}: "
                "the report's own dates contradict each other"
            )
        else:
            verdict.lag_days = lag
        verdict.ticker = clean_ticker(row.ticker)

        # 1. not a member of Congress on the day of the trade (the filing date when the row has none)
        tx_date = row.tx_date if parse_date(row.tx_date) is not None else None
        if case.member is None or not self._in_office(case, tx_date or stamp.filing_date):
            return verdict.kill("ptr_not_member")
        # 2. type, date or amount missing or inconsistent
        if row.tx_type not in TX_TYPES or tx_date is None or row.amount_min is None:
            return verdict.kill("ptr_unreadable_row")
        if row.amount_max is not None and row.amount_max < row.amount_min:
            return verdict.kill("ptr_unreadable_row")
        # 3. an exchange is a corporate action, not a market trade
        if row.tx_type == TX_EXCHANGE:
            return verdict.kill("ptr_exchange")
        # 4 and 5. not a stock or option - unless it is a fund, which is then said as such
        evidence = fund_evidence(case.source, row)
        if evidence:
            verdict.fund_why = "; ".join(evidence)
            return verdict.kill("ptr_fund_or_etf")
        ticker = verdict.ticker
        live = not stamp.is_backfill
        if row.asset_type not in (ASSET_STOCK, ASSET_OPTION):
            if ticker is not None:
                on_file = await self._issuer(run, ticker, spend=False, live=live)
                if on_file.sic == FUND_SIC:
                    verdict.issuer, verdict.fund_why = on_file, _fund_sic_why(ticker, on_file)
                    return verdict.kill("ptr_fund_or_etf")
            return verdict.kill("ptr_non_equity_asset")
        # 6. no ticker: the security cannot be identified, and a ticker is never guessed from a name
        if ticker is None:
            return verdict.kill("ptr_no_ticker")

        below = row.amount_max is not None and row.amount_max < self.settings.congress_min_usd
        verdict.issuer = issuer = await self._issuer(run, ticker, spend=not below, live=live)
        # 5 again, now with reference data
        if issuer.sic == FUND_SIC:
            verdict.fund_why = _fund_sic_why(ticker, issuer)
            return verdict.kill("ptr_fund_or_etf")
        # 7. the disclosed range tops out below the minimum
        if below:
            verdict.committee_match = self._committee_match(case, issuer)
            return verdict.kill("ptr_below_min_amount")
        # 8. an amendment's row and a row on file from another report say the same thing
        repeated_in = self._repeats_stored_row(case, row, ticker)
        if repeated_in is not None:
            verdict.duplicate_of = repeated_in
            verdict.committee_match = self._committee_match(case, issuer)
            return verdict.kill("ptr_amendment_duplicate")

        if live:
            price = await self._price(run, ticker, tx_date)
            if price is not None and price.get("is_fund"):
                kind = price.get("instrument_type")
                verdict.fund_why = (
                    f"the price data ({price.get('source') or 'price helper'}) lists {ticker} as "
                    f"{kind or 'a fund'}"
                )
                return verdict.kill("ptr_fund_or_etf")
            if price is not None and price.get("close") is not None:
                verdict.ref_price = {k: price.get(k) for k in ("date", "close", "last", "source")}
        verdict.committee_match = self._committee_match(case, issuer)
        return verdict

    def _in_office(self, case: _Case, day: str | None) -> bool:
        """Whether the filer held a seat on ``day``; without any date, on the filing date."""
        if case.member is None:
            return False
        if day is None:
            return case.sitting
        return bool(case.roster.in_office(case.member.bioguide, day))

    def _repeats_stored_row(self, case: _Case, row: PtrRow, ticker: str) -> str | None:
        """The stored report (``source:id``) whose row this row repeats, or ``None``.

        A row repeats another when the same member's row with the same ticker, date, type, owner
        and amount range is on file from a different report and one of the two comes from an
        amendment (the listing numbers its report as one, or the row is marked "Amended"). A
        corrected row differs in one of those fields and is a new fact.

        Judgement added here: the rule holds whichever of the two was read first. Reports are
        read newest first, so during a first sync a row marked "Amended" can be on file before
        the row it repeats; the copy read second is the one recorded as the repeat, so that one
        trade is never kept twice.
        """
        if case.member is None:
            return None
        stored = self.store.query(
            "SELECT f.source AS source, f.ext_id AS ext_id, f.payload AS payload, t.details AS details "
            "FROM transactions t JOIN filings f ON f.id = t.filing_id "
            "WHERE t.source IN (?, ?) AND t.actor_id = ? AND t.ticker = ? AND t.tx_date = ? "
            "AND t.tx_code = ? "
            "AND t.owner IS ? AND t.amount_min IS ? AND t.amount_max IS ? "
            "AND NOT (f.source = ? AND f.ext_id = ?) ORDER BY f.id, t.seq",
            (
                SRC_HOUSE,
                SRC_SENATE,
                case.member.bioguide,
                ticker.upper(),
                row.tx_date,
                row.tx_type,
                row.owner,
                row.amount_min,
                row.amount_max,
                case.source,
                case.ref.report_id,
            ),
        )
        amended = case.ref.amendment > 0 or _is_amended_row(row)
        for other in stored:
            if amended or _stored_from_amendment(other):
                return f"{other['source']}:{other['ext_id']}"
        return None

    def _committee_match(self, case: _Case, issuer: _Issuer) -> dict[str, Any]:
        """The ``committee_match`` block of a row: the roster's answer for a legislator in office
        on the filing date. When the issuer's sector is unknown the block says what is missing."""
        if case.member is None or not case.sitting:
            return {"level": None, "why": NOT_IN_OFFICE}
        block = dict(case.roster.committee_match(case.member, sector=issuer.sector, sic=issuer.sic))
        if issuer.sector is None:
            why = issuer.why or "the issuer's industry is unknown"
            if not case.roster.has_committees:
                why += "; the roster has no committee assignments either"
            block["why"] = why
        return block

    def _transaction(self, case: _Case, seq: int, row: PtrRow, row_id: str, verdict: _Verdict) -> Transaction:
        member = case.member
        details: dict[str, Any] = {
            "row": row_id,
            "bioguide": member.bioguide if member is not None else None,
            "asset_type": row.asset_type,
            "tx_type_raw": row.tx_type_raw,
            "amount_raw": row.amount_raw,
            "comment": row.comment,
            "notified_date": row.notified_date,
            "filing_status": row.details.get("filing_status"),
            "committee_match": verdict.committee_match,
            "issuer_cik": verdict.issuer.cik,
            "sic": verdict.issuer.sic,
            "sector": verdict.issuer.sector,
            "lag_days": verdict.lag_days,
            "owner_raw": row.owner_raw,
        }
        if verdict.fund_why:
            details["fund_why"] = verdict.fund_why
        if verdict.date_problem:
            details["date_problem"] = verdict.date_problem
        if verdict.duplicate_of:
            details["duplicate_of"] = verdict.duplicate_of
        from_source = plain_values(row.details, skip=("filing_status",), lists=True)
        if from_source:
            details["source_details"] = from_source
        return Transaction(
            seq=seq,
            tx_code=row.tx_type or "unknown",
            direction=direction_of(row.tx_type),
            disposition=KEPT if verdict.reason is None else KILLED,
            kill_reason=verdict.reason,
            actor=case.actor,
            actor_id=member.bioguide if member is not None else None,
            actor_role=case.role,
            ticker=verdict.ticker,
            asset_name=row.asset_name,
            asset_type=row.asset_type_raw,
            tx_date=row.tx_date,
            amount_min=row.amount_min,
            amount_max=row.amount_max,
            owner=row.owner,
            details=details,
        )

    def _signal(self, case: _Case, row: PtrRow, row_id: str, verdict: _Verdict) -> Signal:
        """The ``congress_trade`` signal of a kept row (docs/ARCHITECTURE.md lists every field)."""
        member, stamp, ticker = case.member, case.stamp, verdict.ticker
        if member is None or ticker is None:
            raise ValueError("a kept row has a member and a ticker")
        details: dict[str, Any] = {
            "chamber": member.chamber,
            "bioguide": member.bioguide,
            "member": member.to_detail(),
            "owner": row.owner,
            "asset_type": row.asset_type,
            "asset_type_raw": row.asset_type_raw,
            "tx_type": row.tx_type,
            "report_id": case.ref.report_id,
            "row": row_id,
            "filing_date": stamp.filing_date,
            "lag_days": verdict.lag_days,
            "notified_date": row.notified_date,
            "comment": row.comment,
            "issuer_cik": verdict.issuer.cik,
            "sic": verdict.issuer.sic,
            "sector": verdict.issuer.sector,
            "committees": member.committee_codes() if case.sitting else [],
            "committee_match": verdict.committee_match,
            "leadership": member.leadership if case.sitting else None,
            "published_precision": stamp.precision,
        }
        if stamp.visible_at:
            details["visible_at"] = stamp.visible_at
        if verdict.date_problem:
            details["date_problem"] = verdict.date_problem
        if case.ref.amendment > 0:
            details["amendment"] = case.ref.amendment
        if _is_amended_row(row):
            # The House numbers no amendment: it prints "Amended" under the row. That word is
            # copied, and ``amendment`` (a number) is left out rather than invented.
            details["filing_status"] = row.details.get("filing_status")
        if verdict.ref_price is not None:
            details["ref_price"] = verdict.ref_price
        return Signal(
            kind=KIND_CONGRESS_TRADE,
            key=f"{case.source}:{case.ref.report_id}:{row_id}",
            bot=BOT_CONGRESS,
            subject=ticker,
            subject_name=display_name(row.asset_name, ticker),
            actor=member.name,
            direction=direction_of(row.tx_type),
            official_url=case.ref.url,
            actor_role=case.role,
            amount_min=row.amount_min,
            amount_max=row.amount_max,
            event_time=row.tx_date,
            published_at=stamp.published_at,
            is_backfill=stamp.is_backfill,
            details=details,
        )

    # -- lookups -----------------------------------------------------------------------------------
    async def _roster_for(self, run: _Run) -> Roster:
        if run.roster is None:
            run.roster = await self._load_roster(run.now)
        return run.roster

    async def _load_roster(self, now: datetime) -> Roster:
        """The roster held in memory, loaded again when it is older than six hours. When loading
        fails the roster already held keeps being used; with none held the pass cannot go on."""
        held = self._roster
        if held is not None and self._roster_at is not None and now - self._roster_at < ROSTER_MAX_AGE:
            return held
        try:
            if self._roster_loader is not None:
                loaded = await self._roster_loader()
            else:
                loaded = await legislators.load_roster(self.http, self.store, now=self.ctx.now)
        except Exception as exc:
            if held is None:
                raise RosterUnavailable(
                    f"the roster of legislators could not be loaded ({_error_text(exc)}), "
                    "so no report can be judged"
                ) from exc
            self.log.warning(
                "roster could not be loaded again (%s); the one in memory is used", _error_text(exc)
            )
            return held
        self._roster, self._roster_at = loaded, now
        return loaded

    async def _issuer(self, run: _Run, ticker: str, *, spend: bool, live: bool) -> _Issuer:
        """Reference data for ``ticker``, asked for at most once per pass.

        What costs nothing is always used: the store's entities (with the default resolver).
        A lookup that may reach the network is made only with ``spend`` - for a stock or option
        row whose range reaches the minimum (a row to keep, or an amendment's repeat of a stored
        row) - and at most :data:`RESOLVER_BUDGET` times per pass, of which rows of history may
        use all but :data:`LIVE_RESERVE`. Leaving out the rows below the minimum is a judgement:
        they are most rows of most reports, and for them the answer could only change which
        reason they are killed for. Amendment repeats are rare, and with the answer rule 5 (a
        fund by its industry code) still comes before rule 8, as the rules are ordered.
        """
        held = run.issuers.get(ticker)
        if held is not None and (held.final or not spend):
            return held
        issuer = await self._look_up(run, ticker, spend=spend, live=live)
        run.issuers[ticker] = issuer
        return issuer

    async def _look_up(self, run: _Run, ticker: str, *, spend: bool, live: bool) -> _Issuer:
        stored: dict[str, Any] | None = None
        if self._resolver is None:
            stored = self.store.get_entity(ticker)
            if stored is not None and stored.get("sic"):
                return _issuer_of(ticker, stored)
        known = _issuer_of(ticker, stored) if stored else _Issuer()
        if self._resolver is None and not self.settings.sec_contact_declared:
            return _unresolved(known, NO_SEC_CONTACT, final=True)
        if not spend:
            return _unresolved(
                known,
                "not looked up: the row is not kept, so no reference request was spent on it",
                final=False,
            )
        if run.reference_down is not None:
            run.unanswered.add(ticker)
            return _unresolved(known, run.reference_down, final=True)
        if run.lookups >= (RESOLVER_BUDGET if live else RESOLVER_BUDGET - LIVE_RESERVE):
            run.not_looked_up.add(ticker)
            return _unresolved(
                known,
                f"not looked up: the limit of {RESOLVER_BUDGET} reference lookups per run was reached",
                final=False,
            )
        run.lookups += 1
        run.not_looked_up.discard(ticker)
        try:
            row = await (self._resolver or self._edgar_lookup)(ticker)
        except _reference_errors() as exc:
            why = (
                f"the reference data could not answer during this run ({type(exc).__name__}): unknown for now"
            )
            run.unanswered.add(ticker)
            if run.reference_error is None:
                run.reference_error = _error_text(exc)
                self.log.warning(
                    "reference lookup failed (%s); the industry of the tickers affected "
                    "stays unknown for now",
                    run.reference_error,
                )
            if isinstance(exc, (ImportError, ConfigurationError, HostBlocked)):
                run.reference_down = why  # nothing else will get through in this pass either
            return _unresolved(known, why, final=True)
        return _issuer_of(ticker, row)

    async def _edgar_lookup(self, ticker: str) -> dict[str, Any] | None:
        """The network half of the default resolver: SEC's ticker file and the issuer's profile."""
        from ..sources import edgar

        return await edgar.lookup_ticker(self.http, self.store, ticker)

    async def _price(self, run: _Run, ticker: str, tx_date: str) -> dict[str, Any] | None:
        """The pricer's answer for a kept row of a live report, at most :data:`PRICER_BUDGET`
        lookups per pass. Any failure means "no price": a price is context, never a condition."""
        if self._pricer is None and self.settings.price_provider != "yahoo":
            return None
        key = (ticker, tx_date)
        if key in run.prices:
            return run.prices[key]
        if run.price_calls >= PRICER_BUDGET:
            return None
        run.price_calls += 1
        try:
            answer = await (self._pricer or self._yahoo_price)(ticker, tx_date)
        except Exception as exc:
            self.log.debug("no reference price for %s on %s: %s", ticker, tx_date, _error_text(exc))
            answer = None
        run.prices[key] = answer if isinstance(answer, dict) else None
        return run.prices[key]

    async def _yahoo_price(self, ticker: str, tx_date: str) -> dict[str, Any] | None:
        """The close on the trade date (or the last session before it) and the latest price."""
        from ..sources import prices

        day = parse_date(tx_date)
        if day is None:
            return None
        quote, bars = await prices.history(
            self.http, ticker, day - timedelta(days=PRICE_LOOKBACK_DAYS), to_eastern(self.ctx.now()).date()
        )
        bar = prices.close_on_or_before(bars, tx_date)
        return {
            "date": bar.day if bar else None,
            "close": bar.close if bar else None,
            "last": quote.price,
            "source": "yahoo",
            "is_fund": quote.is_fund,
            "instrument_type": quote.instrument_type,
        }


def _match_record(match: MemberMatch | None) -> dict[str, Any] | None:
    """The ``match`` block of a filing's payload, copied from the roster's answer: its status and
    its own words, the names of the rules a match beyond plain equality rests on
    (``MemberMatch.rules``), and ``provisional`` when the roster said its answer is not confirmed
    yet (``MemberMatch.provisional``: listed as serving, but no published term covers the filing
    date)."""
    if match is None:
        return None
    record: dict[str, Any] = {"status": match.status, "how": match.how}
    if match.rules:
        record["rules"] = list(match.rules)
    if match.provisional:
        record["provisional"] = True
    return record


def _says_amended(filing_status: object) -> bool:
    return str(filing_status or "").strip().lower() == "amended"


def _is_amended_row(row: PtrRow) -> bool:
    """Whether the report marks the row itself as amended (the House prints it under each row)."""
    return _says_amended(row.details.get("filing_status"))


def _stored_from_amendment(stored: dict[str, Any]) -> bool:
    """The same question for a row on file, given its ``details`` and its filing's ``payload``:
    the listing numbered the report as an amendment, or the row was marked "Amended"."""
    payload, details = stored.get("payload"), stored.get("details")
    number = payload.get("amendment") if isinstance(payload, dict) else None
    if isinstance(number, int) and number > 0:
        return True
    return isinstance(details, dict) and _says_amended(details.get("filing_status"))


def _fund_sic_why(ticker: str, issuer: _Issuer) -> str:
    named = f" ({issuer.sic_description})" if issuer.sic_description else ""
    return f"SEC's industry code for the issuer of {ticker} is {FUND_SIC}{named}"
