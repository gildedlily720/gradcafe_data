"""The terminal's API: read-only, computed from stored records, and never leaking a secret."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from factories import form4_filing
from helpers import no_sleep, run
from insiderdesk.config import Settings
from insiderdesk.engine import Engine
from insiderdesk.http import Http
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
