"""The scoring arithmetic. Pure functions: a signal row + evidence + rubric in, a Score out.

Every component that fires carries a plain-language reason. Those reasons are what the brief and
the terminal show, so a score is never a black box.
"""

from __future__ import annotations

import math
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any

from ..briefing import number, odds, percent, share_price
from ..models import (
    DIR_BUY,
    KIND_CONGRESS_TRADE,
    KIND_INSIDER_BUY,
    KIND_WHALE_CLUSTER,
    Score,
    ScoreComponent,
    ptr_trade,
)
from .evidence import Evidence
from .rubric import Rubric

ROLE_LABELS = {
    "ceo": "CEO",
    "cfo": "CFO",
    "chair": "Chair",
    "president": "President",
    "coo": "COO",
    "officer": "officer",
    "director": "director",
    "ten_percent_owner": "10% owner",
    "other": "other insider",
}
FUND_OR_SHELL_SIC = {"6726", "6770"}  # unit investment trusts / closed-end funds; blank-check companies


# The short forms of money, largest first: (from, divided by, suffix, rounded to).
MONEY_UNITS = (
    (Decimal(1_000_000_000), Decimal(1_000_000_000), "B", Decimal("0.01")),
    (Decimal(1_000_000), Decimal(1_000_000), "M", Decimal("0.01")),
    (Decimal(10_000), Decimal(1_000), "K", Decimal(1)),
    (Decimal(0), Decimal(1), "", Decimal(1)),
)


def money(value: float | None, *, floor: bool = False) -> str:
    """Dollars in short form: $950, $9,999, $250K, $1.25M, $3.40B. The unit is chosen after
    rounding, so 999,500 reads $1.00M, not $1000K. With ``floor`` the figure is cut, never rounded
    up: a reason then never shows an amount past the tier boundary it was scored against."""
    amount = number(value)
    if amount is None:
        return "n/a"
    mode = ROUND_DOWN if floor else ROUND_HALF_UP
    size = abs(Decimal(repr(amount)))
    unit = next(i for i, (start, *_) in enumerate(MONEY_UNITS) if size >= start)
    shown = (size / MONEY_UNITS[unit][1]).quantize(MONEY_UNITS[unit][3], rounding=mode)
    if unit > 0 and shown * MONEY_UNITS[unit][1] >= MONEY_UNITS[unit - 1][0]:
        unit -= 1  # rounding reached the next unit up: 999,999 is $1.00M
        shown = (size / MONEY_UNITS[unit][1]).quantize(MONEY_UNITS[unit][3], rounding=mode)
    suffix = MONEY_UNITS[unit][2]
    sign = "-" if amount < 0 and shown else ""
    return f"${sign}{shown:,}{suffix}" if not suffix else f"${sign}{shown}{suffix}"


def _dollars(value: Any) -> str:
    """Whole dollars, cut rather than rounded, as a disclosed range is printed: $15,001."""
    amount = number(value)
    return "n/a" if amount is None else f"${math.trunc(amount):,}"


def _tier_min(tiers: list[dict[str, Any]], value: float) -> dict[str, Any] | None:
    for tier in tiers:
        if value >= float(tier["min"]):
            return tier
    return None


def _tier_max(tiers: list[dict[str, Any]], value: float) -> dict[str, Any] | None:
    for tier in tiers:
        if value <= float(tier["max"]):
            return tier
    return None


# Components that say the signal's claim no longer holds. Any one of them holds the total at 0 and
# fails the signal whatever the threshold or the other components (Score.vetoed): their -100 alone
# would leave a very strong cluster (up to 112 points before the cap) above a low threshold.
VETO_CODES = frozenset({"dissolved", "contradicted_on_chain"})


def _finish(components: list[ScoreComponent], rubric: Rubric) -> Score:
    components = [c for c in components if c.points != 0 or c.code == "base"]
    total = sum(c.points for c in components)
    vetoed = any(c.code in VETO_CODES for c in components)
    return Score(
        total=0.0 if vetoed else float(max(0.0, min(100.0, round(total, 1)))),
        components=components,
        threshold=rubric.threshold,
        rubric_version=rubric.version,
        vetoed=vetoed,
    )


def _names(members, limit: int = 4, show=lambda m: m.name) -> str:
    shown = [show(m) for m in members[:limit]]
    more = len(members) - len(shown)
    return ", ".join(shown) + (f" +{more} more" if more > 0 else "")


# --- FORM 4 WATCH -----------------------------------------------------------------------------------
def score_insider_buy(signal: dict[str, Any], evidence: Evidence, rubric: Rubric) -> Score:
    r = rubric.insider_buy
    d = signal.get("details") or {}
    out: list[ScoreComponent] = [
        ScoreComponent(
            "base", float(r.get("base", 0)), "open-market cash purchase (code P), not a grant, not a plan"
        )
    ]

    amount = float(signal.get("amount_usd") or 0.0)
    tier = _tier_min(r["size"], amount)
    if tier:
        out.append(
            ScoreComponent(
                "size",
                float(tier["points"]),
                f"{money(amount, floor=True)} paid ({money(tier['min'])}+ tier)",
            )
        )

    role = str(d.get("role_class") or "other")
    points = float(r["role"].get(role, 0))
    title = signal.get("actor_role") or ROLE_LABELS.get(role, role)
    out.append(ScoreComponent("role", points, f"buyer is {title}"))

    n = evidence.cluster_size
    tier = _tier_min(r["cluster"], n)
    if tier:
        who = _names(evidence.cluster, show=lambda m: f"{m.name} {money(m.usd)}")
        out.append(
            ScoreComponent(
                "cluster", float(tier["points"]),
                f"{n} insiders bought within {evidence.cluster_window_days} days: {who}",
            )
        )  # fmt: skip

    conviction = r.get("conviction") or {}
    if d.get("new_position"):
        out.append(
            ScoreComponent(
                "conviction",
                float(conviction.get("new_position", 0)),
                "first reported holding: a new position",
            )
        )
    elif d.get("holding_increase_pct") is not None:
        pct = float(d["holding_increase_pct"])
        tier = _tier_min(conviction.get("tiers") or [], pct)
        if tier:
            out.append(
                ScoreComponent("conviction", float(tier["points"]), f"holding increased {percent(pct)}")
            )

    if d.get("late") is True:
        days = d.get("business_days_to_file")
        first, last = d.get("first_tx_date"), d.get("last_tx_date")
        # The days count from the earliest judged purchase, the late one (a purchase the filer
        # marked as reported early is not judged): name it when there are several.
        start = d.get("counted_from") or first
        trade = f"the purchase of {start}" if start and last and first != last else "the trade"
        out.append(
            ScoreComponent(
                "late",
                float(r.get("late", 0)),
                f"filed late ({days} business days after {trade}; 2 allowed)",
            )
        )
    elif d.get("late") is False:
        out.append(
            ScoreComponent("timely", float(r.get("timely", 0)), "filed within the 2 business days allowed")
        )

    if evidence.overlap:
        who = _names(evidence.overlap)
        if evidence.overlap_committee_match:
            out.append(
                ScoreComponent(
                    "congress_committee_overlap", float(r.get("congress_committee_overlap", 0)),
                    f"member of Congress on a committee with jurisdiction also disclosed buying: {who}",
                )
            )  # fmt: skip
        else:
            out.append(
                ScoreComponent(
                    "congress_overlap",
                    float(r.get("congress_overlap", 0)),
                    f"member of Congress also disclosed buying: {who}",
                )
            )

    pen = r.get("penalties") or {}
    if d.get("is_entity"):
        out.append(
            ScoreComponent(
                "entity_owner", float(pen.get("entity_owner", 0)), "buyer is a fund or company, not a person"
            )
        )
    cautions = [f for f in (d.get("footnote_flags") or []) if f in {"offering_hint", "plan_hint"}]
    if cautions:
        out.append(
            ScoreComponent(
                "footnote_caution",
                float(pen.get("footnote_caution", 0)),
                "footnotes hint at an offering, placement or plan",
            )
        )
    price = signal.get("entry_price")
    if price is not None and 0 < float(price) < 1.0:
        out.append(
            ScoreComponent(
                "penny_stock",
                float(pen.get("penny_stock", 0)),
                f"paid {share_price(price)} a share (under $1)",
            )
        )
    if str(d.get("sic") or "") in FUND_OR_SHELL_SIC:
        out.append(
            ScoreComponent(
                "fund_or_shell",
                float(pen.get("fund_or_shell", 0)),
                f"issuer is a fund or blank-check company (SIC {d.get('sic')})",
            )
        )
    return _finish(out, rubric)


# --- CONGRESS RADAR ---------------------------------------------------------------------------------
def score_congress_trade(signal: dict[str, Any], evidence: Evidence, rubric: Rubric) -> Score:
    r = rubric.congress_trade
    d = signal.get("details") or {}
    # ``direction`` is the side the trade takes on the stock (a put bought is a sell); the words
    # say what the member actually did.
    is_buy = signal.get("direction") == DIR_BUY
    bought, instrument, bet = ptr_trade(d, signal.get("direction"))
    act = ("purchase" if bought else "sale") + (f" ({bet})" if bet else "")
    out: list[ScoreComponent] = [
        ScoreComponent(
            "base",
            float(r["base"].get("buy" if is_buy else "sell", 0)),
            f"{instrument} {act} by a member of Congress, from the official report",
        )
    ]

    low = float(signal.get("amount_min") or 0.0)
    tier = _tier_min(r["amount"], low)
    if tier:
        high = signal.get("amount_max")
        rng = f"{_dollars(low)}+" if high is None else f"{_dollars(low)}-{_dollars(high)}"
        out.append(ScoreComponent("amount", float(tier["points"]), f"disclosed range {rng}"))

    match = d.get("committee_match") or {}
    level = match.get("level")
    committee = match.get("committee_name") or match.get("committee") or "committee"
    if level == "specific":
        why = match.get("why") or f"jurisdiction over {match.get('sector', 'the sector')}"
        out.append(
            ScoreComponent(
                "committee", float(r["committee"].get("specific", 0)), f"sits on {committee}: {why}"
            )
        )
        if match.get("chair_or_ranking"):
            out.append(
                ScoreComponent(
                    "committee_rank",
                    float(r["committee"].get("chair_or_ranking", 0)),
                    f"{match.get('title') or 'chair / ranking member'} of {committee}",
                )
            )
    elif level == "broad":
        out.append(
            ScoreComponent(
                "committee",
                float(r["committee"].get("broad", 0)),
                f"sits on {committee} (economy-wide jurisdiction)",
            )
        )

    if d.get("leadership"):
        out.append(
            ScoreComponent(
                "leadership", float(r.get("leadership", 0)), f"chamber leadership: {d['leadership']}"
            )
        )

    n = evidence.cluster_size
    tier = _tier_min(r["cluster"], n)
    if tier:
        days, names = evidence.cluster_window_days, _names(evidence.cluster)
        if evidence.cluster_has_puts:
            side = "a purchase, or a put sold" if is_buy else "a sale, or a put bought"
            what = f"{n} members on the same side within {days} days ({side}): {names}"
        else:
            what = f"{n} members {'bought' if is_buy else 'sold'} within {days} days: {names}"
        out.append(ScoreComponent("cluster", float(tier["points"]), what))

    lag = d.get("lag_days")
    if lag is not None:
        lag = int(lag)
        tier = _tier_max(r["freshness"], lag)
        if tier is not None:
            out.append(
                ScoreComponent("freshness", float(tier["points"]), f"disclosed {lag} days after the trade")
            )
        else:
            out.append(
                ScoreComponent(
                    "late", float(r.get("late", 0)), f"disclosed {lag} days after the trade (45 allowed)"
                )
            )

    owner = str(d.get("owner") or "")
    if owner in r["owner"]:
        out.append(ScoreComponent("owner", float(r["owner"][owner]), f"owner: {owner}"))

    if bought and instrument == "call option":
        out.append(
            ScoreComponent(
                "option", float(r.get("option", 0)), "call option bought (a leveraged bet on a rise)"
            )
        )

    if is_buy and evidence.overlap:
        who = _names(evidence.overlap, show=lambda m: f"{m.name} {money(m.usd)}")
        out.append(
            ScoreComponent(
                "insider_overlap",
                float(r.get("insider_overlap", 0)),
                f"insider open-market buying at the issuer: {who}",
            )
        )
    return _finish(out, rubric)


# --- WHALE TRACKER ----------------------------------------------------------------------------------
def _list_rank(wallet: dict[str, Any]) -> int | None:
    """A wallet's place among the tracked wallets (1 = most profitable).

    ``list_rank`` is that place. ``rank`` is the wallet's rank on Polymarket's own board, which is
    the same number only while nobody above it was skipped as dormant or as a market maker; it is
    the fallback for records that carry no ``list_rank``.
    """
    for key in ("list_rank", "rank"):
        value = wallet.get(key)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def score_whale_cluster(signal: dict[str, Any], evidence: Evidence, rubric: Rubric) -> Score:
    r = rubric.whale_cluster
    d = signal.get("details") or {}
    wallets = d.get("wallets") or []
    n = int(d.get("wallet_count") or len(wallets))
    window = int(d.get("window_seconds") or 0)
    out: list[ScoreComponent] = [
        ScoreComponent(
            "base",
            float(r.get("base", 0)),
            f"{n} tracked wallets bought the same outcome within {window // 60} minutes",
        )
    ]

    tier = _tier_min(r["wallets"], n)
    if tier:
        out.append(ScoreComponent("wallets", float(tier["points"]), f"{n} wallets ({tier['min']}+ tier)"))

    amount = float(signal.get("amount_usd") or 0.0)
    tier = _tier_min(r["size"], amount)
    if tier:
        out.append(
            ScoreComponent("size", float(tier["points"]), f"{money(amount, floor=True)} net buying combined")
        )

    top10 = sum(1 for w in wallets if _list_rank(w) is not None and _list_rank(w) <= 10)
    rank = r.get("rank") or {}
    if top10 >= 2:
        out.append(
            ScoreComponent(
                "rank",
                float(rank.get("two_top10", 0)),
                f"{top10} of the wallets are among the 10 most profitable tracked wallets",
            )
        )
    elif top10 == 1:
        out.append(
            ScoreComponent(
                "rank",
                float(rank.get("one_top10", 0)),
                "one of the wallets is among the 10 most profitable tracked wallets",
            )
        )

    price = signal.get("entry_price")
    room = r.get("price_room") or {}
    if price is not None:
        price = float(price)
        info, near, long_shot = (
            room.get("informative") or {},
            room.get("near_certain") or {},
            room.get("long_shot") or {},
        )
        if near and price > float(near["above"]):
            out.append(
                ScoreComponent(
                    "price_room",
                    float(near["points"]),
                    f"entry {odds(price, rounding=ROUND_CEILING)}: outcome is already priced as near-certain",
                )
            )
        elif long_shot and price < float(long_shot["below"]):
            out.append(
                ScoreComponent(
                    "price_room",
                    float(long_shot["points"]),
                    f"entry {odds(price, rounding=ROUND_FLOOR)}: a long shot",
                )
            )
        elif info and float(info["low"]) <= price <= float(info["high"]):
            out.append(
                ScoreComponent(
                    "price_room", float(info["points"]), f"entry {odds(price)}: the outcome is still open"
                )
            )

    span = number(d.get("span_seconds"))
    tight = r.get("tight") or {}
    if span is not None and tight and span <= float(tight["within_seconds"]):
        out.append(ScoreComponent("tight", float(tight["points"]), f"cluster formed in {int(span)}s"))

    meaningful = r.get("every_wallet_meaningful") or {}
    if (
        wallets
        and meaningful
        and all(float(w.get("usd") or 0.0) >= float(meaningful["min_usd"]) for w in wallets)
    ):
        out.append(
            ScoreComponent(
                "meaningful",
                float(meaningful["points"]),
                f"every wallet is a net buyer of at least {money(meaningful['min_usd'])}",
            )
        )

    opposing = int((d.get("opposing") or {}).get("wallets") or 0)
    opp = r.get("opposing") or {}
    if opposing and opp:
        points = max(float(opp["floor"]), opposing * float(opp["per_wallet"]))
        out.append(
            ScoreComponent(
                "opposing", points, f"{opposing} tracked wallet(s) traded the other way in the window"
            )
        )

    liquidity = (d.get("market") or {}).get("liquidity")
    thin = r.get("thin_market") or {}
    if liquidity is not None and thin and float(liquidity) < float(thin["below_liquidity_usd"]):
        out.append(
            ScoreComponent(
                "thin_market",
                float(thin["points"]),
                f"thin market ({money(liquidity, floor=True)} liquidity)",
            )
        )

    # A cluster is recomputed while its window is open. When wallets sell out (or hedge with the
    # other outcome) it can fall below the number of wallets that made it a cluster at all.
    needed = d.get("min_wallets")
    dissolved = r.get("dissolved") or {}
    if needed is not None and dissolved and n < int(needed):
        out.append(
            ScoreComponent(
                "dissolved",
                float(dissolved["points"]),
                f"only {n} wallet(s) are still net buyers; a cluster needs {int(needed)}",
            )
        )

    # The chain contradicted the fills after the signal was emitted unconfirmed. WHALE TRACKER keeps
    # the facts the signal was emitted with and records onchain_verified=false; the signal can never
    # be briefed (a brief of it not sent yet is withdrawn; one already sent keeps its alert, with this
    # score on record).
    contradicted = r.get("contradicted_on_chain") or {}
    if contradicted and d.get("onchain_verified") is False:
        out.append(
            ScoreComponent(
                "contradicted_on_chain",
                float(contradicted["points"]),
                "the Polygon chain contradicts the fills this cluster was built from",
            )
        )
    return _finish(out, rubric)


SCORERS = {
    KIND_INSIDER_BUY: score_insider_buy,
    KIND_CONGRESS_TRADE: score_congress_trade,
    KIND_WHALE_CLUSTER: score_whale_cluster,
}


def score_signal(signal: dict[str, Any], evidence: Evidence, rubric: Rubric) -> Score:
    try:
        scorer = SCORERS[signal["kind"]]
    except KeyError as exc:
        raise ValueError(f"no scorer for signal kind {signal.get('kind')!r}") from exc
    return scorer(signal, evidence, rubric)
