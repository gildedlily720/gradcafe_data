"""A small, fully synthetic desk history shared by the web and CLI tests."""

from __future__ import annotations

from factories import congress_signal, form4_filing, insider_signal, whale_signal
from helpers import no_sleep, run
from insiderdesk.bots.base import Context
from insiderdesk.bots.brief import Brief
from insiderdesk.bots.convergence import Convergence
from insiderdesk.http import Http
from insiderdesk.models import KILLED, RunStats
from insiderdesk.timeutil import iso, utcnow


def seed(settings, store):
    """Two Form 4 filings (one kept, one killed), three signals, one alert."""
    now = iso(utcnow())
    kept = form4_filing(published_at=now)
    killed = form4_filing(
        accession="0000999001-26-000099",
        tx_code="S",
        disposition=KILLED,
        kill_reason="f4_sale",
        published_at=now,
    )
    store.save_filing(kept)
    store.save_filing(killed)
    store.replace_tracked_whales(
        [{"address": "0x" + "1" * 40, "rank": 1, "name": "whale-one", "pnl": 9e6, "volume": 5e7}]
    )
    store.save_whale_trades(
        [
            {
                "ext_id": "t1",
                "address": "0x" + "1" * 40,
                "condition_id": "0xc0ffee",
                "token_id": "1234567890",
                "outcome": "Yes",
                "outcome_index": 0,
                "side": "BUY",
                "size": 1000.0,
                "price": 0.5,
                "usd": 500.0,
                "traded_at": now,
                "tx_hash": "0x" + "a" * 64,
                "market_slug": "will-the-fed-cut-in-january",
                "title": "Will the Fed cut rates in January?",
                "disposition": KILLED,
                "kill_reason": "pm_no_cluster",
            }
        ]
    )
    filing_id = store.find_filing(kept.source, kept.ext_id)["id"]
    strong = insider_signal(published_at=now)
    strong.filing_ids = [filing_id]
    weak = congress_signal(amount_min=15_001, amount_max=50_000, published_at=now, lag_days=40)
    ids = [store.upsert_signal(s)[0] for s in (strong, weak, whale_signal(published_at=now))]
    http = Http(settings, store, sleep=no_sleep, retries=0)
    ctx = Context(settings=settings, store=store, http=http)
    run(Convergence(ctx).run_once())
    run(Brief(ctx).run_once())
    run(http.aclose())
    run_id = store.start_run("form4")
    store.finish_run(run_id, RunStats(scanned=2, kept=1, killed=1, kill_reasons={"f4_sale": 1}), ok=True)
    return ids
