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
are followed: the warm poll starts 120 s before the last successful poll, not before the newest
stored row (spec 6.2), and the list is read from one 1,000-row profit board plus one activity
probe per candidate, not from three boards (spec 3.5).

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
  early enough to read it again. Nothing here assumes a receipt exists when a row is visible: a
  fill the node does not know (yet) is "not checked" (``onchain_verified`` null), never a
  contradiction.
* All rows of one transaction share one block timestamp, so the inclusive ``start`` returns whole
  transactions and the fill key is stable across polls (spec 6.3, 6.7). NEX may settle several
  makers under one settlement and surface fills late; the 120 s overlap and the open-cluster margin
  of 120 s are the only allowance for that.
* The leaderboard is republished hourly at about minute 9 (spec 3.3) and its zero-volume rows are
  split/redeem artefacts (spec 3.4). The activity row schema of 2026-12-13: a row with any other
  field, an empty transaction hash or an unknown side or type is reported as unreadable and counted
  once (by its stable key), never guessed and never raised out of a round.

Judgements (not measured)
-------------------------
* A row whose ``proxy_wallet`` is not the polled wallet (OpenAPI: multi-wallet accounts; never
  observed, spec 16 item 13) is not stored: it is counted as unreadable (``other_wallet``).
* A combination position is ``pm_excluded_market`` even when it is a sell.
* "The other outcome" exists only for outcome indexes 0 and 1; for any other index nothing is
  netted against it. Selling the other outcome is not netted (the rule names buys only).
* An opposing wallet's net shares are valued at its own average buy price of the outcome in the
  window, or, without such a buy, at the cluster's entry price.
* ``first_trade_at`` / ``event_time`` are the opening fill of the window and ``last_trade_at`` the
  last fill of the cluster, whoever's; ``span_seconds`` is the difference. ``published_at`` is the
  fill after which ``WHALE_MIN_WALLETS`` wallets counted at the same time; it is fixed when the
  cluster is found.
* Market flags that Gamma does not serve (``closed``, ``acceptingOrders``, ``endDate``) do not
  reject a cluster: only a served value does. Gamma not knowing the condition id counts as
  "metadata cannot be fetched".
* After the first build of a list (per settings fingerprint) a refresh asks at most 60 probes;
  past that budget a stale answer is used and named in the build record, and a wallet without any
  answer is skipped as ``not_probed`` and the build is marked incomplete (refreshed at the next
  run). A failed probe leaves its wallet undecided (``activity_unknown``) for this refresh.
* Rounds are at least 30 s apart (``interval()`` and a guard in ``run_once``), whatever
  ``WHALE_POLL_SECONDS`` says, so that there are never more than two per minute.

Privacy: wallets are identified by address and leaderboard rank only. No profile field of a board
or fill row is read, stored, logged or put into a signal; ``whales.name`` stays NULL. The RPC
address is never logged: only its host name (``sources/polygon.py`` keeps it out of errors).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

from ..config import Settings
from ..http import HostBlocked, Http, HTTPError, host_of
from ..models import BOT_WHALES, DIR_BUY, ERROR, KEPT, KILLED, KIND_WHALE_CLUSTER, RunStats, Signal
from ..sources import polygon
from ..sources import polymarket as pm
from ..timeutil import iso, parse_iso
from .base import Bot, Check

# --- rules and limits ----------------------------------------------------------------------------
WINDOW_MARGIN_SECONDS = 120  # rule D: a cluster stays open until anchor + window + 120 s (late rows)
POLL_OVERLAP_SECONDS = 120  # rule B: a warm poll starts 120 s before the last successful poll
MIN_ROUND_SECONDS = 30.0  # rule B: never more than two polling rounds per minute
POLL_PAGE_LIMIT = 500  # spec 6.2
BOARD_LIMIT = pm.MAX_LIMIT  # rule A: one leaderboard request of 1,000 rows
PROBE_MAX_AGE_SECONDS = 86_400  # rule A.3: a cached probe answer is re-asked once older than a day
MAX_PROBES_PER_REFRESH = 60  # rule A.3: after the first build
MAX_PROBES_FIRST_BUILD = pm.MAX_LIMIT  # one per board row: the first build is bounded by the board only
PROBE_KEEP_SECONDS = 7 * 86_400  # cached answers older than this are dropped from the kv record
PROBE_LOOKBACK_DAYS = 3 * 365  # spec 4.1 (OpenAPI): an activity request without start reaches 3 years back
INTRADAY_SECONDS = 86_400  # rule E: a recurrence of at most a day is an intraday market
STATUS_DEGRADED_SECONDS = 60  # doctor: a serving lag longer than one polling round degrades the source
DOCTOR_BOARD_LIMIT = 50
CLOSED_KEEP_SECONDS = 86_400  # closed cluster records stay in kv for a day (describe), then go
UNREADABLE_KEEP_SECONDS = 86_400  # unreadable-row keys are remembered this long to count each once
TRADES_LIMIT = 50_000  # rows of one condition read per window: far above what a window holds

KV_BUILD = "whales:build"
KV_PROBES = "whales:probes"
KV_POLLS = "whales:polls"
KV_DEPARTED = "whales:departed"
KV_CLUSTERS = "whales:clusters"
KV_UNREADABLE = "whales:unreadable"
KV_ROUND = "whales:round"
KV_PENDING = "whales:pending"  # condition id -> earliest new buy not yet searched for a cluster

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
    """

    asked_at: str
    last_trade_at: str | None = None
    failed: str | None = None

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
    walk can go on (only when probing was allowed); the other fields are then partial."""

    tracked: tuple[TrackedWallet, ...]
    skipped: dict[str, int]
    rows_scanned: int
    board_ran_out: bool
    stale_answers: int
    need_probe: str | None = None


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
) -> Selection:
    """Walk the profit board in rank order and take wallets until ``rules.top_n`` (rule A); pure.

    A wallet is taken when (1) it trades: not a protocol contract (:data:`PROTOCOL_CONTRACTS`) and
    volume above 0 (zero-volume rows are artefacts, spec 3.4); (2) pnl / volume reaches
    ``min_profit_ratio`` (0 switches the test off; the kv key of the skip count is ``market_maker``,
    operator texts say "below the profit-per-share minimum"); (3) with ``active_days`` above 0, its
    newest trade is at most that many days old according to ``probes``. When a candidate's answer
    is missing or older than a day, ``can_probe`` is true and the wallet is not in ``asked`` (already
    probed in this refresh), the walk stops and names it in ``need_probe``. Otherwise a stale answer
    is used (counted in ``stale_answers``) and a missing one skips the wallet as ``not_probed``.
    """
    skipped = dict.fromkeys(SKIP_REASONS, 0)
    tracked: list[TrackedWallet] = []
    seen: set[str] = set()
    minimum = Decimal(str(rules.min_profit_ratio))
    stale = scanned = 0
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
            answer = probes.get(row.address)
            age = _age(answer.asked_at, now) if answer is not None else None
            fresh = age is not None and age <= PROBE_MAX_AGE_SECONDS
            if not fresh and can_probe and row.address not in asked:
                return Selection(tuple(tracked), skipped, scanned, False, stale, need_probe=row.address)
            verdict = _activity(answer, rules.active_days, now)
            if verdict == "missing":
                skipped["not_probed"] += 1
                continue
            if verdict == "unknown":
                skipped["activity_unknown"] += 1
                continue
            if not fresh:
                stale += 1
            if verdict == "dormant":
                skipped["dormant"] += 1
                continue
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
    return Selection(tuple(tracked), skipped, scanned, len(tracked) < rules.top_n, stale)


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
    entry_price: Decimal | None  # dollar-weighted average buy price of the counting wallets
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
    address: str, fills: list[FillRecord], sold: Decimal, other: Decimal, rules: ClusterRules
) -> WalletNet:
    bought = sum((fill.shares for fill in fills), Decimal(0))
    bought_usd = sum((fill.usd for fill in fills), Decimal(0))
    net = bought - sold - other
    avg = bought_usd / bought if bought > 0 else None
    return WalletNet(
        address=address,
        bought=bought,
        bought_usd=bought_usd,
        sold=sold,
        other_bought=other,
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
    positive and its net dollars reach ``min_usd``. A wallet that does not count and is net short by
    at least ``min_usd`` dollars is opposing. ``None`` when the window holds no cluster fill.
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
        sold = sum((f.shares for f in sells if f.address == address), Decimal(0))
        hedged = sum((f.shares for f in hedges if f.address == address), Decimal(0))
        wallets.append(_wallet_net(address, [f for f in own if f.address == address], sold, hedged, rules))
    counting = sorted((w for w in wallets if w.counts), key=lambda w: _when(w.fills[0]))
    bought = sum((w.bought for w in counting), Decimal(0))
    entry = sum((w.bought_usd for w in counting), Decimal(0)) / bought if counting else None
    opposing: list[WalletNet] = []
    against = Decimal(0)
    for wallet in wallets:
        price = wallet.avg_price if wallet.avg_price is not None else entry
        if wallet.counts or wallet.net_shares >= 0 or price is None:
            continue
        value = -wallet.net_shares * price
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
        entry_price=entry,
        net_shares=sum((w.net_shares for w in counting), Decimal(0)),
        net_usd=sum((w.net_usd or Decimal(0) for w in counting), Decimal(0)),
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
    (recurrence known and at most a day) or one that ends less than one window after the completing
    fill -> ``pm_excluded_market``. Only served values reject: an absent flag decides nothing.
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
def _forget_polymarket_cookies(http: Http) -> None:
    """Drop Polymarket cookies from the shared jar before a request made here directly, as
    ``sources/polymarket.py`` does before each of its own (spec 11.4: none is ever sent back)."""
    jar = http.cookies.jar
    for cookie in list(jar):
        domain = cookie.domain.lstrip(".")
        if domain == "polymarket.com" or domain.endswith(".polymarket.com"):
            jar.clear(cookie.domain, cookie.path, cookie.name)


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
    upgraded: set[int] = field(default_factory=set)  # live rows upgraded to kept this run
    refreshed: int = 0  # signals refreshed (not created) this run


class WhaleTracker(Bot):
    """Polls the tracked wallets and emits ``whale_cluster`` signals (see the module docstring)."""

    name: ClassVar[str] = BOT_WHALES
    # Probes allowed in the first build of a list (per settings fingerprint); later refreshes ask at
    # most MAX_PROBES_PER_REFRESH. A class attribute so that a run with a request budget can lower it.
    first_build_probes: ClassVar[int] = MAX_PROBES_FIRST_BUILD

    def enabled(self) -> tuple[bool, str]:
        return True, ""

    def interval(self) -> float:
        """``WHALE_POLL_SECONDS``, but never under 30 s: at most two rounds per minute (rule B)."""
        return max(float(self.settings.whale_poll_seconds), MIN_ROUND_SECONDS)

    async def run_once(self) -> RunStats:
        """A list refresh when due, one polling round and a cluster pass (rule H).

        ``scanned`` = new live rows stored; ``killed`` / ``kill_reasons`` = their dispositions at the
        end of the run; ``kept`` = live rows upgraded to kept; ``signals`` = signals created;
        ``unparsed`` = unreadable rows seen for the first time; ``errors`` = failed wallets, probes,
        lookups, market checks and contradicted clusters. A refusal of the Data API
        (:class:`HostBlocked`) stops the list refresh and the polling round at once; a refusal of
        Gamma or the CLOB only postpones one market check or blanks one price. Each is reported in
        ``note``, and nothing stored is undone.
        """
        now = self.ctx.now()
        run = _Run(RunStats())
        before = self.http.total_requests
        try:
            since = _age(self.store.kv_get(KV_ROUND), now)
            if since is not None and 0 <= since < MIN_ROUND_SECONDS:
                run.stats.note = f"skipped: the last round began {since:.0f} s ago (at most two per minute)"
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
            run.stats.requests = self.http.total_requests - before
        return run.stats

    # -- the tracked list (rule A) ----------------------------------------------------------------------
    def _refresh_due(self, record: Mapping[str, Any], rules: ListRules, now: datetime) -> bool:
        if record.get("fingerprint") != rules.fingerprint() or not record.get("complete"):
            return True
        age = _age(record.get("built_at"), now)
        return age is None or age >= float(self.settings.whale_leaderboard_refresh_seconds)

    async def _refresh_list(self, now: datetime, run: _Run) -> None:
        """Rebuild the tracked list when due: one 1,000-row board request, then probes in rank order.
        A board that cannot be fetched keeps the previous list. Raises :class:`HostBlocked`."""
        rules = ListRules.from_settings(self.settings)
        stored = self.store.kv_get(KV_BUILD)
        record: dict[str, Any] = stored if isinstance(stored, dict) else {}
        if not self._refresh_due(record, rules, now):
            return
        first = record.get("fingerprint") != rules.fingerprint()
        try:
            board, _ = await pm.leaderboard_page(self.http, period=rules.period, limit=BOARD_LIMIT)
        except HostBlocked:
            raise
        except (HTTPError, pm.PolymarketError) as exc:
            why = _error_text(exc)
            run.stats.errors += 1
            run.notes.append(f"leaderboard not fetched ({why}): the previous list is kept")
            self.store.kv_set(KV_BUILD, {**record, "last_failure": {"at": iso(now), "error": why}})
            self.log.warning("leaderboard not fetched: %s", why)
            return
        budget = self.first_build_probes if first else MAX_PROBES_PER_REFRESH
        answers = self._probes(now)
        asked: set[str] = set()
        failed = 0
        while True:
            selection = select_tracked(board, answers, rules, now, can_probe=len(asked) < budget, asked=asked)
            if selection.need_probe is None:
                break
            address = selection.need_probe
            asked.add(address)
            answer = await self._probe(address, now)
            if answer.failed is not None:
                failed += 1
                run.stats.errors += 1
                self.log.warning("activity probe of %s not answered: %s", address, answer.failed)
                if address in answers:
                    continue  # the stale answer stays in use for this refresh
            answers[address] = answer
        self._save_probes(answers)
        self._store_list(selection, rules, now)
        complete = len(selection.tracked) >= rules.top_n or selection.skipped["not_probed"] == 0
        build = {
            "built_at": iso(now),
            "period": rules.period,
            "fingerprint": rules.fingerprint(),
            "board_rows": len(board),
            "rows_scanned": selection.rows_scanned,
            "skipped": selection.skipped,
            "tracked": len(selection.tracked),
            "top_n": rules.top_n,
            "board_ran_out": selection.board_ran_out,
            "complete": complete,
            "first_build": first,
            "probes": {
                "asked": len(asked),
                "failed": failed,
                "budget": budget,
                "stale_answers": selection.stale_answers,
            },
        }
        self.store.kv_set(KV_BUILD, build)
        run.notes.append("list rebuilt: " + build_summary(build))

    async def _probe(self, address: str, now: datetime) -> Probe:
        """The wallet's newest TRADE row: ``GET /v2/activity?user=..&type=TRADE&sort_direction=DESC&limit=1``
        (spec 3.4). Never raises for an answer it cannot read; raises :class:`HostBlocked`."""
        asked_at = iso(now)
        params = {"user": address, "type": "TRADE", "sort_direction": "DESC", "limit": "1"}
        _forget_polymarket_cookies(self.http)
        try:
            response = await self.http.get(pm.DATA_API + "/activity", params=params)
        except HostBlocked:
            raise
        except HTTPError as exc:
            return Probe(asked_at, failed=pm.describe_error(exc))
        try:
            body = json.loads(response.content, parse_float=Decimal)
        except ValueError:
            return Probe(asked_at, failed="the answer is not JSON")
        rows = body.get("data") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            return Probe(asked_at, failed="the answer has no 'data' array")
        if not rows:
            return Probe(asked_at)
        fills, unreadable = pm.read_fills(rows[:1], typed=True)
        if not fills:
            reason = unreadable[0].reason if unreadable else "unreadable"
            return Probe(asked_at, failed=f"the newest row could not be read ({reason})")
        return Probe(asked_at, last_trade_at=fills[0].traded_at)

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
        record, written even when the round stops early."""
        tracked = [row["address"] for row in self.store.tracked_whales()]
        wallets = tracked + [address for address in self._departed(now) if address not in set(tracked)]
        stored = self.store.kv_get(KV_POLLS)
        polls: dict[str, Any] = dict(stored) if isinstance(stored, dict) else {}
        unreadable: list[tuple[str, str]] = []
        already = len(run.new_rows)
        polled = failed = waiting = 0
        try:
            for address in wallets:
                try:
                    record, deferred, bad = await self._poll_wallet(address, polls.get(address), now, run)
                except HostBlocked as exc:
                    run.notes.append(
                        _blocked(exc, f"polling round stopped after {polled} of {len(wallets)} wallets")
                    )
                    break
                except (HTTPError, pm.PolymarketError) as exc:
                    failed += 1
                    run.stats.errors += 1
                    self.log.warning("poll of %s failed: %s", address, _error_text(exc))
                    continue
                polled += 1
                polls[address] = record
                waiting += deferred
                unreadable.extend(bad)
        finally:
            self.store.kv_set(KV_POLLS, polls)
            self._count_unreadable(unreadable, now, run)
        if not wallets:
            run.notes.append("no wallet to poll: the tracked list is empty")
            return
        stored_now = run.new_rows[already:]
        history = sum(1 for row in stored_now if row["is_backfill"])
        text = f"polled {polled} of {_plural(len(wallets), 'wallet')}"
        if failed:
            text += f" ({failed} failed)"
        text += (
            f": {_plural(len(stored_now), 'new fill')} ({len(stored_now) - history} live, {history} history)"
        )
        if waiting:
            text += f", {waiting} waiting for their outcome index"
        run.notes.append(text)

    async def _poll_wallet(
        self, address: str, last: Any, now: datetime, run: _Run
    ) -> tuple[dict[str, Any], int, list[tuple[str, str]]]:
        """Poll one wallet and store its new fills -> ``(poll record, rows deferred, unreadable rows)``.

        Cold (no successful poll, or the last one older than the window): start = now - window, and
        every row is history. Warm: start = last successful poll - 120 s (or earlier, to re-read a
        deferred row); a new row is live unless it is older than the window when first seen. A row
        whose outcome index stays unknown after the token lookup is not stored: it is deferred while
        it is younger than the window, and counted as unreadable after that. Raises the request
        errors of :func:`~insiderdesk.sources.polymarket.wallet_fills`.
        """
        window = int(self.settings.whale_window_seconds)
        now_ts = int(now.timestamp())
        at = parse_iso(last.get("at")) if isinstance(last, dict) else None
        cold = at is None or (now - at).total_seconds() > window
        if at is None or cold:
            start = now_ts - window
        else:
            start = int(at.timestamp()) - POLL_OVERLAP_SECONDS
            resume = last.get("resume_from") if isinstance(last, dict) else None
            if isinstance(resume, int) and not isinstance(resume, bool):
                start = min(start, resume)
        result = await pm.wallet_fills(self.http, address, start=max(start, 0), limit=POLL_PAGE_LIMIT)
        unreadable = [(row.key, row.reason) for row in result.unreadable]
        own: list[pm.Fill] = []
        for fill in result.fills:
            if fill.wallet == address:
                own.append(fill)
            else:
                unreadable.append((f"unreadable:{fill.ext_id}", "other_wallet"))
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
                unreadable.append((f"unreadable:{fill.ext_id}", "outcome_conflict"))
            elif fill.timestamp >= now_ts - window:
                deferred.append(fill)
            else:
                unreadable.append((f"unreadable:{fill.ext_id}", "outcome_unknown"))
        new_ids = self.store.save_whale_trades(
            [self._trade_row(fill, history=cold or now_ts - fill.timestamp > window) for fill in ready]
        )
        stored = self._rows(new_ids)
        run.new_rows.extend(stored)
        self._remember_pending(stored)
        resume_from = min(fill.timestamp for fill in deferred) if deferred else None
        return {"at": iso(now), "resume_from": resume_from}, len(deferred), unreadable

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

    def _count_unreadable(self, unreadable: Sequence[tuple[str, str]], now: datetime, run: _Run) -> None:
        """Count each unreadable row once (by its stable key) in ``RunStats.unparsed`` and in the
        per-reason totals that ``describe()`` shows."""
        stored = self.store.kv_get(KV_UNREADABLE)
        record: dict[str, Any] = stored if isinstance(stored, dict) else {}
        seen: dict[str, str] = {}
        for key, stamp in (record.get("seen") or {}).items():
            age = _age(stamp, now) if isinstance(stamp, str) else None
            if age is not None and age <= UNREADABLE_KEEP_SECONDS:
                seen[key] = stamp
        reasons: dict[str, int] = dict(record.get("by_reason") or {})
        fresh = 0
        for key, reason in unreadable:
            if key in seen:
                continue
            seen[key] = iso(now)
            reasons[reason] = reasons.get(reason, 0) + 1
            fresh += 1
        run.stats.unparsed += fresh
        if fresh or seen != record.get("seen"):
            self.store.kv_set(KV_UNREADABLE, {"seen": seen, "by_reason": reasons})

    # -- clusters (rules C to G) ------------------------------------------------------------------------
    async def _cluster_pass(self, now: datetime, run: _Run) -> None:
        """Recompute every open cluster (it absorbs new fills inside its window), then look for new
        clusters among the not-yet-clustered fills of the conditions that got new buys since the last
        completed pass. A cluster's kv record is written before any of its rows is marked, so that a
        restart finds every cluster a row names and never builds one twice; the conditions to search
        stay in kv until a pass completes, so that a run cut short never leaves new buys unsearched."""
        stored = self.store.kv_get(KV_CLUSTERS)
        clusters: dict[str, dict[str, Any]] = dict(stored) if isinstance(stored, dict) else {}
        try:
            for key in [key for key, record in clusters.items() if not record.get("closed")]:
                await self._update_cluster(key, clusters[key], now, run)
            for cluster in self._discover():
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
            self.store.kv_set(KV_PENDING, {})
        finally:
            for key in [key for key, record in clusters.items() if record.get("closed")]:
                age = _age(clusters[key].get("closed_at"), now)
                if age is None or age > CLOSED_KEEP_SECONDS:
                    del clusters[key]
            self.store.kv_set(KV_CLUSTERS, clusters)

    def _remember_pending(self, rows: Iterable[Mapping[str, Any]]) -> None:
        """Note the conditions of newly stored buys (kv) until a cluster pass has searched them."""
        pending = self._pending()
        changed = False
        for row in rows:
            record = self._record(row)
            if record is None or record.side != "BUY" or record.combo or record.outcome_index is None:
                continue
            if record.ts < pending.get(record.condition_id, record.ts + 1):
                pending[record.condition_id] = record.ts
                changed = True
        if changed:
            self.store.kv_set(KV_PENDING, pending)

    def _pending(self) -> dict[str, int]:
        stored = self.store.kv_get(KV_PENDING)
        return {
            str(condition_id): first
            for condition_id, first in (stored if isinstance(stored, dict) else {}).items()
            if isinstance(first, int) and not isinstance(first, bool)
        }

    def _discover(self) -> list[Cluster]:
        """New clusters (rule D) on every condition with new buys not yet searched: windows that can
        hold one of those buys, over the not-yet-clustered fills of the condition."""
        rules = ClusterRules.from_settings(self.settings)
        found: list[Cluster] = []
        for condition_id, first in sorted(self._pending().items()):
            since = first - rules.window
            rows = self.store.whale_trades(condition_id=condition_id, since=_utc(since), limit=TRADES_LIMIT)
            records = [record for record in (self._record(row) for row in rows) if record is not None]
            found.extend(find_clusters(records, rules, since=since))
        return found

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
        closing = int(now.timestamp()) > int(record["closes_ts"])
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
        self.store.execute(
            "UPDATE whale_trades SET details = ? WHERE id = ?",
            (json.dumps(details, separators=(",", ":"), sort_keys=True, default=str), int(row["id"])),
        )

    def _dispose(
        self,
        ids: Iterable[int],
        disposition: str,
        reason: str | None,
        rows: dict[int, dict[str, Any]],
        run: _Run,
    ) -> None:
        """Set one disposition on rows that do not have it yet; count live rows upgraded to kept."""
        changed = [
            i for i in ids if (rows[i]["disposition"], rows[i]["kill_reason"]) != (disposition, reason)
        ]
        if not changed:
            return
        for i in changed:
            if disposition == KEPT and not rows[i]["is_backfill"]:
                run.upgraded.add(i)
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
        refreshed with ``onchain_verified`` false. It is checked again at the next run while open."""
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
            run.stats.errors += 1
            wrong = [i for i in netting if _onchain(rows[i]).get("verdict") is False]
            self._dispose(members + wrong, ERROR, None, rows, run)
            for i in members + wrong:
                self._note(rows[i], cluster_note=f"cluster {key} not emitted: {reason}")
            self.log.warning("cluster %s not emitted: %s", key, reason)
            if record.get("signal_id") is None:
                return
        else:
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
        """Fill ``RunStats`` from what the run stored and decided, and write its one-line note."""
        stats = run.stats
        live = [int(row["id"]) for row in run.new_rows if not row["is_backfill"]]
        stats.scanned = len(live)
        for row in self._rows(live):
            if row["disposition"] == KILLED:
                stats.killed += 1
                if row["kill_reason"]:
                    stats.kill_reasons[row["kill_reason"]] = stats.kill_reasons.get(row["kill_reason"], 0) + 1
        stats.kept = len(run.upgraded)
        stored = self.store.kv_get(KV_CLUSTERS)
        clusters = stored if isinstance(stored, dict) else {}
        still_open = sum(1 for item in clusters.values() if isinstance(item, dict) and not item.get("closed"))
        if still_open or stats.signals or run.refreshed:
            created = _plural(stats.signals, "new signal")
            run.notes.append(f"clusters: {still_open} open, {created}, {run.refreshed} refreshed")
        if stats.unparsed:
            run.notes.append(f"{_plural(stats.unparsed, 'unreadable row')} counted")
        if stats.signals or run.refreshed:
            self.ctx.notify()
        stats.note = "; ".join(run.notes) or "nothing to do"

    # -- terminal and doctor (rule H) -------------------------------------------------------------------
    def describe(self) -> dict[str, object]:
        """What is watched, with which thresholds, and the last build record of the tracked list."""
        s = self.settings
        build = self.store.kv_get(KV_BUILD)
        clusters = self.store.kv_get(KV_CLUSTERS)
        unreadable = self.store.kv_get(KV_UNREADABLE)
        built = isinstance(build, dict) and bool(build.get("built_at"))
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
            "tracked": len(self.store.tracked_whales()),
            "build": build if built else None,
            "build_summary": build_summary(build) if isinstance(build, dict) and built else "not built yet",
            "open_clusters": sum(
                1
                for item in (clusters if isinstance(clusters, dict) else {}).values()
                if not item.get("closed")
            ),
            "unreadable_rows": (unreadable or {}).get("by_reason", {})
            if isinstance(unreadable, dict)
            else {},
        }

    async def doctor(self) -> list[Check]:
        """The Data API lag, one leaderboard page, the RPC endpoint when confirmation is on, and the
        last build record. Reads only: no signal and no record is written."""
        return [
            await self._status_check(),
            await self._board_check(),
            await self._rpc_check(),
            self._build_check(),
        ]

    async def _status_check(self) -> Check:
        name = "Polymarket Data API"
        try:
            status = await pm.status(self.http)
        except HostBlocked as exc:
            return Check(name, False, f"refused or cooling down ({exc.retry_in:.0f} s)")
        except (HTTPError, pm.PolymarketError) as exc:
            return Check(name, False, f"status not read: {_error_text(exc)}")
        lag = int(status["lag_seconds"])
        if lag > STATUS_DEGRADED_SECONDS:
            return Check(
                name, False, f"source degraded: serving {lag} s behind the chain, clusters may be late"
            )
        return Check(name, True, f"serving {lag} s behind the chain")

    async def _board_check(self) -> Check:
        rules = ListRules.from_settings(self.settings)
        try:
            rows, _ = await pm.leaderboard_page(self.http, period=rules.period, limit=DOCTOR_BOARD_LIMIT)
        except HostBlocked as exc:
            return Check("leaderboard", False, f"refused or cooling down ({exc.retry_in:.0f} s)")
        except (HTTPError, pm.PolymarketError) as exc:
            return Check("leaderboard", False, f"not read: {_error_text(exc)}")
        walk = select_tracked(
            rows, {}, replace(rules, top_n=len(rows), active_days=0), self.ctx.now(), can_probe=False
        )
        return Check(
            "leaderboard",
            True,
            f"{rules.period} profit board answered: first {len(rows)} rows, {walk.skipped['artifact']} "
            f"zero-volume artefacts, {walk.skipped['market_maker']} below the profit-per-share minimum",
        )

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
        return Check(
            "tracked list", bool(build.get("tracked")) and not build.get("last_failure"), build_summary(build)
        )


def _details(row: Mapping[str, Any]) -> dict[str, Any]:
    details = row.get("details")
    return details if isinstance(details, dict) else {}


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
    if probes.get("stale_answers"):
        text += f"; {probes['stale_answers']} decided on probe answers older than a day"
    if not build.get("complete"):
        text += "; incomplete (probe budget reached): continued at the next run"
    elif build.get("board_ran_out"):
        text += "; the board ran out before WHALE_TOP_N"
    failure = build.get("last_failure")
    if isinstance(failure, dict):
        text += f"; the last refresh failed at {failure.get('at')}: {failure.get('error')}"
    return text
