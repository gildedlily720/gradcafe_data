"""Clearly fictional example signals, used only by ``insiderdesk test-brief``.

They exist so the brief format (and a Discord webhook) can be checked before any real signal
arrives. Every name here is invented, the issuer "Example Robotics (EXMPL)" does not exist, and
nothing in this module is ever written to the desk's database or counted in its funnel: the
examples are scored by the real rubric inside a throwaway database.
"""

from __future__ import annotations

import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from .briefing import build_brief
from .config import Settings
from .models import (
    BOT_CONGRESS,
    BOT_FORM4,
    BOT_WHALES,
    DIR_BUY,
    KIND_CONGRESS_TRADE,
    KIND_INSIDER_BUY,
    KIND_WHALE_CLUSTER,
    SRC_HOUSE,
    Signal,
)
from .scoring import load_rubric, score_signal
from .scoring.evidence import gather
from .store import SIG_PASSED, Store
from .timeutil import business_days_between, edgar_is_open, is_business_day, iso, to_eastern, utcnow

TEST_BANNER = "TEST MESSAGE from insiderdesk - fictional example, not a real signal"


def _last_edgar_hour(now: datetime) -> datetime:
    """A recent moment at which EDGAR was accepting filings (business days, 06:00-22:00 Eastern),
    so the fictional Form 4 is never 'filed' on a weekend."""
    stamp = now - timedelta(hours=3)
    for _ in range(24 * 6):
        if edgar_is_open(stamp):
            break
        stamp -= timedelta(hours=1)
    return stamp


def sample_signals() -> list[Signal]:
    now = utcnow().replace(microsecond=0)
    filed_at = _last_edgar_hour(now)
    filed_day = to_eastern(filed_at).date()
    traded_day = filed_day - timedelta(days=1)
    while not is_business_day(traded_day):
        traded_day -= timedelta(days=1)
    to_file = business_days_between(traded_day, filed_day)
    traded = traded_day.isoformat()
    filed = iso(filed_at)
    insider = Signal(
        kind=KIND_INSIDER_BUY,
        key="0000000000-00-000001",
        bot=BOT_FORM4,
        subject="EXMPL",
        subject_name="Example Robotics Inc (fictional)",
        actor="Sample, Jordan A.",
        actor_role="Chief Executive Officer",
        direction=DIR_BUY,
        official_url="https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4",
        amount_usd=1_250_000.0,
        quantity=50_000.0,
        entry_price=25.0,
        event_time=traded,
        published_at=filed,
        details={
            "issuer_cik": "0000000000",
            "accession": "0000000000-00-000001",
            "form_type": "4",
            "owners": [{"cik": "0000000001", "name": "Sample, Jordan A.", "is_officer": True}],
            "role_class": "ceo",
            "is_entity": False,
            "rows": 2,
            "first_tx_date": traded,
            "last_tx_date": traded,
            "shares_after": 150_000.0,
            "holding_increase_pct": 50.0,
            "new_position": False,
            "business_days_to_file": to_file,
            "late": to_file > 2,
            "footnote_flags": [],
            "sic": "3569",
            "sector": "industrials",
        },
    )
    disclosed = (now - timedelta(hours=8)).date().isoformat()
    congress = Signal(
        kind=KIND_CONGRESS_TRADE,
        key=f"{SRC_HOUSE}:00000000:1",
        bot=BOT_CONGRESS,
        subject="EXMPL",
        subject_name="Example Robotics Inc (fictional)",
        actor="Hon. Casey Example",
        actor_role="Rep. ZZ-01",
        direction=DIR_BUY,
        official_url="https://disclosures-clerk.house.gov/FinancialDisclosure",
        amount_min=250_001.0,
        amount_max=500_000.0,
        event_time=(now - timedelta(days=6)).date().isoformat(),
        published_at=f"{disclosed}T00:00:00Z",
        details={
            "chamber": "house",
            "bioguide": "E000000",
            "member": {
                "name": "Casey Example",
                "party": "I",
                "state": "ZZ",
                "district": "1",
                "chamber": "house",
            },
            "owner": "self",
            "asset_type": "stock",
            "asset_type_raw": "ST",
            "tx_type": "purchase",
            "report_id": "00000000",
            "row": 1,
            "filing_date": disclosed,
            "lag_days": 6,
            "committees": ["HSAS"],
            "committee_match": {
                "level": "specific",
                "committee": "HSAS",
                "committee_name": "House Armed Services",
                "sector": "defense",
                "why": "example only",
                "chair_or_ranking": False,
                "title": None,
            },
            "leadership": None,
            "published_precision": "date",
        },
    )
    first = now - timedelta(minutes=9)
    last = now - timedelta(minutes=4)
    wallets = [
        {
            "address": "0x" + f"{rank:040x}",
            "name": None,
            "rank": rank,
            "list_rank": place,
            "pnl": 4_000_000.0 / rank,
            "usd": usd,
            "shares": usd / 0.41,
            "avg_price": 0.41,
            "first_trade_at": iso(first),
            "tx_hash": "0x" + f"{rank:064x}",
        }
        for place, (rank, usd) in enumerate(
            ((27, 60_000.0), (40, 45_000.0), (54, 30_000.0), (61, 25_000.0)), start=1
        )
    ]
    total = sum(w["usd"] for w in wallets)
    whales = Signal(
        kind=KIND_WHALE_CLUSTER,
        key=f"0xexample:0:{int(first.timestamp())}",
        bot=BOT_WHALES,
        subject="example-market",
        subject_name="Will the example event happen? (fictional market)",
        actor=f"{len(wallets)} of 50 tracked wallets",
        direction=DIR_BUY,
        official_url="https://polygonscan.com/",
        amount_usd=total,
        quantity=total / 0.41,
        entry_price=0.41,
        event_time=iso(first),
        published_at=iso(last),
        details={
            "condition_id": "0xexample",
            "outcome": "Yes",
            "outcome_index": 0,
            "token_id": "0",
            "market_url": "https://polymarket.com/",
            "window_seconds": 900,
            "first_trade_at": iso(first),
            "last_trade_at": iso(last),
            "span_seconds": int((last - first).total_seconds()),
            "wallets": wallets,
            "wallet_count": len(wallets),
            "tracked_count": 50,
            "opposing": {"wallets": 0, "usd": 0.0},
            "market": {
                "end_date": iso(now + timedelta(days=30)),
                "liquidity": 400_000.0,
                "volume": 6_000_000.0,
                "closed": False,
            },
            "price_now": {"best_bid": 0.42, "best_ask": 0.43, "mid": 0.425, "at": iso(last)},
            # Never checked: these sample fills are made up. (WHALE TRACKER writes false only onto a
            # signal it had already emitted, when the chain later contradicts it.)
            "onchain_verified": None,
            "tx_hashes": [w["tx_hash"] for w in wallets],
        },
    )
    return [insider, congress, whales]


def sample_briefs(settings: Settings) -> list[str]:
    """The three brief formats, produced by the real scorer and formatter in a throwaway database."""
    rubric = load_rubric(settings)
    cluster_min = float(rubric.insider_buy.get("cluster_min_usd", 25_000))
    briefs = []
    with tempfile.TemporaryDirectory(prefix="insiderdesk-sample-") as tmp:
        store = Store(Path(tmp) / "sample.db")
        try:
            for signal in sample_signals():
                signal_id, _ = store.upsert_signal(signal)
                row = store.get_signal(signal_id)
                score = score_signal(row, gather(row, store, settings, cluster_min_usd=cluster_min), rubric)
                store.save_score(signal_id, score, status=SIG_PASSED, kill_reason=None)
                briefs.append(build_brief(store.get_signal(signal_id)))
        finally:
            store.close()
    return briefs
