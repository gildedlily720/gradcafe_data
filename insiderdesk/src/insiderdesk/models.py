"""Shared vocabulary: sources, dispositions, kill reasons and the records bots exchange.

The funnel the terminal shows ("scanned -> noise killed -> candidates -> alerts") is computed from
these records, so every official record a bot looks at ends in exactly one disposition, and every
kill carries a reason from :data:`KILL_REASONS`.

Two levels are tracked:

* :class:`Filing` - one official document (a Form 4, a PTR). The unit of "filings scanned".
* :class:`Transaction` - one row inside it. A filing is *kept* when at least one row survives.

Whale fills are stored in their own table (see ``store.py``); a fill is the unit there.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# --- sources ------------------------------------------------------------------------------------
SRC_FORM4 = "form4"
SRC_HOUSE = "house_ptr"
SRC_SENATE = "senate_ptr"
SRC_POLYMARKET = "polymarket"
SOURCES = (SRC_FORM4, SRC_HOUSE, SRC_SENATE, SRC_POLYMARKET)
SOURCE_LABELS = {
    SRC_FORM4: "SEC Form 4",
    SRC_HOUSE: "House PTR",
    SRC_SENATE: "Senate PTR",
    SRC_POLYMARKET: "Polymarket fill",
}

# --- bots ---------------------------------------------------------------------------------------
BOT_FORM4 = "form4"
BOT_CONGRESS = "congress"
BOT_WHALES = "whales"
BOT_CONVERGENCE = "convergence"
BOT_BRIEF = "brief"
BOTS = (BOT_FORM4, BOT_CONGRESS, BOT_WHALES, BOT_CONVERGENCE, BOT_BRIEF)
BOT_TITLES = {
    BOT_FORM4: "FORM 4 WATCH",
    BOT_CONGRESS: "CONGRESS RADAR",
    BOT_WHALES: "WHALE TRACKER",
    BOT_CONVERGENCE: "CONVERGENCE",
    BOT_BRIEF: "BRIEF",
}

# --- dispositions -------------------------------------------------------------------------------
KEPT = "kept"  # survived the bot's hard filter (still has to clear CONVERGENCE)
KILLED = "killed"  # noise, with a kill_reason
UNPARSED = "unparsed"  # official record exists but could not be read (e.g. a scanned paper PTR)
ERROR = "error"  # fetch/parse failed; will be retried
DISPOSITIONS = (KEPT, KILLED, UNPARSED, ERROR)

# --- signal kinds -------------------------------------------------------------------------------
KIND_INSIDER_BUY = "insider_buy"
KIND_CONGRESS_TRADE = "congress_trade"
KIND_WHALE_CLUSTER = "whale_cluster"
SIGNAL_KINDS = (KIND_INSIDER_BUY, KIND_CONGRESS_TRADE, KIND_WHALE_CLUSTER)

DIR_BUY = "buy"
DIR_SELL = "sell"
DIR_OTHER = "other"

# What a congressional trade did, in the report's own terms. ``direction`` is the side the trade
# takes on the stock, so a put bought is ``sell``; these words say what was actually done.
PTR_PUT_BETS = {True: "a bet on a fall", False: "a bet against a fall"}  # keyed by "bought"


def ptr_trade(details: dict[str, Any], direction: str | None) -> tuple[bool, str, str | None]:
    """``(bought, instrument, bet)`` for a ``congress_trade`` signal.

    ``bought`` is whether the member bought (else sold), read from ``details["tx_type"]``; for a
    record without it, from the direction, swapped back for a put. ``instrument`` is ``"stock"``,
    ``"call option"``, ``"put option"``, ``"option"`` (call or put not recorded) or
    ``"stock/option"`` (no asset type recorded). ``bet`` is the side a put takes on the stock, else
    ``None``.
    """
    kind = details.get("option_kind") if details.get("asset_type") == "option" else None
    tx = details.get("tx_type")
    if tx == "purchase":
        bought = True
    elif tx in ("sale_full", "sale_partial"):
        bought = False
    else:
        bought = (direction == DIR_BUY) != (kind == "put")
    asset = details.get("asset_type")
    if asset == "option":
        instrument = f"{kind} option" if kind in ("call", "put") else "option"
    else:
        instrument = "stock" if asset == "stock" else "stock/option"
    return bought, instrument, PTR_PUT_BETS[bought] if kind == "put" else None


# --- kill reasons -------------------------------------------------------------------------------
# code -> human label shown in the terminal. Codes are stable: they are stored in the database.
KILL_REASONS: dict[str, str] = {
    # FORM 4 WATCH (row level unless noted)
    "f4_grant_award": "Stock grant / award (code A)",
    "f4_sale": "Sale (code S)",
    "f4_option_exercise": "Option exercise or conversion (codes M, X, C, O)",
    "f4_tax_withholding": "Shares withheld for tax or exercise price (code F)",
    "f4_gift": "Gift (code G)",
    "f4_other_code": "Other non-purchase transaction code",
    "f4_derivative": "Derivative security (options, warrants, RSUs), not a stock purchase",
    "f4_disposition": "Code P reported as a disposition, not an acquisition",
    "f4_plan_10b5_1": "Made under a Rule 10b5-1 trading plan",
    "f4_not_open_market": (
        "Not an open-market buy: an offering, placement or plan by its footnotes, or an issuer with no "
        "trading symbol"
    ),
    "f4_no_price": "Purchase without a usable share count or price",
    "f4_below_threshold": "Open-market purchase below the dollar threshold",
    "f4_no_transactions": "No transactions reported (holdings only)",
    "f4_amendment_duplicate": "Purchase already recorded (a 4/A and its original report it twice)",
    "f4_unreadable": (
        "Filing could not be read (missing or malformed ownership XML, or still unavailable after "
        "repeated attempts)"
    ),
    # CONGRESS RADAR (row level unless noted)
    "ptr_non_equity_asset": (
        "Not a stock or option by the report's own type (bond, Treasury, fund, private company, crypto, "
        "other)"
    ),
    "ptr_fund_or_etf": "Fund or ETF, not a single company (typed as a stock or option)",
    "ptr_exchange": "Exchange / corporate action, not a market trade",
    "ptr_below_min_amount": "Amount range below the minimum",
    "ptr_no_ticker": "Security could not be identified (no ticker)",
    "ptr_not_member": "Filer was not a member of Congress when the trade was made",
    "ptr_amendment_duplicate": "Trade already recorded, repeated or corrected by an amendment",
    "ptr_paper_unparsed": "Paper filing (scanned image): cannot be read automatically",
    "ptr_no_transactions": "Report lists no transactions",
    "ptr_unreadable_row": (
        "Row could not be read reliably (type, date or amount missing or inconsistent, or an option not "
        "said to be a call or a put)"
    ),
    # WHALE TRACKER (fill level)
    "pm_not_buy": "Not a buy (sell or non-trade activity)",
    "pm_dust": "Inside a cluster's window, but the wallet's net buying there is below the minimum",
    "pm_excluded_market": "Market not tracked (combination bet, recurring intraday market, or about to end)",
    "pm_no_cluster": "Fewer tracked wallets bought this outcome inside the window than required",
    "pm_resolved": "Market already resolved or closed",
    "pm_unreadable_row": (
        "Feed row could not be read (unknown field, malformed value, another wallet's row, or an outcome "
        "never identified)"
    ),
    # CONVERGENCE (signal level)
    "score_below_threshold": "Convergence score below the threshold",
    "stale_at_first_sight": (
        "Too old to brief when scored: past the alert age limit (a backlog, or a late re-score)"
    ),
    "duplicate_recent_alert": (
        "Held back as a repeat of another signal on the same subject inside the cool-down"
    ),
    "score_error": "Could not be scored or briefed (malformed signal)",
}


def kill_label(code: str | None) -> str:
    if not code:
        return ""
    return KILL_REASONS.get(code, code)


# --- records ------------------------------------------------------------------------------------
@dataclass
class Transaction:
    """One row of a filing, normalised across sources.

    ``value`` is exact dollars when the source discloses it (Form 4: shares x price); congressional
    reports disclose only a range, carried in ``amount_min`` / ``amount_max`` (max None = open-ended).
    """

    seq: int
    tx_code: str  # Form 4: P,S,A,M,F,G,...  PTR: purchase, sale_full, sale_partial, exchange
    direction: str  # DIR_BUY | DIR_SELL | DIR_OTHER
    disposition: str  # KEPT | KILLED
    kill_reason: str | None = None
    actor: str | None = None  # reporting owner / member
    actor_id: str | None = None  # CIK / bioguide id
    actor_role: str | None = None  # "CEO", "Director", "10% Owner" / "Rep. CA-11", "Sen. GA"
    ticker: str | None = None
    asset_name: str | None = None
    asset_type: str | None = None  # Form 4 security title / PTR asset type code
    tx_date: str | None = None  # YYYY-MM-DD
    shares: float | None = None
    price: float | None = None
    value: float | None = None
    amount_min: float | None = None
    amount_max: float | None = None
    owner: str | None = None  # Form 4: D / I ; PTR: self, spouse, joint, child
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Filing:
    """One official document scanned by a bot, with its parsed rows."""

    source: str  # SRC_*
    ext_id: str  # accession number / House DocID / Senate report uuid
    url: str  # official link a human can open
    actor: str  # reporting owner(s) / member name
    disposition: str  # KEPT | KILLED | UNPARSED | ERROR
    kill_reason: str | None = None
    actor_id: str | None = None
    subject: str | None = None  # issuer ticker (Form 4)
    subject_name: str | None = None  # issuer name (Form 4)
    form_type: str | None = None  # "4", "4/A", "PTR", "PTR/A", "PTR-paper"
    published_at: str | None = None  # UTC ISO: when the source made it public
    is_backfill: bool = False  # loaded as startup context; never alerted
    transactions: list[Transaction] = field(default_factory=list)
    payload: dict[str, Any] = field(default_factory=dict)

    def kept_transactions(self) -> list[Transaction]:
        return [t for t in self.transactions if t.disposition == KEPT]


@dataclass
class Signal:
    """A candidate event that survived a bot's hard filter and now goes to CONVERGENCE."""

    kind: str  # KIND_*
    key: str  # stable de-duplication key, unique per kind
    bot: str  # BOT_*
    subject: str  # ticker, or Polymarket market slug
    subject_name: str  # issuer name / market question
    actor: str  # who: insider, member, or "N wallets"
    direction: str  # DIR_BUY | DIR_SELL
    official_url: str  # the filing (or transaction) a human can verify
    actor_role: str | None = None
    amount_usd: float | None = None  # exact size when known
    amount_min: float | None = None  # disclosed range (congress)
    amount_max: float | None = None
    quantity: float | None = None  # shares / outcome tokens
    entry_price: float | None = None  # price paid per share / per outcome token
    event_time: str | None = None  # when the trade happened (date or UTC ISO)
    published_at: str | None = None  # when it became public (UTC ISO)
    is_backfill: bool = False
    filing_ids: list[int] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class ScoreComponent:
    code: str  # stable id, e.g. "cluster"
    points: float  # may be negative (penalty)
    reason: str  # human-readable evidence, shown in the brief and the terminal


@dataclass
class Score:
    total: float  # clamped to 0..100
    components: list[ScoreComponent]
    threshold: float
    rubric_version: str
    evidence: dict[str, Any] = field(default_factory=dict)  # what the store knew when it was scored
    # A veto component (the claim no longer holds: a dissolved cluster, fills the chain contradicts)
    # holds the total at 0 and fails the signal whatever the threshold.
    vetoed: bool = False

    @property
    def passed(self) -> bool:
        return not self.vetoed and self.total >= self.threshold

    def to_dict(self) -> dict[str, Any]:
        out = {
            "total": self.total,
            "threshold": self.threshold,
            "passed": self.passed,
            "rubric_version": self.rubric_version,
            "components": [asdict(c) for c in self.components],
            "evidence": self.evidence,
        }
        if self.vetoed:
            out["vetoed"] = True
        return out


@dataclass
class RunStats:
    """What one bot run did; persisted to ``bot_runs`` and shown per bot in the terminal."""

    scanned: int = 0  # new official records examined
    kept: int = 0
    killed: int = 0
    unparsed: int = 0
    errors: int = 0
    signals: int = 0  # new signals emitted (source bots) / scored (convergence) / sent (brief)
    requests: int = 0  # HTTP requests made
    note: str = ""
    kill_reasons: dict[str, int] = field(default_factory=dict)

    def count(self, filing: Filing) -> None:
        self.scanned += 1
        if filing.disposition == KEPT:
            self.kept += 1
        elif filing.disposition == KILLED:
            self.killed += 1
            if filing.kill_reason:
                self.kill_reasons[filing.kill_reason] = self.kill_reasons.get(filing.kill_reason, 0) + 1
        elif filing.disposition == UNPARSED:
            self.unparsed += 1
        else:
            self.errors += 1
