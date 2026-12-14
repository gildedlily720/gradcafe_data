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
  roster), a closing price and the instrument type (optional; a fund or ETF kills the row). When a
  lookup has no answer the record says what is missing (``why``, ``date_problem``, a warning)
  instead of filling the gap.
* **Judged here**, each explained where it is coded: which asset types, names, tickers and
  registered issuer names mean "fund" (:data:`FUND_WORDS`, :data:`FUND_ISSUER`,
  :data:`MUTUAL_FUND_TICKER`, :func:`issuer_fund_evidence`); when a report counts as "seen to appear"
  (:meth:`CongressRadar._first_sight`) and that whether it is history is decided at first sight
  with CONVERGENCE's age limit, slack included (:meth:`CongressRadar._stamp`); that a report whose
  filer the roster cannot place, places only provisionally (a sitting legislator whose new term is
  not published yet) or places with a snapshot taken too long before the filing date
  (:data:`ROSTER_LAG_DAYS`) is not judged at all, and waits, asked again whenever the roster
  changes, instead of turning its rows into "not a member" (:meth:`CongressRadar._hold`); that a
  live report waits while the reference data cannot say what a kept row's issuer is
  (:meth:`CongressRadar._read`); that :data:`NETWORK_FAILURES_TO_STOP` documents in a row without a
  usable answer end a source's reading for the pass (:meth:`CongressRadar._poll`); that requests
  for reference data are spent only on rows that
  reach the minimum amount (:meth:`CongressRadar._issuer`); when a symbol printed in the asset
  name is taken as the ticker (:meth:`CongressRadar._ticker_from_name`); that an option the report
  does not call a call or a put cannot be read, and that a put trades against the stock
  (:func:`option_kind`, :func:`direction_of`); how an amendment's row is compared with the rows on
  file, whichever of the two reports was read first, and that an amendment's row nothing on file
  can be compared with is never alerted (:meth:`CongressRadar._compare_with_stored`); that
  committee seats and leadership count only for a legislator in office on the filing date.

The two chambers are polled independently: a failure or a refusal of one never stops the other.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any

from ..http import ConfigurationError, HostBlocked, HTTPError, count_requests, scrub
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
from ..scoring.evidence import mark_overlap_rescore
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
# How long an answer of the reference data is reused in later passes without asking again, so
# that a report waiting for the answers its rows need gets the rest of them in the next pass.
ANSWER_MAX_AGE = timedelta(hours=6)
# A roster last confirmed more than this many days before a report's filing date cannot say who
# held a seat on that date (a departure or a swearing-in since then is unknown to it): the report
# waits for a fresher one. A judgement; the roster is normally confirmed once a day.
ROSTER_LAG_DAYS = 3
RETRY_CEILING = timedelta(hours=6)  # the longest wait before a report that keeps failing is read again
MIN_INTERVAL_SECONDS = 60.0
DUE_SLACK_SECONDS = 1.0  # a poll this close to due is made now: the engine's timer is not exact
MAX_EXTRA_CHARS = 200  # longer strings of a source's ``extra`` are left out of the stored payload
MAX_EXTRA_ITEMS = 12  # longer lists of a row's ``details`` are left out of the stored row

# {"at": when the pass ended, UTC ISO, "listed_at": when it began listing, "ids": [...],
# "since": "YYYY-MM-DD", "waiting": {...}}
LISTED_KEY = "congress:{source}:listed"
# How a chamber's latest polls went, for `insiderdesk doctor` (a process of its own): {"at", "ok_at",
# "failures" (in a row), "since" (the first of them), "error" (the latest), "result" (of a poll that
# went through), "read_at" (the last poll that read a report), "unread" (the reports that could not
# be read since then), "unread_since", "unread_error" (the latest)}.
POLLS_KEY = "congress:{source}:polls"
# Judgements: one report that cannot be read is that report's problem; this many different ones with
# no report read in between are the chamber's (its documents changed, or never arrive whole), and
# `doctor` says the chamber is failing. A last poll more than STALE_POLLS intervals old is pointed out.
UNREAD_TO_FAIL = 2
MAX_UNREAD_KEPT = 2 * MAX_REPORTS_PER_SOURCE  # report ids kept in the record
STALE_POLLS = 3
# Documents in a row that got no usable answer (no complete answer at all, or a server error) that
# end a source's reading for the pass, as in FORM 4 WATCH: the rest wait for the next pass instead
# of each waiting out the HTTP deadline.
NETWORK_FAILURES_TO_STOP = 3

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

# --- rule 4 and rule 5 -------------------------------------------------------------------------------
# docs/ARCHITECTURE.md orders "non-equity asset" before "fund or ETF", and models.KILL_REASONS
# defines the first as "not a stock or option". Rule 4 therefore reads the report's asset type
# only: a row the report types as neither a stock nor an option (``PtrRow.asset_type``, set by the
# chamber's source from its own code or label) is a non-equity asset, whatever its name says and
# also when the type is a fund's (the House codes EF, MF, HE and HN). Rule 5 then looks for a fund
# among the rows typed as a stock or an option, where ETFs, mutual funds and closed-end funds are in
# fact filed (docs/sources/house.md found no EF code among 1,220 rows; docs/sources/senate.md 6.3
# lists IVV, HYG and RNWGX typed "Stock").

# Words that make the name of a stock or option row, or the name SEC registers the issuer under, a
# fund. A judgement, kept narrow on purpose: "Trust"
# and "Fund" alone are in the names of operating companies (Northern Trust) and of private
# partnerships, so they are not matched alone; the sponsors' brands listed are used by fund
# families only (State Street's SPDR, BlackRock's iShares, ProShares, Direxion), while sponsors that
# are also listed companies (Invesco, BlackRock, WisdomTree, Schwab, Fidelity) are not words here;
# a trust or fund of gold, silver, bitcoin or oil is a commodity pool. An index named in the asset
# is not a word here: in tests/fixtures/senate a "Structured Note Strategy S&P 500 Linked Note" is a
# note, not a fund. A match that is the row's own ticker, or a symbol in brackets, is ignored ("ETN"
# is the ticker of an industrial company).
FUND_WORDS = re.compile(
    r"\b(?:ETF|ETN|Index\s+Fund|Mutual\s+Fund|Money\s+Market|SPDR|iShares|ProShares|Direxion|QQQ\s+Trust"
    r"|(?:Gold|Silver|Platinum|Palladium|Bitcoin|Ether|Ethereum|Oil|Natural\s+Gas|Commodity)\s+(?:Trust|Shares|Fund))\b",
    re.IGNORECASE,
)

# A row the report types as a stock whose issuer is itself a fund: the name ends with the word
# "Fund", optionally followed by "Inc." or "LP", by a share class and by the description of the
# shares. Listed closed-end funds are filed as ST stocks in this shape (in tests/fixtures/house:
# "Brookfield Real Assets Income Fund Inc. Common Stock", "Virtus Artificial Intelligence &
# Technology Opportunities Fund Common Shares of Beneficial Interest"), mutual funds as "American
# Funds New World Fund Class R-6". A judgement, applied to stock rows and to registered issuer
# names only: "Fund" followed by other words ("Evergreen Fund Services Inc") stays a company, and a
# bond of a "... Revolving Fund" is already a non-equity asset.
FUND_ISSUER = re.compile(
    r"\bFund(?:,?\s+(?:Inc\.?|L\.?P\.?|LLC))?"
    r"(?:\s*-?\s*(?:(?:Institutional|Investor|Admiral|Advisor|Service|Retail|Premier)\s+)?"
    r"(?:Class\s+[A-Z0-9][A-Z0-9-]*|Class|Shares))?"
    r"(?:\s*-?\s*(?:Common\s+(?:Stock|Shares)|Shares\s+of\s+Beneficial\s+Interest)\b.*)?$",
    re.IGNORECASE,
)

# Nasdaq gives mutual funds and money market funds five-letter symbols whose fifth letter is X
# (its fifth-character symbol suffixes); listed stocks and ETFs carry no such suffix. A mutual fund
# is not in SEC's file of company tickers, so the reference data cannot say "fund" for it.
MUTUAL_FUND_TICKER = re.compile(r"^[A-Z]{4}X$")

FUND_SIC = "6726"  # SEC's industry code for investment trusts and closed-end funds
# SEC's code for commodity contracts brokers and dealers, under which it also files commodity
# pools: in tests/fixtures/congress/sec SPDR Gold Trust (GLD), iShares Bitcoin Trust ETF (IBIT) and
# Grayscale Bitcoin Trust ETF (GBTC) carry it. Read as a fund only together with a registered name
# that is a trust or a fund (judgement: a broker filed under the code keeps its company name).
COMMODITY_POOL_SIC = "6221"
_POOL_NAME = re.compile(r"\b(?:Trust|Fund)\b", re.IGNORECASE)
_SYMBOL_IN_BRACKETS = re.compile(r"\(\s*[A-Z][A-Z0-9.\-]{0,9}\s*\)")
_CALL_OR_PUT = re.compile(r"\b(call|put)s?\b", re.IGNORECASE)
_OPTION_TEXT_KEY = re.compile(r"descr|comment|option", re.IGNORECASE)
# Words left out when the registered name of an issuer is compared with an asset name: legal
# forms, share descriptions and joining words, which either name may carry or drop.
_NAME_FORMS = frozenset(
    "a b c and of the inc incorporated corp corporation co company ltd limited plc llc lp sa nv ag se de "
    "class common stock shares ordinary new".split()
)
NO_SEC_CONTACT = "no SEC contact is configured (SEC_USER_AGENT), so tickers cannot be resolved to an industry"
NOT_IN_OFFICE = "not in office any more: no committee seats"

_TYPE_SUFFIX = re.compile(r"\s*\[[A-Z0-9]{2}\]\s*$")
_SHORT_NAMES = {SRC_HOUSE: "House", SRC_SENATE: "Senate"}


class RosterUnavailable(RuntimeError):
    """The roster of legislators could not be loaded and none is held from an earlier pass.

    Without it no filer can be identified, so the pass stops instead of judging rows blind.
    """


# --- small pure helpers ------------------------------------------------------------------------------
def fund_evidence(row: PtrRow) -> list[str]:
    """What the report itself says that makes a stock or option row a fund; empty when nothing
    does, and always for a row of another type (rule 4 has taken it).

    Judgements, each named in the sentence it adds: the word pattern on the asset name
    (:data:`FUND_WORDS`), a symbol in brackets and the row's own symbol left out; for a stock row
    the shape of a fund's own name (:data:`FUND_ISSUER`); and a ticker of the shape Nasdaq gives
    mutual funds (:data:`MUTUAL_FUND_TICKER`), whether in the ticker column or printed in the name.
    """
    if row.asset_type not in (ASSET_STOCK, ASSET_OPTION):
        return []
    found: list[str] = []
    name = " ".join(_SYMBOL_IN_BRACKETS.sub(" ", row.asset_name or "").split())
    symbols = [clean_ticker(s) for s in (row.ticker, row.details.get("ticker_in_name")) if s]
    own = {s for s in symbols if s}
    words = [hit.group(0) for hit in FUND_WORDS.finditer(name) if hit.group(0).upper() not in own]
    shape = FUND_ISSUER.search(name) if row.asset_type == ASSET_STOCK else None
    if words:
        found.append(f"the asset name contains {' '.join(words[0].split())!r}")
    elif shape is not None:
        found.append(f"the asset name ends in {shape.group(0)!r}, the name of a fund")
    for symbol in sorted(own):
        if MUTUAL_FUND_TICKER.match(symbol):
            found.append(
                f"the ticker {symbol} has the shape Nasdaq gives mutual funds (five letters ending in X)"
            )
    return found


def option_kind(row: PtrRow) -> str | None:
    """``"call"`` or ``"put"`` when the row's own words name exactly one of the two, else ``None``.

    Read from the asset name, the comment or description (the House prints the kind only there:
    "Purchased 20 call options ...") and any detail whose label speaks of a description, a comment
    or an option. Both words, or neither, leave the kind unknown: it is never guessed.
    """
    texts = [row.asset_name, row.comment]
    texts += [
        value
        for key, value in row.details.items()
        if isinstance(value, str) and _OPTION_TEXT_KEY.search(str(key))
    ]
    kinds = {hit.group(1).lower() for text in texts if text for hit in _CALL_OR_PUT.finditer(text)}
    return kinds.pop() if len(kinds) == 1 else None


def display_name(asset_name: str, ticker: str) -> str:
    """The asset name as reported, without a trailing ``[XX]`` type code or ``(TICKER)``."""
    name = _TYPE_SUFFIX.sub("", " ".join((asset_name or "").split()))
    suffix = f"({ticker})"
    if name.upper().endswith(suffix.upper()):
        name = name[: -len(suffix)].rstrip()
    return name or ticker


def direction_of(tx_type: str | None, kind: str | None = None) -> str:
    """``buy`` for a purchase, ``sell`` for a full or partial sale, ``other`` for anything else.

    For a put (``kind`` ``"put"``) the two are swapped, a judgement: the direction is that of the
    position on the stock, and buying a put is a bet that the stock falls (selling one, that it
    does not).
    """
    if tx_type == TX_PURCHASE:
        direction = DIR_BUY
    elif tx_type in (TX_SALE_FULL, TX_SALE_PARTIAL):
        direction = DIR_SELL
    else:
        return DIR_OTHER
    if kind == "put":
        return DIR_SELL if direction == DIR_BUY else DIR_BUY
    return direction


def symbol_and_rest(asset_name: str, symbol: str) -> str:
    """The asset name without the symbol printed in front of it, exactly as printed ("AAPL -
    Apple Inc." gives "Apple Inc."); empty when the name is nothing but the symbol; the whole
    name when it does not begin with the symbol."""
    name = " ".join((asset_name or "").split())
    head = re.match(rf"{re.escape(symbol)}\b\s*[-:–]?\s*", name)
    return name[head.end() :].strip() if head else name


def names_agree(registered: str | None, printed: str) -> bool:
    """Whether every word of the registered name, legal forms and share descriptions left out
    (:data:`_NAME_FORMS`), appears in the printed name. "ALPHABET INC." agrees with "Alphabet Inc. -
    Class A Common Stock"; a registered name with no word left never agrees with anything."""

    def words(text: str) -> list[str]:
        cleaned = re.sub(r"[.'’]", "", text.lower()).replace("&", " and ")
        return [word for word in re.split(r"[^a-z0-9]+", cleaned) if word]

    own = {word for word in words(registered or "") if word not in _NAME_FORMS}
    return bool(own) and own <= set(words(printed))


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


def _no_answer(exc: BaseException) -> bool:
    """A failure of the network or of the server rather than of the report: no complete answer at
    all (status 0: no connection, the deadline, a body over the limit) or a 5xx."""
    return isinstance(exc, HTTPError) and (exc.status == 0 or exc.status >= 500)


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _ago(now: datetime, stamp: str | None) -> str:
    """How long before ``now`` the UTC stamp ``stamp`` was, in words."""
    moment = parse_iso(stamp)
    if moment is None:
        return "at an unknown time"
    seconds = (now - moment).total_seconds()
    if seconds < 60:
        return "less than a minute ago"
    if seconds < 3600:
        return f"{seconds // 60:.0f} min ago"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f} h ago"
    return f"{seconds / 86400:.1f} days ago"


def record_poll(
    store: Any,
    source: str,
    now: datetime,
    *,
    error: str | None = None,
    result: str = "",
    read: int = 0,
    unread: Sequence[str] = (),
    unread_error: str | None = None,
) -> None:
    """Keep how the latest poll of ``source`` went (:data:`POLLS_KEY`): when, what it found when it
    went through, and otherwise its error and since when polls have failed in a row.

    Also the reports that could not be read (``unread``, their ids) since the last poll that read
    one (``read`` is how many this poll read; a paper filing, which has no rows to read, does not
    count): a poll that reads a report starts them afresh, and a poll that asks for none keeps them,
    so that documents that all fail stay visible on the polls in between."""
    key = POLLS_KEY.format(source=source)
    before = store.kv_get(key)
    before = before if isinstance(before, dict) else {}
    if read:
        reading: dict[str, Any] = {"read_at": iso(now)}
    else:
        stamp = before.get("read_at")
        reading = {"read_at": stamp if isinstance(stamp, str) else None}
        kept = before.get("unread")
        ids = [i for i in kept if isinstance(i, str)] if isinstance(kept, list) else []
        new = [i for i in dict.fromkeys(unread) if i not in ids]
        if ids or new:
            since = (
                before.get("unread_since") if ids and isinstance(before.get("unread_since"), str) else None
            )
            latest = unread_error if unread and unread_error else before.get("unread_error")
            reading.update(
                unread=(ids + new)[-MAX_UNREAD_KEPT:],
                unread_since=since or iso(now),
                unread_error=str(latest or "no error recorded")[:300],
            )
    if error is None:
        store.kv_set(key, {"at": iso(now), "ok_at": iso(now), "failures": 0, "result": result, **reading})
        return
    failures = before.get("failures")
    failures = failures + 1 if isinstance(failures, int) and failures > 0 else 1
    since = before.get("since") if failures > 1 and isinstance(before.get("since"), str) else iso(now)
    ok_at = before.get("ok_at") if isinstance(before.get("ok_at"), str) else None
    store.kv_set(
        key,
        {
            "at": iso(now),
            "ok_at": ok_at,
            "failures": failures,
            "since": since,
            "error": error[:300],
            **reading,
        },
    )


# --- records of one pass -----------------------------------------------------------------------------
@dataclass(frozen=True)
class _Issuer:
    """What the reference data says about a ticker and, when it does not say, why not."""

    cik: str | None = None
    name: str | None = None  # the name the issuer is registered under
    sic: str | None = None
    sic_description: str | None = None
    sector: str | None = None  # a key of sectors.SECTORS
    why: str | None = None  # why the sector is unknown; None when it is known
    final: bool = True  # False: no request was spent on it yet, a later row of this pass may spend one
    retry: bool = False  # the answer is missing for now only: asking again later may give it


def issuer_fund_evidence(ticker: str, issuer: _Issuer) -> str | None:
    """What the reference data says that makes the issuer of ``ticker`` a fund, or ``None``.

    Verified: SEC's industry code :data:`FUND_SIC`. Judgements: the word pattern and the fund
    name shape (:data:`FUND_WORDS`, :data:`FUND_ISSUER`) on the name SEC registers the issuer
    under ("SPDR S&P 500 ETF TRUST" has no industry code at all); and the code
    :data:`COMMODITY_POOL_SIC` together with a registered name that is a trust or a fund.
    """
    if issuer.sic == FUND_SIC:
        return _fund_sic_why(ticker, issuer)
    name = " ".join((issuer.name or "").split())
    if not name:
        return None
    hit = FUND_WORDS.search(name)
    if hit is not None:
        return f"the issuer of {ticker} is registered as {name!r}, which contains {' '.join(hit.group(0).split())!r}"
    if FUND_ISSUER.search(name):
        return f"the issuer of {ticker} is registered as {name!r}, the name of a fund"
    if issuer.sic == COMMODITY_POOL_SIC and _POOL_NAME.search(name):
        return (
            f"SEC's industry code for the issuer of {ticker} is {COMMODITY_POOL_SIC} "
            f"({issuer.sic_description or 'commodity contracts brokers and dealers'}) and it is registered "
            f"as {name!r}: a commodity pool"
        )
    return None


@dataclass(frozen=True)
class _Stamp:
    """When a report was filed, when this desk first saw it, and whether it is history."""

    published_at: str | None
    precision: str
    filing_date: str | None
    visible_at: str | None
    first_seen_at: str
    is_backfill: bool
    visible_earliest: bool = False  # visible_at is only the earliest moment it can have appeared


@dataclass(frozen=True)
class _Listing:
    """The previous successful listing of a source, when it is recent enough to compare with."""

    ids: frozenset[str]
    since: str | None  # the first filing date that listing covered
    # report id -> (first_seen_at, visible_at) of a report listed then but left for a later pass
    waiting: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    read_at: datetime | None = None  # when the pass that read it finished
    # When that pass began listing: a report missing from the list appeared after this moment. A
    # record written before it was kept has none, and its read_at stands in.
    listed_at: datetime | None = None


# What a placeholder waits for (``payload["waiting_for"]``); a placeholder without it failed to read.
WAIT_FILER, WAIT_TERM, WAIT_ROSTER_AGE, WAIT_REFERENCE = "filer", "term", "roster_age", "reference"


@dataclass
class _Tally:
    """What the poll of one source did; becomes that source's sentence in the run note."""

    new: int = 0  # live filings counted in the funnel
    kept: int = 0
    history: int = 0
    failed: int = 0  # stored as a placeholder because the report could not be read
    history_failed: int = 0  # the same for a report that is history (not counted in the errors)
    unmatched: int = 0  # stored as a placeholder because the roster cannot place the filer yet
    unconfirmed: int = 0  # stored as a placeholder because the roster's answer is provisional
    behind: int = 0  # stored as a placeholder because the roster is older than the filing date allows
    waiting: int = 0  # stored as a placeholder until the reference data answers for a kept row
    held: int = 0  # placeholders not read again in this pass (see CongressRadar._hold)
    left: int = 0  # beyond the per-pass cap, or after the reading stopped
    stopped: bool = False  # the reading stopped early (see NETWORK_FAILURES_TO_STOP)
    read: int = 0  # reports whose rows were read (for `doctor`; a paper filing has none)
    unread: list[str] = field(default_factory=list)  # ids of the reports that could not be read
    unread_error: str | None = None  # the latest of their errors

    def count(self, waiting_for: object, *, history: bool = False) -> None:
        """Count one placeholder by what it waits for."""
        if waiting_for == WAIT_FILER:
            self.unmatched += 1
        elif waiting_for == WAIT_TERM:
            self.unconfirmed += 1
        elif waiting_for == WAIT_ROSTER_AGE:
            self.behind += 1
        elif waiting_for == WAIT_REFERENCE:
            self.waiting += 1
        elif history:
            self.history_failed += 1
        else:
            self.failed += 1

    def sentence(self) -> str:
        parts: list[str] = []
        if self.new:
            parts.append(f"{_plural(self.new, 'new report')}, {self.kept} kept")
        if self.history:
            parts.append(f"{self.history} older stored as history")
        if self.failed:
            parts.append(f"{self.failed} could not be read (asked for again later)")
        if self.history_failed:
            parts.append(f"{self.history_failed} older could not be read (asked for again later)")
        if self.unmatched:
            parts.append(f"{self.unmatched} filed by someone the roster does not know yet")
        if self.unconfirmed:
            parts.append(
                f"{self.unconfirmed} filed by a legislator whose current term the roster does not show yet"
            )
        if self.behind:
            parts.append(
                f"{self.behind} filed after the roster was last confirmed (judged when it is refreshed)"
            )
        if self.waiting:
            parts.append(f"{self.waiting} waiting for reference data on a kept row (asked for again later)")
        if self.held:
            parts.append(f"{self.held} not asked for again yet")
        if self.stopped:
            parts.append(
                f"reading stopped after {NETWORK_FAILURES_TO_STOP} network failures or server errors in a row"
            )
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
    saved: int = 0  # filings stored in this pass, placeholders included
    lookups: int = 0  # reference lookups that may have reached the network
    not_looked_up: set[str] = field(default_factory=set)  # tickers left out because the limit was reached
    unanswered: set[str] = field(default_factory=set)  # tickers the reference data failed to answer for
    reference_down: str | None = None  # set when the reference data cannot answer for the rest of the pass
    reference_retry: bool = False  # whether that is so for now only (a host cooling down)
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
    rows: tuple[PtrRow, ...] = ()  # all the rows of the report, in its order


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
    differs: dict[str, dict[str, Any]] | None = None  # field -> {"this_row", "on_file"} of a restated row
    history_why: str | None = None  # why a kept row is history although its report is not
    ref_price: dict[str, Any] | None = None
    direction: str = DIR_OTHER
    option_kind: str | None = None  # "call" or "put" for an option row whose report says which
    unreadable_why: str | None = None
    ticker_from: str | None = None  # how a symbol printed in the asset name was confirmed as the ticker
    ticker_why: str | None = None  # why such a symbol was not taken as the ticker
    pending: str | None = None  # why the verdict may still change once the reference data answers

    def kill(self, reason: str) -> _Verdict:
        self.reason = reason
        return self


@dataclass(frozen=True)
class _Comparison:
    """How a row stands against the rows on file from the same member's other reports."""

    duplicate_of: str | None = None  # "source:report id" of the report whose row this one restates
    differs: dict[str, dict[str, Any]] | None = None  # what the restatement changes
    history_why: str | None = None  # set for an amendment's row nothing kept on file can be compared with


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
    return _Issuer(
        cik=text("cik"),
        name=text("name"),
        sic=sic,
        sic_description=text("sic_description"),
        sector=sector,
        why=why,
    )


def _unresolved(known: _Issuer, why: str, *, final: bool, retry: bool = False) -> _Issuer:
    """``known`` as it stands, saying why nothing more was found out about the sector; ``retry``
    when the answer is only missing for now (a failure or a limit of this pass)."""
    return replace(known, why=None if known.sector else why, final=final, retry=retry and not known.sector)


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
        # ticker -> (when the reference data answered, what it said); see ANSWER_MAX_AGE
        self._answers: dict[str, tuple[datetime, _Issuer]] = {}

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
        """The time until the next source that is on is due, never under a minute, so that each
        chamber is polled at its own interval (House every 10 minutes and Senate every 15 by
        default, not every 20). With no source on: the smallest interval, to look again."""
        now = self.ctx.now()
        sources = self._source_list()
        on = [s.source for s in sources if _is_on(s)[0]]
        if not on:
            every = [self._poll_seconds(s.source) for s in sources]
            return max(MIN_INTERVAL_SECONDS, min(every, default=MIN_INTERVAL_SECONDS))
        return max(MIN_INTERVAL_SECONDS, min(self._seconds_until_due(sid, now) for sid in on))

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
            taken = parse_iso(self._roster.as_of)
            out["roster_as_of"] = self._roster.as_of
            out["roster_age_hours"] = (
                None if taken is None else round((self.ctx.now() - taken).total_seconds() / 3600, 1)
            )
        return out

    def local_checks(self) -> list[Check]:
        """Each chamber as the desk last saw it (from the store, so a separate process sees it too),
        and the reference data. No request at all."""
        return [
            *(self._chamber_check(source) for source in self._source_list()),
            *self._parser_check(),
            self._reference_check(),
        ]

    async def doctor(self) -> list[Check]:
        """Each chamber as the desk last saw it, with the answer to one plain GET of its public page
        when it is on (the House's yearly index, the Senate's home page), then the roster, the use
        notice and the reference data. No form is submitted and no report is fetched; the only
        other request this may cause is the roster refresh."""
        checks: list[Check] = []
        for source in self._source_list():
            check = self._chamber_check(source)
            if _is_on(source)[0]:
                check = await self._probed(source, check)
            checks.append(check)
        checks.extend(self._parser_check())
        checks.append(await self._roster_check())
        try:
            from ..sources.house import USE_NOTICE
        except ImportError:
            pass  # the House check above already says that the module could not be loaded
        else:
            checks.append(Check("House use notice", None, USE_NOTICE))
        checks.append(self._reference_check())
        return checks

    def _parser_check(self) -> list[Check]:
        """Once the Senate feed is asked for (``SENATE_EFD_ACCEPT_AGREEMENT``), whether this Python's
        html.parser can read its agreement page: a release without the fixes of 2025 keeps the feed
        off, and that is a failure to fix, not a setting."""
        if not self.settings.senate_accept_agreement:
            return []
        try:
            from ..sources.senate import html_parser_problem
        except ImportError:
            return []  # the Senate check already says that its module could not be loaded
        problem = html_parser_problem()
        if problem is None:
            return [
                Check("Senate parser", True, "html.parser has the fixes of 2025 the agreement check needs")
            ]
        return [Check("Senate parser", False, problem)]

    def _chamber_check(self, source: PtrSource) -> Check:
        """Off and why, or on with how its latest polls went (:func:`record_poll`): a chamber whose
        polls fail, or whose last :data:`UNREAD_TO_FAIL` or more reports asked for could not be read
        with none read in between, is failing, with the error, not "on". A last poll more than
        :data:`STALE_POLLS` intervals old is pointed out (is the desk running?)."""
        label = SOURCE_LABELS.get(source.source, source.source)
        on, why = _is_on(source)
        if isinstance(source, _Unavailable):
            return Check(label, False, why)
        if not on:
            return Check(label, None, f"off - {why}")
        every = f"on - polled every {self._poll_seconds(source.source):g} s"
        record = self.store.kv_get(POLLS_KEY.format(source=source.source))
        if not isinstance(record, dict) or not isinstance(record.get("at"), str):
            return Check(label, True, every)
        now, at = self.ctx.now(), record["at"]
        failures = record.get("failures") if isinstance(record.get("failures"), int) else 0
        unread = record.get("unread") if isinstance(record.get("unread"), list) else []
        if failures <= 0 and len(unread) >= UNREAD_TO_FAIL:
            read_at = record.get("read_at")
            last = (
                f"the last poll that read one was {_ago(now, read_at)} ({read_at})"
                if isinstance(read_at, str)
                else "no poll on record read one"
            )
            return Check(
                label,
                False,
                f"failing - {len(unread)} reports could not be read since {record.get('unread_since') or at} "
                f"and none was read in between; the latest error: {record.get('unread_error')}; {last}",
            )
        if failures <= 0:
            line = f"{every}; last poll {_ago(now, at)} ({at}): {record.get('result') or 'done'}"
            moment = parse_iso(at)
            if moment is not None and now - moment > timedelta(
                seconds=STALE_POLLS * self._poll_seconds(source.source)
            ):
                return Check(label, None, f"{line}; more than {STALE_POLLS} polls ago: is the desk running?")
            return Check(label, True, line)
        ok_at = record.get("ok_at")
        went = (
            f"the last that went through was {_ago(now, ok_at)} ({ok_at})"
            if isinstance(ok_at, str)
            else "none on record went through"
        )
        error = str(record.get("error") or "no error recorded")
        if failures == 1:
            return Check(
                label, False, f"failing - the last poll, {_ago(now, at)} ({at}), failed: {error}; {went}"
            )
        return Check(
            label,
            False,
            f"failing - {failures} polls in a row failed since {record.get('since') or at}; the latest, "
            f"{_ago(now, at)} ({at}): {error}; {went}",
        )

    async def _probed(self, source: PtrSource, check: Check) -> Check:
        """``check`` with what one plain GET of the chamber's public page answered just now: the
        House's yearly index (the feed itself) or the Senate's home page (the page every visitor
        gets first). It is asked through the chamber's own client (its ``probe``), so that a refusal
        starts the pause the desk keeps; a source without one, such as a stand-in, is not asked."""
        probe = getattr(source, "probe", None)
        if not callable(probe):
            return check
        try:
            resp = await probe()
        except Exception as exc:  # the HTTP layer keeps credentials out of its messages
            return Check(
                check.name,
                False,
                f"{check.detail}; the site did not answer properly just now: {_error_text(exc)}",
            )
        index = re.search(r"/([0-9]{4})FD\.zip$", resp.url)
        if resp.status == 404 and index is not None:
            return self._no_index(check, int(index.group(1)))
        if resp.status != 200:
            return Check(check.name, False, f"{check.detail}; the site answered HTTP {resp.status} just now")
        return Check(check.name, check.ok, f"{check.detail}; the site answered just now (HTTP 200)")

    def _no_index(self, check: Check, year: int) -> Check:
        """``check`` after the House's index of ``year`` answered 404: expected in January, before
        the new year's index is out, for a year this desk never read; otherwise the feed is gone."""
        try:
            from ..sources.house import KV_INDEX

            read = self.store.kv_get(KV_INDEX.format(year=year)) is not None
        except ImportError:
            read = False
        if read:
            why = "although it was read before"
        elif to_eastern(self.ctx.now()).month != 1:
            why = "and January is over"
        else:
            detail = f"{check.detail}; the site answered just now (no index for {year} yet, HTTP 404)"
            return Check(check.name, check.ok, detail)
        return Check(
            check.name, False, f"{check.detail}; the index of {year} answered HTTP 404 just now, {why}"
        )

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
        and nothing was stored in the pass, and when the roster cannot be loaded; a failure of one
        report is stored and counted. When a source fails after part of its reports were stored,
        the pass returns its numbers with the failure counted in ``errors`` and named in the note,
        so that the stored work is counted."""
        stats = RunStats()
        run = _Run(now=self.ctx.now(), stats=stats)
        self._answers = {t: a for t, a in self._answers.items() if run.now - a[0] < ANSWER_MAX_AGE}
        notes: list[str] = []
        polled = 0
        failures: list[BaseException] = []
        with count_requests() as sent:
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
                        self._record_poll(source.source, run.now, tally, error=_error_text(exc))
                        self.log.warning("%s poll failed: %s", label, _error_text(exc))
                        done = tally.sentence()
                        notes.append(
                            f"{label}: failed ({_short(_error_text(exc))})"
                            + ("" if done == "nothing new" else f" after {done}")
                        )
                    else:
                        self._last_error.pop(source.source, None)
                        self._record_poll(source.source, run.now, tally, result=tally.sentence())
                        notes.append(f"{label}: {tally.sentence()}")
            finally:
                stats.requests = sent.requests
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
        taken = parse_iso(run.roster.as_of) if run.roster is not None else None
        if taken is not None and run.now - taken > timedelta(days=ROSTER_LAG_DAYS):
            notes.append(
                f"roster: last confirmed {iso(taken)}, {(run.now - taken).days} days ago; reports filed more "
                f"than {ROSTER_LAG_DAYS} days after that wait for a refresh"
            )
        stats.note = "; ".join(notes)
        if polled and len(failures) == polled and not run.saved:
            raise failures[-1]
        return stats

    def _record_poll(self, source: str, now: datetime, tally: _Tally, **outcome: Any) -> None:
        """:func:`record_poll`, as bookkeeping: a write the database refuses is logged and does not
        change how the pass ends."""
        try:
            record_poll(
                self.store,
                source,
                now,
                read=tally.read,
                unread=tally.unread,
                unread_error=tally.unread_error,
                **outcome,
            )
        except Exception as exc:
            self.log.warning(
                "%s: how the poll went was not recorded: %s", _SHORT_NAMES.get(source, source), exc
            )

    def _seconds_until_due(self, source: str, now: datetime) -> float:
        last = self._polled_at.get(source)
        if last is None:
            return 0.0
        wait = self._poll_seconds(source) - (now - last).total_seconds()
        return wait if wait > DUE_SLACK_SECONDS else 0.0

    async def _poll(self, run: _Run, source: PtrSource, tally: _Tally) -> None:
        """List one source, read what is new and remember the listing.

        The listing is remembered only when everything went through, so the next pass compares
        with a list this desk has fully dealt with; reports left for a later pass by the per-pass
        cap are remembered with what their first sight gave them (``waiting``), so that they keep
        it, and so are those left when :data:`NETWORK_FAILURES_TO_STOP` documents in a row got no
        usable answer, which ends the reading for this pass. Reports are fetched newest first; a
        reference without a filing date (a document the House search shows before the index does)
        goes to the front, as the newest ones do.
        Judgement added here: once fetched, reports that amend another (the listing numbers them,
        or a row is marked "Amended", which is all the House prints) are judged after the rest of
        the batch, so that a report an amendment restates is on file when the amendment's rows are
        compared with it, whichever was filed or fetched first.
        """
        sid = source.source
        since = to_eastern(run.now).date() - timedelta(days=max(0, int(self.settings.congress_backfill_days)))
        refs: dict[str, ReportRef] = {}
        listed_at = self.ctx.now()  # a report missing from this listing appears after this moment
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
        reading = batch[:MAX_REPORTS_PER_SOURCE]
        tally.left = len(batch) - len(reading)
        sights = {
            ref.report_id: self._first_sight(run.now, ref, placeholder, listing) for ref, placeholder in batch
        }

        fetched: list[tuple[ReportRef, PtrReport]] = []
        stop: BaseException | None = None
        no_answer = 0  # documents in a row that got no usable answer (NETWORK_FAILURES_TO_STOP)
        for n, (ref, _placeholder) in enumerate(reading):
            try:
                fetched.append((ref, await source.fetch(ref)))
                no_answer = 0
            except (HostBlocked, ConfigurationError) as exc:
                stop = exc  # not about this report: this source stops once what it gave is judged
                break
            except Exception as exc:
                if not _is_on(source)[0]:
                    stop = exc  # the source switched itself off: a refusal, not a broken report
                    break
                self._store_failure(run, tally, sid, ref, sights[ref.report_id], exc)
                no_answer = no_answer + 1 if _no_answer(exc) else 0
                if no_answer >= NETWORK_FAILURES_TO_STOP and n + 1 < len(reading):
                    reading = reading[: n + 1]  # the rest wait for the next pass, as the cap's do
                    tally.stopped, tally.left = True, len(batch) - len(reading)
                    self.log.warning("%s: reading stopped after %d network failures in a row", sid, no_answer)
                    break

        fetched.sort(key=lambda item: _amends(*item))  # stable: the fetch order holds within each group
        for ref, report in fetched:
            first_seen_at, visible_at = sights[ref.report_id]
            try:
                stamp = self._stamp(run.now, ref, report, first_seen_at, visible_at)
                filing, signals = await self._read(run, sid, ref, report, stamp)
            except RosterUnavailable:
                raise  # not about this report: the pass stops
            except Exception as exc:
                self._store_failure(run, tally, sid, ref, sights[ref.report_id], exc)
                continue
            if filing.disposition != ERROR:
                self._failed.pop((sid, ref.report_id), None)
            if filing.disposition != UNPARSED:
                tally.read += 1
            self._save(run, tally, filing, signals)
        if stop is not None:
            raise stop

        waiting = {
            ref.report_id: {"first_seen_at": sights[ref.report_id][0], "visible_at": sights[ref.report_id][1]}
            for ref, _placeholder in batch[len(reading) :]
        }
        self.store.kv_set(
            LISTED_KEY.format(source=sid),
            {
                "at": iso(self.ctx.now()),
                "listed_at": iso(listed_at),
                "ids": ids,
                "since": since.isoformat(),
                "waiting": waiting,
            },
        )

    def _store_failure(
        self,
        run: _Run,
        tally: _Tally,
        sid: str,
        ref: ReportRef,
        sight: tuple[str, str | None],
        exc: Exception,
    ) -> None:
        """Store a report that could not be fetched or read as a placeholder, read again later."""
        self.log.warning("%s report %s could not be read: %s", sid, ref.report_id, _error_text(exc))
        stamp = self._stamp(run.now, ref, None, *sight)
        filing = self._filing(sid, ref, None, None, None, stamp)
        filing.disposition = ERROR
        filing.payload["error"] = _error_text(exc)
        self._note_failure((sid, ref.report_id), run.now)
        tally.unread.append(ref.report_id)
        tally.unread_error = filing.payload["error"]
        self._save(run, tally, filing, [])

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
        waiting: dict[str, tuple[str, str | None]] = {}
        stored = record.get("waiting")
        for report_id, sight in stored.items() if isinstance(stored, dict) else ():
            if isinstance(sight, dict) and isinstance(sight.get("first_seen_at"), str):
                visible = sight.get("visible_at")
                waiting[str(report_id)] = (
                    sight["first_seen_at"],
                    visible if isinstance(visible, str) else None,
                )
        return _Listing(
            ids=frozenset(str(i) for i in record["ids"]),
            since=since if isinstance(since, str) else None,
            waiting=waiting,
            read_at=at,
            listed_at=parse_iso(record.get("listed_at")),
        )

    def _first_sight(
        self, now: datetime, ref: ReportRef, placeholder: dict[str, Any] | None, listing: _Listing | None
    ) -> tuple[str, str | None]:
        """``(first_seen_at, visible_at)`` for a report about to be read.

        A report was *seen to appear* (``visible_at`` = now) when a recent listing exists, did not
        have it, and was looking at its filing date already: a listing that started later (the
        look-back window was widened since) says nothing about it. That last condition is a
        judgement added here, and so is the next: the listing must have been taken at most
        :meth:`_sight_window` ago, since ``visible_at`` = now can be late by the whole gap between
        the two listings. After a longer gap (the desk was down for a few hours, say) the report
        appeared at some moment in it, and ``visible_at`` is the earliest one, the moment that
        listing began (:meth:`_stamp` keeps it from going before the filing stamp): the report is
        never taken for fresher than it is, nor stored as history while it can still be news. Not
        the moment that pass finished: a report posted while it was still reading (an hour, after an
        outage) is missing from its listing too. A
        listing read longer ago than ``ALERT_MAX_AGE_HOURS`` is not compared with
        (:meth:`_listing`): then, as at a first sync, the report is judged by its filing stamp. A
        report with a stored placeholder keeps what it was given at first sight, and so does a
        report the previous listing left for a later pass.
        """
        if placeholder is not None:
            payload = placeholder.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            return payload.get("first_seen_at") or iso(now), payload.get("visible_at")
        if listing is not None and ref.report_id in listing.waiting:
            return listing.waiting[ref.report_id]
        if (
            listing is None
            or ref.report_id in listing.ids
            or (listing.since is not None and ref.filing_date is not None and ref.filing_date < listing.since)
        ):
            return iso(now), None
        taken = listing.listed_at or listing.read_at
        if taken is None or now - taken <= self._sight_window(ref.source):
            return iso(now), iso(now)
        return iso(now), iso(taken)

    def _sight_window(self, source: str) -> timedelta:
        """How long ago the previous listing may have been taken for a report missing from it to
        count as seen to appear now: two polls of the source, and at least an hour, so that a late
        or failed poll does not lose the moment."""
        return max(timedelta(hours=1), timedelta(seconds=2 * self._poll_seconds(source)))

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
        listed filing date stands in, also at 00:00 Eastern. A ``visible_at`` earlier than the
        first sight is the earliest moment the report can have appeared (:meth:`_first_sight`): it
        is marked ``visible_earliest`` and moved up to the filing stamp when it is earlier, since a
        report cannot appear before it is filed. History: no ``visible_at``, and no stamp or a stamp
        that was already older than ``ALERT_MAX_AGE_HOURS`` (plus CONVERGENCE's day of slack when the
        stamp is only a date, see :meth:`_max_age`) when the desk first saw the report: the age rule
        CONVERGENCE applies when it scores, applied at first sight. A report that was fresh then and
        is read later (it failed, or waited for the roster) stays live and is counted; whether it is
        still worth an alert is CONVERGENCE's call.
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
        first_seen = parse_iso(first_seen_at) or now
        old = moment is None or (limit is not None and first_seen - moment > limit)
        seen = parse_iso(visible_at)
        earliest = seen is not None and seen < first_seen
        if seen is not None and moment is not None and seen < moment <= first_seen:
            visible_at = published_at
        return _Stamp(
            published_at=published_at,
            precision=precision,
            filing_date=filing_date,
            visible_at=visible_at,
            first_seen_at=first_seen_at,
            is_backfill=visible_at is None and old,
            visible_earliest=earliest,
        )

    async def _hold(self, run: _Run, sid: str, ref: ReportRef, placeholder: dict[str, Any]) -> bool:
        """Whether a stored placeholder is left alone in this pass.

        Two judgements that spare the chamber's site requests which cannot change anything:

        * a report the roster could not decide (filer unknown or ambiguous, term not published
          yet, snapshot too old for the filing date) is read again only when the roster snapshot
          is another one than the one that was asked: the same snapshot gives the same answer.
          There is no time limit: such a report is never closed on an answer the roster did not
          give. A snapshot that does not say when it was taken cannot be told from the next one,
          so it is asked every pass;
        * a report that failed, or waits for the reference data, is read again at the next poll,
          and after every further failure twice as long is waited, up to six hours.

        Both are remembered in memory only, so a restart reads each placeholder once.
        """
        key = (sid, ref.report_id)
        if key in self._asked:
            asked = self._asked[key]
            return asked is not None and (await self._roster_for(run)).as_of == asked
        failed = self._failed.get(key)
        return failed is not None and run.now < failed[1]

    def _note_failure(self, key: tuple[str, str], now: datetime) -> None:
        count = self._failed.get(key, (0, now))[0] + 1
        wait = timedelta(seconds=self._poll_seconds(key[0])) * 2 ** min(count - 1, 10)
        self._failed[key] = (count, now + min(wait, RETRY_CEILING))

    def _save(self, run: _Run, tally: _Tally, filing: Filing, signals: list[Signal]) -> None:
        """Store one filing and emit its signals. Counted in the funnel once: when the filing is
        new (or replaces a placeholder) and is not history.

        The filing, its signals and the re-score flags are written in one transaction: when a write
        fails none of them is on file, so the report is read again in a later pass, whole, instead
        of staying on file with some of its signals missing."""
        window = timedelta(days=max(0, int(self.settings.congress_cluster_days)))
        emitted = 0
        with self.store.atomic():
            filing_id, created = self.store.save_filing(filing)
            if created and filing.disposition != ERROR:
                for signal in signals:
                    signal.filing_ids = [filing_id]
                    signal_id, new = self.store.upsert_signal(signal)
                    if not new:
                        continue
                    emitted += 1
                    traded = parse_date(signal.event_time)
                    self.store.mark_rescore(
                        KIND_CONGRESS_TRADE,
                        signal.subject,
                        since=(traded - window).isoformat() if traded else None,
                        exclude_id=signal_id,
                    )
                mark_overlap_rescore(self.store, filing)  # insider buys this report's buys corroborate
        run.saved += 1
        if filing.disposition == ERROR:
            # A placeholder of history stays out of the errors as it stays out of the funnel (the
            # bot contract; FORM 4 WATCH does the same): it would count again on every retry.
            if not filing.is_backfill:
                run.stats.errors += 1
            tally.count(filing.payload.get("waiting_for"), history=filing.is_backfill)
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
        run.stats.signals += emitted

    # -- from a report to records ------------------------------------------------------------------
    async def _read(
        self, run: _Run, sid: str, ref: ReportRef, report: PtrReport, stamp: _Stamp
    ) -> tuple[Filing, list[Signal]]:
        """Turn one fetched report into a filing with its rows, and the signals of its kept rows.

        The rows are not judged while the roster cannot decide who filed the report and whether
        they held the seat: the filer is unknown or ambiguous, the roster's answer is provisional,
        or the snapshot was taken more than :data:`ROSTER_LAG_DAYS` days before the filing date.
        The report then waits as a placeholder that says why, asked again whenever the roster
        changes (:meth:`_hold`), for as long as it is listed: it is never recorded as "not a
        member" on an answer the roster did not give. A live report also waits, read again at
        the next poll, while the reference data cannot say for now what the issuer of a row it
        would keep is (its industry, whether it is a fund, or whether a symbol in its name is a
        ticker), as long as CONVERGENCE could still alert on it (:meth:`_alertable`); after that
        the rows are recorded with what is missing named.
        """
        roster = await self._roster_for(run)
        match = roster.match(ref, report)
        member = match.member if match.status not in (MATCH_UNKNOWN, MATCH_AMBIGUOUS) else None
        key = (sid, ref.report_id)
        filing = self._filing(sid, ref, report, match, member, stamp, roster.as_of)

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
        waiting_for, why = self._undecided(roster, match, member, stamp)
        if waiting_for is not None:
            self._asked[key] = roster.as_of
            filing.disposition = ERROR
            filing.payload["waiting_for"] = waiting_for
            filing.payload["error"] = why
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
            rows=tuple(report.rows),
        )
        ids, warning = row_ids(report.rows)
        if warning:
            filing.payload["warnings"].append(warning)
        signals: list[Signal] = []
        pending: list[str] = []
        for seq, (row, row_id) in enumerate(zip(report.rows, ids, strict=True), start=1):
            verdict = await self._judge(run, case, row)
            filing.transactions.append(self._transaction(case, seq, row, row_id, verdict))
            if verdict.reason is None:
                signals.append(self._signal(case, row, row_id, verdict))
            if verdict.pending is not None and verdict.pending not in pending:
                pending.append(verdict.pending)
        if pending and self._alertable(stamp, run.now):
            filing.transactions, filing.disposition = [], ERROR
            filing.payload["waiting_for"] = WAIT_REFERENCE
            filing.payload["error"] = (
                "the reference data could not answer for a row that would be kept: "
                + "; ".join(pending)
                + ". The report is read again at the next poll, while it can still be alerted on."
            )
            self._note_failure(key, run.now)
            return filing, []
        if signals:
            filing.disposition = KEPT
        else:
            filing.disposition = KILLED
            filing.kill_reason = shared_reason(t.kill_reason or "" for t in filing.transactions)
        return filing, signals

    def _undecided(
        self, roster: Roster, match: MemberMatch, member: Member | None, stamp: _Stamp
    ) -> tuple[str | None, str]:
        """What the roster leaves open about the filer of a report (a ``WAIT_*`` value and the
        sentence stored with the placeholder), or ``(None, "")`` when it decides."""
        if member is None:
            return WAIT_FILER, (
                f"the roster cannot say who filed this report ({match.status}): {match.how}. Its rows are "
                "not judged until it can; the report is read again whenever the roster changes."
            )
        if match.provisional:
            return WAIT_TERM, (
                f"the roster lists {member.name} as serving but shows no term covering the filing date yet "
                f"({match.status}, provisional): {match.how}. Its rows are not judged until the roster "
                "shows the term; the report is read again whenever the roster changes."
            )
        taken = parse_iso(roster.as_of)
        filed = parse_date(stamp.filing_date)
        if taken is not None and filed is not None:
            gap = (filed - to_eastern(taken).date()).days
            if gap > ROSTER_LAG_DAYS:
                return WAIT_ROSTER_AGE, (
                    f"the roster was last confirmed at {roster.as_of}, {gap} days before the filing date "
                    f"{stamp.filing_date}: it cannot say whether {member.name} held the seat then. The "
                    "rows are judged once the roster is refreshed."
                )
        return None, ""

    def _alertable(self, stamp: _Stamp, now: datetime) -> bool:
        """Whether CONVERGENCE would still alert on a signal of this report now: its age rule
        (``Convergence._is_stale``), mirrored. History never is; without an age limit, always."""
        if stamp.is_backfill:
            return False
        limit = self._max_age(None if stamp.visible_at else stamp.precision)
        moment = parse_iso(stamp.visible_at) or parse_iso(stamp.published_at)
        return limit is None or moment is None or now - moment <= limit

    def _filing(
        self,
        sid: str,
        ref: ReportRef,
        report: PtrReport | None,
        match: MemberMatch | None,
        member: Member | None,
        stamp: _Stamp,
        roster_as_of: str | None = None,
    ) -> Filing:
        """The filing record of a report, before its rows are judged (disposition still open).

        ``form_type`` is ``PTR/A`` when the listing numbers the report as an amendment or when one
        of its rows is marked "Amended" (the House marks amendments on the rows only). The match
        block names the roster snapshot that gave it (``roster_as_of``).
        """
        rows = report.rows if report is not None else []
        amended = ref.amendment > 0 or any(_is_amended_row(row) for row in rows)
        printed = (report.filer_name if report is not None else "") or ref.filer_name or ""
        earliest = {"visible_earliest": True} if stamp.visible_earliest else {}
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
                **earliest,
                "first_seen_at": stamp.first_seen_at,
                "state_district": ref.state_district,
                "match": _match_record(match, roster_as_of),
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

        Rule 4 reads the report's asset type only (see the note above :data:`FUND_WORDS`); rule 5
        (fund) fires on what is known when the row is judged: the report's name and ticker always;
        the issuer's SEC industry code and registered name when the reference data has them; the
        price data's instrument type when a price was fetched. Requests for reference data are
        spent only on rows that reach the minimum amount: the rows to keep and the amendment
        repeats (see :meth:`_issuer`). So a fund that nothing in the report gives away, and whose
        amount is below the minimum, is recorded as below the minimum.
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
        if row.asset_type == ASSET_OPTION:
            verdict.option_kind = option_kind(row)
        verdict.direction = direction_of(row.tx_type, verdict.option_kind)

        # 1. not a member of Congress on the day of the trade (the filing date when the row has none)
        tx_date = row.tx_date if parse_date(row.tx_date) is not None else None
        if case.member is None or not self._in_office(case, tx_date or stamp.filing_date):
            return verdict.kill("ptr_not_member")
        # 2. type, date or amount missing or inconsistent; for an option, call or put not said
        if row.tx_type not in TX_TYPES or tx_date is None or row.amount_min is None:
            return verdict.kill("ptr_unreadable_row")
        if row.amount_max is not None and row.amount_max < row.amount_min:
            return verdict.kill("ptr_unreadable_row")
        if row.asset_type == ASSET_OPTION and row.tx_type != TX_EXCHANGE and verdict.option_kind is None:
            verdict.unreadable_why = (
                "the report does not say whether the option is a call or a put (or names both), so "
                "whether the trade bets on the stock rising or falling cannot be read"
            )
            return verdict.kill("ptr_unreadable_row")
        # 3. an exchange is a corporate action, not a market trade
        if row.tx_type == TX_EXCHANGE:
            return verdict.kill("ptr_exchange")
        # 4. not a stock or an option by the report's own type
        if row.asset_type not in (ASSET_STOCK, ASSET_OPTION):
            return verdict.kill("ptr_non_equity_asset")
        # 5. a fund, by what the report says
        evidence = fund_evidence(row)
        if evidence:
            verdict.fund_why = "; ".join(evidence)
            return verdict.kill("ptr_fund_or_etf")
        live = not stamp.is_backfill
        below = row.amount_max is not None and row.amount_max < self.settings.congress_min_usd
        # 6. no ticker: the security cannot be identified, and a ticker is never guessed from a name
        ticker = verdict.ticker
        if ticker is None:
            ticker = await self._ticker_from_name(run, row, verdict, spend=not below, live=live)
            if ticker is None:
                return verdict.kill("ptr_no_ticker")
            verdict.ticker = ticker

        verdict.issuer = issuer = await self._issuer(run, ticker, spend=not below, live=live)
        # 5 again, now with reference data
        fund_why = issuer_fund_evidence(ticker, issuer)
        if fund_why is not None:
            verdict.fund_why = fund_why
            return verdict.kill("ptr_fund_or_etf")
        # 7. the disclosed range tops out below the minimum
        if below:
            verdict.committee_match = self._committee_match(case, issuer)
            return verdict.kill("ptr_below_min_amount")
        # 8. an amendment's row and a row on file from another report tell of the same trade
        compared = self._compare_with_stored(case, row, ticker)
        if compared.duplicate_of is not None:
            verdict.duplicate_of, verdict.differs = compared.duplicate_of, compared.differs
            verdict.committee_match = self._committee_match(case, issuer)
            return verdict.kill("ptr_amendment_duplicate")
        verdict.history_why = compared.history_why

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
        if issuer.retry:
            verdict.pending = f"{ticker}: {issuer.why}"
        verdict.committee_match = self._committee_match(case, issuer)
        return verdict

    async def _ticker_from_name(
        self, run: _Run, row: PtrRow, verdict: _Verdict, *, spend: bool, live: bool
    ) -> str | None:
        """The symbol a stock or option row prints in front of its asset name, or as its whole
        name, when the ticker column is empty (``details["ticker_in_name"]``, set by the Senate
        source: "AAPL - Apple Inc. - Common Stock", "WBD").

        The symbol is the filer's own entry. It is taken as the ticker only when the reference
        data knows it and the name it is registered under agrees with the rest of the asset name
        (:func:`names_agree`; a name that is nothing but the symbol has nothing to disagree
        with). Otherwise the row keeps rule 6 and ``ticker_why`` says why. Reference requests
        follow the rows' budget (``spend``), as for any ticker.
        """
        hint = clean_ticker(row.details.get("ticker_in_name"))
        if hint is None:
            return None
        issuer = await self._issuer(run, hint, spend=spend, live=live)
        rest = symbol_and_rest(row.asset_name, hint)
        start = f"the asset name begins with {hint}"
        if issuer.cik is None and issuer.name is None:
            missing = issuer.why or f"its answer for {hint} names no registrant (no CIK, no registered name)"
            verdict.ticker_why = f"{start}, which the reference data does not confirm as a ticker: {missing}"
            if issuer.retry:
                verdict.pending = f"{hint}: {issuer.why}"
            return None
        if rest and issuer.name is None:
            verdict.ticker_why = f"{start}, but the reference data gives no registered name for {hint} to compare with {rest!r}"
            return None
        if rest and not names_agree(issuer.name, rest):
            verdict.ticker_why = (
                f"{start}, but the reference data registers {hint} as {issuer.name!r}, which does not match "
                f"{rest!r}"
            )
            return None
        registered = f"registers it as {issuer.name!r}" if issuer.name else f"knows it (CIK {issuer.cik})"
        verdict.ticker_from = (
            f"the symbol {hint} printed in front of the asset name; the reference data {registered}"
            if rest
            else f"the asset name is the symbol {hint}; the reference data {registered}"
        )
        return hint

    def _in_office(self, case: _Case, day: str | None) -> bool:
        """Whether the filer held a seat on ``day``; without any date, on the filing date."""
        if case.member is None:
            return False
        if day is None:
            return case.sitting
        return bool(case.roster.in_office(case.member.bioguide, day))

    def _compare_with_stored(self, case: _Case, row: PtrRow, ticker: str) -> _Comparison:
        """How the row stands against the same member's rows on file from other reports with the
        same ticker, date and type ("counterparts"). Records on file are never rewritten, so the
        copy read second gives way. Judgements, in this order:

        * a counterpart with the same owner and range, one of the two from an amendment (the
          listing numbers its report as one, or the row is marked "Amended"): a repeat, recorded
          as the duplicate of that report (whichever was read first: during a first sync a row
          marked "Amended" can be on file before the row it repeats);
        * an amendment's row whose counterpart was kept but says another owner or range: the
          amendment restates that trade, recorded as its duplicate with what it changes
          (``differs``), never as a second trade; the stored row stays the kept one. A kept row
          that another row of the same report restates exactly is that row's, so a spouse's trade
          printed beside the member's own identical one is never taken for a correction of it;
        * an ordinary row whose counterpart comes from an amendment: the amendment on file
          restates it, so this row is the duplicate, with what differs;
        * an amendment's row with no kept counterpart: it may restate a report that is not on file
          (most Senate amendments name a report older than the look-back window), so whether it
          is a new trade cannot be told; it is kept as history, never alerted (``history_why``).
        """
        if case.member is None:
            return _Comparison()
        stored = self.store.query(
            "SELECT f.source AS source, f.ext_id AS ext_id, f.payload AS payload, t.details AS details, "
            "t.owner AS owner, t.amount_min AS amount_min, t.amount_max AS amount_max, "
            "t.disposition AS disposition, t.kill_reason AS kill_reason "
            "FROM transactions t JOIN filings f ON f.id = t.filing_id "
            "WHERE t.source IN (?, ?) AND t.actor_id = ? AND t.ticker = ? AND t.tx_date = ? "
            "AND t.tx_code = ? AND NOT (f.source = ? AND f.ext_id = ?) ORDER BY f.id, t.seq",
            (
                SRC_HOUSE,
                SRC_SENATE,
                case.member.bioguide,
                ticker.upper(),
                row.tx_date,
                row.tx_type,
                case.source,
                case.ref.report_id,
            ),
        )
        mine = {"owner": row.owner, "amount_min": row.amount_min, "amount_max": row.amount_max}

        def differs(other: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
            changed = {k: {"this_row": v, "on_file": other[k]} for k, v in mine.items() if other[k] != v}
            return changed or None

        def where(other: dict[str, Any]) -> str:
            return f"{other['source']}:{other['ext_id']}"

        amended = case.ref.amendment > 0 or _is_amended_row(row)
        same = [other for other in stored if differs(other) is None]
        for other in same:
            if amended or _stored_from_amendment(other):
                return _Comparison(duplicate_of=where(other))
        if amended:
            kept = [other for other in stored if other["disposition"] == KEPT]
            free = [other for other in kept if not self._restated_by_another_row(case, row, ticker, other)]
            if free:
                return _Comparison(duplicate_of=where(free[0]), differs=differs(free[0]))
            if kept:
                on_file = (
                    f" (the kept row in {where(kept[0])} with the same ticker, date and type is restated "
                    "exactly by another row of this report)"
                )
            elif stored:
                on_file = f" (the row on file in {where(stored[0])} was not kept: {stored[0]['kill_reason']})"
            else:
                on_file = ""
            return _Comparison(
                history_why=(
                    f"a row of an amendment that matches no kept row on file{on_file}: whether it is a new "
                    "trade cannot be told, so it is kept as history and never alerted"
                )
            )
        for other in stored:
            if _stored_from_amendment(other):
                return _Comparison(duplicate_of=where(other), differs=differs(other))
        return _Comparison()

    @staticmethod
    def _restated_by_another_row(case: _Case, row: PtrRow, ticker: str, other: dict[str, Any]) -> bool:
        """Whether a row of the report other than ``row`` says exactly what the row on file
        ``other`` says: ticker (from the ticker column or printed in front of the name), date,
        type, owner and range."""
        for mine in case.rows:
            if mine is row:
                continue
            symbol = clean_ticker(mine.ticker) or clean_ticker(mine.details.get("ticker_in_name"))
            if (
                symbol == ticker.upper()
                and (mine.tx_date, mine.tx_type) == (row.tx_date, row.tx_type)
                and (mine.owner, mine.amount_min, mine.amount_max)
                == (other["owner"], other["amount_min"], other["amount_max"])
            ):
                return True
        return False

    def _committee_match(self, case: _Case, issuer: _Issuer) -> dict[str, Any]:
        """The ``committee_match`` block of a row: the roster's answer for a legislator in office
        on the filing date; for anyone else the same keys with nothing matched and the reason.
        When the issuer's sector is unknown the block says what is missing."""
        if case.member is None or not case.sitting:
            return {
                "level": None,
                "committee": None,
                "committee_name": None,
                "sector": SECTORS.get(issuer.sector or ""),
                "why": NOT_IN_OFFICE,
                "chair_or_ranking": False,
                "title": None,
            }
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
        for key, value in (
            ("fund_why", verdict.fund_why),
            ("date_problem", verdict.date_problem),
            ("duplicate_of", verdict.duplicate_of),
            ("differs", verdict.differs),
            ("history_why", verdict.history_why),
            ("option_kind", verdict.option_kind),
            ("unreadable_why", verdict.unreadable_why),
            ("ticker_from", verdict.ticker_from),
            ("ticker_why", verdict.ticker_why),
        ):
            if value:
                details[key] = value
        from_source = plain_values(row.details, skip=("filing_status",), lists=True)
        if from_source:
            details["source_details"] = from_source
        return Transaction(
            seq=seq,
            tx_code=row.tx_type or "unknown",
            direction=verdict.direction,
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
            "committee_names": member.committee_names() if case.sitting else {},
            "committee_match": verdict.committee_match,
            "leadership": member.leadership if case.sitting else None,
            "published_precision": stamp.precision,
        }
        if stamp.visible_at:
            details["visible_at"] = stamp.visible_at
        if stamp.visible_earliest:
            details["visible_earliest"] = True
        if verdict.date_problem:
            details["date_problem"] = verdict.date_problem
        if case.ref.amendment > 0:
            details["amendment"] = case.ref.amendment
        if _is_amended_row(row):
            # The House numbers no amendment: it prints "Amended" under the row. That word is
            # copied, and ``amendment`` (a number) is left out rather than invented.
            details["filing_status"] = row.details.get("filing_status")
        for key, value in (
            ("history_why", verdict.history_why),
            ("option_kind", verdict.option_kind),
            ("ticker_from", verdict.ticker_from),
        ):
            if value:
                details[key] = value
        if verdict.ref_price is not None:
            details["ref_price"] = verdict.ref_price
        return Signal(
            kind=KIND_CONGRESS_TRADE,
            key=f"{case.source}:{case.ref.report_id}:{row_id}",
            bot=BOT_CONGRESS,
            subject=ticker,
            subject_name=display_name(
                symbol_and_rest(row.asset_name, ticker) if verdict.ticker_from else row.asset_name, ticker
            ),
            actor=member.name,
            direction=verdict.direction,
            official_url=case.ref.url,
            actor_role=case.role,
            amount_min=row.amount_min,
            amount_max=row.amount_max,
            event_time=row.tx_date,
            published_at=stamp.published_at,
            is_backfill=stamp.is_backfill or verdict.history_why is not None,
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

        What costs nothing is always used: the store's entities (with the default resolver) and
        the answers of the last :data:`ANSWER_MAX_AGE`.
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
        """What the reference data says about ``ticker`` (see :meth:`_issuer`). An answer is
        remembered for :data:`ANSWER_MAX_AGE` and costs nothing in later passes. A failure means
        "unknown for now", never a failed report: a missing module or SEC contact for the rest of
        the process; a refusal, or no usable answer (:func:`_no_answer`: a server that trickles
        would hold every lookup for the whole HTTP deadline), for the rest of the pass; anything
        else for this ticker in this pass. Only an HTTP failure or the EDGAR client's own error is
        marked as worth asking again (``retry``, see :func:`_for_now`): a broken answer or a defect
        of the resolver is not cured by asking again minutes later, so the rows are judged without
        the answer."""
        stored: dict[str, Any] | None = None
        if self._resolver is None:
            stored = self.store.get_entity(ticker)
            if stored is not None and stored.get("sic"):
                return _issuer_of(ticker, stored)
        remembered = self._answers.get(ticker)
        if remembered is not None and run.now - remembered[0] < ANSWER_MAX_AGE:
            return remembered[1]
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
            return _unresolved(known, run.reference_down, final=True, retry=run.reference_retry)
        if run.lookups >= (RESOLVER_BUDGET if live else RESOLVER_BUDGET - LIVE_RESERVE):
            run.not_looked_up.add(ticker)
            return _unresolved(
                known,
                f"not looked up: the limit of {RESOLVER_BUDGET} reference lookups per run was reached",
                final=False,
                retry=True,
            )
        run.lookups += 1
        run.not_looked_up.discard(ticker)
        try:
            row = await (self._resolver or self._edgar_lookup)(ticker)
        except Exception as exc:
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
            lasting = isinstance(exc, (ImportError, ConfigurationError))
            retry = not lasting and _for_now(exc)
            if lasting or isinstance(exc, HostBlocked) or _no_answer(exc):
                run.reference_down, run.reference_retry = why, retry  # nothing else gets through
            return _unresolved(known, why, final=True, retry=retry)
        issuer = _issuer_of(ticker, row)
        self._answers[ticker] = (run.now, issuer)
        return issuer

    async def _edgar_lookup(self, ticker: str) -> dict[str, Any] | None:
        """The network half of the default resolver: SEC's ticker file and the issuer's profile."""
        from ..sources import edgar

        return await edgar.lookup_ticker(self.http, self.store, ticker)

    async def _price(self, run: _Run, ticker: str, tx_date: str) -> dict[str, Any] | None:
        """The pricer's answer for a kept row of a live report, at most :data:`PRICER_BUDGET`
        lookups per pass. Any failure means "no price": a missing price never blocks or kills a row."""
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
        try:
            quote, bars = await prices.history(
                self.http,
                ticker,
                day - timedelta(days=PRICE_LOOKBACK_DAYS),
                to_eastern(self.ctx.now()).date(),
            )
        except prices.UnreadableSeries as exc:  # no close to read, but the meta still names the instrument
            quote, bars = exc.quote, []
        bar = prices.close_on_or_before(bars, tx_date)
        return {
            "date": bar.day if bar else None,
            "close": bar.close if bar else None,
            "last": quote.price,
            "source": "yahoo",
            "is_fund": quote.is_fund,
            "instrument_type": quote.instrument_type,
        }


def _for_now(exc: Exception) -> bool:
    """Whether a failure of the reference data is one that asking again later may cure: an HTTP
    failure (a refusal or a cool-down included) or the EDGAR client's own error (SEC's ticker file
    could not be read). A judgement: anything else is taken for a broken answer or a defect of
    the resolver."""
    if isinstance(exc, HTTPError):
        return True
    try:
        from ..sources import edgar
    except ImportError:
        return False
    error = getattr(edgar, "EdgarError", None)
    return isinstance(error, type) and isinstance(exc, error)


def _match_record(match: MemberMatch | None, roster_as_of: str | None = None) -> dict[str, Any] | None:
    """The ``match`` block of a filing's payload, copied from the roster's answer: its status and
    its own words, the names of the rules a match beyond plain equality rests on
    (``MemberMatch.rules``), ``provisional`` when the roster said its answer is not confirmed
    yet (``MemberMatch.provisional``: listed as serving, but no published term covers the filing
    date), and when the snapshot that answered was last confirmed (``roster_as_of``)."""
    if match is None:
        return None
    record: dict[str, Any] = {"status": match.status, "how": match.how}
    if match.rules:
        record["rules"] = list(match.rules)
    if match.provisional:
        record["provisional"] = True
    if roster_as_of is not None:
        record["roster_as_of"] = roster_as_of
    return record


def _amends(ref: ReportRef, report: PtrReport) -> bool:
    """Whether a fetched report amends another: the listing numbers it, or a row is marked
    "Amended" (the House numbers no amendment)."""
    return ref.amendment > 0 or any(_is_amended_row(row) for row in report.rows)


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
