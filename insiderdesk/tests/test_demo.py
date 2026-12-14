"""The sample desk behind ``insiderdesk demo``: fictional from end to end, built by the real
machinery, complete enough to show every state of the terminal, and consistent with itself."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from factories import form4_filing, whale_signal
from insiderdesk import config, demo
from insiderdesk.config import Settings
from insiderdesk.models import (
    BOT_BRIEF,
    BOT_CONGRESS,
    BOT_CONVERGENCE,
    BOT_FORM4,
    BOT_WHALES,
    BOTS,
    KILL_REASONS,
    KIND_CONGRESS_TRADE,
    KIND_INSIDER_BUY,
    KIND_WHALE_CLUSTER,
    SIGNAL_KINDS,
    SOURCES,
    SRC_FORM4,
    SRC_HOUSE,
    SRC_POLYMARKET,
    SRC_SENATE,
)
from insiderdesk.paper import BENCHMARK
from insiderdesk.scoring import load_rubric
from insiderdesk.scoring import score as scorer
from insiderdesk.store import SIGNAL_STATUSES, Store
from insiderdesk.timeutil import UTC, iso, nyse_close_at, parse_iso, to_eastern
from insiderdesk.web import app as web
from insiderdesk.web import create_app

NOW = datetime(2026, 12, 11, 20, 0, tzinfo=UTC)  # a Friday, 15:00 in New York
# Moments that put the story on awkward ground: a Sunday, the small hours of a Monday, a holiday.
OTHER_MOMENTS = (
    datetime(2026, 12, 13, 15, 0, tzinfo=UTC),
    datetime(2026, 12, 14, 7, 0, tzinfo=UTC),
    datetime(2026, 12, 25, 18, 0, tzinfo=UTC),
    datetime(2026, 7, 4, 12, 0, tzinfo=UTC),
)
SUMMARY = ("filings", "whale fills", "signals", "briefs", "paper positions")
TABLES = {
    "filings": "filings",
    "whale fills": "whale_trades",
    "signals": "signals",
    "briefs": "alerts",
    "paper positions": "paper_positions",
}
OFFICIAL_PAGES = {demo.EDGAR_URL, demo.HOUSE_URL, demo.SENATE_URL, demo.POLYMARKET_URL}
OFFICIAL_HOSTS = {"www.sec.gov", "disclosures-clerk.house.gov", "efdsearch.senate.gov", "polymarket.com"}
URL = re.compile(r"https?://[^\s\"'<>\\)\]]+")
# Well-known listed companies: none of them may appear anywhere on the sample desk.
REAL_TICKERS = (
    "AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOG", "GOOGL", "META", "NFLX", "AVGO", "ORCL", "INTC",
    "AMD", "CRM", "ADBE", "JPM", "BAC", "WFC", "XOM", "CVX", "LMT", "RTX", "NOC", "PFE", "MRNA",
    "LLY", "JNJ", "UNH", "WMT", "COST", "DIS", "PLTR", "COIN", "SMCI", "ARM",
)  # fmt: skip
REAL_TICKER = re.compile(rf"\b({'|'.join(REAL_TICKERS)})\b")
SOURCE_BOT = {
    SRC_FORM4: BOT_FORM4,
    SRC_HOUSE: BOT_CONGRESS,
    SRC_SENATE: BOT_CONGRESS,
    SRC_POLYMARKET: BOT_WHALES,
}
FUNNEL_FIELDS = (("scanned", "scanned"), ("kept", "kept"), ("killed", "killed"), ("unparsed", "unparsed"),
                 ("error", "errors"))  # fmt: skip
KILL_REASONS_USED = " UNION ".join(
    f"SELECT kill_reason FROM {table}"
    for table in ("filings", "transactions", "whale_trades", "unreadable_rows", "signals")
)
STRAY_FILL = {
    "ext_id": "fill-1",
    "address": "0x" + "ab" * 20,
    "condition_id": "0x" + "cd" * 32,
    "side": "BUY",
    "traded_at": iso(NOW),
    "disposition": "killed",
    "kill_reason": "pm_no_cluster",
}


def sample_settings(path: Path) -> Settings:
    """Settings that never read the developer's environment or .env files."""
    return Settings(
        sec_user_agent="Test Operator ops@example.org",
        user_agent="insiderdesk-test/0 (unit tests)",
        db_path=path,
        price_provider="none",
    )


def build(path: Path, now: datetime = NOW) -> tuple[Settings, Store, dict[str, int]]:
    settings = sample_settings(path)
    store = Store(path)
    return settings, store, demo.build(settings, store, now=now)


@pytest.fixture(scope="module")
def desk(tmp_path_factory):
    """One sample desk shared by the read-only checks below."""
    settings, store, counts = build(tmp_path_factory.mktemp("desk") / "sample.db")
    yield settings, store, counts
    store.close()


@pytest.fixture(scope="module")
def sample(desk) -> Store:
    return desk[1]


def rows(store: Store, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return store.query(sql, params)


def column(store: Store, sql: str, *params: Any) -> list[Any]:
    """The first column of every row a query returns."""
    return [next(iter(r.values())) for r in store.query(sql, params)]


def live_signals(store: Store) -> list[dict[str, Any]]:
    """The signals of the desk's own sessions (history excluded)."""
    return rows(store, "SELECT * FROM signals WHERE is_backfill = 0 ORDER BY id")


def components(signal: dict[str, Any]) -> list[dict[str, Any]]:
    return list((signal["score_detail"] or {}).get("components") or [])


def at(stamp: str | None) -> datetime:
    moment = parse_iso(stamp)
    assert moment is not None, f"not a timestamp: {stamp!r}"
    return moment


def text_cells(store: Store) -> list[tuple[str, str]]:
    """Every text value stored in every table, as ``(table, text)``."""
    out = []
    for table in [r["name"] for r in rows(store, "SELECT name FROM sqlite_master WHERE type = 'table'")]:
        for row in store.conn.execute(f"SELECT * FROM {table}"):
            out += [(table, value) for value in tuple(row) if isinstance(value, str)]
    return out


def contradicted_fills(store: Store, since: str | None) -> tuple[int, int]:
    """The fills of clusters the chain contradicted after their signal was emitted (stored ``since``),
    and the number of those clusters. The run that stored the fills counted them kept, the run that
    found the contradiction counted one error, and the records now hold the fills as errors."""
    where = (
        "disposition = 'error' AND is_backfill = 0 AND details LIKE '%not emitted: the chain contradicts%'"
    )
    notes = column(store, f"SELECT details FROM whale_trades WHERE {where}" + (" AND observed_at >= ?" if since else ""),
                   *([since] if since else []))  # fmt: skip
    return len(notes), len({note["cluster_note"].split(" not emitted:")[0] for note in notes})


def funnel_matches_runs(store: Store, since: str | None) -> None:
    """The funnel (counted from stored records) equals the totals the bot runs recorded, once the
    fills of a contradicted cluster are moved back to where the runs counted them. Unreadable feed
    rows are scanned and unparsed in both. A source bot counts every signal it emits, history too,
    and says how many were history: the funnel's candidates and the window's history add up to its
    candidates, and CONVERGENCE's history is every history signal it scored in the window."""
    funnel = store.funnel(since)
    runs = store.bot_status(since)
    history = store.history_counts(since)
    moved, clusters = contradicted_fills(store, since)
    window = " AND created_at >= ?" if since else ""
    for bot in (BOT_FORM4, BOT_CONGRESS, BOT_WHALES):
        sources = [s for s in SOURCES if SOURCE_BOT[s] == bot]
        totals = runs.get(bot, {}).get("totals") or {}
        for counted, recorded in FUNNEL_FIELDS:
            stored = sum(int(funnel["by_source"][s][counted]) for s in sources)
            if bot == BOT_WHALES:
                stored += {"kept": moved, "error": clusters - moved}.get(counted, 0)
            assert stored == int(totals.get(recorded) or 0), (since, bot, counted)
        made = column(store, f"SELECT COUNT(*) FROM signals WHERE is_backfill = 1 AND bot = ?{window}",
                      bot, *([since] if since else []))[0]  # fmt: skip
        assert runs.get(bot, {}).get("history", 0) == made, (since, bot)
    emitted = sum(int((runs.get(bot, {}).get("totals") or {}).get("signals") or 0)
                  for bot in (BOT_FORM4, BOT_CONGRESS, BOT_WHALES))  # fmt: skip
    assert funnel["signals"]["total"] + history["signals"] == emitted, since
    scored = "SELECT COUNT(*) FROM signals WHERE is_backfill = 1 AND scored_at >= ?"
    assert runs[BOT_CONVERGENCE]["history"] == column(store, scored, since or "")[0], since


def check_story_order(store: Store, now: datetime) -> None:
    """Nothing happens after ``now`` and nothing happens before what caused it."""
    for f in rows(store, "SELECT id, published_at, observed_at FROM filings"):
        assert at(f["published_at"]) <= at(f["observed_at"]) <= now, f
    for t in rows(store, "SELECT id, traded_at, observed_at FROM whale_trades"):
        assert at(t["traded_at"]) <= at(t["observed_at"]) <= now, t
    signals = {s["id"]: s for s in rows(store, "SELECT * FROM signals")}
    for s in signals.values():
        assert at(s["created_at"]) <= at(s["updated_at"]) <= now, s["id"]
        if s["scored_at"]:
            assert at(s["created_at"]) <= at(s["scored_at"]) <= now, s["id"]
        for filing_id in s["filing_ids"] or []:
            observed = store.scalar("SELECT observed_at FROM filings WHERE id = ?", (filing_id,))
            assert at(observed) <= at(s["created_at"]), s["id"]
    alerts = {a["id"]: a for a in rows(store, "SELECT * FROM alerts")}
    for a in alerts.values():
        # A briefed signal can be scored again later (new evidence refreshes its stored score), so
        # the alert is checked against the signal's creation, not its latest scoring.
        assert at(signals[a["signal_id"]]["created_at"]) <= at(a["created_at"]) <= now, a["id"]
        for stamp in (a["delivered_at"], a["last_attempt_at"]):
            if stamp:
                assert at(a["created_at"]) <= at(stamp) <= now, a["id"]
    for p in rows(store, "SELECT * FROM paper_positions"):
        alerted = at(alerts[p["alert_id"]]["created_at"])
        assert alerted <= at(p["created_at"]) <= now, p["id"]
        for stamp in (p["entry_at"], p["last_at"], p["exit_at"]):
            if stamp:
                assert alerted <= at(stamp) <= now, p["id"]
        if p["exit_at"]:
            assert at(p["entry_at"]) <= at(p["exit_at"]), p["id"]
    for r in rows(store, "SELECT id, started_at, finished_at FROM bot_runs"):
        assert at(r["started_at"]) <= at(r["finished_at"]) <= now, r


# --- building -----------------------------------------------------------------------------------------
def test_build_fills_an_empty_store_and_reports_what_it_stored(settings, store, sample, capsys, monkeypatch):
    def no_network(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the sample desk opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    # An operator's own webhook and thresholds: the webhook is cleared and the thresholds are put
    # back to the packaged defaults, so the sample is the same desk on every installation.
    settings.discord_webhook_url = "https://discord.com/api/webhooks/1/not-a-real-hook"
    settings.convergence_threshold, settings.whale_min_wallets, settings.paper_hold_days = 55.0, 6, 10
    started = time.perf_counter()
    counts = demo.build(settings, store, now=NOW)
    elapsed = time.perf_counter() - started
    assert tuple(counts) == SUMMARY
    for what, table in TABLES.items():
        assert counts[what] == store.scalar(f"SELECT COUNT(*) FROM {table}") > 0, what
    assert 500 <= counts["filings"] <= 900 and 150 <= counts["whale fills"] <= 300
    assert elapsed < 5, f"building the sample desk took {elapsed:.1f} s"
    # The briefs went to a muted console: nothing reached the screen and nothing left the machine.
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert {a["channel"] for a in rows(store, "SELECT channel FROM alerts")} <= {"console", None}
    defaults = Settings()
    assert all(getattr(settings, name) == getattr(defaults, name) for name in demo.PINNED_SETTINGS)
    assert settings.discord_webhook_url == ""
    outcome = "SELECT kind, subject, status, kill_reason, score FROM signals ORDER BY id"
    assert rows(store, outcome) == rows(sample, outcome)


def test_banner_is_one_line_that_says_the_records_are_fictional():
    assert "\n" not in demo.BANNER and "fictional sample data" in demo.BANNER


def test_a_naive_moment_is_taken_as_utc(sample, tmp_path):
    _, naive, _ = build(tmp_path / "naive.db", NOW.replace(tzinfo=None))
    assert naive.kv_get("session_started_at") == sample.kv_get("session_started_at")


@pytest.mark.parametrize("record", ["filing", "fill", "signal"])
def test_build_refuses_a_store_that_already_holds_records(settings, store, record):
    if record == "filing":
        store.save_filing(form4_filing())
    elif record == "fill":
        store.save_whale_trades([STRAY_FILL])
    else:
        store.upsert_signal(whale_signal())
    before = {
        table: store.scalar(f"SELECT COUNT(*) FROM {table}") for table in [*TABLES.values(), "bot_runs"]
    }
    with pytest.raises(ValueError, match="empty database"):
        demo.build(settings, store, now=NOW)
    assert {table: store.scalar(f"SELECT COUNT(*) FROM {table}") for table in before} == before


def dump(store: Store) -> dict[str, list[tuple[Any, ...]]]:
    tables = [r["name"] for r in rows(store, "SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {t: [tuple(r) for r in store.conn.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}


def test_the_same_moment_always_gives_the_same_desk(sample, tmp_path):
    _, again, _ = build(tmp_path / "again.db")
    first, second = dump(sample), dump(again)
    assert first.keys() == second.keys()
    for table in first:
        assert first[table] == second[table], f"{table} differs between two builds for the same moment"


# --- fiction, obviously so -----------------------------------------------------------------------------
def test_every_stored_link_is_an_official_landing_page(sample):
    links = Counter()
    for table, text in text_cells(sample):
        for link in URL.findall(text):
            links[(table, link.rstrip(".,:;"))] += 1
    assert links, "the sample desk should link to the official sites"
    for (table, link), _ in links.items():
        assert urllib.parse.urlsplit(link).hostname in OFFICIAL_HOSTS, (table, link)
        assert link in OFFICIAL_PAGES, f"{table} links to {link}, which is not a landing or search page"
    for column, table in (("url", "filings"), ("official_url", "signals")):
        assert {r[column] for r in rows(sample, f"SELECT DISTINCT {column} FROM {table}")} <= OFFICIAL_PAGES


def test_no_real_ticker_appears_anywhere(sample):
    for table, text in text_cells(sample):
        found = REAL_TICKER.search(text)
        assert found is None, f"{table} mentions the real ticker {found.group(0) if found else ''}"
    cast = {issuer.ticker for issuer in demo.ISSUERS.values()}
    assert {r["ticker"] for r in rows(sample, "SELECT DISTINCT ticker FROM transactions")} <= cast | {None}
    subjects = rows(sample, "SELECT DISTINCT subject FROM signals WHERE kind != ?", (KIND_WHALE_CLUSTER,))
    assert {r["subject"] for r in subjects} <= set(demo.ISSUERS)


def test_people_companies_wallets_and_filings_are_invented(sample):
    ciks = column(sample, "SELECT DISTINCT issuer_cik FROM transactions WHERE source = ?", SRC_FORM4)
    ciks += column(sample, "SELECT DISTINCT actor_id FROM filings WHERE source = ?", SRC_FORM4)
    ciks += [
        accession[:10]
        for accession in column(sample, "SELECT ext_id FROM filings WHERE source = ?", SRC_FORM4)
    ]
    # EDGAR numbers filers in sequence and has passed 2,000,000; the sample stays far above that.
    assert ciks and all(re.fullmatch(r"000999\d{4}", cik) for cik in ciks), "CIKs stay in 000999xxxx"
    assert all(int(cik) > 9_990_000 for cik in ciks)
    addresses = column(sample, "SELECT address FROM whales UNION SELECT address FROM whale_trades")
    assert addresses and all(re.fullmatch(r"0x([0-9a-f]{2})\1{19}", a) for a in addresses)
    members = [
        d["member"] for d in column(sample, "SELECT details FROM signals WHERE kind = ?", KIND_CONGRESS_TRADE)
    ]
    assert members and {m["state"] for m in members} <= {"ZZ", "XX", "QQ", "YY"}
    assert all(m["name"].startswith("Hon. ") for m in members)
    invented = re.compile(r"fictional|imaginary|made-up|sample|placeholder|demo|example", re.I)
    titles = column(sample, "SELECT DISTINCT title FROM whale_trades")
    assert titles and all(invented.search(title) for title in titles), "every market says it is invented"


# --- every state of the terminal -----------------------------------------------------------------------
def test_all_four_sources_fill_the_funnel_in_realistic_proportions(sample):
    by_source = sample.funnel()["by_source"]
    for source in SOURCES:
        assert by_source[source]["scanned"] > 0 and by_source[source]["kept"] > 0, source
    form4 = by_source[SRC_FORM4]
    assert form4["killed"] / form4["scanned"] > 0.9, "Form 4 is overwhelmingly noise"
    assert form4["unparsed"] and form4["error"], "some Form 4s cannot be read or fetched"
    for source in (SRC_HOUSE, SRC_SENATE):
        assert by_source[source]["killed"] > 0, source
    assert by_source[SRC_HOUSE]["reasons"].get("ptr_paper_unparsed"), "paper filings cannot be parsed"
    assert by_source[SRC_HOUSE]["error"], "a House report could not be fetched"
    fills = by_source[SRC_POLYMARKET]
    assert max(fills["reasons"], key=fills["reasons"].get) == "pm_no_cluster"
    assert fills["unparsed"] == fills["reasons"]["pm_unreadable_row"] == 1, (
        "a feed row the parser cannot read"
    )
    assert fills["reasons"]["pm_no_cluster"] > fills["killed"] / 2


def test_every_kill_reason_used_is_known_and_every_known_one_is_used(sample):
    used = set(column(sample, KILL_REASONS_USED)) - {None}
    assert used - set(KILL_REASONS) == set(), "kill reasons that models.KILL_REASONS does not define"
    assert set(KILL_REASONS) - used == set(), "kill reasons the sample desk never shows"


def test_signals_in_every_status_and_kind(desk, sample):
    threshold = load_rubric(desk[0]).threshold
    live = live_signals(sample)
    assert {s["status"] for s in live} == set(SIGNAL_STATUSES)
    assert {s["kind"] for s in live} == set(SIGNAL_KINDS)
    new = [s for s in live if s["status"] == "new"]
    assert len(new) == 1 and new[0]["score"] is None and new[0]["scored_at"] is None
    below = [s for s in live if s["kill_reason"] == "score_below_threshold"]
    assert len({s["score"] for s in below}) >= 5, "several signals killed by score, at different scores"
    assert {s["kill_reason"] for s in live if s["status"] == "suppressed"} == {"duplicate_recent_alert"}
    errors = [s for s in live if s["kill_reason"] == "score_error"]
    assert len(errors) == 1 and errors[0]["score"] is None
    scores = [float(s["score"]) for s in live if s["score"] is not None]
    assert {int(score // 10) for score in scores} >= {3, 4, 5, 6, 7, 8, 9}, "scores from the 30s to the 90s"
    assert all(s["score"] >= threshold for s in live if s["status"] in ("passed", "suppressed"))
    # Every brief went out at a passing score. A briefed signal keeps its alert when a later re-score
    # falls: only the cluster the chain contradicted after its brief.
    briefed = [s for s in live if s["status"] == "briefed"]
    sent = {r["signal_id"]: r["score"] for r in rows(sample, "SELECT signal_id, score FROM alerts")}
    assert briefed and all(sent[s["id"]] >= threshold for s in briefed)
    fallen = [s for s in briefed if s["score"] < threshold]
    assert len(fallen) == 1 and fallen[0]["details"]["onchain_verified"] is False
    assert all(s["score"] < threshold for s in below)


def kind_codes(function: Any) -> set[str]:
    return set(re.findall(r'ScoreComponent\(\s*"(\w+)"', inspect.getsource(function)))


def test_stored_scores_show_every_component_the_scorer_supports(sample):
    """Every component and penalty in scoring/score.py appears in at least one stored score of
    its kind, computed by the real CONVERGENCE bot."""
    seen: dict[str, set[str]] = {kind: set() for kind in SIGNAL_KINDS}
    points: dict[str, set[float]] = {}
    for s in rows(sample, "SELECT kind, score_detail FROM signals WHERE score_detail IS NOT NULL"):
        for c in components(s):
            seen[s["kind"]].add(c["code"])
            points.setdefault(c["code"], set()).add(float(c["points"]))
    expected = {
        KIND_INSIDER_BUY: kind_codes(scorer.score_insider_buy),
        KIND_CONGRESS_TRADE: kind_codes(scorer.score_congress_trade),
        KIND_WHALE_CLUSTER: kind_codes(scorer.score_whale_cluster),
    }
    for kind, codes in expected.items():
        assert codes and codes - seen[kind] == set(), f"{kind} components never shown: {codes - seen[kind]}"
    penalties = {code for code, values in points.items() if min(values) < 0}
    assert {"late", "footnote_caution", "entity_owner", "penny_stock", "fund_or_shell", "opposing",
            "thin_market", "price_room"} <= penalties  # fmt: skip
    assert len(points["price_room"]) >= 3, "an open outcome, a near certainty and a long shot"
    assert len(points["committee"]) >= 2, "a committee with jurisdiction, and a broad one"


def test_a_briefed_cluster_the_chain_contradicts_keeps_its_alert_and_is_vetoed(sample):
    doubted = [s for s in live_signals(sample) if s["details"].get("onchain_verified") is False]
    assert len(doubted) == 1 and doubted[0]["kind"] == KIND_WHALE_CLUSTER
    signal = doubted[0]
    assert signal["details"]["onchain_reason"].startswith("the chain contradicts 1 of 4 fill(s); first: ")
    assert signal["status"] == "briefed", "a brief already sent keeps its alert"
    assert sample.scalar("SELECT COUNT(*) FROM alerts WHERE signal_id = ?", (signal["id"],)) == 1
    veto = [c for c in components(signal) if c["code"] == "contradicted_on_chain"]
    assert len(veto) == 1 and veto[0]["points"] == -100 and signal["score_detail"]["vetoed"] is True
    assert web._signal_view(signal)["veto"] == veto[0]["reason"]
    fills = column(sample, "SELECT disposition FROM whale_trades WHERE details LIKE ?",
                   f"%cluster {signal['key']} not emitted: the chain contradicts%")  # fmt: skip
    assert fills == ["error"] * 4
    runs = rows(
        sample, "SELECT errors FROM bot_runs WHERE note LIKE '%1 signal marked contradicted by the chain%'"
    )
    assert runs == [{"errors": 1}]


def test_briefs_delivered_to_the_console_and_one_that_failed(sample):
    alerts = rows(sample, "SELECT * FROM alerts")
    delivered = [a for a in alerts if a["delivered_at"]]
    assert len(delivered) >= 10 and {a["channel"] for a in delivered} == {"console"}
    failed = [a for a in alerts if not a["delivered_at"]]
    assert len(failed) == 1
    assert failed[0]["delivery_error"] and failed[0]["attempts"] > 1 and failed[0]["last_attempt_at"]
    for a in alerts:
        assert len(a["brief"].splitlines()) == 5, a["id"]
    assert {a["kind"] for a in alerts} == set(SIGNAL_KINDS)


def test_paper_ledger_in_every_state(sample):
    positions = rows(sample, "SELECT * FROM paper_positions")
    by_status = Counter(p["status"] for p in positions)
    assert {"pending", "open", "closed", "skipped"} <= set(by_status)
    equities = [p for p in positions if p["venue"] == "equity"]
    opened = [p for p in equities if p["status"] == "open"]
    assert any(p["last_price"] > p["entry_price"] for p in opened), "an open position that is up"
    assert any(p["last_price"] < p["entry_price"] for p in opened), "an open position that is down"
    closed = [p for p in equities if p["status"] == "closed"]
    assert any(p["exit_price"] > p["entry_price"] for p in closed), "a closed gain"
    assert any(p["exit_price"] < p["entry_price"] for p in closed), "a closed loss"
    assert all(p["benchmark_entry"] and p["benchmark_last"] for p in opened + closed), (
        f"{BENCHMARK} benchmark"
    )
    settled = [p for p in positions if p["venue"] == "polymarket" and p["status"] == "closed"]
    assert settled and all(p["exit_price"] in (0.0, 1.0) for p in settled), "a settled market position"
    notes = " | ".join(p["note"] for p in positions if p["status"] == "skipped")
    assert "sale disclosure" in notes and "no exchange ticker" in notes


@pytest.mark.parametrize(
    ("now", "last_day", "closed_at"),
    [
        # Christmas Eve 2026: the NYSE closes at 13:00 in New York.
        (datetime(2026, 12, 24, 19, 0, tzinfo=UTC), "2026-12-24", "2026-12-24T18:00:00Z"),
        (datetime(2026, 12, 24, 17, 30, tzinfo=UTC), "2026-12-23", "2026-12-23T21:00:00Z"),
        (datetime(2026, 12, 25, 18, 0, tzinfo=UTC), "2026-12-24", "2026-12-24T18:00:00Z"),
        # An ordinary session ends at 16:00.
        (datetime(2026, 12, 23, 21, 30, tzinfo=UTC), "2026-12-23", "2026-12-23T21:00:00Z"),
        (datetime(2026, 12, 23, 20, 30, tzinfo=UTC), "2026-12-22", "2026-12-22T21:00:00Z"),
    ],
)
def test_sample_prices_close_when_the_exchange_does(now, last_day, closed_at):
    book = demo.PriceBook(demo.Clock(now), now.date() - timedelta(days=30))
    start = (now - timedelta(days=10)).date()
    quote, bars = asyncio.run(book.history(None, "SPY", start, now.date()))
    assert bars[-1].day == last_day
    assert quote.at == closed_at and quote.price == bars[-1].close


def test_the_sample_ledger_marks_an_early_close_at_its_real_time(tmp_path):
    now = datetime(2026, 12, 24, 19, 0, tzinfo=UTC)  # 14:00 in New York, an hour after the close
    _, store, _ = build(tmp_path / "sample.db", now)
    try:
        marked = column(
            store, "SELECT last_at FROM paper_positions WHERE venue = 'equity' AND status = 'open'"
        )
        assert marked, "open stock positions"
        assert "2026-12-24T18:00:00Z" in marked, "the early close of 24 December is on the ledger"
        for stamp in marked:
            assert stamp == iso(nyse_close_at(to_eastern(at(stamp)).date())), stamp
    finally:
        store.close()


def test_bot_runs_add_up_and_one_of_them_failed(sample):
    runs = rows(sample, "SELECT bot, COUNT(*) AS n, SUM(ok = 1) AS ok FROM bot_runs GROUP BY bot")
    assert {r["bot"] for r in runs} == set(BOTS)
    assert all(r["ok"] >= 10 for r in runs), runs
    failed = rows(sample, "SELECT * FROM bot_runs WHERE ok = 0")
    assert len(failed) == 1 and failed[0]["error"] and "503" in failed[0]["error"]
    for since in (None, sample.kv_get("session_started_at")):
        funnel_matches_runs(sample, since)
    for hours in (1, 6, 24, 24 * 7, 24 * 30, 24 * 200):
        funnel_matches_runs(sample, iso(NOW - timedelta(hours=hours)))
    convergence = sample.bot_status()[BOT_CONVERGENCE]["totals"]
    assert convergence["scanned"] >= len([s for s in live_signals(sample) if s["scored_at"]])
    assert sample.bot_status()[BOT_BRIEF]["totals"]["errors"] >= 1, "the failed delivery shows on BRIEF"


def test_the_desk_has_been_open_for_about_thirty_hours(sample):
    opened = at(sample.kv_get("session_started_at"))
    assert timedelta(hours=29) <= NOW - opened <= timedelta(hours=31)
    assert at(sample.scalar("SELECT MIN(started_at) FROM bot_runs")) < NOW - timedelta(days=90), (
        "older history"
    )


def test_fifty_tracked_wallets_with_rank_profit_and_volume_and_no_name(sample):
    wallets = rows(sample, "SELECT * FROM whales ORDER BY rank")
    assert len(wallets) == demo.TRACKED_WALLETS == 50
    assert len({w["rank"] for w in wallets}) == 50 and all(
        w["pnl"] > 0 and w["volume"] > w["pnl"] for w in wallets
    )
    assert all(w["name"] is None for w in wallets), "WHALE TRACKER never stores a profile name"
    assert sorted(w["details"]["list_rank"] for w in wallets) == list(range(1, 51))


def test_older_records_are_stored_as_history(sample):
    history = sample.history_counts()
    assert all(history["by_source"][source] > 0 for source in SOURCES)
    assert history["signals"] >= 1
    # CONVERGENCE never alerts on history: it kills such a signal as stale at first sight.
    killed = column(sample, "SELECT kill_reason FROM signals WHERE is_backfill = 1 AND status = 'killed'")
    assert killed and set(killed) == {"stale_at_first_sight"}
    assert not sample.scalar(
        "SELECT COUNT(*) FROM alerts a JOIN signals s ON s.id = a.signal_id WHERE s.is_backfill = 1"
    )


def test_long_and_awkward_values(sample):
    assert sample.scalar("SELECT MAX(LENGTH(subject_name)) FROM signals") >= 100, "a very long issuer name"
    assert sample.scalar("SELECT MAX(LENGTH(title)) FROM whale_trades") >= 120, (
        "a market title of 120+ characters"
    )
    members = [
        r["details"]
        for r in rows(sample, "SELECT details FROM signals WHERE kind = ?", (KIND_CONGRESS_TRADE,))
    ]
    assert any(len(d["member"]["name"]) >= 40 and len(d["committees"]) >= 3 for d in members)
    assert sample.scalar(
        "SELECT COUNT(*) FROM transactions WHERE amount_min = 1000001 AND amount_max = 5000000"
    )
    assert sample.scalar("SELECT COUNT(*) FROM signals WHERE subject LIKE 'CIK%'"), (
        "an issuer without a ticker"
    )
    assert sample.scalar("SELECT COUNT(*) FROM transactions WHERE source = ? AND price IS NULL", (SRC_FORM4,))


def test_disclosure_lags_look_like_the_real_ones(sample):
    form4 = sample.lag_stats(SRC_FORM4)
    assert 1 <= form4["median"] <= 3 and form4["max"] > 5, "a day or two, with a late outlier"
    for source in (SRC_HOUSE, SRC_SENATE):
        lags = sample.lag_stats(source, limit_days=45)
        assert 5 <= lags["min"] and 20 <= lags["median"] <= 35 and lags["over_limit"] >= 1, (source, lags)


# --- one consistent story ------------------------------------------------------------------------------
def test_nothing_happens_after_now_or_before_what_caused_it(sample):
    check_story_order(sample, NOW)


def test_records_carry_the_start_of_the_run_that_found_them(sample):
    starts = {(r["bot"], r["started_at"]) for r in rows(sample, "SELECT bot, started_at FROM bot_runs")}
    for f in rows(sample, "SELECT source, observed_at FROM filings"):
        assert (SOURCE_BOT[f["source"]], f["observed_at"]) in starts, f
    for t in rows(sample, "SELECT observed_at FROM whale_trades"):
        assert (BOT_WHALES, t["observed_at"]) in starts, t


@pytest.mark.parametrize("now", OTHER_MOMENTS, ids=lambda moment: moment.strftime("%a-%Y-%m-%d-%H%M"))
def test_the_story_holds_at_awkward_moments(tmp_path, now):
    _, store, counts = build(tmp_path / "sample.db", now)
    try:
        assert all(
            counts[what] == store.scalar(f"SELECT COUNT(*) FROM {table}") for what, table in TABLES.items()
        )
        live = live_signals(store)
        assert {s["status"] for s in live} == set(SIGNAL_STATUSES)
        assert {s["kind"] for s in live} == set(SIGNAL_KINDS)
        assert {p["status"] for p in rows(store, "SELECT status FROM paper_positions")} >= {
            "pending", "open", "closed", "skipped"}  # fmt: skip
        assert store.scalar("SELECT COUNT(*) FROM alerts WHERE delivered_at IS NULL") == 1
        assert store.scalar("SELECT COUNT(*) FROM bot_runs WHERE ok = 0") == 1
        for since in (None, store.kv_get("session_started_at"), iso(now - timedelta(hours=24))):
            funnel_matches_runs(store, since)
        check_story_order(store, now)
    finally:
        store.close()


# --- the terminal on the sample desk -------------------------------------------------------------------
def test_every_view_of_the_terminal_runs_on_the_sample_desk(desk, sample):
    settings = desk[0]
    for window in web.WINDOWS:
        view = web.overview(sample, settings, None, window, demo=True)
        assert view["demo"] is True, window
        json.dumps(view)
    everything = web.overview(sample, settings, None, "all", demo=True)
    assert everything["funnel"]["scanned"] == sample.funnel()["scanned"]
    for source in (None, *SOURCES):
        assert web.tape(sample, 500, source)["items"], source
    for status in (None, *SIGNAL_STATUSES):
        for kind in (None, *SIGNAL_KINDS):
            json.dumps(web.signals(sample, status=status, kind=kind, limit=500, include_backfill=True))
    for signal_id in column(sample, "SELECT id FROM signals"):
        detail = web.signal_detail(sample, signal_id)
        assert detail is not None and json.dumps(detail)
    views = [web.alerts(sample, 200), web.paper(sample, settings), web.whales(sample), web.rubric_view(settings),
             web.state_token(sample)]  # fmt: skip
    for view in views:
        json.dumps(view)
    assert len(web.whales(sample)["tracked"]) == 50


def test_every_endpoint_answers_on_the_sample_desk(desk, sample):
    app = create_app(desk[0], sample, demo=True)
    client = TestClient(app, base_url="http://127.0.0.1")  # a name the terminal answers to
    signal_ids = column(sample, "SELECT id FROM signals")
    paths = [f"/api/overview?window={window}" for window in web.WINDOWS] + ["/api/signals?backfill=true"]
    for route in app.routes:
        if isinstance(route, APIRoute) and "GET" in route.methods:
            if "{signal_id}" in route.path:
                paths += [route.path.replace("{signal_id}", str(signal_id)) for signal_id in signal_ids]
            else:
                paths.append(route.path)
    assert len(paths) > len(signal_ids) + len(web.WINDOWS) + 5
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, path
    assert client.get("/api/overview").json()["demo"] is True


def free_port() -> int:
    """A free port in the range the project's tests may use (8800-8899)."""
    for port in range(8800, 8900):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    pytest.skip("no free port between 8800 and 8899")


# uvicorn raises the signal that stopped it again once it has shut down; cmd_demo's own handlers take
# it, so SIGTERM (what systemd and docker send) cleans up as Ctrl-C does.
@pytest.mark.parametrize(
    "sig", [pytest.param(signal.SIGINT, id="SIGINT"), pytest.param(signal.SIGTERM, id="SIGTERM")]
)
def test_cli_demo_serves_the_sample_terminal_and_shuts_down_cleanly(tmp_path, sig):
    port = free_port()
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in config.ENV_VARS}
    env.update(INSIDERDESK_DB=str(tmp_path / "desk.db"), INSIDERDESK_HOME=str(tmp_path), PRICE_PROVIDER="none",
               TMPDIR=str(scratch))  # fmt: skip
    proc = subprocess.Popen(
        [sys.executable, "-m", "insiderdesk.cli", "demo", "--port", str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, cwd=tmp_path,
    )  # fmt: skip
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        body = None
        for _ in range(150):
            try:
                body = json.loads(opener.open(f"http://127.0.0.1:{port}/api/overview", timeout=2).read())
                break
            except OSError:
                time.sleep(0.1)
        assert body is not None, "the sample terminal never came up"
        assert body["demo"] is True and body["funnel"]["scanned"] > 0
        proc.send_signal(sig)
        output, _ = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 0, output
    assert demo.BANNER in output and "Traceback" not in output
    assert not (tmp_path / "desk.db").exists(), "the sample desk never touches the configured database"
    assert list(scratch.iterdir()) == [], "the throwaway database is removed on the way out"
