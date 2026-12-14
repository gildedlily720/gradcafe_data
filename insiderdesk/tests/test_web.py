"""The terminal's API: read-only, computed from stored records, and never leaking a secret."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factories import congress_signal, form4_filing, house_filing
from helpers import no_sleep, run
from insiderdesk import store as store_module
from insiderdesk.bots.base import Bot, Context
from insiderdesk.bots.convergence import Convergence
from insiderdesk.config import Settings
from insiderdesk.engine import Engine
from insiderdesk.http import Http
from insiderdesk.models import BOT_CONGRESS, BOT_CONVERGENCE, KILLED, SRC_HOUSE, Filing, RunStats
from insiderdesk.timeutil import iso, utcnow
from insiderdesk.web import app as web
from insiderdesk.web import create_app
from seeding import seed

SECRET_WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/SECRET-token_value"
SECRET_CONTACT = "ops@example.org"
LOCAL = "http://127.0.0.1"  # the terminal answers only to the names it is reached by (see below)


@pytest.fixture
def client(settings, store, capsys):
    settings.discord_webhook_url = ""
    seed(settings, store)
    capsys.readouterr()  # swallow the console briefs
    return TestClient(create_app(settings, store), base_url=LOCAL)


def test_overview_numbers_come_from_the_stored_records(client):
    data = client.get("/api/overview?window=all").json()
    funnel = data["funnel"]
    assert (funnel["scanned"], funnel["kept"], funnel["killed"]) == (3, 1, 2)
    assert funnel["noise_killed_pct"] == 66.7
    by_key = {s["key"]: s for s in data["sources"]}
    assert (by_key["form4"]["scanned"], by_key["form4"]["killed"], by_key["form4"]["noise_killed_pct"]) == (
        2,
        1,
        50.0,
    )
    assert by_key["form4"]["reasons"] == [{"code": "f4_sale", "label": "Sale (code S)", "n": 1}]
    assert by_key["polymarket"]["scanned"] == 1 and by_key["house_ptr"]["scanned"] == 0
    assert by_key["form4"]["lag_days"]["n"] == 2 and by_key["polymarket"]["lag_days"] is None
    assert {r["code"] for r in data["kill_reasons"]} == {"f4_sale", "pm_no_cluster"}
    assert funnel["signals"]["total"] == 3 and funnel["alerts"]["total"] == funnel["signals"]["briefed"]
    assert [b["name"] for b in data["bots"]] == ["form4", "congress", "whales", "convergence", "brief"]
    form4 = data["bots"][0]
    assert (
        form4["title"] == "FORM 4 WATCH" and form4["last_run"]["ok"] == 1 and form4["totals"]["scanned"] == 2
    )
    assert data["threshold"] == 80 and data["engine_attached"] is False


def test_older_records_are_shown_as_history_and_stay_out_of_the_funnel(client, store):
    before = client.get("/api/overview?window=all").json()
    assert before["history"] == {"records": 0, "signals": 0}
    old = form4_filing(accession="0000999001-26-000500", published_at="2026-10-01T15:00:00Z")
    old.is_backfill = True
    store.save_filing(old)
    after = client.get("/api/overview?window=all").json()
    assert after["funnel"] == before["funnel"]
    assert after["history"] == {"records": 1, "signals": 0}
    by_key = {s["key"]: s for s in after["sources"]}
    assert by_key["form4"]["history"] == 1 and by_key["house_ptr"]["history"] == 0
    flagged = [i for i in client.get("/api/tape").json()["items"] if i["is_backfill"]]
    assert [i["id"] for i in flagged] == [f"f{store.find_filing(old.source, old.ext_id)['id']}"]


def test_history_alone_reads_the_same_on_the_bot_cards_and_in_the_funnel(settings, store, monkeypatch):
    """Right after the desk opens, CONGRESS RADAR's first poll may find only older reports: it stores
    them as history and makes a candidate of each kept row, which CONVERGENCE scores only for the
    record. The funnel counts none of it, so the overview says, for the chosen window, how much
    history the funnel left out and how many of each bot's candidates are history."""
    clock = {"now": utcnow()}
    monkeypatch.setattr(store_module, "_now", lambda: iso(clock["now"]))  # the store stamps on this clock

    def report(doc_id: str, ticker: str, *, history: bool) -> Filing:
        published = "2026-10-01T00:00:00Z" if history else iso(clock["now"])
        filing = house_filing(doc_id=doc_id, ticker=ticker, published_at=published)
        filing.is_backfill = history
        store.save_filing(filing)
        return filing

    def candidate(filing: Filing, ticker: str) -> None:
        signal = congress_signal(doc_id=filing.ext_id, ticker=ticker, published_at=filing.published_at)
        signal.is_backfill = filing.is_backfill
        store.upsert_signal(signal)

    def first_poll() -> RunStats:  # three older reports, two of them with a kept row
        for doc_id in ("20038001", "20038002", "20038003"):
            older = report(doc_id, "ACME", history=True)
            if doc_id != "20038003":
                candidate(older, "ACME")
        return RunStats(signals=2)  # every new candidate, history too, as the source bots count them

    def second_poll() -> RunStats:  # a new report, on another company
        candidate(report("20039001", "BETA", history=False), "BETA")
        return RunStats(scanned=1, kept=1, signals=1)

    def broken_poll() -> RunStats:  # an older report stored before the listing broke off
        candidate(report("20038004", "ACME", history=True), "ACME")
        raise RuntimeError("the listing broke off")

    polls = [first_poll, second_poll, broken_poll]

    class Radar(Bot):
        name = BOT_CONGRESS

        async def run_once(self) -> RunStats:
            return polls.pop(0)()

    def now():
        return clock["now"]

    http = Http(settings, store, sleep=no_sleep)
    ctx = Context(settings=settings, store=store, http=http, now=now)
    bots = {bot.name: bot for bot in (Radar(ctx), Convergence(ctx))}
    engine = Engine(settings, store=store, http=http, bots=bots, now=now)

    def cycle() -> tuple[dict, dict, dict]:
        run(engine.run_cycle())
        clock["now"] += timedelta(minutes=5)
        data = web.overview(store, settings, engine, "session")
        cards = {b["name"]: b for b in data["bots"]}
        return data, cards[BOT_CONGRESS], cards[BOT_CONVERGENCE]

    data, radar, scorer = cycle()
    assert data["funnel"]["scanned"] == 0 and data["funnel"]["signals"]["total"] == 0
    assert data["window_history"] == {
        "records": 3,
        "by_source": {"form4": 0, "house_ptr": 3, "senate_ptr": 0, "polymarket": 0},
        "signals": {"total": 2, "new": 0, "killed": 2, "passed": 0, "briefed": 0, "suppressed": 0},
    }
    assert data["history"] == {"records": 3, "signals": 2}  # all time, as before
    assert (radar["totals"]["signals"], radar["history"]) == (2, 2)  # "2 candidates, 2 of them from history"
    assert (scorer["totals"]["scanned"], scorer["totals"]["killed"], scorer["history"]) == (2, 2, 2)
    reasons = {s["kill_reason"] for s in store.query("SELECT kill_reason FROM signals")}
    assert reasons == {"stale_at_first_sight"}  # scored only for the record

    second = iso(clock["now"])
    data, radar, scorer = cycle()
    assert data["funnel"]["signals"]["total"] == 1 and data["window_history"]["signals"]["total"] == 2
    assert (radar["totals"]["signals"], radar["history"]) == (3, 2)
    assert (scorer["totals"]["scanned"], scorer["history"]) == (3, 2)

    # A run that fails counts no candidates, so nothing it stored is called its history; the funnel
    # leaves that out as history all the same, and CONVERGENCE scores it, only for the record.
    data, radar, scorer = cycle()
    assert radar["totals"]["failed"] == 1 and (radar["totals"]["signals"], radar["history"]) == (3, 2)
    assert (data["window_history"]["records"], data["window_history"]["signals"]["total"]) == (4, 3)
    assert (scorer["totals"]["scanned"], scorer["history"]) == (4, 3)

    everything = web.overview(store, settings, engine, "all")
    assert everything["funnel"]["signals"]["total"] == 1  # the new report's candidate alone
    assert everything["window_history"]["records"] == everything["history"]["records"] == 4
    assert everything["window_history"]["signals"]["total"] == everything["history"]["signals"] == 3

    # A window that opens with the second poll holds the broken poll's history alone ...
    assert (store.history_counts(second)["records"], store.history_counts(second)["signals"]) == (1, 1)
    runs = store.bot_status(second)
    assert (runs[BOT_CONGRESS]["totals"]["signals"], runs[BOT_CONGRESS]["history"]) == (1, 0)
    assert (runs[BOT_CONVERGENCE]["totals"]["scanned"], runs[BOT_CONVERGENCE]["history"]) == (2, 1)
    later = iso(clock["now"])  # ... and one that opens after all of it counts none of it
    assert store.history_counts(later)["records"] == store.history_counts(later)["signals"] == 0
    assert all(status["history"] == 0 for status in store.bot_status(later).values())
    run(http.aclose())


def test_tape_merges_filings_and_fills_newest_first(client):
    items = client.get("/api/tape").json()["items"]
    assert len(items) == 3
    assert {i["source"] for i in items} == {"form4", "polymarket"}
    fill = next(i for i in items if i["source"] == "polymarket")
    assert (
        fill["actor"] == "whale-one"
        and fill["reason"] == "pm_no_cluster"
        and fill["url"].startswith("https://polygonscan.com/tx/0x")
    )
    killed = next(i for i in items if i["reason"] == "f4_sale")
    assert killed["disposition"] == "killed" and killed["reason_label"] == "Sale (code S)"
    only = client.get("/api/tape?source=form4").json()["items"]
    assert len(only) == 2 and all(i["source"] == "form4" for i in only)
    assert client.get("/api/tape?source=nope").status_code == 400


def test_signals_show_score_components_and_fate(client):
    items = client.get("/api/signals").json()["items"]
    assert len(items) == 3
    by_kind = {i["kind"]: i for i in items}
    insider = by_kind["insider_buy"]
    assert insider["status"] == "briefed" and insider["score"] >= insider["threshold"] == 80
    assert {c["code"] for c in insider["components"]} >= {"base", "role", "size"}
    weak = by_kind["congress_trade"]
    assert weak["status"] == "killed" and weak["kill_reason"] == "score_below_threshold"
    assert weak["kill_reason_label"] == "Convergence score below the threshold"
    assert insider["veto"] is None and weak["veto"] is None
    killed_only = client.get("/api/signals?status=killed").json()["items"]
    assert [i["kind"] for i in killed_only] == ["congress_trade"]
    assert client.get("/api/signals?kind=whale_cluster").json()["items"][0]["kind_label"] == "Whale cluster"


def test_signal_detail_links_the_filing_rows_and_the_brief(client):
    insider = next(i for i in client.get("/api/signals").json()["items"] if i["kind"] == "insider_buy")
    detail = client.get(f"/api/signals/{insider['id']}").json()
    assert detail["details"]["accession"] == "0000999001-26-000010"
    assert (
        detail["filings"][0]["rows"][0]["tx_code"] == "P"
        and detail["filings"][0]["rows"][0]["disposition"] == "kept"
    )
    assert len(detail["alert"]["lines"]) == 5 and detail["alert"]["lines"][0].startswith("INSIDER BUY · ACME")
    assert "cluster" in detail["evidence"]
    assert client.get("/api/signals/424242").status_code == 404


def test_alerts_are_five_plain_lines(client):
    items = client.get("/api/alerts").json()["items"]
    assert items and all(len(a["lines"]) == 5 for a in items)
    assert all("**" not in line and "​" not in line for a in items for line in a["lines"])
    assert all(a["channel"] == "console" and a["delivered_at"] for a in items)


def test_state_token_changes_when_something_new_is_recorded(client, store):
    before = client.get("/api/state").json()["token"]
    assert client.get("/api/state").json()["token"] == before
    store.save_filing(form4_filing(accession="0000999001-26-000123"))
    assert client.get("/api/state").json()["token"] != before


def test_paper_whales_rubric_and_health(client):
    paper = client.get("/api/paper").json()
    assert paper["stake_usd"] == 100.0 and paper["benchmark"] == "SPY" and paper["positions"] == []
    whales = client.get("/api/whales").json()
    assert whales["tracked"] == [
        {"rank": 1, "address": "0x" + "1" * 40, "name": "whale-one", "pnl": 9e6, "volume": 5e7}
    ]
    rubric = client.get("/api/rubric").json()
    assert rubric["threshold"] == 80 and "f4_sale" in rubric["kill_reasons"]
    assert client.get("/healthz").json()["ok"] is True
    assert client.get("/api/overview?window=bogus").status_code == 400


def test_the_rubric_view_serves_the_rubric_in_effect_as_json(client, settings):
    resp = client.get("/api/rubric")
    assert resp.status_code == 200 and resp.headers["content-type"] == "application/json"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == json.loads(json.dumps(web.rubric_view(settings)))


def _looped() -> dict:
    loop: list = []
    loop.append(loop)
    return {"loop": loop}


@pytest.mark.parametrize(
    "section, problem",
    [(lambda: {"logo": b"\xff"}, "UnicodeDecodeError"), (lambda: {"notes": float("nan")}, "ValueError"),
     (_looped, "RecursionError"), (lambda: {"note": "\ud800"}, "UnicodeEncodeError")],
    ids=["binary", "nan", "loop", "lone-surrogate"],
)  # fmt: skip
def test_a_rubric_json_cannot_carry_is_said_by_the_rubric_view_not_a_500(
    client, monkeypatch, caplog, section, problem
):
    """load_rubric refuses what JSON cannot carry (tests/test_scoring.py). Should anything still slip
    by it, the rubric view answers with the problem, as for a rubric that does not load, and the
    terminal shows it as a refused view: never an internal error that says nothing."""
    real = web.load_rubric
    monkeypatch.setattr(web, "load_rubric", lambda settings: replace(real(settings), insider_buy=section()))
    with caplog.at_level(logging.WARNING, logger="insiderdesk.web"):
        resp = client.get("/api/rubric")
    assert resp.status_code == 200, resp.text
    error = resp.json()["error"]
    assert error.startswith(f"the scoring rubric loaded but cannot be served as JSON ({problem}: "), error
    assert "cannot be served" in caplog.text
    assert client.get("/api/overview").status_code == 200


def test_the_api_is_read_only_and_sets_safe_headers(client):
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)("/api/signals").status_code == 405
    resp = client.get("/api/overview")
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'self'" in resp.headers["content-security-policy"]
    assert client.get("/openapi.json").status_code == 404 and client.get("/docs").status_code == 404
    page = client.get("/")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]


@pytest.mark.parametrize(
    "host",
    [
        "rebind.attacker.example",
        "rebind.attacker.example:8765",
        "127.0.0.1.attacker.example:8765",
        "localhost.attacker.example",
        "testserver",
        "[::2]:8765",
        "127.0.0.1:port",
        "",
    ],
)
def test_a_request_under_any_other_host_name_is_refused(settings, store, host):
    """DNS rebinding: a page on another site makes the browser send requests to this machine under
    that site's own name, and read the answers as its own. Under any name the terminal is not reached
    by, every path answers 400 and shows nothing."""
    seed(settings, store)
    client = TestClient(create_app(settings, store), base_url=LOCAL)
    for path in ("/api/signals", "/api/overview?window=all", "/api/state", "/", "/healthz", "/static/app.js"):
        response = client.get(path, headers={"Host": host})
        assert response.status_code == 400, path
        assert response.text == "Invalid host header", path
        assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("host", [b"127.0.0.1:\xb2", b"[::1]:\xb2", b"localhost:8\xb2"])
def test_a_port_that_is_not_ascii_digits_is_refused(settings, store, host):
    """R3H-02: str.isdigit() passed '²' (byte 0xB2 of a header read as Latin-1) as a port."""
    from insiderdesk.web.app import host_name

    assert host_name(host.decode("latin-1")) is None
    client = TestClient(create_app(settings, store), base_url=LOCAL)
    response = client.get("/healthz", headers={"Host": host})
    assert response.status_code == 400 and response.text == "Invalid host header"


@pytest.mark.parametrize(
    ("bind", "host"),
    [
        ("127.0.0.1", "127.0.0.1:8765"),
        ("127.0.0.1", "localhost:8765"),
        ("127.0.0.1", "LOCALHOST"),
        ("127.0.0.1", "[::1]:8765"),
        ("127.0.0.1", "[::1]"),
        ("0.0.0.0", "127.0.0.1:8765"),  # Docker: bound to every address, reached through the published port
        ("0.0.0.0", "localhost:8765"),
        ("192.168.1.20", "192.168.1.20:8765"),  # the address it was bound to
        ("::1", "[::1]:9000"),
        ("127.0.0.1", "desk.example.net"),  # INSIDERDESK_ALLOWED_HOSTS, e.g. behind the operator's proxy
        ("127.0.0.1", "Desk.Example.Net:443"),
        ("127.0.0.1", "[fd00::5]:8765"),
    ],
)
def test_the_terminal_answers_to_its_local_names_its_bind_address_and_the_configured_names(
    settings, store, bind, host
):
    settings.host = bind
    settings.allowed_hosts = ("desk.example.net", "[fd00::5]")
    client = TestClient(create_app(settings, store), base_url=LOCAL)
    for path in ("/healthz", "/api/state", "/"):
        assert client.get(path, headers={"Host": host}).status_code == 200, (path, host)


def test_allowed_host_names_are_read_from_the_environment():
    loaded = Settings.load(
        {"INSIDERDESK_ALLOWED_HOSTS": " desk.example.net, Other.Example.org:8443 ,,"}, use_files=False
    )
    assert loaded.allowed_hosts == ("desk.example.net", "other.example.org:8443")
    assert Settings.load({}, use_files=False).allowed_hosts == ()


def test_no_endpoint_leaks_the_contact_address_the_webhook_or_the_session_store(settings, store, capsys):
    settings.sec_user_agent = f"Test Operator {SECRET_CONTACT}"
    seed(settings, store)
    capsys.readouterr()
    settings.discord_webhook_url = SECRET_WEBHOOK
    store.kv_set("senate_efd_session", {"sessionid": "SECRET-cookie-value", "csrftoken": "SECRET-csrf"})
    http = Http(settings, store, sleep=no_sleep)
    engine = Engine(settings, store=store, http=http, bots={})
    client = TestClient(create_app(settings, store, engine), base_url=LOCAL)
    signal_id = client.get("/api/signals").json()["items"][0]["id"]
    paths = ["/api/overview?window=all", "/api/tape", "/api/signals", f"/api/signals/{signal_id}", "/api/alerts",
             "/api/paper", "/api/whales", "/api/rubric", "/api/state", "/healthz", "/"]  # fmt: skip
    for path in paths:
        body = client.get(path).text
        for secret in (
            SECRET_CONTACT,
            "SECRET-token_value",
            "SECRET-cookie-value",
            "SECRET-csrf",
            "Test Operator",
        ):
            assert secret not in body, f"{path} leaks {secret}"
    config = client.get("/api/overview").json()["config"]
    assert config["sec_user_agent_set"] is True and config["discord_webhook_set"] is True
    assert "sec_user_agent" not in config and "discord_webhook_url" not in config
    run(http.aclose())


def test_overview_with_a_live_engine_reports_bot_state(settings, store):
    http = Http(settings, store, sleep=no_sleep)
    engine = Engine(settings, store=store, http=http, bot_names=["convergence", "brief"])
    run(engine.run_cycle())
    data = web.overview(store, settings, engine, "session")
    by_name = {b["name"]: b for b in data["bots"]}
    assert by_name["convergence"]["selected"] and by_name["convergence"]["enabled"] is True
    assert by_name["convergence"]["about"]["threshold"] == 80
    assert by_name["form4"]["selected"] is False and by_name["form4"]["enabled"] is False
    assert data["window"]["since"] == data["session_started_at"] is not None
    assert data["http"]["total_requests"] == 0 and data["engine_attached"] is True
    json.dumps(data)  # everything must be serialisable
    run(http.aclose())


def test_unknown_window_is_rejected_by_the_view(store):
    with pytest.raises(ValueError):
        web.window_since(store, "1y")


def test_an_odd_date_in_a_stored_report_does_not_break_the_overview(settings, store):
    """OVM-02: a report whose filing_date or visible_at is a list or an object made the all-time
    figures raise AttributeError, so every /api/overview answered 500 until that report was gone."""
    # The published day stands in for the filing date; a sighting time that is not text is none.
    for ext, payload in (
        ("1", {"filing_date": ["2026-12-09"], "visible_at": "2026-12-11T14:00:00Z"}),
        ("2", {"filing_date": "2026-12-09", "visible_at": {"at": "2026-12-11T14:00:00Z"}}),
    ):
        store.save_filing(
            Filing(source=SRC_HOUSE, ext_id=ext, url="u", actor="Rep X", disposition=KILLED,
                   kill_reason="ptr_no_transactions", form_type="PTR", published_at="2026-12-09T05:00:00Z",
                   payload={"published_precision": "date", **payload})
        )  # fmt: skip
    client = TestClient(create_app(settings, store), base_url=LOCAL, raise_server_exceptions=False)
    response = client.get("/api/overview?window=all")
    assert response.status_code == 200, response.text
    house = {s["key"]: s for s in response.json()["sources"]}[SRC_HOUSE]
    assert house["visibility"] == {"n": 1, "dated": {"n": 1, "median_days": 2, "p90_days": 2, "max_days": 2}}


def _open_connections(path) -> int:
    """The connections open on the database at ``path``, by their descriptors of its write-ahead log:
    SQLite opens ``<db>-wal`` once per connection and closes it with the connection. Its descriptors
    of the database file itself are no measure: SQLite keeps a closed connection's one open, for the
    next connection to reuse, while another holds a lock on the file (in WAL mode, always), so they
    follow the most threads that ever used the store at once (OVM-03)."""
    count, wal = 0, f"{os.path.realpath(path)}-wal"  # readlink gives the real path
    for fd in Path("/proc/self/fd").iterdir():
        try:
            if os.readlink(fd) == wal:
                count += 1
        except OSError:
            continue
    return count


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="counts open files through /proc")
def test_requests_on_fresh_worker_threads_do_not_pile_up_open_files(client, settings):
    """Every request below runs on a worker thread that ends with it, as the server's idle workers
    do. The open files on the database must stay level: each left-behind connection holds some."""
    assert client.get("/api/overview?window=all").status_code == 200
    before = _open_connections(settings.db_path)
    assert before >= 1, "no connection counted: is the database in WAL mode?"
    for _ in range(40):
        assert client.get("/api/overview").status_code == 200
        assert client.get("/api/state").status_code == 200
    assert _open_connections(settings.db_path) <= before + 4


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="counts open files through /proc")
def test_bursts_after_the_idle_workers_retire_do_not_pile_up_open_files(settings, store, monkeypatch, capsys):
    """The server retires a worker thread after 10 s idle, so each burst of requests after a pause
    runs on new threads (here the idle time is cut to 50 ms, and the bursts come at least 0.2 s
    apart)."""
    from anyio._backends import _asyncio as anyio_backend

    monkeypatch.setattr(anyio_backend.WorkerThread, "MAX_IDLE_TIME", 0.05)
    settings.discord_webhook_url = ""
    seed(settings, store)
    with TestClient(create_app(settings, store), base_url=LOCAL) as client:

        def burst() -> None:
            paths = ["/api/overview?window=24h", "/api/state"] * 4
            with ThreadPoolExecutor(8) as pool:
                assert set(pool.map(lambda path: client.get(path).status_code, paths)) == {200}

        def settled() -> int:
            """The open connections at the same point after every burst, however many threads it used.
            Once they are idle, the next request reuses one worker and anyio stops the others; once
            those have ended, the first use of the store by a new thread closes their connections."""
            time.sleep(0.2)  # every worker idle for longer than MAX_IDLE_TIME
            assert client.get("/api/state").status_code == 200
            deadline = time.monotonic() + 10
            while sum(isinstance(t, anyio_backend.WorkerThread) for t in threading.enumerate()) > 1:
                assert time.monotonic() < deadline, "the stopped worker threads did not end"
                time.sleep(0.01)
            fresh = threading.Thread(target=lambda: store.conn)
            fresh.start()
            fresh.join()
            return _open_connections(settings.db_path)

        counts = []
        for _ in range(10):
            burst()
            counts.append(settled())
    # Level, not growing: a connection left behind by each retired thread adds up burst after burst.
    assert min(counts) >= 2, counts  # the anchor and this thread's connection: it measures something
    assert max(counts[-3:]) <= max(counts[:3]) + 1, counts


# --- the overview's cost follows the window, not the history kept -------------------------------------
BIG_TABLES = {"filings", "transactions", "bot_runs", "whale_trades", "unreadable_rows", "signals"}
SMALL_INDEXES = {"bot_runs_open"}  # partial: holds only the runs in progress


def _whole_table_reads(store, statements: list[str]) -> list[str]:
    """Plan steps that read a growing table whole: a table scan, or an index walked end to end
    (an index walked in order under a LIMIT stops after the rows it needs)."""
    found = set()
    for sql in statements:
        if not sql.lstrip().upper().startswith(("SELECT", "WITH")):
            continue
        aliases = {a: t for t, a in re.findall(r"(?:FROM|JOIN)\s+(\w+)\s+(?:AS\s+)?(\w+)", sql, re.I)}
        for row in store.conn.execute(f"EXPLAIN QUERY PLAN {sql}"):
            scan = re.match(r"SCAN (\w+)", row[3])
            index = re.search(r"USING (?:COVERING )?INDEX (\w+)", row[3])
            if (
                scan
                and aliases.get(scan[1], scan[1]) in BIG_TABLES
                and not (index and index[1] in SMALL_INDEXES)
            ):
                if index is None or " LIMIT " not in sql.upper():
                    found.add(f"{row[3]}  <-  {sql[:100]}")
    return sorted(found)


def test_the_terminal_reads_no_whole_table_once_the_all_time_figures_are_known(client, store, monkeypatch):
    """The terminal polls these every few seconds. Once the all-time lag and visibility figures are
    computed, a request reads indexes and the window's rows only: a whole-table read per request
    makes every poll slower as months of records pile up, until the terminal times out."""
    assert client.get("/api/overview?window=24h").status_code == 200  # computes the all-time figures
    statements: list[str] = []
    connect = store._connect

    def traced():
        conn = connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(store, "_connect", traced)  # every request here runs on a fresh worker thread
    for path in ("/api/overview?window=24h", "/api/state", "/api/tape?limit=80"):
        assert client.get(path).status_code == 200
    assert any("FROM bot_runs" in sql for sql in statements), "nothing was traced"
    assert _whole_table_reads(store, statements) == []


def _until(check, seconds: float = 10.0):
    """Ask ``check`` again until it returns something true, for ``seconds`` at most."""
    deadline = time.monotonic() + seconds
    while True:
        found = check()
        if found or time.monotonic() > deadline:
            return found
        time.sleep(0.02)


def test_the_all_time_figures_are_computed_once_and_again_after_a_filing_is_stored(
    client, store, monkeypatch
):
    calls: list[str] = []
    lag_stats = store.lag_stats

    def counted(source, *args, **kwargs):
        calls.append(source)
        return lag_stats(source, *args, **kwargs)

    monkeypatch.setattr(store, "lag_stats", counted)
    for window in ("24h", "all", "24h"):
        first = client.get(f"/api/overview?window={window}").json()
    assert sorted(calls) == ["form4", "house_ptr", "senate_ptr"]  # once per dated source, not per request
    lag = {s["key"]: s for s in first["sources"]}["form4"]["lag_days"]
    store.save_filing(
        form4_filing(accession="0000999001-26-000124", owner_cik="0001700009", tx_date="2026-11-30")
    )

    def form4_rows() -> int:
        data = client.get("/api/overview?window=24h").json()
        return {s["key"]: s for s in data["sources"]}["form4"]["lag_days"]["n"]

    assert form4_rows() == lag["n"]  # answered at once with what was computed, while a new pass runs
    # A new filing (stored, or replacing a placeholder) has a new id: computed again, once.
    assert _until(lambda: form4_rows() == lag["n"] + 1)
    assert len(calls) == 6


def test_requests_during_a_recomputation_get_the_figures_already_computed(
    settings, store, monkeypatch, capsys
):
    """On a desk a year old the figures take seconds to compute, and the terminal gives up on a
    request after 8: no request waits for a pass over the history once there are figures to show."""
    seed(settings, store)
    cache = web.AllTimeStats(store)
    before = cache.get()
    store.save_filing(form4_filing(accession="0000999001-26-000125", owner_cik="0001700010"))
    entered, release = threading.Event(), threading.Event()
    passes: list[str] = []
    lag_stats = store.lag_stats

    def slow(source, *args, **kwargs):
        passes.append(source)
        entered.set()
        release.wait(10)
        return lag_stats(source, *args, **kwargs)

    monkeypatch.setattr(store, "lag_stats", slow)

    def timed_get() -> tuple[object, float]:
        began = time.monotonic()
        return cache.get(), time.monotonic() - began

    try:
        figures, first = timed_get()  # stale: answered at once, and a pass starts in the background
        assert figures is before
        assert entered.wait(10)
        figures, second = timed_get()  # no second pass over the history while one is running
        assert figures is before
        assert first < 2 and second < 2, (first, second)  # the pass is held for up to 10 s
    finally:
        release.set()
    assert _until(lambda: cache.get() is not before)
    assert cache.get()["form4"]["lag_days"]["n"] == before["form4"]["lag_days"]["n"] + 1
    assert sorted(passes) == ["form4", "house_ptr", "senate_ptr"]


def test_a_request_that_saw_the_old_figures_as_the_pass_ended_starts_no_second_pass(
    settings, store, monkeypatch, capsys
):
    """OVM-01: a request read the old figures, then the running pass ended before it tried the lock.
    It found the lock free and started a second pass over the whole history for the same filings
    (seconds of work on a desk a year old), and made the test above fail under load."""
    seed(settings, store)
    cache = web.AllTimeStats(store)
    before = cache.get()
    store.save_filing(form4_filing(accession="0000999001-26-000127", owner_cik="0001700012"))
    entered, release = threading.Event(), threading.Event()
    passes: list[tuple[str, threading.Thread]] = []
    lag_stats = store.lag_stats

    def held(source, *args, **kwargs):
        passes.append((source, threading.current_thread()))
        entered.set()
        release.wait(10)
        return lag_stats(source, *args, **kwargs)

    monkeypatch.setattr(store, "lag_stats", held)
    assert cache.get() is before  # stale: a pass starts, held at its first source
    assert entered.wait(10)
    running = passes[0][1]
    newest_filing = cache._newest_filing

    def newest_then_the_pass_ends() -> int:
        newest = newest_filing()
        release.set()  # after this request read the old figures, before it tries the lock
        running.join(10)
        return newest

    monkeypatch.setattr(cache, "_newest_filing", newest_then_the_pass_ends)
    figures = cache.get()
    assert not running.is_alive()
    with cache._lock:  # a second pass, if one was started, holds the lock until it ends
        pass
    assert sorted(source for source, _ in passes) == ["form4", "house_ptr", "senate_ptr"]
    assert figures["form4"]["lag_days"]["n"] == before["form4"]["lag_days"]["n"] + 1  # what the pass made


def test_a_request_that_finds_a_pass_for_a_newer_filing_ended_starts_no_pass_of_its_own(
    settings, store, monkeypatch
):
    """A request read the old figures and newest filing N1; before it tried the lock, filing N2 was
    stored and another request ran a whole pass for N2. The first request then found the lock free
    and figures that were not for N1, started a pass labelled N1 over the same filings, and the next
    request, seeing N2 != N1, started a third."""
    seed(settings, store)
    cache = web.AllTimeStats(store)
    cache.get()
    store.save_filing(form4_filing(accession="0000999001-26-000131", owner_cik="0001700021"))
    passes: list[str] = []
    lag_stats = store.lag_stats

    def counted(source, *args, **kwargs):
        passes.append(source)
        return lag_stats(source, *args, **kwargs)

    monkeypatch.setattr(store, "lag_stats", counted)
    newest_filing = cache._newest_filing
    other_ran = threading.Event()

    def newest_then_another_request_runs_a_pass() -> int:
        newest = newest_filing()
        if threading.current_thread().name == "first":
            store.save_filing(form4_filing(accession="0000999001-26-000132", owner_cik="0001700022"))
            other = threading.Thread(target=cache.get, name="other")
            other.start()
            other.join(10)
            with cache._lock:  # the other request's pass ends
                pass
            other_ran.set()
        return newest

    monkeypatch.setattr(cache, "_newest_filing", newest_then_another_request_runs_a_pass)
    first = threading.Thread(target=cache.get, name="first")
    first.start()
    first.join(10)
    assert other_ran.is_set()
    with cache._lock:  # a pass the first request started, if any, ends
        pass
    monkeypatch.setattr(cache, "_newest_filing", newest_filing)
    cache.get()  # the next request
    with cache._lock:
        pass
    assert sorted(passes) == ["form4", "house_ptr", "senate_ptr"], passes
    assert cache._cached[0] == newest_filing()


def test_a_failed_recomputation_keeps_the_figures_and_is_tried_again(settings, store, monkeypatch, caplog):
    seed(settings, store)
    cache = web.AllTimeStats(store)
    before = cache.get()
    store.save_filing(form4_filing(accession="0000999001-26-000126", owner_cik="0001700011"))
    lag_stats = store.lag_stats

    def refused(*_args, **_kwargs):
        raise sqlite3.OperationalError("interrupted")  # the store closing under it, say

    monkeypatch.setattr(store, "lag_stats", refused)
    with caplog.at_level(logging.WARNING, logger="insiderdesk"):
        assert cache.get() is before
        assert _until(lambda: "figures were not updated (OperationalError: interrupted)" in caplog.text)
    monkeypatch.setattr(store, "lag_stats", lag_stats)
    assert _until(lambda: cache.get() is not before)  # the next request starts another pass
    assert cache.get()["form4"]["lag_days"]["n"] == before["form4"]["lag_days"]["n"] + 1


def test_state_token_changes_when_a_run_starts_and_when_it_ends(client, store):
    before = client.get("/api/state").json()["token"]
    run_id = store.start_run("form4")
    started = client.get("/api/state").json()["token"]
    store.finish_run(run_id, RunStats(scanned=1), ok=True)
    assert len({before, started, client.get("/api/state").json()["token"]}) == 3
