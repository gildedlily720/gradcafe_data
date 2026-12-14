"""WHALE TRACKER: tracked Polymarket wallets that net-buy the same outcome inside one window.

One run (:meth:`WhaleTracker.run_once`) is a list refresh when one is due, one polling round over
the tracked wallets and a cluster pass. All state lives in the store (``whales``, ``whale_trades``,
``signals`` and the ``whales:*`` kv records), so the bot object may be discarded after any run.

The decisions are pure functions, tested on their own: :func:`select_tracked` (board rows and
cached probe answers -> the tracked list) and :func:`find_clusters` / :func:`evaluate_cluster`
(fill records and :class:`ClusterRules` -> clusters with their counting, dust and opposing
wallets). :class:`WhaleTracker` makes the requests and keeps the books around them.

Sources: docs/ARCHITECTURE.md ("whale_cluster"), the product rules A-H this bot was built to, and
docs/sources/polymarket.md (cited as "spec N.N"). Where the rules and the spec differ, the rules
are followed: the list is read from one 1,000-row profit board plus one activity probe per
candidate, not from three boards (spec 3.5). The warm poll starts no later than the rules say,
120 s before the last successful poll, and earlier when the newest fill read is older than that:
120 s before that fill, as spec 6.2 recommends, but no further back than one window. Block times
are compared with the Data API's clock (its ``Date`` header), not with this machine's, so that a
machine clock that runs ahead cannot start polls after the rows they should read or make live
rows history. What the headers can move for live rows is bounded (:meth:`WhaleTracker._data_now`):
while no row confirms the ``Date``, this machine's clock is set back by at most an hour
(``MAX_LEAD_SECONDS``), never so far that a fill older than ``ALERT_MAX_AGE_HOURS`` is live; once
rows served up to that ``Date`` confirm it (some dated within the window before it, none after it),
by the whole lead, for that run and the next, up to 15 hours (``MAX_CONFIRMED_LEAD_SECONDS``) and,
with ``ALERT_MAX_AGE_HOURS`` set, that age and one window; and not at all once served rows show the
``Date`` to be behind block time. Where polls read is apart (:meth:`WhaleTracker._reach`): the
window before the ``Date`` itself, for a lead of up to 15 hours, so that the rows that confirm it
are read and a machine clock that far ahead loses no record (what is read beyond the bounds above
is stored as history), but not in a run whose ``Date`` was seen behind block time, nor in the next
(the run after a run that saw no row past its ``Date`` reads back again).
A run that refreshes the list takes its first lead from the board's ``Date``. A row that a warm
poll reads first and that is dated before the start of that wallet's last poll is history (it was
asked for before, and not served): so the rows dated just before a ``Date`` far behind block time,
which confirm it while the wallets are quiet, are not live when polls then read back to it
(R7W-01). Beyond 15 hours, polls go by this machine's clock set back by the cap only: when that
starts them after the Data API's clock, no fill can be read, and the note and the doctor say so. No
warm poll starts more than one window and 120 s back from where polls read, a deferred row aside.

Verified, and by what
---------------------
* Requests and parsers are those of ``sources/polymarket.py`` and ``sources/polygon.py`` (each
  verified there against the raw captures of 2026-12-13). The one request made here directly, the
  activity probe ``GET /v2/activity?user=<wallet>&type=TRADE&sort_direction=DESC&limit=1``, is the
  request of spec 3.4 (50 such requests, seq 68-117) with the documented default ``DESC`` sent
  explicitly; ``tests/test_whales_bot.py`` reads ``dataapi_activity_rank1_dormant_50.json`` through
  it (newest trade November 2024: dormant).
* The board decisions are checked against ``dataapi_leaderboard_all_pnl_top50.json`` (13 of the
  top 50 below a profit of 0.02 dollars per share, spec 3.4) and the zero-volume artefacts of
  ``dataapi_leaderboard_month_pnl_top50.json``; the market checks against
  ``gamma_markets_keyset_two_condition_ids.json`` (open), ``gamma_markets_keyset_closed_any.json``
  (closed and resolved) and ``synthetic/gamma_markets_keyset_updown_synthetic.json`` (recurring);
  the 999 path against ``dataapi_tokens_for_ctf_rows_with_outcome_index_999.json``.

Measured on 2026-12-13 only: re-measure after the NEX launch of 2026-12-14 (spec 14)
-------------------------------------------------------------------------------------
* A fill appears in the Data API about 3 s after its block, with ``outcome_index`` 999 on rows 2
  to 7 s old, healed within about 15 s (spec 4.5, 4.6). A row whose outcome stays unknown after
  the token lookup is deferred, never stored with 999, and the next poll of that wallet starts
  early enough to read it again; a row deferred by a cold poll is still a row of that poll and is
  stored as history (rule B), and a row a warm poll deferred while young stays live. Nothing here
  assumes a receipt exists when a row is visible: a fill the node does not know (yet) is "not
  checked" (``onchain_verified`` null), never a contradiction.
* All rows of one transaction share one block timestamp, so the inclusive ``start`` returns whole
  transactions and the fill key is stable across polls (spec 6.3, 6.7). NEX may settle several
  makers under one settlement and surface fills late, and the Data API can serve behind the chain
  (``/v2/status``). A fill served late is newer than the newest fill a poll has read, so the next
  polls read it while it is younger than the window; a fill inserted more than 120 s behind a newer
  row of the same wallet is not read, and a fill that arrives after its cluster closed (120 s after
  the window) does not join it. A fill served more than one window late is not read at all (it
  could only be history); the doctor says when the lag is that long.
* The leaderboard is republished hourly at about minute 9 (spec 3.3) and its zero-volume rows are
  split/redeem artefacts (spec 3.4). The activity row schema of 2026-12-13: a row with any other
  field, an empty transaction hash, an unknown side or type, or an amount no fill can have is
  recorded as unreadable once (by its stable key) and, unless it is history, counted as scanned
  and unparsed in the funnel and in the run that first sees it, never guessed and never raised out
  of a round. A schema change (NEX, 2026-12-14) therefore shows as unreadable rows, not as a
  quiet feed.

Judgements (not measured)
-------------------------
* A row whose ``proxy_wallet`` is not the polled wallet (OpenAPI: multi-wallet accounts; never
  observed, spec 16 item 13) is not stored: it is counted as unreadable (``other_wallet``).
* A combination position is ``pm_excluded_market`` even when it is a sell.
* "The other outcome" exists only for outcome indexes 0 and 1; for any other index nothing is
  netted against it. Selling the other outcome is not netted (the rule names buys only).
* An opposing wallet's net short shares are valued at the average price of the fills that made it
  short (its sells of the outcome at their price, its buys of the other outcome at theirs): the
  dollars it traded against the outcome, not the outcome's price (rule D names no price).
* ``entry_price`` is the counting wallets' net dollars over their net shares (each net share at
  its wallet's average buy price, rule D), so that entry x quantity = amount; with no sell and no
  hedge in the window it is the average price of every buy.
* ``first_trade_at`` / ``event_time`` are the opening fill of the window and ``last_trade_at`` the
  last fill of the cluster, whoever's; ``span_seconds`` is the difference. ``published_at`` is the
  fill after which ``WHALE_MIN_WALLETS`` wallets counted at the same time. It is fixed when the
  cluster is found, and so is ``is_backfill``: a row stored later (a deferred row, or the cold-poll
  row of a wallet added at a refresh) can land before that fill, but the signal keeps the moment
  and the live or history standing with which the desk saw the cluster complete, so that a live
  signal, perhaps already alerted, never turns into history.
* Market flags that Gamma does not serve (``closed``, ``acceptingOrders``, ``endDate``) do not
  reject a cluster: only a served value does. Gamma not knowing the condition id counts as
  "metadata cannot be fetched".
* After the first build of a list (per settings fingerprint) a refresh asks at most 60 probes;
  past that budget a stale answer is used and named in the build record, and a wallet without any
  answer is skipped as ``not_probed`` and the build is marked incomplete. An incomplete first build
  (possible only with a lowered first-build budget) is continued at the next run; an incomplete
  later refresh keeps its partial list until the next refresh. A failed probe leaves its wallet
  undecided for this refresh; that says nothing about the wallet, so a wallet of the last list
  stays on it (``kept_undecided``), whatever an older cached answer says, while its last answer is
  cached (a week) or when the probe failed on a row the parser cannot read. Once no answer is left,
  a wallet of the last list whose probe fails on HTTP, or that the refresh's budget does not reach
  (R7W-02), is decided on the desk's own polls (``decided_on_polls``) while they work: the newest
  of its fills stored, of the rows its polls read (``hwm``) and of the last trade the list knew of
  it, as an answer of its last successful poll, when that poll is no more than a week old. Without
  such a poll, or with no trade known at all, it is skipped (``activity_unknown``), as is any other
  wallet whose probe fails. The build record keeps since when each tracked wallet's probe has
  failed (``probe_failing``; a wallet that a refresh's budget leaves unasked keeps its date): once
  one has failed for more than a day, the doctor's check fails and the bots panel says so, so that
  probes that keep failing (a change of the API, say) are not left unseen while the list lives on
  cached answers and polls (R4W-02). Answers are stored when the walk ends, a refusal included, so
  no answered wallet is probed twice within a day; the probes of a refresh stopped by a refusal are
  not deducted from the budget of the refresh that retries it.
* A probe answer whose newest row the parser cannot read (a change of the row format) is such a
  failed probe. The row is recorded once as unreadable, under the key a poll gives the same row,
  and counted by reason in the build record, with the wallets kept and the candidates left out for
  such a row (``unreadable_kept``, ``unreadable_skipped``; a wallet kept for an HTTP error is not
  blamed on the row format, R4W-08); no fill and no activity is taken from it. So such a change
  keeps the last list instead of emptying it; a first build, with no last list, tracks none of
  those wallets, and the note, the bots panel and the doctor say why. A probe answer without a
  readable ``Date`` has its row's block time bounded by this machine's clock, an hour ahead, as a
  poll's is (R4W-05).
* A leaderboard row the parser does not understand is left out and counted; a board without one
  readable row counts as not fetched (the previous list is kept).
* Rounds are at least 30 s apart (``interval()`` and a guard in ``run_once``), whatever
  ``WHALE_POLL_SECONDS`` says, so that there are never more than two per minute.

Privacy: wallets are identified by address and leaderboard rank only. No profile field of a board
or fill row is read, stored, logged or put into a signal; ``whales.name`` stays NULL. The RPC
address is never logged: only its host name (``sources/polygon.py`` keeps it out of errors).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

from ..config import Settings
from ..http import HostBlocked, HTTPError, count_requests, host_of
from ..models import (
    BOT_WHALES,
    DIR_BUY,
    ERROR,
    KEPT,
    KILLED,
    KIND_WHALE_CLUSTER,
    SRC_POLYMARKET,
    RunStats,
    Signal,
)
from ..sources import polygon
from ..sources import polymarket as pm
from ..timeutil import iso, parse_iso, utcnow
from .base import Bot, Check

# --- rules and limits ----------------------------------------------------------------------------
WINDOW_MARGIN_SECONDS = 120  # rule D: a cluster stays open until anchor + window + 120 s (late rows)
POLL_OVERLAP_SECONDS = 120  # rule B: a warm poll starts 120 s before the last poll (or newest fill read)
CLOCK_SKEW_SECONDS = 30  # a machine clock further than this from the Data API's is reported (TIME-3)
MAX_LEAD_SECONDS = 3600  # the most the Data API's Date may set this machine's clock back (R3W-03)
# ... unless rows served up to that Date confirm it (R4W-01): then by up to 15 hours, as a hardware
# clock kept in local time and read as UTC runs up to 14 hours ahead (UTC+14).
MAX_CONFIRMED_LEAD_SECONDS = 15 * 3600
MIN_ROUND_SECONDS = 30.0  # rule B: never more than two polling rounds per minute
POLL_PAGE_LIMIT = 500  # spec 6.2
BOARD_LIMIT = pm.MAX_LIMIT  # rule A: one leaderboard request of 1,000 rows
PROBE_MAX_AGE_SECONDS = 86_400  # rule A.3: a cached probe answer is re-asked once older than a day
MAX_PROBES_PER_REFRESH = 60  # rule A.3: after the first build
MAX_PROBES_FIRST_BUILD = pm.MAX_LIMIT  # one per board row: the first build is bounded by the board only
PROBE_KEEP_SECONDS = 7 * 86_400  # cached answers older than this are dropped from the kv record
PROBE_LOOKBACK_DAYS = 3 * 365  # spec 4.1 (OpenAPI): an activity request without start reaches 3 years back
INTRADAY_SECONDS = 86_400  # rule E: a market that itself recurs at most daily is intraday
STATUS_DEGRADED_SECONDS = 60  # doctor: a serving lag longer than one polling round degrades the source
DOCTOR_BOARD_LIMIT = 50
CLOSED_KEEP_SECONDS = 86_400  # closed cluster records stay in kv for a day (describe), then go
UNREADABLE_REASON = "pm_unreadable_row"  # funnel code of a row that cannot be read (models.KILL_REASONS)
FORMAT_CHANGED = "the activity format has changed since 2026-12-13"  # said of unknown_field rows
TRADES_LIMIT = 50_000  # rows of one condition read per window: far above what a window holds

KV_BUILD = "whales:build"
KV_PROBES = "whales:probes"
KV_POLLS = "whales:polls"
KV_DEPARTED = "whales:departed"
KV_CLUSTERS = "whales:clusters"
KV_ROUND = "whales:round"
KV_SEARCHED = "whales:searched"  # the highest whale_trades.id that a completed cluster pass searched

SKIP_REASONS = (
    "contract",
    "artifact",
    "market_maker",
    "dormant",
    "activity_unknown",
    "not_probed",
    "duplicate",
)
SKIP_LABELS = {
    "contract": "protocol contracts",
    "artifact": "zero-volume artefacts",
    "market_maker": "below the profit-per-share minimum",
    "dormant": "dormant",
    "activity_unknown": "activity unknown (probe failed)",
    "not_probed": "not probed yet (probe budget)",
    "duplicate": "repeated addresses",
}

# Polymarket's own contracts (spec 8.3: the vendor's contracts page and the fee receiver seen on
# chain), lower case. None of them is a trader; a board row with one of them is skipped.
PROTOCOL_CONTRACTS = frozenset(
    address.lower()
    for address in (
        "0xE111180000d2663C0091e4f400237545B87B996B",  # CTF Exchange
        "0xe2222d279d744050d28e00520010520000310F59",  # Neg Risk CTF Exchange
        "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa",  # ExchangeV3
        "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045",  # Conditional Tokens
        "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF",  # PositionManager
        "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB",  # pUSD
        "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296",  # Neg Risk Adapter
        "0x115f48dc2a731aa16251c6d6e1befc42f92accc9",  # fee receiver
        "0x12121212006e4CD160D18e3f00711DA5c3372600",  # Router
        "0x1000008dD9001B968442c1000017eaE6E0dA00Ba",  # BinaryModule
        "0x200000900045e3B6259600682756002200028933",  # NegRiskModule
        "0x30000034706C7d8e12009DAB006Be20000c031A8",  # CombinatorialModule
        "0xa1200000d0002264C9a1698e001292D00E1b00af",  # AutoRedeemer
        "0x0A0a0A0A8B00C51b7D810501b03F230028C04a87",  # OracleAggregator
        "0x00000000000Fb5C9ADea0298D729A0CB3823Cc07",  # Deposit Wallet Factory
        "0xaB45c5A4B0c941a2F231C04C3f49182e1A254052",  # Polymarket Proxy Factory
        "0xaacfeea03eb1561c4e67d661e40682bd20e3541b",  # Gnosis Safe Factory
    )
)


def _utc(ts: int) -> str:
    return iso(datetime.fromtimestamp(ts, timezone.utc))


def _age(stamp: str | None, now: datetime) -> float | None:
    moment = parse_iso(stamp)
    return None if moment is None else (now - moment).total_seconds()


def _float(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


# --- the tracked list (rule A), pure -----------------------------------------------------------------
@dataclass(frozen=True)
class ListRules:
    """The settings that define the tracked list. Their fingerprint is stored with each build, and a
    change of any of them rebuilds the list at the next run."""

    period: str
    top_n: int
    min_profit_ratio: float
    active_days: int

    @classmethod
    def from_settings(cls, settings: Settings) -> ListRules:
        return cls(
            period=settings.whale_leaderboard_period,
            top_n=int(settings.whale_top_n),
            min_profit_ratio=float(settings.whale_min_profit_ratio),
            active_days=int(settings.whale_active_days),
        )

    def fingerprint(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Probe:
    """One answer to "when did this wallet last trade?" (the activity probe of spec 3.4).

    ``last_trade_at`` is the block time of the newest TRADE row; ``None`` with ``failed`` empty means
    the wallet has no trade in the probe's reach (three years). ``failed`` says why the answer could
    not be read: the wallet then stays undecided, and a failed answer is never cached.
    ``unreadable``: it failed on a newest row the parser cannot read (a format change), not for
    want of a readable answer (an HTTP error, a body that is not the list).
    """

    asked_at: str
    last_trade_at: str | None = None
    failed: str | None = None
    unreadable: bool = False

    @classmethod
    def from_kv(cls, value: Any) -> Probe | None:
        if not isinstance(value, dict) or not isinstance(value.get("asked_at"), str):
            return None
        last = value.get("last_trade_at")
        return cls(asked_at=value["asked_at"], last_trade_at=last if isinstance(last, str) else None)

    def to_kv(self) -> dict[str, Any]:
        return {"asked_at": self.asked_at, "last_trade_at": self.last_trade_at}


@dataclass(frozen=True)
class TrackedWallet:
    """A wallet taken onto the list: address and standing only (never a profile field)."""

    address: str
    rank: int
    list_rank: int
    pnl: Decimal
    volume: Decimal
    profit_ratio: Decimal
    last_trade_at: str | None  # None when WHALE_ACTIVE_DAYS is 0 (no probe is made)


@dataclass(frozen=True)
class Selection:
    """The result of one walk over the board. ``need_probe`` names the wallet to probe before the
    walk can go on (only when probing was allowed); the other fields are then partial.
    ``undecided_kept``: wallets of the last list kept although their activity could not be decided;
    ``unreadable_kept`` of them, and ``unreadable_skipped`` of the ``activity_unknown`` skips, for a
    probe that failed on a row the parser cannot read (R4W-08). ``failing``: tracked wallets whose
    probe failed for want of an answer (an HTTP error, a body that is not the list), kept on a
    cached answer or on their own polls. ``decided_on_polls``: tracked wallets decided on their own
    polls with no answer left, after such a failed probe or with none asked (past the probe budget;
    R4W-02, R7W-02)."""

    tracked: tuple[TrackedWallet, ...]
    skipped: dict[str, int]
    rows_scanned: int
    board_ran_out: bool
    stale_answers: int
    need_probe: str | None = None
    undecided_kept: int = 0
    unreadable_kept: int = 0
    unreadable_skipped: int = 0
    failing: tuple[str, ...] = ()
    decided_on_polls: int = 0


def _activity(answer: Probe | None, active_days: int, now: datetime) -> str:
    """``"active"``, ``"dormant"``, ``"unknown"`` (the answer failed or cannot decide) or
    ``"missing"`` (no answer at all)."""
    if answer is None:
        return "missing"
    if answer.failed is not None:
        return "unknown"
    if answer.last_trade_at is None:
        return "dormant" if active_days <= PROBE_LOOKBACK_DAYS else "unknown"
    age = _age(answer.last_trade_at, now)
    if age is None:
        return "unknown"
    return "dormant" if age > active_days * 86_400 else "active"


def select_tracked(
    board: Sequence[pm.BoardRow],
    probes: Mapping[str, Probe],
    rules: ListRules,
    now: datetime,
    *,
    can_probe: bool,
    asked: Collection[str] = (),
    standing: Mapping[str, str | None] | None = None,
    failed: Mapping[str, Probe] | None = None,
    own: Mapping[str, Probe] | None = None,
) -> Selection:
    """Walk the profit board in rank order and take wallets until ``rules.top_n`` (rule A); pure.

    A wallet is taken when (1) it trades: not a protocol contract (:data:`PROTOCOL_CONTRACTS`) and
    volume above 0 (zero-volume rows are artefacts, spec 3.4); (2) pnl / volume reaches
    ``min_profit_ratio`` (0 switches the test off; the kv key of the skip count is ``market_maker``,
    operator texts say "below the profit-per-share minimum"); (3) with ``active_days`` above 0, its
    newest trade is at most that many days old according to ``probes``. When a candidate's answer
    is missing or older than a day, ``can_probe`` is true and the wallet is not in ``asked`` (already
    probed in this refresh), the walk stops and names it in ``need_probe``. Otherwise a stale answer
    is used (counted in ``stale_answers``) and a missing one skips the wallet as ``not_probed``. A
    wallet whose activity cannot be decided is skipped as ``activity_unknown``: its answer failed
    (``failed``, the answers of this refresh that failed, or a failed answer in ``probes``) and no
    stale answer is left, or the answer cannot decide. A wallet of the last list (``standing``:
    address -> the newest trade that list knew of) is kept instead, with that newest trade, and
    counted in ``undecided_kept``, when its answer cannot decide, and when its probe failed (whatever
    a stale answer says, R3W-10) on a row the parser cannot read (a format change: the list must
    survive it) or with a successful answer of the last ``PROBE_KEEP_SECONDS`` still in ``probes``.
    When no such answer is left for a wallet of the last list whose probe failed for want of an
    answer (an HTTP error, a body that is not the list), or that was not asked (past the probe
    budget), its activity is taken from the desk's own polls (``own``: address -> the newest trade
    the desk knows of it, as of its last successful poll of the last ``PROBE_KEEP_SECONDS``) and
    decided as an answer would be (R4W-02, R7W-02); without them it is skipped as
    ``activity_unknown`` (a failed probe) or ``not_probed``, so a wallet whose probes and polls both
    fail leaves the list after a week (R3W-11). ``failing`` names the tracked wallets whose probe
    failed in this walk for want of an answer.
    """
    skipped = dict.fromkeys(SKIP_REASONS, 0)
    tracked: list[TrackedWallet] = []
    seen: set[str] = set()
    minimum = Decimal(str(rules.min_profit_ratio))
    standing, failed, own = standing or {}, failed or {}, own or {}
    stale = scanned = kept = kept_unreadable = skipped_unreadable = on_polls = 0
    failing: list[str] = []
    for row in board:
        if len(tracked) >= rules.top_n:
            break
        scanned += 1
        if row.address in seen:
            skipped["duplicate"] += 1
            continue
        seen.add(row.address)
        if row.address in PROTOCOL_CONTRACTS:
            skipped["contract"] += 1
            continue
        if row.volume <= 0:
            skipped["artifact"] += 1
            continue
        ratio = row.pnl / row.volume
        if minimum > 0 and ratio < minimum:
            skipped["market_maker"] += 1
            continue
        last_trade: str | None = None
        if rules.active_days > 0:
            answer, failure = probes.get(row.address), failed.get(row.address)
            if answer is not None and answer.failed is not None:
                answer, failure = None, failure or answer
            age = _age(answer.asked_at, now) if answer is not None else None
            fresh = age is not None and age <= PROBE_MAX_AGE_SECONDS
            if not fresh and failure is None and can_probe and row.address not in asked:
                return Selection(tuple(tracked), skipped, scanned, False, stale, row.address, kept)
            listed, odd = row.address in standing, failure is not None and failure.unreadable
            # No answer is left for a wallet of the last list whose probe failed for want of an answer,
            # or that the probe budget did not reach: the desk's own polls decide, when it has them
            # (R4W-02, R7W-02).
            polled = own.get(row.address) if listed and not odd and answer is None else None
            verdict = _activity(polled or answer or failure, rules.active_days, now)
            if verdict == "missing":
                skipped["not_probed"] += 1
                continue
            if (
                polled is None
                and listed
                and (
                    (failure is None and verdict == "unknown")
                    or (failure is not None and (odd or answer is not None))
                )
            ):
                kept += 1
                kept_unreadable += odd
                last_trade = standing[row.address]
                if failure is not None and not odd:
                    failing.append(row.address)
            elif verdict == "unknown":
                skipped["activity_unknown"] += 1
                skipped_unreadable += odd
                continue
            else:
                if not fresh and polled is None:
                    stale += 1
                if verdict == "dormant":
                    skipped["dormant"] += 1
                    continue
                if polled is not None:
                    on_polls += 1
                    if failure is not None:  # a wallet the budget left unasked keeps its date
                        failing.append(row.address)
                    last_trade = polled.last_trade_at
                else:
                    last_trade = answer.last_trade_at if answer is not None else None
        tracked.append(
            TrackedWallet(
                address=row.address,
                rank=row.rank,
                list_rank=len(tracked) + 1,
                pnl=row.pnl,
                volume=row.volume,
                profit_ratio=ratio,
                last_trade_at=last_trade,
            )
        )
    return Selection(
        tuple(tracked),
        skipped,
        scanned,
        len(tracked) < rules.top_n,
        stale,
        None,
        kept,
        unreadable_kept=kept_unreadable,
        unreadable_skipped=skipped_unreadable,
        failing=tuple(failing),
        decided_on_polls=on_polls,
    )


# --- clusters (rule D), pure ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ClusterRules:
    """The thresholds of the cluster rule. An open cluster keeps the values it was found with."""

    window: int
    min_wallets: int
    min_usd: Decimal

    @classmethod
    def from_settings(cls, settings: Settings) -> ClusterRules:
        return cls(
            window=int(settings.whale_window_seconds),
            min_wallets=int(settings.whale_min_wallets),
            min_usd=Decimal(str(settings.whale_min_trade_usd)),
        )


@dataclass(frozen=True)
class FillRecord:
    """One stored fill as the cluster rule reads it: block time (epoch seconds), side, outcome and
    exact amounts (``usd`` = shares x price, fee excluded). ``cluster`` is the signal key of the
    cluster the fill belongs to, ``None`` while it belongs to none."""

    id: int
    address: str
    condition_id: str
    outcome_index: int | None
    side: str
    ts: int
    shares: Decimal
    usd: Decimal
    is_backfill: bool = False
    cluster: str | None = None
    combo: bool = False


@dataclass(frozen=True)
class WalletNet:
    """One wallet's net position on the cluster's outcome inside the window (rule D)."""

    address: str
    bought: Decimal  # shares of the outcome bought in the cluster's fills
    bought_usd: Decimal
    sold: Decimal  # shares of the outcome sold inside the window
    other_bought: Decimal  # shares of the other outcome bought inside the window
    against_usd: Decimal  # dollars of those sells and buys of the other outcome (shares x price)
    net_shares: Decimal
    avg_price: Decimal | None  # dollar-weighted average buy price of the outcome; None without a buy
    net_usd: Decimal | None  # net_shares x avg_price
    counts: bool
    fills: tuple[FillRecord, ...]  # the wallet's cluster fills, oldest first


@dataclass(frozen=True)
class Cluster:
    """A window on one outcome and what the rule makes of it. ``fills`` are the cluster's fills (the
    BUY fills of the outcome in the window that belong to no other cluster), oldest first;
    ``wallets`` every wallet with a fill, a sell or a buy of the other outcome in the window;
    ``counting`` those that count, in the order of their first fill; ``completing`` the fill after
    which ``min_wallets`` wallets counted at the same time (``None`` if they never did)."""

    condition_id: str
    outcome_index: int
    anchor: FillRecord
    rules: ClusterRules
    fills: tuple[FillRecord, ...]
    wallets: tuple[WalletNet, ...]
    counting: tuple[WalletNet, ...]
    opposing: tuple[WalletNet, ...]
    opposing_usd: Decimal
    completing: FillRecord | None
    entry_price: Decimal | None  # net_usd / net_shares: the price the counting wallets' net position cost
    net_shares: Decimal
    net_usd: Decimal

    @property
    def key(self) -> str:
        """The signal key: ``"{condition_id}:{outcome_index}:{unix time of the opening fill}"``."""
        return f"{self.condition_id}:{self.outcome_index}:{self.anchor.ts}"

    @property
    def window_end(self) -> int:
        return self.anchor.ts + self.rules.window

    @property
    def closes_at(self) -> int:
        return self.window_end + WINDOW_MARGIN_SECONDS

    @property
    def kept_ids(self) -> list[int]:
        return [fill.id for wallet in self.counting for fill in wallet.fills]

    @property
    def dust_ids(self) -> list[int]:
        counting = {wallet.address for wallet in self.counting}
        return [fill.id for fill in self.fills if fill.address not in counting]


def other_outcome(index: int) -> int | None:
    """The other outcome of a binary market (0 <-> 1); ``None`` for any other index (judgement)."""
    return 1 - index if index in (0, 1) else None


def _when(fill: FillRecord) -> tuple[int, int]:
    return fill.ts, fill.id


def _counts(bought: Decimal, bought_usd: Decimal, minus: Decimal, rules: ClusterRules) -> bool:
    if bought <= 0:
        return False
    net = bought - minus
    return net > 0 and net * (bought_usd / bought) >= rules.min_usd


def _wallet_net(
    address: str,
    fills: list[FillRecord],
    against: Sequence[FillRecord],
    other_index: int | None,
    rules: ClusterRules,
) -> WalletNet:
    """One wallet's books: ``fills`` its cluster fills, ``against`` its sells of the outcome and its
    buys of the other outcome (``other_index``) in the window."""
    bought = sum((fill.shares for fill in fills), Decimal(0))
    bought_usd = sum((fill.usd for fill in fills), Decimal(0))
    sold = sum((f.shares for f in against if f.side == "SELL"), Decimal(0))
    other = sum((f.shares for f in against if f.side == "BUY" and f.outcome_index == other_index), Decimal(0))
    net = bought - sold - other
    avg = bought_usd / bought if bought > 0 else None
    return WalletNet(
        address=address,
        bought=bought,
        bought_usd=bought_usd,
        sold=sold,
        other_bought=other,
        against_usd=sum((f.usd for f in against), Decimal(0)),
        net_shares=net,
        avg_price=avg,
        net_usd=None if avg is None else net * avg,
        counts=_counts(bought, bought_usd, sold + other, rules),
        fills=tuple(fills),
    )


def _completing(
    own: Sequence[FillRecord], minus: Sequence[FillRecord], rules: ClusterRules
) -> FillRecord | None:
    """The first cluster fill after which ``min_wallets`` wallets counted at the same time, reading
    the cluster fills and the netting rows of the window in time order."""
    own_ids = {fill.id for fill in own}
    state: dict[str, list[Decimal]] = {}
    for event in sorted((*own, *minus), key=_when):
        books = state.setdefault(event.address, [Decimal(0), Decimal(0), Decimal(0)])
        if event.id not in own_ids:
            books[2] += event.shares
            continue
        books[0] += event.shares
        books[1] += event.usd
        if sum(1 for b in state.values() if _counts(b[0], b[1], b[2], rules)) >= rules.min_wallets:
            return event
    return None


def evaluate_cluster(
    fills: Iterable[FillRecord],
    *,
    condition_id: str,
    outcome_index: int,
    anchor_ts: int,
    rules: ClusterRules,
    member_of: str | None = None,
    taken: Collection[int] = (),
) -> Cluster | None:
    """The window ``[anchor_ts, anchor_ts + window]`` on one outcome, computed from ``fills``; pure.

    Cluster fills are the BUY fills of the outcome in the window that belong to no cluster (or to
    ``member_of``, the signal key of the cluster being recomputed) and are not in ``taken``. Per
    wallet: net shares = bought (cluster fills) - sold (SELL fills of the outcome in the window) -
    bought of the other outcome of the same condition in the window; net dollars = net shares x the
    wallet's average buy price of the outcome in the window. A wallet counts when its net shares are
    positive and its net dollars reach ``min_usd``. The entry price is the counting wallets' net
    dollars over their net shares, so that entry x quantity = amount (it is the average of every buy
    when nobody sold or hedged). A wallet that does not count and is net short is opposing when its
    short shares, valued at the average price of the fills that made it short (its sells of the
    outcome and its buys of the other outcome, share-weighted: the dollars it actually traded against
    the outcome), reach ``min_usd`` (judgement: rule D names no price). ``None`` when the window holds
    no cluster fill.
    """
    end = anchor_ts + rules.window
    other = other_outcome(outcome_index)
    inside = [f for f in fills if f.condition_id == condition_id and not f.combo and anchor_ts <= f.ts <= end]
    own = sorted(
        (
            f
            for f in inside
            if f.side == "BUY"
            and f.outcome_index == outcome_index
            and f.cluster in (None, member_of)
            and f.id not in taken
        ),
        key=_when,
    )
    if not own:
        return None
    sells = [f for f in inside if f.side == "SELL" and f.outcome_index == outcome_index]
    hedges = [f for f in inside if f.side == "BUY" and other is not None and f.outcome_index == other]
    wallets: list[WalletNet] = []
    for address in sorted({f.address for f in (*own, *sells, *hedges)}):
        mine = [f for f in own if f.address == address]
        against_fills = [f for f in (*sells, *hedges) if f.address == address]
        wallets.append(_wallet_net(address, mine, against_fills, other, rules))
    counting = sorted((w for w in wallets if w.counts), key=lambda w: _when(w.fills[0]))
    net_shares = sum((w.net_shares for w in counting), Decimal(0))
    net_usd = sum((w.net_usd or Decimal(0) for w in counting), Decimal(0))
    opposing: list[WalletNet] = []
    against = Decimal(0)
    for wallet in wallets:
        if wallet.counts or wallet.net_shares >= 0:
            continue
        value = -wallet.net_shares * wallet.against_usd / (wallet.sold + wallet.other_bought)
        if value >= rules.min_usd:
            opposing.append(wallet)
            against += value
    return Cluster(
        condition_id=condition_id,
        outcome_index=outcome_index,
        anchor=own[0],
        rules=rules,
        fills=tuple(own),
        wallets=tuple(wallets),
        counting=tuple(counting),
        opposing=tuple(opposing),
        opposing_usd=against,
        completing=_completing(own, [*sells, *hedges], rules),
        entry_price=net_usd / net_shares if counting else None,
        net_shares=net_shares,
        net_usd=net_usd,
    )


def find_clusters(
    fills: Sequence[FillRecord], rules: ClusterRules, *, since: int | None = None
) -> list[Cluster]:
    """Every new cluster among the not-yet-clustered BUY fills of ``fills`` (rule D); pure.

    Per ``(condition_id, outcome_index)``, oldest first: a fill at ``t`` (not before ``since``)
    opens the window ``[t, t + window]`` over the not-yet-clustered BUY fills of its key. When at
    least ``min_wallets`` distinct wallets count there, the cluster is anchored at ``t`` and its
    fills are taken; otherwise the next fill is tried. A fill belongs to at most one cluster; a
    wallet can join a later cluster with later fills. Sells and buys of the other outcome in
    ``fills`` are used for netting whatever cluster they belong to.
    """
    keys: list[tuple[str, int]] = sorted(
        {
            (f.condition_id, f.outcome_index)
            for f in fills
            if f.side == "BUY" and not f.combo and f.outcome_index is not None and f.cluster is None
        }
    )
    found: list[Cluster] = []
    for condition_id, outcome_index in keys:
        candidates = sorted(
            (
                f
                for f in fills
                if f.condition_id == condition_id
                and f.outcome_index == outcome_index
                and f.side == "BUY"
                and not f.combo
                and f.cluster is None
            ),
            key=_when,
        )
        taken: set[int] = set()
        tried: int | None = None
        for row in candidates:
            if row.id in taken or row.ts == tried or (since is not None and row.ts < since):
                continue
            tried = row.ts
            cluster = evaluate_cluster(
                fills,
                condition_id=condition_id,
                outcome_index=outcome_index,
                anchor_ts=row.ts,
                rules=rules,
                taken=taken,
            )
            if cluster is not None and len(cluster.counting) >= rules.min_wallets:
                found.append(cluster)
                taken.update(fill.id for fill in cluster.fills)
    return found


def market_rejection(market: pm.Market, completing_ts: int, window: int) -> tuple[str, str] | None:
    """Rule E: ``(kill_reason, why)`` when the cluster's market is rejected, else ``None``; pure.

    Closed, resolved or not accepting orders -> ``pm_resolved``; a recurring intraday market
    (``Market.recurring_seconds`` known and at most a day: the market itself recurs, which
    ``sources/polymarket.py`` decides from its own window, not from its series' posting cadence) or
    one that ends less than one window after the completing fill -> ``pm_excluded_market``. Only
    served values reject: an absent flag decides nothing.
    """
    if market.closed is True:
        return "pm_resolved", "the market is closed"
    if (market.resolution_status or "").lower() == "resolved":
        return "pm_resolved", "the market is resolved"
    if market.accepting_orders is False:
        return "pm_resolved", "the market does not accept orders"
    if market.recurring_seconds is not None and market.recurring_seconds <= INTRADAY_SECONDS:
        return "pm_excluded_market", f"a recurring intraday market (every {market.recurring_seconds} s)"
    end = parse_iso(market.end_date)
    if end is not None and end.timestamp() - completing_ts < window:
        return (
            "pm_excluded_market",
            f"the market ends at {market.end_date}, within one window of the completing fill",
        )
    return None


# --- the bot -------------------------------------------------------------------------------------------
def _blocked(exc: HostBlocked, what: str) -> str:
    host = host_of(exc.url) or "a host"
    return (
        f"{host} refused a request or is cooling down ({exc.retry_in:.0f} s): {what}, what was stored is kept"
    )


def _error_text(exc: Exception) -> str:
    return pm.describe_error(exc) if isinstance(exc, HTTPError) else str(exc)


@dataclass
class _Run:
    """What one run did, gathered for :class:`RunStats` and its note."""

    stats: RunStats
    notes: list[str] = field(default_factory=list)
    new_rows: list[dict[str, Any]] = field(default_factory=list)  # every row stored this run
    live_ids: set[int] = field(default_factory=set)  # the live ones: the fills this run records
    # Live fills of earlier runs whose disposition this run changed: what it was before.
    before: dict[int, tuple[str, str | None]] = field(default_factory=dict)
    history_unreadable: int = 0  # unreadable history rows recorded for the first time
    served_early: int = 0  # rows served older than the requested start (the filter was not honoured)
    left_out: int = 0  # of those, rows older than the window: not read
    refreshed: int = 0  # signals refreshed (not created) this run
    contradicted: int = 0  # signals emitted earlier that now record a contradiction by the chain
    ahead: int | None = None  # seconds this machine's clock runs ahead of the Data API's (TIME-3)
    # Seconds by which rows of an answer were dated after its Date, not after this machine's clock:
    # the Date is behind block time, and the run goes by this machine's clock from then on (R3W-03).
    date_behind: int | None = None
    # The lead (``ahead``) at which an answer's rows confirmed its Date: polls follow that Date in full
    # (up to WhaleTracker._confirm_limit), not only MAX_LEAD_SECONDS (R4W-01).
    confirmed: int | None = None
    # Whether a poll of the last run that measured the clocks was served rows dated after its Date:
    # polls then read back to the Date only as far as WhaleTracker._data_now goes (R7W-01).
    behind_before: bool = False


class WhaleTracker(Bot):
    """Polls the tracked wallets and emits ``whale_cluster`` signals (see the module docstring)."""

    name: ClassVar[str] = BOT_WHALES
    # Probes allowed in the first build of a list (per settings fingerprint) and in each later refresh
    # (rule A.3). Class attributes so that a run with a request budget can lower them.
    first_build_probes: ClassVar[int] = MAX_PROBES_FIRST_BUILD
    refresh_probes: ClassVar[int] = MAX_PROBES_PER_REFRESH

    def enabled(self) -> tuple[bool, str]:
        return True, ""

    def interval(self) -> float:
        """``WHALE_POLL_SECONDS``, but never under 30 s: at most two rounds per minute (rule B)."""
        return max(float(self.settings.whale_poll_seconds), MIN_ROUND_SECONDS)

    async def run_once(self) -> RunStats:
        """A list refresh when due, one polling round and a cluster pass (rule H).

        ``RunStats`` count one outcome per new live record, in the run that first records it, as the
        funnel does (ACC-6): ``scanned`` = live fills stored and live unreadable rows recorded this
        run; each of them is ``kept``, ``killed`` (``kill_reasons``) or an ``errors`` fill (the chain
        contradicts it) by its disposition at the end of the run, or ``unparsed`` (an unreadable row).
        So scanned = kept + killed + unparsed + error fills, and over many runs scanned and unparsed
        add up to the funnel's. A later change of a fill's disposition (a buy that a later cluster
        keeps) is named in the note of the run that makes it, not counted again: the funnel shows
        the current dispositions. ``errors`` also counts what is not a record: failed wallets,
        probes, token lookups and market checks, a leaderboard that cannot be used, and a
        contradiction of fills recorded by earlier runs. History rows and leaderboard rows are no
        outcome of a run: the note and the build record report them. ``signals`` = signals created.
        A refusal of the Data API
        (:class:`HostBlocked`) stops the list refresh and the polling round at once; a refusal of
        Gamma or the CLOB only postpones one market check or blanks one price. Each is reported in
        ``note``, and nothing stored is undone.
        """
        now = self.ctx.now()
        # The clock difference the last polls measured, and whether their rows confirmed the Data
        # API's Date, until this run's answers say.
        polls = self.store.kv_get(KV_POLLS)
        run = _Run(RunStats(), ahead=_last_ahead(polls), confirmed=_last_confirmed(polls))
        run.behind_before = _last_behind(polls)
        with count_requests() as sent:
            try:
                since = _age(self.store.kv_get(KV_ROUND), now)
                if since is not None and 0 <= since < MIN_ROUND_SECONDS:
                    run.stats.note = (
                        f"skipped: the last round began {since:.0f} s ago (at most two per minute)"
                    )
                    return run.stats
                self.store.kv_set(KV_ROUND, iso(now))
                try:
                    await self._refresh_list(now, run)
                except HostBlocked as exc:
                    run.notes.append(_blocked(exc, "list refresh and polling round stopped"))
                else:
                    await self._poll_round(now, run)
                await self._cluster_pass(now, run)
                self._finish(run)
            finally:
                run.stats.requests = sent.requests
        return run.stats

    # -- the tracked list (rule A) ----------------------------------------------------------------------
    def _refresh_due(self, record: Mapping[str, Any], rules: ListRules, now: datetime) -> bool:
        """Rule A: rebuild at once when the list settings change, and every
        ``WHALE_LEADERBOARD_REFRESH_SECONDS`` after the last refresh. A first build cut short by its
        probe budget is continued at the next run (only a lowered first-build budget can cut it short:
        the default allows one probe per board row). A later refresh that ran out of its probes keeps
        its partial list until the next refresh, so that no refresh period sends more probes or board
        requests than rule A allows."""
        if record.get("fingerprint") != rules.fingerprint():
            return True
        if record.get("first_build") and not record.get("complete"):
            return True
        age = _age(record.get("built_at"), now)
        return age is None or age >= float(self.settings.whale_leaderboard_refresh_seconds)

    async def _refresh_list(self, now: datetime, run: _Run) -> None:
        """Rebuild the tracked list when due: one 1,000-row board request, then probes in rank order.
        A board that cannot be fetched, or that holds no readable row, keeps the previous list; rows
        that cannot be read are left out and counted in the build record (``board_unreadable``) and
        its note, not in ``RunStats``: a board row is no record of the funnel.
        Probe answers are stored as soon as the walk ends, also when a refusal ends it, so that no
        answered wallet is probed again within a day; so is every newest row a probe could not read
        (:meth:`_record_probe_rows`). A wallet of the last list whose activity cannot be decided
        stays on the list (:func:`select_tracked`), so that a change of the row format does not
        empty it; a failed probe does not overwrite the wallet's cached answer, and does not let it
        drop a wallet of the last list either (R3W-10). Once no answer is left for such a wallet, its
        own polls decide (:meth:`_polled_activity`, R4W-02). The build record says since when each
        tracked wallet's probes have failed for want of an answer (``probe_failing``), and how many
        wallets were kept or skipped for a newest row the parser cannot read (``unreadable_kept``,
        ``unreadable_skipped``, R4W-08). When no poll record holds a clock difference to start from (a
        fresh desk), the board's ``Date`` gives one (R7W-01). Raises :class:`HostBlocked`."""
        rules = ListRules.from_settings(self.settings)
        stored = self.store.kv_get(KV_BUILD)
        record: dict[str, Any] = stored if isinstance(stored, dict) else {}
        if not self._refresh_due(record, rules, now):
            return
        first = record.get("fingerprint") != rules.fingerprint() or (
            bool(record.get("first_build")) and not record.get("complete")
        )
        try:
            page = await pm.leaderboard_page(self.http, period=rules.period, limit=BOARD_LIMIT)
        except HostBlocked:
            raise
        except (HTTPError, pm.PolymarketError) as exc:
            self._board_failed(record, now, run, "leaderboard not fetched", _error_text(exc))
            return
        if page.answered_at is not None:
            # The board's Date is this run's first measure of the clocks, fresher than the last run's
            # records (a fresh desk has none, and this machine's clock may have jumped since): the first
            # poll then reads where the Data API is, and the start it records is not after that (R7W-01).
            run.ahead = int(self.ctx.now().timestamp()) - page.answered_at
        served = len(page.rows) + len(page.unreadable)
        if page.unreadable:
            reasons = sorted({item.reason for item in page.unreadable})
            self.log.warning(
                "leaderboard: %d of %d rows unreadable (%s)", len(page.unreadable), served, ", ".join(reasons)
            )
        if not page.rows:
            self._board_failed(
                record, now, run, "leaderboard not readable", f"{served} of {served} rows unreadable"
            )
            return
        board = page.rows
        budget = self.first_build_probes if first else self.refresh_probes
        answers = self._probes(now)
        standing = {row["address"]: _details(row).get("last_trade_at") for row in self.store.tracked_whales()}
        own = self._polled_activity(standing, now) if rules.active_days > 0 else {}
        asked: set[str] = set()
        failures: dict[str, Probe] = {}  # this refresh's failed answers; a stale answer stays cached
        unread: list[tuple[str, pm.Unreadable]] = []
        try:
            while True:
                selection = select_tracked(
                    board,
                    answers,
                    rules,
                    now,
                    can_probe=len(asked) < budget,
                    asked=asked,
                    standing=standing,
                    failed=failures,
                    own=own,
                )
                if selection.need_probe is None:
                    break
                address = selection.need_probe
                asked.add(address)
                answer, row = await self._probe(address, now)
                if row is not None:
                    unread.append((address, row))
                if answer.failed is not None:
                    failures[address] = answer
                    run.stats.errors += 1
                    self.log.warning("activity probe of %s not answered: %s", address, answer.failed)
                    continue
                answers[address] = answer
        finally:
            self._save_probes(answers)
            self._record_probe_rows(unread, now, run)
        self._store_list(selection, rules, now)
        complete = len(selection.tracked) >= rules.top_n or selection.skipped["not_probed"] == 0
        build = {
            "built_at": iso(now),
            "period": rules.period,
            "fingerprint": rules.fingerprint(),
            "board_rows": served,
            "board_unreadable": len(page.unreadable),
            "rows_scanned": selection.rows_scanned,
            "skipped": selection.skipped,
            "tracked": len(selection.tracked),
            "top_n": rules.top_n,
            "board_ran_out": selection.board_ran_out,
            "complete": complete,
            "first_build": first,
            "kept_undecided": selection.undecided_kept,
            "unreadable_kept": selection.unreadable_kept,
            "unreadable_skipped": selection.unreadable_skipped,
            "probes": {
                "asked": len(asked),
                "failed": len(failures),
                "budget": budget,
                "stale_answers": selection.stale_answers,
            },
        }
        if unread:  # answers whose newest row could not be read, by the parser's reason
            reasons: dict[str, int] = {}
            for _, row in unread:
                reasons[row.reason] = reasons.get(row.reason, 0) + 1
            build["probes"]["unreadable"] = dict(sorted(reasons.items()))
        if selection.decided_on_polls:
            build["decided_on_polls"] = selection.decided_on_polls
        # Since when each tracked wallet's probes have failed for want of an answer (R4W-02).
        before = record.get("probe_failing")
        since = before if isinstance(before, dict) else {}
        failing = {
            address: since[address] if isinstance(since.get(address), str) else iso(now)
            for address in selection.failing
        }
        # A tracked wallet this refresh did not ask (past its budget) has not answered since: it keeps
        # its date, or the alarm would never come for a wallet the budget leaves out once a day.
        listed = {wallet.address for wallet in selection.tracked}
        for address, when in since.items():
            if address in listed and address not in asked and isinstance(when, str):
                failing.setdefault(address, when)
        if failing:
            build["probe_failing"] = failing
        self.store.kv_set(KV_BUILD, build)
        run.notes.append("list rebuilt: " + build_summary(build))

    def _board_failed(self, record: dict[str, Any], now: datetime, run: _Run, what: str, why: str) -> None:
        """Rule A: the board could not be used; the previous list is kept and the failure reported."""
        run.stats.errors += 1
        run.notes.append(f"{what} ({why}): the previous list is kept")
        self.store.kv_set(KV_BUILD, {**record, "last_failure": {"at": iso(now), "error": f"{what}: {why}"}})
        self.log.warning("%s: %s", what, why)

    async def _probe(self, address: str, now: datetime) -> tuple[Probe, pm.Unreadable | None]:
        """The wallet's newest TRADE row (spec 3.4, :func:`~insiderdesk.sources.polymarket.newest_trade`),
        and that row when the parser cannot read it. An answer without a readable ``Date`` has its
        block time bounded by this machine's clock as a poll's is, an hour ahead (R4W-05). Never
        raises for an answer it cannot read; raises :class:`HostBlocked`."""
        clock = int(self.ctx.now().timestamp()) + MAX_LEAD_SECONDS
        answer = await pm.newest_trade(self.http, address, clock=clock)
        unreadable = answer.unreadable is not None
        probe = Probe(iso(now), last_trade_at=answer.traded_at, failed=answer.failed, unreadable=unreadable)
        return probe, answer.unreadable

    def _record_probe_rows(self, rows: Sequence[tuple[str, pm.Unreadable]], now: datetime, run: _Run) -> None:
        """Record the newest rows that probes could not read, each once, under the key a poll of the
        same wallet gives the same row: a row first seen by a probe is not counted again by a poll,
        nor the other way round. Live or history by the poll's rule (:meth:`_poll_wallet`): history
        when the probed wallet would be polled cold (never polled, or not within the window) or the
        row is older than the window. Nothing else is taken from such a row: no fill, no activity."""
        if not rows:
            return
        window = int(self.settings.whale_window_seconds)
        polls = self.store.kv_get(KV_POLLS)
        last = polls if isinstance(polls, dict) else {}
        data_now = self._data_now(int(now.timestamp()), run)
        self._count_unreadable(
            [
                (
                    row.key,
                    row.reason,
                    _cold(last.get(address), now, window)
                    or (row.timestamp is not None and data_now - row.timestamp > window),
                )
                for address, row in rows
            ],
            run,
        )

    def _polled_activity(self, standing: Mapping[str, str | None], now: datetime) -> dict[str, Probe]:
        """What the desk's own data shows of the activity of each wallet of the last list (address ->
        the last trade the list knew of it), for one whose probe fails for want of an answer once no
        answer is left (R4W-02): the newest of its fills stored, of the rows its polls read (``hwm``)
        and of that last known trade, as an answer asked at its last successful poll. Only for a
        wallet polled successfully within ``PROBE_KEEP_SECONDS``, as long as an answer is kept: polls
        that fail too say nothing of it. A wallet with no such trade at all is left out."""
        stored = self.store.kv_get(KV_POLLS)
        polls = stored if isinstance(stored, dict) else {}
        out: dict[str, Probe] = {}
        for address, known in standing.items():
            record = polls.get(address)
            at = record.get("at") if isinstance(record, dict) else None
            age = _age(at, now) if isinstance(at, str) else None
            if age is None or age > PROBE_KEEP_SECONDS:
                continue
            newest = [record["hwm"]] if _is_int(record.get("hwm")) else []
            traded = self.store.scalar(
                "SELECT MAX(traded_at) FROM whale_trades WHERE address = ?", (address.lower(),)
            )
            for text in (traded, known):
                moment = parse_iso(text) if isinstance(text, str) else None
                if moment is not None:
                    newest.append(int(moment.timestamp()))
            if newest:
                out[address] = Probe(at, last_trade_at=_utc(max(newest)))
        return out

    def _probes(self, now: datetime) -> dict[str, Probe]:
        stored = self.store.kv_get(KV_PROBES)
        answers: dict[str, Probe] = {}
        for address, value in (stored if isinstance(stored, dict) else {}).items():
            answer = Probe.from_kv(value)
            age = _age(answer.asked_at, now) if answer is not None else None
            if answer is not None and age is not None and age <= PROBE_KEEP_SECONDS:
                answers[address] = answer
        return answers

    def _save_probes(self, answers: Mapping[str, Probe]) -> None:
        self.store.kv_set(
            KV_PROBES,
            {address: answer.to_kv() for address, answer in answers.items() if answer.failed is None},
        )

    def _store_list(self, selection: Selection, rules: ListRules, now: datetime) -> None:
        """Replace the tracked list (``name`` always NULL) and start the extra window of every wallet
        that left it: it is polled for one more window (rule A, spec 6.8)."""
        previous = {row["address"] for row in self.store.tracked_whales()}
        self.store.replace_tracked_whales(
            [
                {
                    "address": wallet.address,
                    "rank": wallet.rank,
                    "name": None,
                    "pnl": float(wallet.pnl),
                    "volume": float(wallet.volume),
                    "details": {
                        "list_rank": wallet.list_rank,
                        "profit_ratio": float(wallet.profit_ratio),
                        "last_trade_at": wallet.last_trade_at,
                        "period": rules.period,
                    },
                }
                for wallet in selection.tracked
            ]
        )
        departed = self._departed(now)
        current = {wallet.address for wallet in selection.tracked}
        for address in previous - current:
            departed[address] = iso(now)
        for address in current:
            departed.pop(address, None)
        self.store.kv_set(KV_DEPARTED, departed)

    def _departed(self, now: datetime) -> dict[str, str]:
        """Wallets that left the list less than one window ago, with the time they left."""
        stored = self.store.kv_get(KV_DEPARTED)
        window = float(self.settings.whale_window_seconds)
        out: dict[str, str] = {}
        for address, left in (stored if isinstance(stored, dict) else {}).items():
            age = _age(left, now) if isinstance(left, str) else None
            if age is not None and age <= window:
                out[address] = left
        return out

    # -- polling (rule B) -----------------------------------------------------------------------------
    async def _poll_round(self, now: datetime, run: _Run) -> None:
        """One activity request per tracked wallet (all pages), and per wallet still inside its extra
        window after leaving the list. A failing wallet is counted and skipped, its last poll time
        unchanged; a refusal stops the round. The last successful poll of every wallet is one kv
        record, written even when the round stops early. A wallet polled no more keeps its entry
        until that is older than the window (a poll would then start cold without it): before, every
        wallet ever polled stayed in the record (S38)."""
        tracked = [row["address"] for row in self.store.tracked_whales()]
        wallets = tracked + [address for address in self._departed(now) if address not in set(tracked)]
        stored = self.store.kv_get(KV_POLLS)
        window, polled_now = float(self.settings.whale_window_seconds), set(wallets)
        polls: dict[str, Any] = {}
        for address, record in (stored if isinstance(stored, dict) else {}).items():
            at = record.get("at") if isinstance(record, dict) else None
            age = _age(at, now) if isinstance(at, str) else None
            if address in polled_now or (age is not None and age <= window):
                polls[address] = record
        unreadable: list[tuple[str, str, bool]] = []
        already = len(run.new_rows)
        polled = failed = waiting = late = 0
        last_failure = ""
        try:
            for address in wallets:
                try:
                    record, deferred, bad, gap = await self._poll_wallet(
                        address, polls.get(address), now, run
                    )
                except HostBlocked as exc:
                    run.notes.append(
                        _blocked(exc, f"polling round stopped after {polled} of {len(wallets)} wallets")
                    )
                    break
                except (HTTPError, pm.PolymarketError, ValueError, OverflowError) as exc:
                    # An answer that cannot be read fails its wallet, not the round (R3W-04).
                    failed += 1
                    run.stats.errors += 1
                    last_failure = _error_text(exc)
                    self.log.warning("poll of %s failed: %s", address, last_failure)
                    continue
                polled += 1
                polls[address] = record
                waiting += deferred
                late += gap
                unreadable.extend(bad)
        finally:
            self.store.kv_set(KV_POLLS, polls)
            self._count_unreadable(unreadable, run)
        if not wallets:
            text = "no wallet to poll: the tracked list is empty"
            unreadable = _probe_unreadable(self.store.kv_get(KV_BUILD))
            if unreadable:
                text += (
                    f", and the last list build left out {_plural(sum(unreadable.values()), 'candidate')} "
                    f"whose newest activity row this desk cannot read ({_listed(unreadable)})"
                )
            run.notes.append(text)
            return
        stored_now = run.new_rows[already:]
        history = sum(1 for row in stored_now if row["is_backfill"])
        text = f"polled {polled} of {_plural(len(wallets), 'wallet')}"
        if failed:
            text += f" ({failed} failed{': ' if failed == 1 else ', the last: '}{last_failure})"
        text += (
            f": {_plural(len(stored_now), 'new fill')} ({len(stored_now) - history} live, {history} history)"
        )
        if waiting:
            text += f", {waiting} waiting for their outcome index"
        if late:
            window = int(self.settings.whale_window_seconds)
            text += f", {late} polled cold: last polled more than the {window} s window ago"
        if run.served_early:
            text += (
                f", {_plural(run.served_early, 'row')} served older than the requested start (the start "
                f"filter was not honoured), {run.left_out} of them older than the window left out"
            )
        run.notes.append(text)

    async def _poll_wallet(
        self, address: str, last: Any, now: datetime, run: _Run
    ) -> tuple[dict[str, Any], int, list[tuple[str, str, bool]], bool]:
        """Poll one wallet and store its new fills -> ``(poll record, rows deferred, unreadable rows as
        (key, reason, history), cold after a gap)``.

        Block times are compared with the run's moment on the Data API's clock (:meth:`_data_now`),
        not with this machine's, which may run ahead of it (TIME-3). Cold (no successful poll, or the
        last one older than the window): start = now - window, and every row is history; the last
        element is True when the wallet had been polled before (the gap since then was longer than
        the window). Warm: start = 120 s before the last successful poll (rule B), on the Data API's
        clock when its answer said (``served_at``) and on this machine's if that is earlier; or
        earlier, 120 s before the newest fill read since the last cold poll (``hwm``, spec 6.2), but
        never further back than one window (now - window when no fill was read yet); or earlier
        still, to re-read a deferred row. Else no warm poll starts further back than one window and
        the overlap, whatever a header said (R3W-03). "Now" in these starts is :meth:`_reach`: a cold
        poll, and that floor, never start after the Data API's own clock less the window (and the
        overlap) for a lead of up to ``MAX_CONFIRMED_LEAD_SECONDS``, unless a ``Date`` was seen
        behind block time in this run or the last, so that a machine clock far ahead loses no fill
        (R4W-01) and no record (R7W-03). The Data API can serve a fill later than the overlap (its
        serving lag, NF-a33c-5): such a fill is newer than the newest fill read, so it is read while
        it is younger than the window. A new row is live unless it is older than the window when
        first seen, or a warm poll reads it and it is dated before the start of the last poll
        (``start`` in the record): polls overlap, so it was asked for before and not served, or a
        cold poll would have stored it as history. That keeps the rows dated just before a ``Date``
        far behind block time, which confirm it while the wallets are quiet, from being live when
        polls then read back to it (R7W-01). The record also keeps how far this machine's clock ran
        ahead of the Data API's (``ahead``), and the lead at which the rows confirmed the Data API's
        ``Date`` (``confirmed``, when that is more than :meth:`_lead_limit`), from which the next run
        starts.

        A row whose outcome index stays unknown after the token lookup is not stored: it is deferred
        while it is younger than the window, and counted as unreadable after that. A deferred row
        keeps the standing it had when first seen until it is stored or given up: the poll record
        keeps the keys of the rows a cold poll deferred (``cold_rows``: history) and of those a warm
        poll deferred young (``live_rows``: live, ACC-5). An unreadable row is history by the same
        rule as a stored one, as far as its served timestamp can be read. A row older than the
        requested start (the Data API did not honour it, ACC-8) is read like any other when it is
        inside the window, so a fill already stored keeps its key and is neither stored nor counted
        again; an older one is left out. Raises the request errors of
        :func:`~insiderdesk.sources.polymarket.wallet_fills`.
        """
        window = int(self.settings.whale_window_seconds)
        now_ts = int(now.timestamp())
        at = parse_iso(last.get("at")) if isinstance(last, dict) else None
        cold = _cold(last, now, window)
        held: set[str] = set()
        young: set[str] = set()
        asked_from: int | None = None  # the start of the last poll: an older row was never asked for
        reach = self._reach(now_ts, run) - window
        if at is None or cold:
            start = reach
        else:
            anchor = int(at.timestamp())
            if _is_int(last.get("served_at")):
                anchor = min(anchor, last["served_at"])
            # Rule B's start, or earlier: 120 s before the newest fill read, for a fill served late, but
            # no further back than one window for that.
            behind = last["hwm"] - POLL_OVERLAP_SECONDS if _is_int(last.get("hwm")) else reach
            start = min(anchor - POLL_OVERLAP_SECONDS, max(behind, reach))
            # Never further back than the window and the overlap, whatever a header said (R3W-03).
            start = max(start, reach - POLL_OVERLAP_SECONDS)
            if _is_int(last.get("resume_from")):
                start = min(start, last["resume_from"])
            held, young = _keys(last.get("cold_rows")), _keys(last.get("live_rows"))
            asked_from = last["start"] if _is_int(last.get("start")) else None
        result = await pm.wallet_fills(self.http, address, start=max(start, 0), limit=POLL_PAGE_LIMIT)
        machine_now = int(self.ctx.now().timestamp())
        date_behind = _date_behind(result, machine_now)
        if date_behind is not None:
            run.date_behind = max(run.date_behind or 0, date_behind)
        if result.answered_at is not None:
            run.ahead = machine_now - result.answered_at
            if run.date_behind is not None:
                run.confirmed = None
            elif _date_confirmed(result, window) and run.ahead <= self._confirm_limit():
                run.confirmed = run.ahead
            elif run.confirmed is not None and abs(run.ahead - run.confirmed) > CLOCK_SKEW_SECONDS:
                run.confirmed = None  # the lead has moved since its Date was confirmed
        data_now = self._data_now(now_ts, run)
        floor = min(result.start, data_now - window)
        fills = [fill for fill in result.fills if fill.timestamp >= floor]
        # An unreadable row is left out only when its block time is older than the floor: one whose
        # served timestamp is no block time (the source leaves 0 or -5 out) stays on record (R3W-05).
        bad = [
            row
            for row in result.unreadable
            if row.timestamp is None or row.timestamp <= 0 or row.timestamp >= floor
        ]
        run.served_early += result.before_start
        run.left_out += len(result.fills) - len(fills) + len(result.unreadable) - len(bad)

        def history(timestamp: int | None, ext_id: str = "") -> bool:
            """Cold, deferred by a cold poll, or older than the window when first seen (a row a warm
            poll deferred was young then), or dated before the last poll's start (R7W-01)."""
            if cold or ext_id in held:
                return True
            if ext_id in young or timestamp is None:
                return False
            return data_now - timestamp > window or (asked_from is not None and timestamp < asked_from)

        unreadable = [(row.key, row.reason, history(row.timestamp)) for row in bad]
        # Without a readable Date the source bounds no block time (S13); this machine's clock does,
        # with an hour's margin for a clock that runs behind (R3W-03).
        newest = machine_now + MAX_LEAD_SECONDS + pm.FUTURE_SLACK_SECONDS
        own: list[pm.Fill] = []
        for fill in fills:
            if result.answered_at is None and fill.timestamp > newest:
                unreadable.append(
                    (f"unreadable:{fill.ext_id}", "bad_timestamp", history(fill.timestamp, fill.ext_id))
                )
            elif fill.wallet == address:
                own.append(fill)
            else:
                unreadable.append(
                    (f"unreadable:{fill.ext_id}", "other_wallet", history(fill.timestamp, fill.ext_id))
                )
        unknown = {fill.token_id for fill in own if fill.outcome_index is None and not fill.combo}
        if unknown:
            try:
                infos = await pm.tokens(self.http, unknown, store=self.store)
            except HostBlocked:
                raise
            except (HTTPError, pm.PolymarketError) as exc:
                run.stats.errors += 1
                self.log.warning("token lookup for %s failed: %s", address, _error_text(exc))
                infos = {}
            own = pm.with_outcomes(own, infos)
        ready: list[pm.Fill] = []
        deferred: list[pm.Fill] = []
        for fill in own:
            if fill.combo or fill.outcome_index is not None:
                ready.append(fill)
            elif fill.outcome_source == "conflict":
                unreadable.append(
                    (f"unreadable:{fill.ext_id}", "outcome_conflict", history(fill.timestamp, fill.ext_id))
                )
            elif fill.timestamp >= data_now - window:
                deferred.append(fill)
            else:  # given up: judged like a stored row first seen now (R3W-08)
                unreadable.append(
                    (f"unreadable:{fill.ext_id}", "outcome_unknown", history(fill.timestamp, fill.ext_id))
                )
        new_ids = self.store.save_whale_trades(
            [self._trade_row(fill, history=history(fill.timestamp, fill.ext_id)) for fill in ready]
        )
        stored = self._rows(new_ids)
        run.new_rows.extend(stored)
        run.live_ids.update(int(row["id"]) for row in stored if not row["is_backfill"])
        resume_from = min(fill.timestamp for fill in deferred) if deferred else None
        record: dict[str, Any] = {"at": iso(now), "start": result.start, "resume_from": resume_from}
        if result.served_at is not None:
            record["served_at"] = result.served_at
        if result.answered_at is not None:
            record["ahead"] = run.ahead
        if run.confirmed is not None and run.confirmed > self._lead_limit():
            record["confirmed"] = run.confirmed  # the next run follows that lead from its first poll
        if date_behind is not None:
            record["date_behind"] = date_behind
        # The newest block time of a fill read since the last cold poll; a row dated after the answer
        # was made (on the Data API's clock) does not count.
        made = result.served_at if result.served_at is not None else data_now
        seen = [fill.timestamp for fill in fills if fill.timestamp <= made]
        if not cold and _is_int(last.get("hwm")):
            seen.append(last["hwm"])
        if seen:
            record["hwm"] = max(seen)
        waiting = {fill.ext_id for fill in deferred}
        still_cold = {fill.ext_id for fill in deferred if history(fill.timestamp, fill.ext_id)}
        if still_cold:
            record["cold_rows"] = sorted(still_cold)
        if waiting - still_cold:
            record["live_rows"] = sorted(waiting - still_cold)
        if result.before_start:
            record["before_start"] = result.before_start
        return record, len(deferred), unreadable, cold and at is not None

    def _data_now(self, now_ts: int, run: _Run) -> int:
        """The run's moment on the Data API's clock, which is block time: this machine's clock set
        back by how far it was found to run ahead (TIME-3). Never set forward: a clock that runs
        behind loses no row (polls start earlier than they need to, and rows stay live and clusters
        open that much longer), and the doctor reports it. Never set back by more than
        ``MAX_LEAD_SECONDS``, nor so far that a fill older than ``ALERT_MAX_AGE_HOURS`` could be live,
        unless the rows served confirm the ``Date`` (:meth:`_lead_cap`); and not at all once the rows
        of an answer in this run showed its ``Date`` to be behind block time (``date_behind``): a
        ``Date`` header alone cannot make old rows live (R3W-03). This decides which rows are live;
        where polls read is :meth:`_reach`."""
        if run.date_behind is not None:
            return now_ts
        return now_ts - min(max(run.ahead or 0, 0), self._lead_cap(run.confirmed))

    def _lead_limit(self) -> int:
        """The most seconds :meth:`_data_now` sets this machine's clock back while no row confirms
        the Data API's ``Date``: ``MAX_LEAD_SECONDS``, and less with ``ALERT_MAX_AGE_HOURS`` set, as a
        row is live while it is younger than the window on the clock set back: no fill older than
        ``ALERT_MAX_AGE_HOURS`` can then be live."""
        limit = MAX_LEAD_SECONDS
        alert_age = float(self.settings.alert_max_age_hours) * 3600
        if alert_age > 0:
            limit = min(limit, max(int(alert_age - float(self.settings.whale_window_seconds)), 0))
        return limit

    def _confirm_limit(self) -> int:
        """The most seconds a ``Date`` that rows confirm can set this machine's clock back (R4W-01):
        ``MAX_CONFIRMED_LEAD_SECONDS``, and with ``ALERT_MAX_AGE_HOURS`` set no more than that age and
        one window. Rows dated just before a ``Date`` far behind block time, with none after it (quiet
        wallets), look the same as rows of a correct ``Date`` on a machine whose clock runs ahead: a
        lead beyond this is not followed for live rows, whatever the rows say (R3W-03). Polls still
        read where that ``Date`` says, up to ``MAX_CONFIRMED_LEAD_SECONDS`` (:meth:`_reach`), and store
        what they read as history (R7W-03)."""
        limit = MAX_CONFIRMED_LEAD_SECONDS
        alert_age = float(self.settings.alert_max_age_hours) * 3600
        if alert_age > 0:
            limit = min(limit, int(alert_age + float(self.settings.whale_window_seconds)))
        return max(limit, self._lead_limit())

    def _lead_cap(self, confirmed: int | None) -> int:
        """How far :meth:`_data_now` may set this machine's clock back: :meth:`_lead_limit`, or the lead
        at which the rows confirmed the ``Date`` (with ``CLOCK_SKEW_SECONDS`` for jitter), up to
        :meth:`_confirm_limit`."""
        limit = self._lead_limit()
        if confirmed is None:
            return limit
        return max(limit, min(confirmed + CLOCK_SKEW_SECONDS, self._confirm_limit()))

    def _reach(self, now_ts: int, run: _Run) -> int:
        """The moment from which a poll reads one window back: :meth:`_data_now`, but never later than
        the Data API's own clock by the last answer (this machine's clock less ``ahead``), for a lead
        of up to ``MAX_CONFIRMED_LEAD_SECONDS``. Not while a ``Date`` was seen behind block time in
        this run or the last (``behind_before``): that would read hours of rows back each round
        (R7W-01); a lead that rows confirm meanwhile is followed all the same, by :meth:`_data_now`.
        Without it, a lead the cap does not follow, more than the cap, the window and the overlap,
        started every poll after the Data API's now: no fill was read and none could confirm the
        ``Date`` (R4W-01). Where polls read and which rows are live are apart: a row dated before the
        last poll's start is history, and a lead beyond :meth:`_confirm_limit` is read but not
        followed for live rows (:meth:`_poll_wallet`)."""
        data_now = self._data_now(now_ts, run)
        lead = run.ahead
        if (
            lead is None
            or lead <= 0
            or run.date_behind is not None
            or run.behind_before
            or lead > MAX_CONFIRMED_LEAD_SECONDS
        ):
            return data_now
        return min(data_now, now_ts - lead)

    @staticmethod
    def _trade_row(fill: pm.Fill, *, history: bool) -> dict[str, Any]:
        """A fill as a ``whale_trades`` row with its first disposition (rule C). ``details`` keeps the
        exact served texts that the on-chain check and the netting need."""
        if fill.combo:
            disposition, reason = KILLED, "pm_excluded_market"
        elif fill.side == "SELL":
            disposition, reason = KILLED, "pm_not_buy"
        else:
            disposition, reason = KILLED, "pm_no_cluster"
        return {
            "ext_id": fill.ext_id,
            "address": fill.wallet,
            "condition_id": fill.condition_id,
            "token_id": fill.token_id,
            "outcome": fill.outcome,
            "outcome_index": fill.outcome_index,
            "side": fill.side,
            "size": float(fill.shares),
            "price": float(fill.price),
            "usd": float(fill.usd),
            "traded_at": fill.traded_at,
            "tx_hash": fill.tx_hash,
            "market_slug": fill.market_slug,
            "event_slug": fill.event_slug,
            "title": fill.title,
            "disposition": disposition,
            "kill_reason": reason,
            "is_backfill": history,
            "details": {
                "ts": fill.timestamp,
                "shares": fill.shares_text,
                "price": fill.price_text,
                "usd": str(fill.usd),
                "system": fill.system,
                "combo": fill.combo,
                "outcome_source": fill.outcome_source,
            },
        }

    def _rows(self, ids: Iterable[int]) -> list[dict[str, Any]]:
        wanted = sorted(set(ids))
        rows: list[dict[str, Any]] = []
        for first in range(0, len(wanted), 500):
            chunk = wanted[first : first + 500]
            marks = ",".join("?" * len(chunk))
            rows.extend(
                self.store.query(f"SELECT * FROM whale_trades WHERE id IN ({marks}) ORDER BY id", chunk)
            )
        return rows

    def _count_unreadable(self, unreadable: Sequence[tuple[str, str, bool]], run: _Run) -> None:
        """Record each unreadable row once, by its stable key (``unreadable_rows``). A live one is a
        record of the run that first saw it, scanned and unparsed (``RunStats``), as it is in the
        funnel; a history one stays out of both and is only named in the note. ``describe()`` and the
        doctor total them by reason, live and history apart."""
        live = [row for row in unreadable if not row[2]]
        history = [row for row in unreadable if row[2]]
        if live:
            fresh = self.store.save_unreadable_rows(SRC_POLYMARKET, UNREADABLE_REASON, live)
            run.stats.unparsed += sum(fresh.values())
        if history:
            fresh = self.store.save_unreadable_rows(SRC_POLYMARKET, UNREADABLE_REASON, history)
            run.history_unreadable += sum(fresh.values())

    # -- clusters (rules C to G) ------------------------------------------------------------------------
    async def _cluster_pass(self, now: datetime, run: _Run) -> None:
        """Recompute every open cluster (it absorbs new fills inside its window), then look for new
        clusters among the not-yet-clustered fills of the conditions that got new buys since the last
        completed pass. A cluster's kv record is written before any of its rows is marked, so that a
        restart finds every cluster a row names and never builds one twice. What to search is read
        from the stored rows (every row above the kv mark of the last completed pass), and the mark
        moves only when a pass completes: a run cut short anywhere, a crash right after rows were
        committed included, never leaves new buys unsearched."""
        stored = self.store.kv_get(KV_CLUSTERS)
        clusters: dict[str, dict[str, Any]] = dict(stored) if isinstance(stored, dict) else {}
        try:
            for key in [key for key, record in clusters.items() if not record.get("closed")]:
                await self._update_cluster(key, clusters[key], now, run)
            found, searched = self._discover()
            for cluster in found:
                if cluster.key in clusters:
                    continue  # recorded by a pass that was cut short: updated above while open
                completing = cluster.completing or cluster.fills[-1]
                clusters[cluster.key] = {
                    "condition_id": cluster.condition_id,
                    "outcome_index": cluster.outcome_index,
                    "anchor_ts": cluster.anchor.ts,
                    "window": cluster.rules.window,
                    "min_wallets": cluster.rules.min_wallets,
                    "min_usd": str(cluster.rules.min_usd),
                    "closes_ts": cluster.closes_at,
                    "published_ts": completing.ts,
                    "is_backfill": completing.is_backfill,
                    "state": "unchecked",
                    "found_at": iso(now),
                    "closed": False,
                }
                self.store.kv_set(KV_CLUSTERS, clusters)
                await self._update_cluster(cluster.key, clusters[cluster.key], now, run, new=True)
            self.store.kv_set(KV_SEARCHED, searched)
        finally:
            for key in [key for key, record in clusters.items() if record.get("closed")]:
                age = _age(clusters[key].get("closed_at"), now)
                if age is None or age > CLOSED_KEEP_SECONDS:
                    del clusters[key]
            self.store.kv_set(KV_CLUSTERS, clusters)

    def _discover(self) -> tuple[list[Cluster], int]:
        """New clusters (rule D) around the buys stored since the last completed pass: the rows whose
        id is above the kv mark (ids only grow: ``AUTOINCREMENT``, and no row is ever deleted). On each
        condition with such a buy, the windows that can hold one are searched over the condition's
        not-yet-clustered fills. Returns the clusters and the highest id read, which the caller stores
        as the new mark once the pass completes. Without a mark every stored row is searched once:
        rows already in a cluster are skipped, and a search finds the same clusters each time."""
        rules = ClusterRules.from_settings(self.settings)
        mark = self.store.kv_get(KV_SEARCHED)
        mark = mark if isinstance(mark, int) and not isinstance(mark, bool) else 0
        top = int(self.store.scalar("SELECT COALESCE(MAX(id), 0) FROM whale_trades") or 0)
        first: dict[str, int] = {}
        new_buys = self.store.query(
            "SELECT * FROM whale_trades WHERE id > ? AND id <= ? AND side = 'BUY' ORDER BY id", (mark, top)
        )
        for row in new_buys:
            record = self._record(row)
            if record is None or record.combo or record.outcome_index is None:
                continue
            first[record.condition_id] = min(record.ts, first.get(record.condition_id, record.ts))
        found: list[Cluster] = []
        for condition_id, earliest in sorted(first.items()):
            since = earliest - rules.window
            rows = self.store.whale_trades(condition_id=condition_id, since=_utc(since), limit=TRADES_LIMIT)
            records = [record for record in (self._record(row) for row in rows) if record is not None]
            found.extend(find_clusters(records, rules, since=since))
        return found, top

    @staticmethod
    def _record(row: Mapping[str, Any]) -> FillRecord | None:
        """A stored row as a :class:`FillRecord`: exact served amounts, replaced by the on-chain
        amounts once the fill was matched on chain. ``None`` for a row that cannot be read."""
        details = row.get("details") if isinstance(row.get("details"), dict) else {}
        stamp = details.get("ts")
        if not isinstance(stamp, int) or isinstance(stamp, bool):
            moment = parse_iso(row.get("traded_at"))
            if moment is None:
                return None
            stamp = int(moment.timestamp())
        onchain = details.get("onchain") if isinstance(details.get("onchain"), dict) else {}
        try:
            if onchain.get("verdict") is True and onchain.get("shares") and onchain.get("usd"):
                shares, usd = Decimal(onchain["shares"]), Decimal(onchain["usd"])
            else:
                shares = Decimal(str(details.get("shares") or row.get("size")))
                usd = Decimal(str(details.get("usd") or row.get("usd")))
        except (InvalidOperation, TypeError):
            return None
        cluster = details.get("cluster")
        return FillRecord(
            id=int(row["id"]),
            address=str(row["address"]),
            condition_id=str(row["condition_id"]),
            outcome_index=row.get("outcome_index"),
            side=str(row["side"]),
            ts=stamp,
            shares=shares,
            usd=usd,
            is_backfill=bool(row.get("is_backfill")),
            cluster=cluster if isinstance(cluster, str) else None,
            combo=bool(details.get("combo")),
        )

    async def _update_cluster(
        self, key: str, record: dict[str, Any], now: datetime, run: _Run, *, new: bool = False
    ) -> None:
        """Recompute one cluster from every row in its window and act on it: market check once (rule
        E), then dispositions, on-chain check and signal (rules C, F, G). A cluster is recomputed when
        it is found (``new``, even when its rows were first seen after its close) and on every run
        while it is open: now at most anchor + window + 120 s (rule D). The first run after that only
        closes it, telling the rows of a cluster that closed unchecked why it gave no signal: a closed
        cluster is never recomputed, checked or refreshed again."""
        rules = ClusterRules(
            window=int(record["window"]),
            min_wallets=int(record["min_wallets"]),
            min_usd=Decimal(record["min_usd"]),
        )
        condition_id, index, anchor = (
            record["condition_id"],
            int(record["outcome_index"]),
            int(record["anchor_ts"]),
        )
        closing = self._data_now(int(now.timestamp()), run) > int(record["closes_ts"])
        rows = {
            int(row["id"]): row
            for row in self.store.whale_trades(
                condition_id=condition_id,
                since=_utc(anchor),
                until=_utc(anchor + rules.window),
                limit=TRADES_LIMIT,
            )
        }
        if closing and not new:
            if record["state"] == "unchecked":
                members = [row for row in rows.values() if _details(row).get("cluster") == key]
                self._closed_unchecked(key, record, members)
            record["closed"], record["closed_at"] = True, iso(now)
            return
        records = [item for item in (self._record(row) for row in rows.values()) if item is not None]
        cluster = evaluate_cluster(
            records,
            condition_id=condition_id,
            outcome_index=index,
            anchor_ts=anchor,
            rules=rules,
            member_of=key,
        )
        if cluster is not None:
            for fill in cluster.fills:
                self._note(rows[fill.id], cluster=key)
            if record["state"] == "unchecked":
                await self._check_market(record, now, run)
            if record["state"] == "rejected":
                rejection = record["rejection"]
                self._dispose([fill.id for fill in cluster.fills], KILLED, rejection["code"], rows, run)
                for fill in cluster.fills:
                    self._note(rows[fill.id], cluster_note=f"cluster {key} rejected: {rejection['why']}")
            elif record["state"] == "checked":
                await self._emit(key, record, cluster, rows, now, run)
            elif closing:
                self._closed_unchecked(key, record, [rows[fill.id] for fill in cluster.fills])
        if closing:
            record["closed"], record["closed_at"] = True, iso(now)

    def _closed_unchecked(
        self, key: str, record: Mapping[str, Any], members: Iterable[dict[str, Any]]
    ) -> None:
        """Rule E: a cluster that closes before its market could be checked gives no signal; its rows
        keep ``pm_no_cluster`` and say why in ``details``."""
        why = record.get("market_error") or "unknown"
        note = f"cluster {key} closed unchecked: the market metadata could not be fetched ({why})"
        for row in members:
            self._note(row, cluster_note=note)

    async def _check_market(self, record: dict[str, Any], now: datetime, run: _Run) -> None:
        """Rule E, once per cluster: fetch the market and accept or reject the cluster. Metadata that
        cannot be fetched (a refusal of the host included: nothing is sent while it cools down)
        decides nothing: an error is counted and the check is retried at the next run."""
        try:
            market = await pm.market(self.http, record["condition_id"])
            why = "Gamma does not know this condition id"
        except HostBlocked as exc:
            market, why = None, f"refused or cooling down ({exc.retry_in:.0f} s)"
            run.notes.append(_blocked(exc, "a market check is postponed"))
        except (HTTPError, pm.PolymarketError) as exc:
            market, why = None, _error_text(exc)
        if market is None:
            run.stats.errors += 1
            record["market_error"] = why
            record["market_errors"] = int(record.get("market_errors") or 0) + 1
            self.log.warning("market %s not checked: %s", record["condition_id"], why)
            return
        record["market"] = {
            "question": market.question,
            "market_slug": market.market_slug,
            "event_slug": market.event_slug,
            "end_date": market.end_date,
            "liquidity": _float(market.liquidity),
            "volume": _float(market.volume),
            "closed": market.closed,
            "accepting_orders": market.accepting_orders,
            "neg_risk": market.neg_risk,
            "version": market.version,
            "recurring_seconds": market.recurring_seconds,
            "series_recurrence": market.recurrence,
            "resolution_status": market.resolution_status,
            "checked_at": iso(now),
        }
        rejection = market_rejection(market, int(record["published_ts"]), int(record["window"]))
        if rejection is None:
            record["state"] = "checked"
        else:
            record["state"] = "rejected"
            record["rejection"] = {"code": rejection[0], "why": rejection[1]}

    def _note(self, row: dict[str, Any], **changes: Any) -> None:
        """Merge ``changes`` into a row's ``details`` (written only when something changes)."""
        details = dict(row["details"]) if isinstance(row.get("details"), dict) else {}
        if all(details.get(name) == value for name, value in changes.items()):
            return
        details.update(changes)
        row["details"] = details
        self.store.set_whale_trade_details(int(row["id"]), details)

    def _dispose(
        self,
        ids: Iterable[int],
        disposition: str,
        reason: str | None,
        rows: dict[int, dict[str, Any]],
        run: _Run,
    ) -> None:
        """Set one disposition on rows that do not have it yet. A live row of an earlier run keeps
        what it had before, so that the note can name the change (it was counted by its own run)."""
        changed = [
            i for i in ids if (rows[i]["disposition"], rows[i]["kill_reason"]) != (disposition, reason)
        ]
        if not changed:
            return
        for i in changed:
            if not rows[i]["is_backfill"] and i not in run.live_ids:
                run.before.setdefault(i, (rows[i]["disposition"], rows[i]["kill_reason"]))
            rows[i]["disposition"], rows[i]["kill_reason"] = disposition, reason
        self.store.set_whale_trade_disposition(changed, disposition, reason)

    async def _emit(
        self,
        key: str,
        record: dict[str, Any],
        cluster: Cluster,
        rows: dict[int, dict[str, Any]],
        now: datetime,
        run: _Run,
    ) -> None:
        """Rules F and G for a cluster whose market passed: check the counting wallets' fills on chain,
        recompute with the on-chain amounts of matched fills, set the dispositions and emit or refresh
        the signal. A contradiction emits nothing and records the cluster's rows and every
        contradicted netting row as ``error`` (docs/ARCHITECTURE.md); a signal emitted earlier is
        never refreshed with the contradicted numbers, it only records the contradiction
        (:meth:`_mark_contradicted`). The cluster is checked again at the next run while open."""
        verdict, reason, checked = await self._confirm(cluster, rows)
        records = [item for item in (self._record(row) for row in rows.values()) if item is not None]
        cluster = (
            evaluate_cluster(
                records,
                condition_id=cluster.condition_id,
                outcome_index=cluster.outcome_index,
                anchor_ts=cluster.anchor.ts,
                rules=cluster.rules,
                member_of=key,
            )
            or cluster
        )
        record["onchain_verified"] = verdict
        members = [fill.id for fill in cluster.fills]
        member_ids = set(members)
        netting = [i for i in checked if i not in member_ids]
        if verdict is False:
            wrong = [i for i in netting if _onchain(rows[i]).get("verdict") is False]
            if run.live_ids.isdisjoint(members + wrong):
                run.stats.errors += 1  # only earlier records are contradicted: no fill of this run counts it
            self._dispose(members + wrong, ERROR, None, rows, run)
            for i in members + wrong:
                self._note(rows[i], cluster_note=f"cluster {key} not emitted: {reason}")
            self.log.warning("cluster %s not emitted: %s", key, reason)
            self._mark_contradicted(key, reason, run)
            return
        self._dispose(cluster.kept_ids, KEPT, None, rows, run)
        self._dispose(cluster.dust_ids, KILLED, "pm_dust", rows, run)
        for i in members:
            self._note(rows[i], cluster_note=None)
        for i in netting:  # a netting row recorded as error by an earlier check, no longer contradicted
            row = rows[i]
            if row["disposition"] == ERROR and not _details(row).get("cluster"):
                first = "pm_not_buy" if row["side"] == "SELL" else "pm_no_cluster"
                self._dispose([i], KILLED, first, rows, run)
                self._note(row, cluster_note=None)
        price = await self._price_now(rows[cluster.anchor.id].get("token_id"), now, run)
        signal_id, created = self.store.upsert_signal(
            self._signal(key, record, cluster, rows, verdict, reason, price)
        )
        record["signal_id"] = signal_id
        if created:
            run.stats.signals += 1
        else:
            run.refreshed += 1

    def _mark_contradicted(self, key: str, reason: str, run: _Run) -> None:
        """Rule F for a cluster that was signalled while unconfirmed and that the chain now
        contradicts. A signal cannot be withdrawn and the contradicted cluster must not be published,
        so the stored signal keeps every fact it was last emitted with (wallets, dollars, price) and
        only records the contradiction: ``onchain_verified`` false and ``onchain_reason``. The write
        goes through ``store.upsert_signal``, which flags the signal for re-scoring; nothing is written
        when it already records this reason. CONVERGENCE then re-scores it with the rubric's
        ``contradicted_on_chain`` veto; a brief already sent keeps its alert (docs/ARCHITECTURE.md)."""
        stored = self.store.find_signal(KIND_WHALE_CLUSTER, key)
        if stored is None:
            return
        details = dict(stored["details"]) if isinstance(stored.get("details"), dict) else {}
        if details.get("onchain_verified") is False and details.get("onchain_reason") == reason:
            return
        details.update(onchain_verified=False, onchain_reason=reason)
        filing_ids = stored.get("filing_ids")
        self.store.upsert_signal(
            Signal(
                kind=KIND_WHALE_CLUSTER,
                key=key,
                bot=stored["bot"],
                subject=stored["subject"],
                subject_name=stored["subject_name"],
                actor=stored["actor"],
                direction=stored["direction"],
                official_url=stored["official_url"],
                actor_role=stored.get("actor_role"),
                amount_usd=stored.get("amount_usd"),
                amount_min=stored.get("amount_min"),
                amount_max=stored.get("amount_max"),
                quantity=stored.get("quantity"),
                entry_price=stored.get("entry_price"),
                event_time=stored.get("event_time"),
                published_at=stored.get("published_at"),
                is_backfill=bool(stored.get("is_backfill")),
                filing_ids=list(filing_ids) if isinstance(filing_ids, list) else [],
                details=details,
            )
        )
        run.contradicted += 1

    async def _confirm(
        self, cluster: Cluster, rows: dict[int, dict[str, Any]]
    ) -> tuple[bool | None, str, list[int]]:
        """Rule F: check every fill behind the counting wallets' numbers (their buys in the cluster,
        their sells and their buys of the other outcome in the window) against the chain ->
        ``(verdict, reason, ids of the rows checked)``. A transaction whose fills all matched is not
        asked again; when one of its fills is pending, all of its rows here are sent together, in feed
        order, because each on-chain log serves one fill only. Each true or false verdict is kept in
        the row's ``details``."""
        counting = {wallet.address for wallet in cluster.counting}
        other = other_outcome(cluster.outcome_index)
        ids = {fill.id for wallet in cluster.counting for fill in wallet.fills}
        for row_id, row in rows.items():
            netting = (row["side"] == "SELL" and row["outcome_index"] == cluster.outcome_index) or (
                row["side"] == "BUY" and other is not None and row["outcome_index"] == other
            )
            if netting and row["address"] in counting:
                ids.add(row_id)
        wanted = sorted((rows[i] for i in ids), key=lambda row: (row["traded_at"], row["id"]))
        checked = [int(row["id"]) for row in wanted]
        if not wanted:
            return None, "no fill to check", checked
        reason = ""
        open_txs = {row.get("tx_hash") for row in wanted if _onchain(row).get("verdict") is not True}
        pending = [row for row in wanted if row.get("tx_hash") in open_txs]
        if pending:
            expected = [
                polygon.ExpectedFill(
                    ext_id=row["ext_id"],
                    tx_hash=row.get("tx_hash") or "",
                    wallet=row["address"],
                    token_id=row.get("token_id") or "",
                    side=row["side"],
                    shares=str(_details(row).get("shares") or row.get("size")),
                    price=str(_details(row).get("price") or row.get("price")),
                )
                for row in pending
            ]
            confirmation = await polygon.confirm_fills(self.http, self.settings, expected)
            reason = confirmation.reason
            for row, check in zip(pending, confirmation.fills, strict=True):
                if check.verdict is not None:
                    self._note(
                        row,
                        onchain={
                            "verdict": check.verdict,
                            "reason": check.reason,
                            "taker": check.is_taker_order,
                            "shares": check.shares,
                            "usd": check.usd,
                            "fee": check.fee,
                            "price": check.price,
                            "log_index": check.log_index,
                            "block": check.block_number,
                            "exchange": check.exchange,
                        },
                    )
        contradicted = [row for row in wanted if _onchain(row).get("verdict") is False]
        if contradicted:
            first = _onchain(contradicted[0]).get("reason")
            text = f"the chain contradicts {len(contradicted)} of {len(wanted)} fill(s); first: {first}"
            return False, text, checked
        if all(_onchain(row).get("verdict") is True for row in wanted):
            return True, f"all {len(wanted)} fill(s) found on chain", checked
        return None, reason or "not every fill could be checked", checked

    async def _price_now(self, token_id: Any, now: datetime, run: _Run) -> dict[str, Any]:
        """The outcome's best bid and ask now (CLOB book, spec 9); ``None`` values when the book
        cannot be read, a refusal of the host included (nothing is sent while it cools down)."""
        empty: dict[str, Any] = {"best_bid": None, "best_ask": None, "mid": None, "at": None}
        if not isinstance(token_id, str) or not token_id:
            return empty
        try:
            bid, ask = await pm.top_of_book(self.http, token_id)
        except HostBlocked as exc:
            run.notes.append(_blocked(exc, "the price is shown as unknown"))
            return empty
        except (HTTPError, pm.PolymarketError, ValueError) as exc:
            self.log.info("book of token %s not read: %s", token_id, _error_text(exc))
            return empty
        mid = (bid + ask) / 2 if bid is not None and ask is not None else None
        return {"best_bid": _float(bid), "best_ask": _float(ask), "mid": _float(mid), "at": iso(now)}

    def _signal(
        self,
        key: str,
        record: Mapping[str, Any],
        cluster: Cluster,
        rows: dict[int, dict[str, Any]],
        verdict: bool | None,
        reason: str,
        price: dict[str, Any],
    ) -> Signal:
        """The ``whale_cluster`` signal (rule G, docs/ARCHITECTURE.md): every value is copied from a
        stored row, the market record or the build record, or computed from them.

        ``tracked_count`` (the T of the actor) is the tracked list now plus the counting wallets that
        have left it since they traded (a wallet is polled for one more window after it leaves the
        list, so that a cluster in progress is not cut, spec 6.8): N never exceeds T. Such a wallet
        is marked ``tracked`` false in ``wallets`` (judgement)."""
        market = record.get("market") or {}
        anchor = rows[cluster.anchor.id]
        on_list = {row["address"] for row in self.store.tracked_whales()}
        tracked = len(on_list | {wallet.address for wallet in cluster.counting})
        build = self.store.kv_get(KV_BUILD)
        board = build.get("fingerprint") if isinstance(build, dict) else None
        if not isinstance(board, dict):
            board = ListRules.from_settings(self.settings).fingerprint()
        slug = market.get("market_slug") or anchor.get("market_slug") or ""
        event_slug = market.get("event_slug") or anchor.get("event_slug") or ""
        try:
            link: str | None = pm.market_url(event_slug, slug)
        except ValueError:
            link = None
        try:
            official = pm.tx_url(anchor.get("tx_hash") or "")
        except ValueError:
            official = link or ""
        wallets = [
            self._wallet_detail(wallet, rows, wallet.address in on_list) for wallet in cluster.counting
        ]
        outcome = next(
            (rows[fill.id]["outcome"] for fill in cluster.fills if rows[fill.id].get("outcome")), None
        )
        last = cluster.fills[-1]
        hashes = [rows[fill.id].get("tx_hash") for wallet in cluster.counting for fill in wallet.fills]
        details = {
            "condition_id": cluster.condition_id,
            "outcome": outcome,
            "outcome_index": cluster.outcome_index,
            "token_id": anchor.get("token_id"),
            "market_url": link,
            "window_seconds": cluster.rules.window,
            "first_trade_at": _utc(cluster.anchor.ts),
            "last_trade_at": _utc(last.ts),
            "span_seconds": last.ts - cluster.anchor.ts,
            "wallets": wallets,
            "wallet_count": len(wallets),
            "tracked_count": tracked,
            "opposing": {"wallets": len(cluster.opposing), "usd": float(cluster.opposing_usd)},
            "market": {
                name: market.get(name)
                for name in ("end_date", "liquidity", "volume", "closed", "neg_risk", "version")
            },
            "price_now": price,
            "onchain_verified": verdict,
            "onchain_reason": reason,
            "tx_hashes": list(dict.fromkeys(h for h in hashes if h)),
            "min_wallets": cluster.rules.min_wallets,
            "board": {name: board.get(name) for name in ("period", "min_profit_ratio", "active_days")},
        }
        return Signal(
            kind=KIND_WHALE_CLUSTER,
            key=key,
            bot=BOT_WHALES,
            subject=slug or cluster.condition_id,
            subject_name=market.get("question") or anchor.get("title") or "",
            actor=f"{len(wallets)} of {tracked} tracked wallets",
            direction=DIR_BUY,
            official_url=official,
            amount_usd=float(cluster.net_usd),
            quantity=float(cluster.net_shares),
            entry_price=_float(cluster.entry_price),
            event_time=_utc(cluster.anchor.ts),
            published_at=_utc(int(record["published_ts"])),
            is_backfill=bool(record["is_backfill"]),
            details=details,
        )

    def _wallet_detail(
        self, wallet: WalletNet, rows: dict[int, dict[str, Any]], on_list: bool
    ) -> dict[str, Any]:
        """One counting wallet for ``details.wallets``: address and standing (never a profile field),
        net numbers, its first fill, and ``taker`` once its largest fill was matched on chain. The
        standing of a wallet that has left the list (``tracked`` false) is that of the last list it
        was on: the store keeps its row, marked untracked."""
        whale = self.store.whale(wallet.address) or {}
        info = whale.get("details") if isinstance(whale.get("details"), dict) else {}
        largest = max(wallet.fills, key=lambda fill: (fill.usd, -fill.ts))
        check = _onchain(rows[largest.id])
        return {
            "address": wallet.address,
            "name": None,
            "tracked": on_list,
            "rank": whale.get("rank"),
            "list_rank": info.get("list_rank"),
            "pnl": whale.get("pnl"),
            "profit_ratio": info.get("profit_ratio"),
            "usd": _float(wallet.net_usd),
            "shares": float(wallet.net_shares),
            "avg_price": _float(wallet.avg_price),
            "first_trade_at": _utc(wallet.fills[0].ts),
            "tx_hash": rows[wallet.fills[0].id].get("tx_hash"),
            "taker": check.get("taker") if check.get("verdict") is True else None,
        }

    def _finish(self, run: _Run) -> None:
        """Fill ``RunStats`` from what the run stored and decided (one outcome per new live record,
        see :meth:`run_once`), and write its one-line note."""
        stats = run.stats
        fills = self._rows(run.live_ids)
        stats.scanned = len(fills) + stats.unparsed
        for row in fills:
            if row["disposition"] == KEPT:
                stats.kept += 1
            elif row["disposition"] == KILLED:
                stats.killed += 1
                if row["kill_reason"]:
                    stats.kill_reasons[row["kill_reason"]] = stats.kill_reasons.get(row["kill_reason"], 0) + 1
            else:
                stats.errors += 1
        moved: dict[str, int] = {}
        for row in self._rows(run.before):
            if (row["disposition"], row["kill_reason"]) != run.before[int(row["id"])]:
                label = row["kill_reason"] or row["disposition"]
                moved[label] = moved.get(label, 0) + 1
        if moved:
            changes = ", ".join(f"{n} now {label}" for label, n in sorted(moved.items()))
            run.notes.append(
                f"{_plural(sum(moved.values()), 'live fill')} of earlier runs changed: {changes}"
            )
        stored = self.store.kv_get(KV_CLUSTERS)
        clusters = stored if isinstance(stored, dict) else {}
        still_open = sum(1 for item in clusters.values() if isinstance(item, dict) and not item.get("closed"))
        if still_open or stats.signals or run.refreshed or run.contradicted:
            created = _plural(stats.signals, "new signal")
            text = f"clusters: {still_open} open, {created}, {run.refreshed} refreshed"
            if run.contradicted:
                text += f", {run.contradicted} marked contradicted by the chain"
            run.notes.append(text)
        if stats.unparsed:
            run.notes.append(f"{_plural(stats.unparsed, 'unreadable row')} counted")
        if run.history_unreadable:
            run.notes.append(f"{_plural(run.history_unreadable, 'unreadable history row')} recorded")
        limit = self._lead_cap(run.confirmed)
        if run.date_behind is not None:
            run.notes.append(
                f"the Data API served rows dated up to {run.date_behind} s after its Date header: that "
                "Date is behind block time, so polls went by this machine's clock from that answer on"
            )
        elif run.ahead is not None and run.ahead > max(self._lead_limit(), CLOCK_SKEW_SECONDS):
            # Jitter within CLOCK_SKEW_SECONDS is no clock problem, whatever the cap (R4W-03); a lead
            # followed past the limit a Date alone moves polls is still one (R7W-01).
            follows = self._follow_text(run.ahead, limit, doctor=False, behind=run.behind_before)
            run.notes.append(
                f"this machine's clock runs {run.ahead} s ahead of the Data API's Date header{follows}; check "
                "this machine's clock (NTP): if it is right, the Date is wrong"
            )
        elif run.ahead is not None and run.ahead > CLOCK_SKEW_SECONDS:
            run.notes.append(
                f"this machine's clock runs {run.ahead} s ahead of the Data API's: polls go by the Data "
                "API's clock; set this machine's clock right (NTP)"
            )
        if stats.signals or run.refreshed or run.contradicted:
            self.ctx.notify()
        stats.note = "; ".join(run.notes) or "nothing to do"

    # -- terminal and doctor (rule H) -------------------------------------------------------------------
    def describe(self) -> dict[str, object]:
        """What is watched, with which thresholds, the settings it cannot work with (``warnings``, one
        line, empty when none) and the last build record of the tracked list. ``sources`` is there
        only when the Data API's rows show a problem, which the bots panel shows in red
        (:meth:`_source_problems`)."""
        s = self.settings
        build = self.store.kv_get(KV_BUILD)
        clusters = self.store.kv_get(KV_CLUSTERS)
        built = isinstance(build, dict) and bool(build.get("built_at"))
        problems = self._source_problems(build)
        sources = {"label": "Polymarket Data API", "enabled": True, "state": {"problems": problems}}
        return {
            "watches": watch_text(s),
            "period": s.whale_leaderboard_period,
            "top_n": s.whale_top_n,
            "min_profit_ratio": s.whale_min_profit_ratio,
            "active_days": s.whale_active_days,
            "window_seconds": s.whale_window_seconds,
            "min_wallets": s.whale_min_wallets,
            "min_trade_usd": s.whale_min_trade_usd,
            "poll_seconds": self.interval(),
            "refresh_seconds": s.whale_leaderboard_refresh_seconds,
            "onchain_confirmation": s.polygon_rpc_mode,
            "warnings": "; ".join(settings_warnings(s, self.interval())),
            "tracked": len(self.store.tracked_whales()),
            "build": build if built else None,
            "build_summary": build_summary(build) if isinstance(build, dict) and built else "not built yet",
            "open_clusters": sum(
                1
                for item in (clusters if isinstance(clusters, dict) else {}).values()
                if not item.get("closed")
            ),
            "unreadable_rows": self._unreadable_reasons(history=False),
            "unreadable_history_rows": self._unreadable_reasons(history=True),
            **({"sources": {SRC_POLYMARKET: sources}} if problems else {}),
        }

    def _source_problems(self, build: Any) -> list[str]:
        """Operator sentences for what the rows of the Data API show to be wrong: a list build whose
        probes answered rows this desk cannot read, when that is a format change or cost the list
        wallets (:func:`_probes_cost`), tracked wallets whose probes have failed for more than a day
        (:func:`_failing_long`, R4W-02), and rows recorded in the last day with fields that the format
        of 2026-12-13 does not have. Empty when there is none."""
        problems = []
        unreadable = _probe_unreadable(build)
        if unreadable and _probes_cost(build):
            text = (
                f"the activity probes of the last list build answered "
                f"{_plural(sum(unreadable.values()), 'row')} this desk cannot read ({_listed(unreadable)})"
            )
            if "unknown_field" in unreadable:
                text += f": {FORMAT_CHANGED}"
            # Only the wallets these rows cost: not those kept or skipped for an HTTP error (R4W-08).
            kept, unknown = _count(build, "unreadable_kept"), _count(build, "unreadable_skipped")
            if kept:
                text += f"; {_plural(kept, 'wallet')} of the last list kept, undecided"
            elif unknown:
                verb = "is" if unknown == 1 else "are"
                text += f"; {_plural(unknown, 'candidate')} {verb} not tracked until such rows can be read"
            problems.append(text)
        failing = _failing_long(build)
        if failing:
            problems.append(
                f"the activity probes of {_plural(failing, 'tracked wallet')} have failed for more than a day: "
                "a wallet whose probe fails stays on the list while its last answer or its own polls are "
                "less than a week old"
            )
        fresh = self._fresh_unknown_fields()
        if fresh:
            problems.append(
                f"{_plural(fresh, 'activity row')} recorded in the last day with fields that the format of "
                "2026-12-13 does not have: the feed has changed, and such rows stay unread until the parser "
                "knows the fields"
            )
        return problems

    def _fresh_unknown_fields(self) -> int:
        """Unreadable activity rows recorded in the last day (this machine's day, as ``observed_at``)
        with fields that the format of 2026-12-13 does not have."""
        return int(
            self.store.scalar(
                "SELECT COUNT(*) FROM unreadable_rows WHERE source = ? AND why = 'unknown_field' "
                "AND observed_at >= ?",
                (SRC_POLYMARKET, iso(utcnow() - timedelta(days=1))),
            )
            or 0
        )

    def _unreadable_reasons(self, *, history: bool) -> dict[str, int]:
        """Unreadable activity rows recorded, by the parser's reason: the live ones (the funnel's
        unparsed rows) or the history ones."""
        return {
            row["why"]: int(row["n"])
            for row in self.store.query(
                "SELECT why, COUNT(*) AS n FROM unreadable_rows WHERE source = ? AND is_backfill = ? "
                "GROUP BY why ORDER BY why",
                (SRC_POLYMARKET, int(history)),
            )
        }

    async def doctor(self) -> list[Check]:
        """The Data API lag and this machine's clock against the Data API's, one leaderboard page,
        the RPC endpoint when confirmation is on, the last build record, the rows that could not be
        read and the settings. Reads only: no signal and no record is written."""
        return [
            *await self._status_checks(),
            await self._board_check(),
            await self._rpc_check(),
            self._build_check(),
            self._rows_check(),
            self._settings_check(),
        ]

    def _rows_check(self) -> Check:
        """Activity rows that could not be read, by reason: live ones (counted in the funnel) and
        history ones apart. Rows recorded in the last day with fields the format of 2026-12-13 does
        not have mean that the feed has changed: a failure, because such rows stay unread until the
        parser knows the fields. So is a last poll that was served rows older than its ``start``
        (the Data API no longer honours it, and each poll reads more than it needs). Anything else
        is information."""
        name = "activity rows"
        live, history = self._unreadable_reasons(history=False), self._unreadable_reasons(history=True)
        clauses: list[str] = []
        fresh = 0
        if live or history:
            parts = []
            if live:
                parts.append(f"{sum(live.values())} counted in the funnel ({_listed(live)})")
            if history:
                parts.append(f"{sum(history.values())} history, outside it ({_listed(history)})")
            total = sum(live.values()) + sum(history.values())
            text = f"{_plural(total, 'unreadable row')} recorded: {', '.join(parts)}"
            fresh = self._fresh_unknown_fields()
            if fresh:
                text += (
                    f"; {fresh} of them, in the last day, carry fields that the format of 2026-12-13 does "
                    "not have: the feed has changed, and such rows stay unread until the parser knows the "
                    "fields"
                )
            clauses.append(text)
        # Only the last polls of wallets still polled, made within the window, say what the Data API
        # does now: a record kept for a wallet polled no more is no evidence (R3W-06).
        polls, now = self.store.kv_get(KV_POLLS), self.ctx.now()
        polled = {row["address"] for row in self.store.tracked_whales()} | set(self._departed(now))
        window = float(self.settings.whale_window_seconds)
        ignored = 0
        for address, record in (polls if isinstance(polls, dict) else {}).items():
            at = record.get("at") if isinstance(record, dict) else None
            age = _age(at, now) if isinstance(at, str) else None
            if address in polled and age is not None and age <= window and record.get("before_start"):
                ignored += 1
        if ignored:
            clauses.append(
                f"the last poll of {_plural(ignored, 'wallet')} served rows older than the requested "
                "start: the Data API does not honour start, and each poll reads more than it needs"
            )
        if not clauses:
            return Check(name, None, "no unreadable row recorded")
        return Check(name, False if fresh or ignored else None, "; ".join(clauses))

    async def _status_checks(self) -> list[Check]:
        """The Data API's serving lag and, from the same answer, this machine's clock against the
        Data API's (TIME-3). A lag above one polling round degrades the source; the check says what
        it does to the desk: under the window a fill served late is still read (:meth:`_poll_wallet`
        reads back to 120 s before the newest fill read), above it no poll reaches it."""
        name = "Polymarket Data API"
        unmeasured = Check("clock", None, "not compared: the Data API's status was not read")
        try:
            status = await pm.status(self.http)
        except HostBlocked as exc:
            return [Check(name, False, f"refused or cooling down ({exc.retry_in:.0f} s)"), unmeasured]
        except (HTTPError, pm.PolymarketError) as exc:
            return [Check(name, False, f"status not read: {_error_text(exc)}"), unmeasured]
        lag, window = int(status["lag_seconds"]), int(self.settings.whale_window_seconds)
        if lag <= STATUS_DEGRADED_SECONDS:
            health = Check(name, True, f"serving {lag} s behind the chain")
        elif lag <= window:
            health = Check(
                name,
                False,
                f"source degraded: serving {lag} s behind the chain, so fills, and the clusters they make, "
                f"can reach the desk that much later; each poll reads back to {POLL_OVERLAP_SECONDS} s before "
                "the newest fill it has read, so a fill served late is still read while it is younger than "
                f"the {window} s window",
            )
        else:
            health = Check(
                name,
                False,
                f"source degraded: serving {lag} s behind the chain, more than the {window} s window: if the "
                "activity feed is that far behind, its fills are older than the window when they are served, "
                "further back than any poll reads, and no cluster can be found until the lag is back under "
                "the window",
            )
        return [health, self._clock_check(status.get("answered_at"))]

    def _clock_check(self, answered_at: Any) -> Check:
        """This machine's clock against the Data API's, which follows block time. Polls and clusters go
        by the Data API's clock, but a clock that is off still misdates what is shown and stored. The
        Data API's clock is its ``Date`` header: polls follow it at most :meth:`_lead_limit` back, or
        as far as the rows of the last polls confirmed it (R4W-01), and not at all in a run whose
        polls were served rows dated after it (R3W-03). A lead within ``CLOCK_SKEW_SECONDS`` is
        jitter, whatever the limit (R4W-03); a lead past :meth:`_lead_limit` fails the check also
        while polls follow it, as it is one only if this machine's clock is wrong (R7W-01)."""
        stored = self.store.kv_get(KV_POLLS)
        polls = _latest_polls(stored)
        behind = max((r["date_behind"] for r in polls if _is_int(r.get("date_behind"))), default=None)
        if behind is not None:
            return Check(
                "clock",
                False,
                f"the last polls were served rows dated up to {behind} s after the Data API's Date header: "
                "that Date is behind block time, so polls go by this machine's clock, not the Date",
            )
        if not _is_int(answered_at):
            return Check("clock", None, "not compared: the Data API's answer carried no time")
        ahead = int(self.ctx.now().timestamp()) - answered_at
        confirmed = _last_confirmed(stored)
        if confirmed is not None and abs(ahead - confirmed) > CLOCK_SKEW_SECONDS:
            confirmed = None  # the lead has moved since the rows confirmed the Date
        limit = self._lead_cap(confirmed)
        if ahead > max(self._lead_limit(), CLOCK_SKEW_SECONDS):
            return Check(
                "clock",
                False,
                f"this machine's clock runs {ahead} s ahead of the Data API's"
                f"{self._follow_text(ahead, limit, doctor=True)}; check this machine's clock (NTP): if it is "
                "right, the Data API's Date header is wrong",
            )
        if ahead > CLOCK_SKEW_SECONDS:
            return Check(
                "clock",
                False,
                f"this machine's clock runs {ahead} s ahead of the Data API's: polls go by the Data API's "
                "clock, but set this machine's clock right (NTP)",
            )
        if ahead < -CLOCK_SKEW_SECONDS:
            return Check(
                "clock",
                False,
                f"this machine's clock runs {-ahead} s behind the Data API's: polls start earlier than "
                f"they need to, and rows stay live up to {-ahead} s too long; set this machine's clock "
                "right (NTP)",
            )
        return Check("clock", True, f"within {CLOCK_SKEW_SECONDS} s of the Data API's ({abs(ahead)} s apart)")

    def _follow_text(self, ahead: int, limit: int, *, doctor: bool, behind: bool = False) -> str:
        """What polls do with a lead of ``ahead`` s that is more than :meth:`_lead_limit`, ``limit`` being
        :meth:`_lead_cap` of the lead the rows confirmed: the middle of the clock note (``doctor``
        False) and of the doctor's clock check. ``behind``: polls did not read back to the ``Date``, as
        the last run's polls were served rows dated after theirs (:meth:`_reach`)."""
        date, went = ("its Date header", "go") if doctor else ("that Date", "went")
        if ahead <= limit:  # rows confirmed the lead: it is followed in full (R4W-01)
            return (
                f", more than the {self._lead_limit()} s polls follow on {date} alone; rows served up to "
                f"that Date confirm it, so polls {went} by the Data API's clock"
            )
        head = f", more than the {limit} s polls follow"
        if ahead > MAX_CONFIRMED_LEAD_SECONDS:
            lost = self._no_fill_text(ahead, limit)
            return f"{head}: polls {went} by this machine's clock set back {limit} s{lost}"
        if behind:
            return (
                f"{head}: polls {went} by this machine's clock set back {limit} s and did not read back to "
                f"{date}, as the last polls were served rows dated after their Date"
            )
        if ahead <= self._confirm_limit():
            return (
                f"{head} until rows served up to {date} confirm it: polls {went} by this machine's clock set "
                f"back {limit} s, but read the window before that Date"
            )
        return (
            f"{head}: polls read the window before {date}, but every fill they read is history, as a lead "
            f"of more than {self._confirm_limit()} s is not followed for live rows even when rows confirm "
            "the Date (ALERT_MAX_AGE_HOURS and one window)"
        )

    def _no_fill_text(self, ahead: int, limit: int) -> str:
        """The clause of the clock note and check for a lead that polls do not read back to (beyond
        ``MAX_CONFIRMED_LEAD_SECONDS``) and that is more than the cap, the window and the overlap:
        every poll then starts after the Data API's clock, and no fill can be read (R4W-01). Empty
        otherwise."""
        most, window = MAX_CONFIRMED_LEAD_SECONDS, float(self.settings.whale_window_seconds)
        if ahead <= most or ahead - limit <= window + POLL_OVERLAP_SECONDS:
            return ""
        return (
            f"; a lead of more than {most} s is not followed even when rows confirm the Date: if the Date "
            "is right, every poll starts after the Data API's clock and no fill can be read"
        )

    async def _board_check(self) -> Check:
        rules = ListRules.from_settings(self.settings)
        try:
            page = await pm.leaderboard_page(self.http, period=rules.period, limit=DOCTOR_BOARD_LIMIT)
        except HostBlocked as exc:
            return Check("leaderboard", False, f"refused or cooling down ({exc.retry_in:.0f} s)")
        except (HTTPError, pm.PolymarketError) as exc:
            return Check("leaderboard", False, f"not read: {_error_text(exc)}")
        rows = page.rows
        served = len(rows) + len(page.unreadable)
        walk = select_tracked(
            rows, {}, replace(rules, top_n=len(rows), active_days=0), self.ctx.now(), can_probe=False
        )
        detail = (
            f"{rules.period} profit board answered: first {served} rows, {walk.skipped['artifact']} "
            f"zero-volume artefacts, {walk.skipped['market_maker']} below the profit-per-share minimum"
        )
        if page.unreadable:
            detail += f", {len(page.unreadable)} unreadable"
        return Check("leaderboard", bool(rows), detail)

    async def _rpc_check(self) -> Check:
        name = "on-chain confirmation"
        url = polygon.rpc_url(self.settings)
        if url is None:
            return Check(name, None, "off (POLYGON_RPC_URL=none): clusters are emitted unconfirmed")
        try:
            head = await polygon.block_number(self.http, url)
        except polygon.RpcError as exc:
            return Check(name, False, str(exc))
        return Check(name, True, f"{host_of(url)} answers: block {head:,}")

    def _build_check(self) -> Check:
        build = self.store.kv_get(KV_BUILD)
        if not isinstance(build, dict) or not build.get("built_at"):
            failure = build.get("last_failure") if isinstance(build, dict) else None
            detail = "not built yet"
            if isinstance(failure, dict):
                detail += f"; the last attempt failed at {failure.get('at')}: {failure.get('error')}"
            return Check("tracked list", None, detail)
        tracked, need = int(build.get("tracked") or 0), int(self.settings.whale_min_wallets)
        detail = build_summary(build)
        if tracked < need:
            detail += f"; fewer than the {need} wallets a cluster needs"
        # An odd newest row among probe answers is information unless it is a format change or cost
        # the list wallets (R3W-09); probes failing for more than a day are an alarm (R4W-02).
        costly = bool(_probe_unreadable(build)) and _probes_cost(build)
        ok = tracked >= need and not build.get("last_failure") and not costly and not _failing_long(build)
        return Check("tracked list", ok, detail)

    def _settings_check(self) -> Check:
        """:func:`settings_warnings`, and whether the last run left room for warm polls. Two polls of a
        wallet are the pause plus a whole run apart (``engine._source_loop`` pauses after a run ends),
        and rule B makes a poll cold when they are further apart than the window. The run's length is
        read from the engine's run log (``bot_runs``, wall-clock times); without a finished run only
        the settings are judged."""
        interval, window = self.interval(), float(self.settings.whale_window_seconds)
        problems = settings_warnings(self.settings, interval)
        spare = window - interval
        took = self._last_run_seconds()
        if not problems and took is not None and took > spare:
            problems.append(
                f"the last run took {took:.0f} s, more than the {spare:g} s that WHALE_WINDOW_SECONDS "
                f"({window:g}) leaves after the {interval:g} s pause between runs: polls go cold and "
                "their rows are history"
            )
        if problems:
            return Check("settings", False, "; ".join(problems))
        detail = (
            f"polls stay warm while a run takes less than {spare:g} s "
            f"(pause {interval:g} s, window {window:g} s)"
        )
        if took is not None:
            detail += f"; the last run took {took:.0f} s"
        return Check("settings", True, detail)

    def _last_run_seconds(self) -> float | None:
        """How long the last finished run of this bot took, from the engine's run log."""
        row = self.store.query_one(
            "SELECT started_at, finished_at FROM bot_runs WHERE bot = ? AND finished_at IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (self.name,),
        )
        if row is None:
            return None
        start, end = parse_iso(row["started_at"]), parse_iso(row["finished_at"])
        return (end - start).total_seconds() if start is not None and end is not None else None


def _details(row: Mapping[str, Any]) -> dict[str, Any]:
    details = row.get("details")
    return details if isinstance(details, dict) else {}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _cold(last: Any, now: datetime, window: float) -> bool:
    """Rule B: a wallet with no successful poll, or none within the window, is polled cold."""
    at = parse_iso(last.get("at")) if isinstance(last, dict) else None
    return at is None or (now - at).total_seconds() > window


def _keys(value: Any) -> set[str]:
    """The keys a poll record lists (``cold_rows``, ``live_rows``)."""
    return {key for key in value if isinstance(key, str)} if isinstance(value, list) else set()


def _probe_unreadable(build: Any) -> dict[str, int]:
    """The probe answers of a build record whose newest row could not be read, by reason."""
    probes = build.get("probes") if isinstance(build, dict) else None
    found = probes.get("unreadable") if isinstance(probes, dict) else None
    return {str(why): int(n) for why, n in found.items() if _is_int(n)} if isinstance(found, dict) else {}


def _count(build: Any, key: str) -> int:
    """A count of a build record, 0 when it is missing."""
    count = build.get(key) if isinstance(build, dict) else None
    return count if _is_int(count) else 0


def _probes_cost(build: Any) -> bool:
    """Whether the probe answers of a build record that could not be read are a problem, not
    information (R3W-09): a format change (``unknown_field``), or the list paid for them, by
    wallets of the last list kept undecided for such a row or by candidates skipped for one while
    the list is short. Wallets kept or skipped because their probe failed otherwise (an HTTP error)
    are no cost of these rows (R4W-08)."""
    if not isinstance(build, dict):
        return False
    tracked, top_n = build.get("tracked"), build.get("top_n")
    short = _is_int(tracked) and _is_int(top_n) and tracked < top_n
    return (
        "unknown_field" in _probe_unreadable(build)
        or _count(build, "unreadable_kept") > 0
        or (short and _count(build, "unreadable_skipped") > 0)
    )


def _failing_long(build: Any) -> int:
    """The tracked wallets of a build record whose probes had failed for want of an answer for more
    than a day when it was built (``probe_failing``, R4W-02): an alarm before such wallets leave the
    list."""
    failing = build.get("probe_failing") if isinstance(build, dict) else None
    built = build.get("built_at") if isinstance(build, dict) else None
    moment = parse_iso(built) if isinstance(built, str) else None
    if not isinstance(failing, dict) or moment is None:
        return 0
    return sum(
        1
        for since in failing.values()
        if isinstance(since, str) and (_age(since, moment) or 0) > PROBE_MAX_AGE_SECONDS
    )


def _listed(reasons: Mapping[str, int]) -> str:
    return ", ".join(f"{why} {n}" for why, n in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0])))


def _last_ahead(polls: Any) -> int | None:
    """How far this machine's clock ran ahead of the Data API's at the newest poll that measured it
    (``ahead``); ``None`` when no poll record says, or when a poll of that run was served rows dated
    after its ``Date`` (``date_behind``): that ``Date`` was behind block time (R3W-03)."""
    latest = _latest_polls(polls)
    if any(_is_int(record.get("date_behind")) for record in latest):
        return None
    return max((record["ahead"] for record in latest if _is_int(record.get("ahead"))), default=None)


def _last_confirmed(polls: Any) -> int | None:
    """The lead at which the rows of the newest polls that measured the clocks confirmed the Data
    API's ``Date`` (``confirmed``, R4W-01); ``None`` when none did, or when a poll of that run was
    served rows dated after its ``Date`` (``date_behind``)."""
    latest = _latest_polls(polls)
    if any(_is_int(record.get("date_behind")) for record in latest):
        return None
    return max((record["confirmed"] for record in latest if _is_int(record.get("confirmed"))), default=None)


def _last_behind(polls: Any) -> bool:
    """Whether a poll of the newest run that measured the clocks was served rows dated after its
    ``Date`` (``date_behind``, R7W-01)."""
    return any(_is_int(record.get("date_behind")) for record in _latest_polls(polls))


def _latest_polls(polls: Any) -> list[dict[str, Any]]:
    """The poll records of the newest run that measured the clocks (all share its ``at``)."""
    records = [
        record
        for record in (polls.values() if isinstance(polls, dict) else ())
        if isinstance(record, dict) and isinstance(record.get("at"), str) and _is_int(record.get("ahead"))
    ]
    newest = max((record["at"] for record in records), default=None)
    return [record for record in records if record["at"] == newest]


def _date_behind(result: pm.WalletFills, machine_now: int) -> int | None:
    """Seconds by which the newest row of an answer is dated after the answer's ``Date``, when that is
    more than ``CLOCK_SKEW_SECONDS`` and the row is not dated after this machine's clock: no row is
    served before its block, so that ``Date`` is behind block time and says nothing of this machine's
    clock (R3W-03). Unreadable rows count by their block time when it can be read (a row refused as
    more than ``FUTURE_SLACK_SECONDS`` after the ``Date`` among them). ``None`` otherwise."""
    if result.answered_at is None:
        return None
    stamps = [fill.timestamp for fill in result.fills]
    stamps += [row.timestamp for row in result.unreadable if row.timestamp is not None]
    lower = result.answered_at + CLOCK_SKEW_SECONDS
    return max((ts - result.answered_at for ts in stamps if lower < ts <= machine_now), default=None)


def _date_confirmed(result: pm.WalletFills, window: int) -> bool:
    """Whether the rows of an answer confirm its ``Date`` (R4W-01), the mirror of :func:`_date_behind`:
    a row dated within the window before that ``Date`` (or up to ``CLOCK_SKEW_SECONDS`` after it)
    and none dated later. Unreadable rows count by their block time when it can be read."""
    if result.answered_at is None:
        return False
    stamps = [fill.timestamp for fill in result.fills]
    stamps += [row.timestamp for row in result.unreadable if row.timestamp is not None and row.timestamp > 0]
    upper = result.answered_at + CLOCK_SKEW_SECONDS
    return any(ts >= result.answered_at - window for ts in stamps) and all(ts <= upper for ts in stamps)


def _onchain(row: Mapping[str, Any]) -> dict[str, Any]:
    check = _details(row).get("onchain")
    return check if isinstance(check, dict) else {}


def watch_text(settings: Settings) -> str:
    """What the bot watches, in one operator sentence."""
    parts = [
        f"the first {settings.whale_top_n} wallets of the {settings.whale_leaderboard_period} profit board"
    ]
    parts.append("that trade (no zero-volume artefact, no protocol contract)")
    if settings.whale_min_profit_ratio > 0:
        parts.append(f"earn at least {settings.whale_min_profit_ratio:g} dollars per share traded")
    if settings.whale_active_days > 0:
        parts.append(f"and traded in the last {settings.whale_active_days} days")
    return (
        " ".join(parts)
        + f"; a cluster is {settings.whale_min_wallets} or more of them net buying one outcome for at least "
        + f"{settings.whale_min_trade_usd:g} dollars each within {settings.whale_window_seconds:g} s"
    )


def settings_warnings(settings: Settings, interval: float) -> list[str]:
    """Settings with which the bot runs but cannot do its job, one operator sentence each.

    Both are certain, not judged. The engine pauses ``interval`` seconds after a run ends
    (``engine._source_loop``), so two polls of one wallet are always more than ``interval`` apart: with
    a window no longer than that, every poll is cold (rule B), every row history and no signal live.
    The tracked list holds at most ``WHALE_TOP_N`` wallets (rule A): with fewer than
    ``WHALE_MIN_WALLETS`` a cluster needs rows of wallets that have left the list. Whether a window a
    little longer than the pause leaves room for a whole run is measured by the doctor.
    """
    warnings = []
    window = float(settings.whale_window_seconds)
    if window <= interval:
        warnings.append(
            f"WHALE_WINDOW_SECONDS ({window:g}) is not longer than the {interval:g} s pause between runs: "
            "every poll is cold, every row history, and no live signal can appear"
        )
    if settings.whale_top_n < settings.whale_min_wallets:
        warnings.append(
            f"WHALE_TOP_N ({settings.whale_top_n}) is below WHALE_MIN_WALLETS "
            f"({settings.whale_min_wallets}): the tracked list alone can never make a cluster"
        )
    return warnings


def build_summary(build: Mapping[str, Any]) -> str:
    """One operator line for a build record (skip reasons named as in every operator text)."""
    skipped = build.get("skipped") or {}
    text = (
        f"{build.get('tracked', 0)} of {build.get('top_n', '?')} wallets from "
        f"{build.get('rows_scanned', 0)} of {build.get('board_rows', 0)} rows of the "
        f"{build.get('period', '?')} profit board, built "
        f"{build.get('built_at', '?')}"
    )
    parts = [f"{n} {SKIP_LABELS.get(code, code)}" for code, n in skipped.items() if n]
    if parts:
        text += "; skipped: " + ", ".join(parts)
    probes = build.get("probes") or {}
    if probes.get("asked"):
        text += f"; {_plural(int(probes['asked']), 'activity probe')} ({probes.get('failed', 0)} failed)"
    unreadable = _probe_unreadable(build)
    if unreadable:
        text += (
            f"; {_plural(sum(unreadable.values()), 'probe answer')} with a newest row this desk cannot read "
            f"({_listed(unreadable)})"
        )
        if "unknown_field" in unreadable:
            text += f": {FORMAT_CHANGED}"
    if build.get("kept_undecided"):
        text += f"; {_plural(int(build['kept_undecided']), 'wallet')} of the last list kept, undecided"
    if _count(build, "decided_on_polls"):
        text += (
            f"; {_plural(build['decided_on_polls'], 'wallet')} of the last list decided on this desk's own "
            "polls (probe failed or not asked, no answer cached)"
        )
    failing = _failing_long(build)
    if failing:
        text += (
            f"; the activity probes of {_plural(failing, 'tracked wallet')} have failed for more than a day"
        )
    if probes.get("stale_answers"):
        text += f"; {probes['stale_answers']} decided on probe answers older than a day"
    if build.get("board_unreadable"):
        text += f"; {_plural(int(build['board_unreadable']), 'unreadable board row')} left out"
    if not build.get("complete"):
        later = "run" if build.get("first_build") else "refresh"
        text += f"; incomplete (probe budget reached): continued at the next {later}"
    elif build.get("board_ran_out"):
        text += "; the board ran out before WHALE_TOP_N"
    failure = build.get("last_failure")
    if isinstance(failure, dict):
        text += f"; the last refresh failed at {failure.get('at')}: {failure.get('error')}"
    return text
