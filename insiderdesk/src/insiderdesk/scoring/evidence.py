"""Evidence for CONVERGENCE, read from the store at scoring time.

Scoring a signal means asking the database what else is known about the same subject *right now*:
who else bought, on which dates, and whether another source corroborates it. Keeping this separate
from the scoring arithmetic keeps both testable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from ..config import Settings
from ..models import DIR_BUY, KEPT, SRC_FORM4, SRC_HOUSE, SRC_SENATE, Filing
from ..store import Store
from ..timeutil import parse_date

CONGRESS_OVERLAP_DAYS = 45  # how far back a congressional buy still corroborates an insider buy
INSIDER_OVERLAP_DAYS = 30  # how close an insider buy must be to corroborate a congressional buy


@dataclass
class ClusterMember:
    actor_id: str
    name: str
    role: str | None
    usd: float | None
    first_date: str | None
    last_date: str | None
    url: str | None = None
    amount_min: float | None = None
    amount_max: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class Evidence:
    """What the store knows around one signal. Unused fields stay at their defaults."""

    cluster: list[ClusterMember] = field(default_factory=list)  # includes the signal's own actor
    cluster_window_days: int = 0
    overlap: list[ClusterMember] = field(default_factory=list)  # corroboration from another source
    overlap_committee_match: bool = False
    cluster_has_puts: bool = False  # a congressional cluster includes a put (its side is not "bought")

    @property
    def cluster_size(self) -> int:
        return len(self.cluster)


def _window(event: str | None, days: int) -> tuple[str | None, str | None]:
    d = parse_date(event)
    if d is None:
        return None, None
    return (d - timedelta(days=days)).isoformat(), (d + timedelta(days=days)).isoformat()


class _Groups:
    """Union-find over reporting owners, used to merge owners that reported the same purchase."""

    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def insider_cluster(
    store: Store,
    *,
    issuer_cik: str | None,
    ticker: str | None,
    event_date: str | None,
    window_days: int,
    min_usd: float,
    own_actor_id: str | None,
) -> list[ClusterMember]:
    """Distinct insiders with open-market purchases in one issuer within ``window_days`` of the event.

    Eligible rows are code-P acquisitions that were either kept or killed only for being under the
    dollar threshold: a smaller co-buyer still counts toward a cluster, a 10b5-1 or offering
    purchase does not. Two reporting owners that disclose the *same* purchase (identical date,
    share count and price - a director and a fund the director controls, joint filers) count once.
    The signal's own insider is always a member, whatever its size.
    """
    since, until = _window(event_date, window_days)
    if not (issuer_cik or ticker) or since is None:
        return []
    where = ["t.source = ?", "t.tx_code = 'P'", "t.direction = ?", "t.tx_date BETWEEN ? AND ?",
             "(t.disposition = ? OR t.kill_reason = 'f4_below_threshold')"]  # fmt: skip
    params: list[Any] = [SRC_FORM4, DIR_BUY, since, until, KEPT]
    if issuer_cik and ticker:
        where.append("(t.issuer_cik = ? OR t.ticker = ?)")
        params += [issuer_cik, ticker.upper()]
    elif issuer_cik:
        where.append("t.issuer_cik = ?")
        params.append(issuer_cik)
    else:
        where.append("t.ticker = ?")
        params.append(ticker.upper())  # type: ignore[union-attr]
    rows = store.query(
        "SELECT t.actor, t.actor_id, t.actor_role, t.tx_date, t.shares, t.price, t.value, f.url AS url "
        f"FROM transactions t JOIN filings f ON f.id = t.filing_id WHERE {' AND '.join(where)} "
        "ORDER BY t.tx_date, t.id",
        params,
    )

    groups = _Groups()
    by_signature: dict[tuple[str, int, float], str] = {}
    for r in rows:
        actor = r["actor_id"] or r["actor"] or "?"
        groups.find(actor)
        if r["shares"] and r["price"]:
            signature = (r["tx_date"], int(round(r["shares"])), round(float(r["price"]), 4))
            first = by_signature.setdefault(signature, actor)
            if first != actor:
                groups.union(first, actor)

    members: dict[str, ClusterMember] = {}
    seen_signatures: dict[str, set[tuple[str, int, float]]] = {}
    for r in rows:
        actor = r["actor_id"] or r["actor"] or "?"
        root = groups.find(actor)
        m = members.get(root)
        if m is None:
            m = members[root] = ClusterMember(
                actor_id=root, name=r["actor"] or "?", role=r["actor_role"], usd=0.0, first_date=r["tx_date"],
                last_date=r["tx_date"], url=r["url"],
            )  # fmt: skip
        signature = (r["tx_date"], int(round(r["shares"] or 0)), round(float(r["price"] or 0), 4))
        if signature in seen_signatures.setdefault(root, set()):
            continue  # the same purchase reported again by a related owner
        seen_signatures[root].add(signature)
        m.usd = (m.usd or 0.0) + float(r["value"] or 0.0)
        m.last_date = max(m.last_date or r["tx_date"], r["tx_date"])

    own_root = groups.find(own_actor_id) if own_actor_id and own_actor_id in groups.parent else None
    kept = [m for root, m in members.items() if root == own_root or (m.usd or 0.0) >= min_usd]
    kept.sort(key=lambda m: -(m.usd or 0.0))
    return kept


def _member_key(row: dict[str, Any]) -> str:
    return str(row.get("actor_id") or (row.get("actor") or "?").strip().lower())


def congress_rows(
    store: Store,
    *,
    ticker: str | None,
    direction: str,
    since: str | None,
    until: str | None,
) -> list[dict[str, Any]]:
    if not ticker or since is None:
        return []
    return store.kept_rows(
        source=[SRC_HOUSE, SRC_SENATE], ticker=ticker, direction=direction, since_date=since, until_date=until
    )


def congress_members(rows: list[dict[str, Any]]) -> list[ClusterMember]:
    """Collapse PTR rows to distinct members (a member's spouse and joint rows count once)."""
    members: dict[str, ClusterMember] = {}
    for r in rows:
        key = _member_key(r)
        m = members.get(key)
        if m is None:
            m = members[key] = ClusterMember(
                actor_id=key, name=r.get("actor") or "?", role=r.get("actor_role"), usd=None,
                first_date=r.get("tx_date"), last_date=r.get("tx_date"), url=r.get("filing_url"),
                amount_min=0.0, amount_max=0.0,
            )  # fmt: skip
        m.first_date = min(m.first_date or r["tx_date"], r["tx_date"])
        m.last_date = max(m.last_date or r["tx_date"], r["tx_date"])
        m.amount_min = (m.amount_min or 0.0) + float(r.get("amount_min") or 0.0)
        if r.get("amount_max") is None or m.amount_max is None:
            m.amount_max = None  # an open-ended range keeps the total open-ended
        else:
            m.amount_max += float(r["amount_max"])
    return sorted(members.values(), key=lambda m: -(m.amount_min or 0.0))


def gather(
    signal: dict[str, Any], store: Store, settings: Settings, *, cluster_min_usd: float = 25_000.0
) -> Evidence:
    """Collect the evidence the rubric needs for ``signal`` (a row from ``store.get_signal``)."""
    from ..models import KIND_CONGRESS_TRADE, KIND_INSIDER_BUY  # local: avoids a wider import surface

    details = signal.get("details") or {}
    kind = signal["kind"]
    event = signal.get("event_time")
    ticker = (
        signal["subject"] if signal.get("subject") and not str(signal["subject"]).startswith("CIK") else None
    )

    if kind == KIND_INSIDER_BUY:
        owners = details.get("owners") or []
        own_actor = (owners[0].get("cik") if owners else None) or details.get("actor_id")
        cluster = insider_cluster(
            store,
            issuer_cik=details.get("issuer_cik"),
            ticker=ticker,
            event_date=event,
            window_days=settings.form4_cluster_days,
            min_usd=cluster_min_usd,
            own_actor_id=own_actor,
        )
        since, _ = _window(event, CONGRESS_OVERLAP_DAYS)
        published = (signal.get("published_at") or "")[:10] or None
        rows = congress_rows(store, ticker=ticker, direction=DIR_BUY, since=since, until=published or event)
        matched = any(
            ((r.get("details") or {}).get("committee_match") or {}).get("level") == "specific" for r in rows
        )
        return Evidence(
            cluster=cluster,
            cluster_window_days=settings.form4_cluster_days,
            overlap=congress_members(rows),
            overlap_committee_match=matched,
        )

    if kind == KIND_CONGRESS_TRADE:
        since, until = _window(event, settings.congress_cluster_days)
        rows = congress_rows(store, ticker=ticker, direction=signal["direction"], since=since, until=until)
        cluster = congress_members(rows)
        overlap: list[ClusterMember] = []
        if signal["direction"] == DIR_BUY and ticker:
            i_since, i_until = _window(event, INSIDER_OVERLAP_DAYS)
            insiders = store.kept_rows(
                source=SRC_FORM4, ticker=ticker, direction=DIR_BUY, since_date=i_since, until_date=i_until
            )
            by_actor: dict[str, ClusterMember] = {}
            for r in insiders:
                key = _member_key(r)
                m = by_actor.setdefault(
                    key,
                    ClusterMember(actor_id=key, name=r.get("actor") or "?", role=r.get("actor_role"), usd=0.0,
                                  first_date=r.get("tx_date"), last_date=r.get("tx_date"), url=r.get("filing_url")),
                )  # fmt: skip
                m.usd = (m.usd or 0.0) + float(r.get("value") or 0.0)
            overlap = sorted(by_actor.values(), key=lambda m: -(m.usd or 0.0))
        puts = any((r.get("details") or {}).get("option_kind") == "put" for r in rows)
        return Evidence(
            cluster=cluster,
            cluster_window_days=settings.congress_cluster_days,
            overlap=overlap,
            cluster_has_puts=puts,
        )

    return Evidence()


def mark_overlap_rescore(store: Store, filing: Filing) -> int:
    """After a filing is stored: flag the signals of the other source whose overlap evidence, as
    :func:`gather` reads it, takes in one of the filing's kept purchases, so that CONVERGENCE scores
    them again. A Form 4 flags congressional buys traded within :data:`INSIDER_OVERLAP_DAYS` of one
    of its purchases; a PTR flags insider buys made at most :data:`CONGRESS_OVERLAP_DAYS` after one
    of its purchases and published on or after it. The age rules stay CONVERGENCE's: a stale signal
    is scored again but never briefed, and a briefed one keeps its one alert. Returns the number of
    signals flagged."""
    from ..models import KIND_CONGRESS_TRADE, KIND_INSIDER_BUY  # local, as in gather

    bought: dict[str, list[date]] = {}
    for row in filing.transactions:
        day = parse_date(row.tx_date)
        if row.disposition == KEPT and row.direction == DIR_BUY and row.ticker and day is not None:
            bought.setdefault(row.ticker.upper(), []).append(day)
    flagged = 0
    for ticker, days in bought.items():
        first, last = min(days), max(days)
        if filing.source == SRC_FORM4:
            flagged += store.mark_rescore(
                KIND_CONGRESS_TRADE,
                ticker,
                direction=DIR_BUY,
                event_since=(first - timedelta(days=INSIDER_OVERLAP_DAYS)).isoformat(),
                event_until=(last + timedelta(days=INSIDER_OVERLAP_DAYS)).isoformat(),
            )
        elif filing.source in (SRC_HOUSE, SRC_SENATE):
            flagged += store.mark_rescore(
                KIND_INSIDER_BUY,
                ticker,
                since=first.isoformat(),
                event_until=(last + timedelta(days=CONGRESS_OVERLAP_DAYS)).isoformat(),
            )
    return flagged
