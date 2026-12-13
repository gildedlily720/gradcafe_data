"""Builders for the records the pipeline passes around. Values are synthetic but shaped exactly
like what the source bots emit (see docs/ARCHITECTURE.md, "Signal contracts")."""

from __future__ import annotations

from typing import Any

from insiderdesk.models import (
    BOT_CONGRESS,
    BOT_FORM4,
    BOT_WHALES,
    DIR_BUY,
    DIR_SELL,
    KEPT,
    KILLED,
    KIND_CONGRESS_TRADE,
    KIND_INSIDER_BUY,
    KIND_WHALE_CLUSTER,
    SRC_FORM4,
    SRC_HOUSE,
    Filing,
    Signal,
    Transaction,
)

ISSUER_CIK = "0000999001"
FILING_URL = (
    "https://www.sec.gov/Archives/edgar/data/999001/000099900126000010/0000999001-26-000010-index.htm"
)


def form4_filing(
    *,
    accession: str = "0000999001-26-000010",
    owner: str = "Vance Eleanor R.",
    owner_cik: str = "0001700001",
    role: str = "CEO",
    ticker: str = "ACME",
    issuer_cik: str = ISSUER_CIK,
    tx_date: str = "2026-12-09",
    shares: float = 10_000,
    price: float = 100.0,
    disposition: str = KEPT,
    kill_reason: str | None = None,
    tx_code: str = "P",
    published_at: str = "2026-12-10T21:05:00Z",
    is_backfill: bool = False,
) -> Filing:
    row = Transaction(
        seq=1,
        tx_code=tx_code,
        direction=DIR_BUY if tx_code == "P" else DIR_SELL,
        disposition=disposition,
        kill_reason=kill_reason,
        actor=owner,
        actor_id=owner_cik,
        actor_role=role,
        ticker=ticker,
        asset_name="Common Stock",
        tx_date=tx_date,
        shares=shares,
        price=price,
        value=shares * price,
        owner="D",
        details={"issuer_cik": issuer_cik},
    )
    return Filing(
        source=SRC_FORM4,
        ext_id=accession,
        url=FILING_URL.replace("0000999001-26-000010", accession),
        actor=owner,
        actor_id=owner_cik,
        subject=ticker,
        subject_name="Acme Robotics Inc",
        form_type="4",
        published_at=published_at,
        disposition=disposition if disposition == KEPT else KILLED,
        kill_reason=kill_reason,
        is_backfill=is_backfill,
        transactions=[row],
    )


def insider_signal(
    *,
    accession: str = "0000999001-26-000010",
    owner: str = "Vance Eleanor R.",
    owner_cik: str = "0001700001",
    role_class: str = "ceo",
    role: str = "CEO",
    ticker: str = "ACME",
    amount: float = 1_000_000.0,
    shares: float = 10_000,
    price: float | None = None,
    event_time: str = "2026-12-09",
    published_at: str = "2026-12-10T21:05:00Z",
    late: bool | None = False,
    is_backfill: bool = False,
    **details: Any,
) -> Signal:
    base: dict[str, Any] = {
        "issuer_cik": ISSUER_CIK,
        "accession": accession,
        "form_type": "4",
        "owners": [
            {
                "cik": owner_cik,
                "name": owner,
                "is_officer": role_class not in {"director", "ten_percent_owner"},
            }
        ],
        "role_class": role_class,
        "is_entity": False,
        "rows": 1,
        "first_tx_date": event_time,
        "last_tx_date": event_time,
        "business_days_to_file": 1 if late is False else 6,
        "late": late,
        "footnote_flags": [],
        "sic": "3569",
        "sector": "industrials",
    }
    base.update(details)
    return Signal(
        kind=KIND_INSIDER_BUY,
        key=accession,
        bot=BOT_FORM4,
        subject=ticker,
        subject_name="Acme Robotics Inc",
        actor=owner,
        actor_role=role,
        direction=DIR_BUY,
        official_url=FILING_URL.replace("0000999001-26-000010", accession),
        amount_usd=amount,
        quantity=shares,
        entry_price=price if price is not None else amount / shares,
        event_time=event_time,
        published_at=published_at,
        is_backfill=is_backfill,
        details=base,
    )


def house_filing(
    *,
    doc_id: str = "20039001",
    member: str = "Hon. Dana Whitfield",
    bioguide: str = "W000901",
    ticker: str = "ACME",
    tx_date: str = "2026-12-03",
    tx_code: str = "purchase",
    amount_min: float = 100_001,
    amount_max: float | None = 250_000,
    owner: str = "self",
    committee_level: str | None = None,
    published_at: str = "2026-12-08T00:00:00Z",
) -> Filing:
    details: dict[str, Any] = {"bioguide": bioguide}
    if committee_level:
        details["committee_match"] = {
            "level": committee_level,
            "committee": "HSAS",
            "committee_name": "House Armed Services",
        }
    row = Transaction(
        seq=1,
        tx_code=tx_code,
        direction=DIR_BUY if tx_code == "purchase" else DIR_SELL,
        disposition=KEPT,
        actor=member,
        actor_id=bioguide,
        actor_role="Rep. TX-07",
        ticker=ticker,
        asset_name="Acme Robotics Inc - Common Stock",
        asset_type="ST",
        tx_date=tx_date,
        amount_min=amount_min,
        amount_max=amount_max,
        owner=owner,
        details=details,
    )
    return Filing(
        source=SRC_HOUSE,
        ext_id=doc_id,
        url=f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/{doc_id}.pdf",
        actor=member,
        actor_id=bioguide,
        form_type="PTR",
        published_at=published_at,
        disposition=KEPT,
        transactions=[row],
    )


def congress_signal(
    *,
    doc_id: str = "20039001",
    row: int = 1,
    member: str = "Hon. Dana Whitfield",
    bioguide: str = "W000901",
    ticker: str = "ACME",
    direction: str = DIR_BUY,
    amount_min: float | None = 100_001,
    amount_max: float | None = 250_000,
    event_time: str = "2026-12-03",
    published_at: str = "2026-12-08T00:00:00Z",
    lag_days: int | None = 5,
    owner: str = "self",
    committee_match: dict[str, Any] | None = None,
    is_backfill: bool = False,
    **details: Any,
) -> Signal:
    base: dict[str, Any] = {
        "chamber": "house",
        "bioguide": bioguide,
        "member": {"name": member, "party": "R", "state": "TX", "district": "7", "chamber": "house"},
        "owner": owner,
        "asset_type": "stock",
        "asset_type_raw": "ST",
        "tx_type": "purchase" if direction == DIR_BUY else "sale_full",
        "report_id": doc_id,
        "row": row,
        "filing_date": published_at[:10],
        "lag_days": lag_days,
        "committees": [],
        "committee_match": committee_match or {"level": None},
        "leadership": None,
        "published_precision": "date",
    }
    base.update(details)
    return Signal(
        kind=KIND_CONGRESS_TRADE,
        key=f"{SRC_HOUSE}:{doc_id}:{row}",
        bot=BOT_CONGRESS,
        subject=ticker,
        subject_name="Acme Robotics Inc",
        actor=member,
        actor_role="Rep. TX-07 (R)",
        direction=direction,
        official_url=f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/{doc_id}.pdf",
        amount_min=amount_min,
        amount_max=amount_max,
        event_time=event_time,
        published_at=published_at,
        is_backfill=is_backfill,
        details=base,
    )


ARMED_SERVICES_MATCH = {
    "level": "specific",
    "committee": "HSAS",
    "committee_name": "House Armed Services",
    "sector": "defense",
    "why": "jurisdiction over defense contractors",
    "chair_or_ranking": False,
    "title": None,
}


def wallet(rank: int, usd: float, *, name: str | None = None, price: float = 0.55) -> dict[str, Any]:
    address = "0x" + f"{rank:040x}"
    return {
        "address": address,
        "name": name,
        "rank": rank,
        "pnl": 5_000_000.0 / rank,
        "usd": usd,
        "shares": usd / price,
        "avg_price": price,
        "first_trade_at": "2026-12-12T15:00:00Z",
        "tx_hash": "0x" + f"{rank:064x}",
    }


def whale_signal(
    *,
    wallets: list[dict[str, Any]] | None = None,
    price: float = 0.55,
    span_seconds: int = 240,
    opposing: int = 0,
    liquidity: float = 250_000.0,
    key: str = "0xc0ffee:0:1765551600",
    published_at: str = "2026-12-12T15:04:00Z",
    **details: Any,
) -> Signal:
    wallets = (
        wallets
        if wallets is not None
        else [wallet(3, 40_000), wallet(14, 35_000), wallet(22, 30_000), wallet(41, 15_000)]
    )
    total = sum(w["usd"] for w in wallets)
    base: dict[str, Any] = {
        "condition_id": "0xc0ffee",
        "outcome": "Yes",
        "outcome_index": 0,
        "token_id": "1234567890",
        "market_url": "https://polymarket.com/event/will-the-fed-cut-in-january",
        "window_seconds": 900,
        "first_trade_at": "2026-12-12T15:00:00Z",
        "last_trade_at": published_at,
        "span_seconds": span_seconds,
        "wallets": wallets,
        "wallet_count": len(wallets),
        "tracked_count": 50,
        "opposing": {"wallets": opposing, "usd": 5_000.0 * opposing},
        "market": {
            "end_date": "2027-01-28T00:00:00Z",
            "liquidity": liquidity,
            "volume": 4_000_000.0,
            "closed": False,
        },
        "price_now": {"best_bid": price, "best_ask": price + 0.01, "mid": price + 0.005, "at": published_at},
        "onchain_verified": True,
        "tx_hashes": [w["tx_hash"] for w in wallets],
    }
    base.update(details)
    return Signal(
        kind=KIND_WHALE_CLUSTER,
        key=key,
        bot=BOT_WHALES,
        subject="will-the-fed-cut-in-january",
        subject_name="Will the Fed cut rates in January?",
        actor=f"{len(wallets)} of 50 tracked wallets",
        direction=DIR_BUY,
        official_url="https://polygonscan.com/tx/" + wallets[0]["tx_hash"]
        if wallets
        else "https://polygonscan.com/",
        amount_usd=total,
        quantity=sum(w["shares"] for w in wallets),
        entry_price=price,
        event_time="2026-12-12T15:00:00Z",
        published_at=published_at,
        details=base,
    )


def as_row(signal: Signal, **overrides: Any) -> dict[str, Any]:
    """The dict a scorer receives (what ``Store.get_signal`` returns), without touching a database."""
    row: dict[str, Any] = {
        "id": 1,
        "kind": signal.kind,
        "key": signal.key,
        "bot": signal.bot,
        "subject": signal.subject,
        "subject_name": signal.subject_name,
        "actor": signal.actor,
        "actor_role": signal.actor_role,
        "direction": signal.direction,
        "amount_usd": signal.amount_usd,
        "amount_min": signal.amount_min,
        "amount_max": signal.amount_max,
        "quantity": signal.quantity,
        "entry_price": signal.entry_price,
        "event_time": signal.event_time,
        "published_at": signal.published_at,
        "official_url": signal.official_url,
        "is_backfill": int(signal.is_backfill),
        "details": signal.details,
        "status": "new",
        "score": None,
        "score_detail": None,
    }
    row.update(overrides)
    return row
