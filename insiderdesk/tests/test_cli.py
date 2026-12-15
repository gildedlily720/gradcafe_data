"""The command line: every read-only report, the one-shot pass, and the things it must never print."""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import httpx
import pytest
import respx

from helpers import run
from insiderdesk import cli, config
from insiderdesk.bots import Check
from insiderdesk.config import env_example
from insiderdesk.store import Store
from seeding import seed
from test_briefing import direction_formats

PROJECT = Path(__file__).resolve().parent.parent
WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A clean environment: no developer .env, no inherited settings, a private database."""
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [])
    for name in config.ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    db = tmp_path / "desk.db"
    monkeypatch.setenv("INSIDERDESK_DB", str(db))
    monkeypatch.setenv("PRICE_PROVIDER", "none")
    return db


@pytest.fixture
def seeded(env, settings, capsys):
    settings.db_path = env
    store = Store(env)
    ids = seed(settings, store)
    store.close()
    capsys.readouterr()
    return ids


def call(capsys, *argv: str) -> tuple[int, str]:
    code = cli.main(list(argv))
    return code, capsys.readouterr().out


def test_no_command_prints_help(env, capsys):
    code, out = call(
        capsys,
    )
    assert code == 0 and "never places a trade" in out and "senate-agreement" in out


def test_version(env, capsys):
    assert call(capsys, "version") == (0, "0.1.0\n")


def test_env_example_file_matches_the_code(env, capsys):
    code, out = call(capsys, "config", "--example")
    assert code == 0 and out == env_example()
    assert (PROJECT / ".env.example").read_text() == env_example(), (
        "regenerate with `insiderdesk config --example > .env.example`"
    )
    for name in config.ENV_VARS:
        assert f"# {name}=" in out
    assert "@gmail" not in out and "hooks.slack" not in out


def test_config_never_prints_secrets(env, capsys, monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "Jane Tester jane.tester@example.org")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    monkeypatch.setenv("FORM4_MIN_USD", "500000")
    code, out = call(capsys, "config")
    assert code == 0
    assert "jane.tester" not in out and "abcDEF" not in out and "Jane Tester" not in out
    assert "SEC_USER_AGENT" in out and "(set)" in out
    assert "500000" in out and "from your environment/.env" in out


def test_bad_setting_is_a_readable_error_not_a_traceback(env, capsys, monkeypatch):
    monkeypatch.setenv("CONVERGENCE_THRESHOLD", "150")
    code, out = call(capsys, "stats")
    assert code == 2 and "configuration error" in out and "CONVERGENCE_THRESHOLD" in out


def test_reports_on_an_empty_database(env, capsys):
    assert call(capsys, "stats")[0] == 0
    assert "no signals recorded yet" in call(capsys, "signals")[1]
    assert "no briefs yet" in call(capsys, "alerts")[1]
    assert "no delivered briefs yet, so no positions." in call(capsys, "paper")[1]
    assert call(capsys, "explain", "1") == (1, "no signal with id 1\n")


def test_stats_show_the_funnel_and_why_records_died(seeded, capsys):
    code, out = call(capsys, "stats")
    assert code == 0
    assert "scanned 3 official records · noise killed 2 (66.7%) · kept 1" in out
    assert "Sale (code S)" in out and "Fewer tracked wallets" in out
    assert "SEC Form 4" in out and "FORM 4 WATCH" in out
    data = json.loads(call(capsys, "stats", "--json")[1])
    assert data["funnel"]["scanned"] == 3 and data["window"]["key"] == "all"


def test_signals_alerts_and_explain(seeded, capsys):
    code, out = call(capsys, "signals")
    assert (
        code == 0
        and "Insider buy" in out
        and "briefed" in out
        and "Convergence score below the threshold" in out
    )
    killed = call(capsys, "signals", "--status", "killed", "--json")[1]
    assert [s["kind"] for s in json.loads(killed)["items"]] == ["congress_trade"]

    code, out = call(capsys, "alerts")
    assert code == 0 and "INSIDER BUY · ACME" in out and "sent via console" in out and "**" not in out

    code, out = call(capsys, "explain", str(seeded[0]))
    assert code == 0
    assert "score     85/100 (threshold 80) -> briefed" in out
    assert "+25" in out and "buyer is CEO" in out
    assert "filing 0000999001-26-000010 (form4)" in out and "brief" in out

    code, out = call(capsys, "explain", str(seeded[1]))
    assert "-> killed: Convergence score below the threshold" in out


def test_paper_report_after_a_ledger_pass(seeded, env, capsys, settings):
    settings.db_path = env
    code, out = call(capsys, "once", "--bots", "convergence,brief", "--log-level", "ERROR")
    assert code == 0 and "CONVERGENCE" in out and "paper ledger: opened 2" in out
    code, out = call(capsys, "paper")
    assert code == 0 and "No real orders, ever." in out
    assert "2 alerts: 0 open, 0 closed, 2 waiting for an entry price, 0 not tracked" in out
    data = json.loads(call(capsys, "paper", "--json")[1])
    assert data["summary"]["pending"] == 2 and data["summary"]["staked_usd"] == 0


def test_once_json_and_exit_codes(env, capsys):
    code, out = call(capsys, "once", "--bots", "convergence,brief", "--json", "--log-level", "ERROR")
    data = json.loads(out)
    assert code == 0 and data["bots"]["convergence"]["ok"] is True and data["load_errors"] == {}
    with pytest.raises(SystemExit) as exc:
        cli.main(["once", "--bots", "nonsense"])
    assert "unknown bot" in str(exc.value)


def test_rubric_report(env, capsys):
    code, out = call(capsys, "rubric")
    assert (
        code == 0
        and "briefed at 80/100 or more" in out
        and "[insider_buy]" in out
        and "[whale_cluster]" in out
    )
    assert json.loads(call(capsys, "rubric", "--json")[1])["threshold"] == 80


def test_doctor_offline_reports_setup_without_touching_the_network(env, capsys, monkeypatch):
    monkeypatch.setenv("INSIDERDESK_BOTS", "convergence,brief")
    with respx.mock(assert_all_called=False) as router:  # any request would raise
        code, out = call(capsys, "doctor", "--offline")
        assert not router.calls
    assert code == 0, out
    assert "scoring rubric" in out and "database" in out and "all checks passed" in out
    assert "not selected (INSIDERDESK_BOTS)" in out and "network checks skipped" in out


def test_doctor_flags_an_exposed_bind_address(env, capsys, monkeypatch):
    monkeypatch.setenv("INSIDERDESK_BOTS", "convergence,brief")
    monkeypatch.setenv("INSIDERDESK_HOST", "0.0.0.0")
    code, out = call(capsys, "doctor", "--offline")
    assert code == 1 and "the terminal has no login" in out


def test_doctor_checks_the_discord_webhook_without_posting(env, capsys, monkeypatch):
    monkeypatch.setenv("INSIDERDESK_BOTS", "brief")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    with respx.mock() as router:
        route = router.get(WEBHOOK).mock(
            return_value=httpx.Response(200, json={"name": "desk-briefs", "channel_id": "42"})
        )
        code, out = call(capsys, "doctor")
    assert code == 0 and route.called and route.calls[0].request.method == "GET"
    assert "reachable: webhook 'desk-briefs' in channel 42" in out and "abcDEF" not in out


def test_doctor_reports_a_dead_webhook_without_leaking_it(env, capsys, monkeypatch):
    monkeypatch.setenv("INSIDERDESK_BOTS", "brief")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    with respx.mock() as router:
        router.get(WEBHOOK).mock(return_value=httpx.Response(404, json={"message": "Unknown Webhook"}))
        code, out = call(capsys, "doctor")
    assert code == 1 and "Discord webhook" in out and "FAIL" in out
    assert "abcDEF_ghi-JKL.mno" not in out


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("https://discord.com/channels/123456789012345678/abcDEF_ghi-JKL.mno", "it is the link of a channel"),
        (
            "http://discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno",
            "does not start with https://",
        ),
        ("https://discord.example.org/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno", "its host is not"),
        (
            "https://discord.com:443/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno",
            "adds a port or a user",
        ),
        (
            "https://desk@discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno",
            "adds a port or a user",
        ),
        (
            "https://discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno?wait=true",
            "after the token",
        ),
        ("https://discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno?", "after the token"),
        ("https://discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno#top", "after the token"),
        ("https://discord.com/api/webhooks/abcDEF_ghi-JKL.mno", "its path is not /api/webhooks/<id>/<token>"),
    ],
    ids=[
        "channel link",
        "plain http",
        "other host",
        "port",
        "user name",
        "query",
        "bare ?",
        "fragment",
        "no id",
    ],
)
def test_doctor_offline_fails_a_webhook_url_that_is_no_webhook_without_showing_or_using_it(
    env, capsys, monkeypatch, url, why
):
    monkeypatch.setenv("INSIDERDESK_BOTS", "brief")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", url)
    with respx.mock(assert_all_called=False) as router:  # any request would raise
        code, out = call(capsys, "doctor", "--offline")
        assert not router.calls
    line = next(line for line in out.splitlines() if line.split()[1:3] == ["Discord", "webhook"])
    assert code == 1 and "FAIL" in line and "not a Discord webhook URL" in line and why in line, out
    assert "BRIEF stays off" in line and "off - DISCORD_WEBHOOK_URL is not a Discord webhook URL" in out
    assert "abcDEF" not in out and "123456789012345678" not in out


def test_the_run_banner_shows_a_webhook_url_that_is_no_webhook_as_an_error(settings, store, capsys):
    from insiderdesk.engine import Engine

    settings.discord_webhook_url = "https://discord.com/channels/123456789012345678/876543210987654321"
    engine = Engine(settings, store=store, bot_names=["convergence", "brief"])
    try:
        cli._desk_banner(engine, settings, None)
    finally:
        run(engine.aclose())
    lines = {line.split()[0]: line for line in capsys.readouterr().out.splitlines()[1:] if line.strip()}
    assert lines["CONVERGENCE"].split()[1] == "on" and lines["BRIEF"].split()[1] == "error"
    assert lines["BRIEF"].index("DISCORD_WEBHOOK_URL") == lines["WHALE"].index("not selected")  # one column
    assert "DISCORD_WEBHOOK_URL is not a Discord webhook URL: it is the link of a channel" in lines["BRIEF"]
    assert "876543210987654321" not in lines["BRIEF"]
    settings.discord_webhook_url = ""  # not set: briefs go to the console, and nothing is wrong
    engine = Engine(settings, store=store, bot_names=["brief"])
    try:
        cli._desk_banner(engine, settings, None)
    finally:
        run(engine.aclose())
    assert any(line.split()[:2] == ["BRIEF", "on"] for line in capsys.readouterr().out.splitlines())


def test_a_last_run_that_was_cancelled_or_has_not_finished_is_information_not_a_failure(store):
    from insiderdesk.models import RunStats

    assert cli._last_run(None) == Check("last run", None, "none on record yet")
    good = store.start_run("whales")
    store.finish_run(good, RunStats(note="2 fills"), ok=True)
    ended = store.bot_status()["whales"]["last_ok"]["finished_at"]
    cancelled = store.start_run("whales")
    store.finish_run(cancelled, RunStats(), ok=False, error="cancelled")
    check = cli._last_run(store.bot_status()["whales"])
    assert check.ok is None and check.detail.endswith(
        f", cancelled when the desk stopped; the last that went through ended {ended}"
    )
    store.start_run("whales")
    check = cli._last_run(store.bot_status()["whales"])
    assert check.ok is None and check.detail.endswith(", not finished (running, or the desk stopped)")


def test_doctor_offline_reports_what_the_desk_recorded_of_failing_runs_and_polls(env, capsys, monkeypatch):
    from insiderdesk.bots import congress
    from insiderdesk.models import RunStats
    from insiderdesk.timeutil import utcnow

    store = Store(env)
    try:
        good = store.start_run("convergence")
        store.finish_run(good, RunStats(note="scored 2"), ok=True)
        bad = store.start_run("convergence")
        store.finish_run(bad, RunStats(), ok=False, error="OperationalError: database is locked")
        for _ in range(3):  # three House polls refused, as a pass records them
            congress.record_poll(
                store,
                "house_ptr",
                utcnow(),
                error="HTTPError: HTTP 503 for https://disclosures-clerk.house.gov/x: 'down'",
            )
    finally:
        store.close()
    monkeypatch.setenv("INSIDERDESK_BOTS", "congress,convergence")
    with respx.mock(assert_all_called=False) as router:  # any request would raise
        code, out = call(capsys, "doctor", "--offline")
        assert not router.calls
    assert code == 1, out
    house = next(line for line in out.splitlines() if line.split()[1:3] == ["House", "PTR"])
    assert "FAIL" in house and "failing - 3 polls in a row failed since " in house and "HTTP 503" in house
    runs = [line for line in out.splitlines() if line.split()[1:3] == ["last", "run"]]
    assert any("FAIL" in line and "failed: OperationalError: database is locked" in line for line in runs)
    assert any("the last that went through ended " in line for line in runs)


def test_test_brief_prints_three_fictional_examples(env, capsys):
    code, out = call(capsys, "test-brief")
    assert code == 0
    assert out.count("score ") == 3 and "(fictional)" in out and "fictional market" in out
    assert "INSIDER BUY · EXMPL" in out and "CONGRESS BUY · EXMPL" in out and "WHALE CLUSTER · BUY Yes" in out
    assert not Path(os.environ["INSIDERDESK_DB"]).exists(), "examples must never touch the desk's database"


def test_test_brief_send_needs_a_webhook_and_marks_the_message_as_a_test(env, capsys, monkeypatch):
    assert call(capsys, "test-brief", "--send")[0] == 1
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    with respx.mock() as router:
        route = router.post(WEBHOOK).mock(return_value=httpx.Response(200, json={"id": "1"}))
        code, out = call(capsys, "test-brief", "--send")
    assert code == 0 and "test message delivered" in out
    body = json.loads(route.calls[0].request.content)
    assert body["content"].startswith(
        "**TEST MESSAGE from insiderdesk - fictional example, not a real signal**"
    )
    assert body["allowed_mentions"] == {"parse": []}


def test_table_alignment():
    text = cli.table([["a", 1], ["bbb", 22]], ["name", "n"], right=(1,))
    assert text.splitlines() == ["name   n", "----  --", "a      1", "bbb   22"]
    assert cli.table([]) == ""


def test_run_refuses_a_busy_port_before_starting_any_bot(env, capsys):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        code, out = call(capsys, "run", "--port", str(port), "--bots", "convergence,brief")
    assert code == 2 and "cannot open the terminal" in out
    assert not Path(os.environ["INSIDERDESK_DB"]).exists()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_run_serves_the_terminal_and_shuts_down_cleanly(tmp_path, sig):
    """Control-C, a service manager's stop, and a Terminal window that closes (SIGHUP) all close the
    desk the same way: it lets go of its lock and empties the lock file, so no stale process id stays."""
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if k not in config.ENV_VARS}
    env.update(
        INSIDERDESK_DB=str(tmp_path / "desk.db"), INSIDERDESK_HOME=str(tmp_path), PRICE_PROVIDER="none"
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "insiderdesk.cli", "run", "--port", str(port), "--bots", "convergence,brief"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, cwd=tmp_path,
        # As from a Terminal window, whatever this suite inherited (nohup leaves SIGHUP ignored).
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
    )  # fmt: skip
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        body = None
        for _ in range(100):
            try:
                body = json.loads(opener.open(f"http://127.0.0.1:{port}/api/overview", timeout=2).read())
                break
            except OSError:
                time.sleep(0.1)
        assert body is not None, "the terminal never came up"
        assert body["engine_attached"] is True and body["session_started_at"]
        proc.send_signal(sig)
        output, _ = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, output
    assert "closing the desk" in output and "Traceback" not in output
    assert Path(f"{os.path.realpath(tmp_path / 'desk.db')}.lock").read_text() == ""


def test_a_desk_started_under_nohup_keeps_ignoring_sighup(monkeypatch):
    """nohup leaves SIGHUP ignored so that the desk outlives its Terminal window: it stays ignored."""
    ignored = {signal.SIGHUP}
    monkeypatch.setattr(signal, "getsignal", lambda sig: signal.SIG_IGN if sig in ignored else signal.SIG_DFL)
    assert cli._stop_signals() == [signal.SIGINT, signal.SIGTERM]
    ignored.clear()
    assert cli._stop_signals() == [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]


def test_brief_doctor_states(settings, store):
    from insiderdesk.bots.base import Context
    from insiderdesk.bots.brief import Brief
    from insiderdesk.http import Http

    http = Http(settings, store)
    bot = Brief(Context(settings=settings, store=store, http=http))
    (check,) = run(bot.doctor())
    assert check.ok is None and "console" in check.detail
    settings.discord_webhook_url = "https://example.com/not-a-webhook"
    (check,) = run(bot.doctor())
    assert check.ok is False and "not a Discord webhook URL" in check.detail
    run(http.aclose())


# --- senate-agreement -------------------------------------------------------------------------------
SENATE_HOME = "https://efdsearch.senate.gov/search/home/"
HTML_UTF8 = {"Content-Type": "text/html; charset=utf-8"}  # what the site declares
SENATE_FIXTURES = PROJECT / "tests" / "fixtures" / "senate"
PROMISE = "I understand the prohibitions on obtaining and use of financial disclosure reports."


@pytest.mark.senate_parser
def test_senate_agreement_shows_the_live_text_and_submits_nothing(env, capsys):
    page = (SENATE_FIXTURES / "home_agreement.html").read_bytes()
    with respx.mock() as router:  # any request other than the one GET below would raise
        home = router.get(SENATE_HOME).mock(
            return_value=httpx.Response(
                200, content=page, headers={"Content-Type": "text/html; charset=utf-8"}
            )
        )
        code, out = call(capsys, "senate-agreement")
    assert code == 0
    assert [c.request.method for c in home.calls] == ["GET"]  # read once, nothing posted
    assert "This command only displays it; nothing has been submitted." in out
    assert "It shall be unlawful for any person to obtain or use a report" in out
    assert PROMISE in out
    assert f"fingerprint of this text (SHA-256): {config.Settings().senate_agreement_sha256}" in out
    assert "it matches SENATE_EFD_AGREEMENT_SHA256 in your settings." in out
    # Reading the text is not accepting it: the feed stays off until the operator opts in.
    assert "The Senate feed is OFF." in out
    assert "csrfmiddlewaretoken" not in out and "sessionid" not in out


@pytest.mark.senate_parser
def test_senate_agreement_reports_a_changed_text_instead_of_accepting_it(env, monkeypatch, capsys):
    monkeypatch.setenv("SENATE_EFD_ACCEPT_AGREEMENT", "true")
    page = (SENATE_FIXTURES / "home_agreement.html").read_bytes()
    changed = page.replace(b"any commercial purpose", b"any commercial or research purpose")
    assert changed != page
    with respx.mock() as router:
        home = router.get(SENATE_HOME).mock(
            return_value=httpx.Response(200, content=changed, headers=HTML_UTF8)
        )
        code, out = call(capsys, "senate-agreement")
    assert code == 0 and [c.request.method for c in home.calls] == ["GET"]
    # The new text is shown with its own fingerprint, and the earlier opt-in does not cover it.
    assert "any commercial or research purpose" in out
    assert "it does NOT match SENATE_EFD_AGREEMENT_SHA256 in your settings" in out
    assert "The Senate feed is OFF although SENATE_EFD_ACCEPT_AGREEMENT=true" in out
    assert "the desk accepts this agreement on your behalf" not in out


def test_senate_agreement_fails_cleanly_when_the_site_does_not_answer(env, capsys):
    with respx.mock() as router:
        router.get(SENATE_HOME).mock(return_value=httpx.Response(503, text="Service Unavailable"))
        code, out = call(capsys, "senate-agreement")
    assert code == 1 and "could not read the agreement page" in out


@pytest.mark.senate_parser
def test_senate_agreement_says_when_a_pause_was_lifted(env, monkeypatch, capsys):
    """After a refusal the feed pauses itself for a day; the operator's own check ends the pause."""
    from insiderdesk.http import Http
    from insiderdesk.sources.senate import SenateEFD

    monkeypatch.setenv("SENATE_EFD_ACCEPT_AGREEMENT", "true")
    settings = config.Settings.load()
    store = Store(env)
    http = Http(settings, store)
    efd = SenateEFD(http, settings, store)
    efd._pause("the site refused a request (HTTP 403)", status=403)
    was_on, why = efd.enabled()
    assert not was_on and "paused until" in why
    run(http.aclose())
    store.close()

    page = (SENATE_FIXTURES / "home_agreement.html").read_bytes()
    with respx.mock() as router:
        home = router.get(SENATE_HOME).mock(return_value=httpx.Response(200, content=page, headers=HTML_UTF8))
        code, out = call(capsys, "senate-agreement")
    assert code == 0 and [c.request.method for c in home.calls] == ["GET"]
    assert "Until this check the feed was off: Senate feed is paused until" in out
    assert "the site refused a request (HTTP 403)" in out
    assert "The site answered normally just now, so the feed is on again." in out
    # A second look finds nothing left to report.
    with respx.mock() as router:
        router.get(SENATE_HOME).mock(return_value=httpx.Response(200, content=page, headers=HTML_UTF8))
        code, out = call(capsys, "senate-agreement")
    assert code == 0 and "Until this check" not in out and "on your behalf" in out


@pytest.mark.senate_parser
def test_senate_agreement_makes_no_database_where_there_is_none(env, monkeypatch, capsys, tmp_path):
    """The check lifts a pause in the desk's own database. Given a path where there is none (a relative
    --db typed in another folder, or the usual place for a desk that runs on another), it makes no file
    there, and says that no desk's pause was checked."""
    page = (SENATE_FIXTURES / "home_agreement.html").read_bytes()
    assert not env.exists()
    with respx.mock() as router:
        home = router.get(SENATE_HOME).mock(return_value=httpx.Response(200, content=page, headers=HTML_UTF8))
        code, out = call(capsys, "senate-agreement")
    assert code == 0 and [c.request.method for c in home.calls] == ["GET"]
    assert not env.exists() and not any(tmp_path.glob("desk.db*"))
    assert f"There is no database at {env} yet, so no desk's Senate pause was checked or lifted." in out
    assert "run this again with its --db to check that desk's" in out
    # The desk's own database: its pause is looked at, and nothing is said about a missing one.
    Store(env).close()
    with respx.mock() as router:
        router.get(SENATE_HOME).mock(return_value=httpx.Response(200, content=page, headers=HTML_UTF8))
        code, out = call(capsys, "senate-agreement")
    assert code == 0 and "There is no database" not in out


@pytest.mark.parametrize(
    "argv",
    [["run", "--d", "x.db"], ["run", "--d=x.db"], ["once", "--d", "x.db"], ["serve", "--po", "8766"]],
)
def test_an_abbreviated_option_is_refused(env, argv, capsys):
    """An option by its full name only: a desk started with ``--d`` for ``--db`` would run on that file,
    while the commands it names for you would not carry the --db."""
    with pytest.raises(SystemExit) as stopped:
        cli.build_parser().parse_args(argv)
    assert stopped.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


@pytest.mark.senate_parser
def test_senate_agreement_shows_the_new_page_when_its_layout_changed(env, monkeypatch, capsys):
    """A layout the desk does not know is never accepted, but the operator can still read the page."""
    monkeypatch.setenv("SENATE_EFD_ACCEPT_AGREEMENT", "true")
    page = (SENATE_FIXTURES / "home_agreement.html").read_bytes()
    changed = page.replace(b"Get Access", b"Get Access - additional terms of use apply", 1)
    assert changed != page
    with respx.mock() as router:  # any request other than the one GET below would raise
        home = router.get(SENATE_HOME).mock(
            return_value=httpx.Response(200, content=changed, headers=HTML_UTF8)
        )
        code, out = call(capsys, "senate-agreement")
    assert code == 1 and [c.request.method for c in home.calls] == ["GET"]
    assert "The Senate eFD agreement page has changed" in out
    assert "additional terms of use apply" in out  # the page's own words are shown
    assert "It shall be unlawful for any person to obtain or use a report" in out
    assert "the Senate feed stays off until insiderdesk is updated" in out
    assert "Nothing has been submitted." in out
    assert "csrfmiddlewaretoken" not in out and "sessionid" not in out


def test_console_output_never_carries_terminal_controls_or_direction_overrides(capsys):
    cli.out("title\x1b]0;owned\x07 ‮0001$ \x9b2J end\tcol\nnext")
    printed = capsys.readouterr().out
    assert "\x1b" not in printed and "\x07" not in printed and "\x9b" not in printed
    assert "‮" not in printed and printed.count("�") == 4
    assert "\tcol\nnext" in printed  # tab and newline are layout, not controls


def test_console_output_never_carries_an_invisible_direction_mark(capsys):
    """S09: U+200F, U+061C, U+070F (R3X-01) and U+200E reorder the figures next to them as the controls
    above do."""
    cli.out("buyer is Chief Executive Officer\u200f +20 $1.25M paid \u061c\u070f\u200e")
    printed = capsys.readouterr().out
    assert printed == "buyer is Chief Executive Officer\ufffd +20 $1.25M paid \ufffd\ufffd\ufffd\n"


def test_console_output_drops_what_the_brief_drops(capsys):
    """R3X-01: every invisible character that steers the direction of the text, taken from the Unicode
    data (see test_briefing), reaches the console as U+FFFD, as it is dropped from a brief."""
    marks = direction_formats()
    cli.out("".join(marks))
    assert capsys.readouterr().out == "\ufffd" * len(marks) + "\n"


def test_a_value_with_line_breaks_or_tabs_keeps_to_its_own_cell():
    """Outside text in a cell cannot start a row or a column of its own; the table keeps its layout."""
    text = cli.table(
        [["evil\n 9  forged  row", "a\tb"], ["ok", "c\r\nd\u2028e\x85f\x0bg"]], ["name", "value"]
    )
    lines = text.splitlines()
    assert len(lines) == 4 and "\t" not in text and "\r" not in text
    assert lines[2] == "evil  9  forged  row  a b"
    assert lines[3] == "ok                    c d e f g"


def test_outside_text_cannot_add_a_line_to_a_report(env, capsys):
    """Made up: a market slug and question carrying a line break and a forged row, as a site could serve
    them. Every report keeps each value on its own line or in its own cell, and the record keeps it as
    served."""
    from factories import whale_signal

    forged_row = "\n 9  Whale cluster  forged-market  3 of 3 tracked wallets  buy   $4.8M     97  passed"
    signal = whale_signal()
    signal.subject += forged_row
    signal.subject_name += "\r\nscore     99/100 (threshold 80) -> briefed\tok"
    signal.actor += "\x1b[2J\u202e"
    store = Store(env)
    signal_id, _created = store.upsert_signal(signal)
    stored = store.query("SELECT subject, subject_name FROM signals WHERE id = ?", (signal_id,))[0]
    store.close()
    assert stored["subject"].endswith(forged_row)  # nothing is changed in the database

    code, out = call(capsys, "signals")
    assert code == 0 and "\t" not in out and "\x1b" not in out and "\u202e" not in out
    assert not any(line.lstrip().startswith("9  Whale cluster") for line in out.splitlines())
    rows = [line for line in out.splitlines() if "will-the-fed-cut-in-january" in line]
    assert len(rows) == 1 and "forged-market" in rows[0]

    code, out = call(capsys, "explain", str(signal_id))
    assert code == 0 and "\t" not in out
    assert not any(line.startswith(("score     99", " 9  Whale")) for line in out.splitlines())
    title = out.splitlines()[0]
    assert "forged-market" in title and "-> briefed ok" in title


def test_signals_says_when_history_signals_are_hidden(env, capsys):
    """Signals loaded as history are listed only with --backfill. An empty list says that they are
    hidden, or that the filters match nothing, instead of claiming that nothing was recorded."""
    from factories import congress_signal

    store = Store(env)
    store.upsert_signal(congress_signal(is_backfill=True))
    store.close()
    code, out = call(capsys, "signals")
    assert code == 0 and "no live signals; 1 history signal hidden" in out and "--backfill" in out
    assert "ACME" in call(capsys, "signals", "--backfill")[1]
    assert "no signals match these filters" in call(capsys, "signals", "--status", "briefed")[1]
    assert "no signals match these filters" in call(capsys, "signals", "--status", "briefed", "--backfill")[1]


def test_explain_numbers_rows_as_the_report_does_and_marks_the_signal_row(env, capsys):
    """A Senate report numbers its rows in reverse, so the listing order (``seq``) is not the
    report's own number. The rows table shows the report's number, the one the signal's key and
    "Report X, row N" name, and marks the signal's row."""
    from factories import congress_signal
    from insiderdesk.models import DIR_SELL, KEPT, SRC_SENATE, Filing, Transaction

    uuid = "5a3b1e00-0000-4000-8000-000000000001"

    def row(seq: int, number: str, ticker: str, tx_code: str, tx_date: str) -> Transaction:
        return Transaction(seq=seq, tx_code=tx_code, direction=DIR_SELL, disposition=KEPT, ticker=ticker,
                           tx_date=tx_date, amount_min=15_001, amount_max=50_000, details={"row": number})  # fmt: skip

    store = Store(env)
    filing_id, _ = store.save_filing(
        Filing(
            source=SRC_SENATE,
            ext_id=uuid,
            url=f"https://efdsearch.senate.gov/search/view/ptr/{uuid}/",
            actor="Sen. Example",
            disposition=KEPT,
            form_type="PTR",
            published_at="2026-05-20T15:00:00Z",
            payload={"filing_date": "2026-05-20"},
            transactions=[
                row(1, "2", "ACME", "sale_full", "2026-05-04"),
                row(2, "1", "SMPLB", "sale_partial", "2026-04-27"),
            ],
        )
    )
    signal = congress_signal(doc_id=uuid, row="2", ticker="ACME", direction=DIR_SELL, event_time="2026-05-04")
    signal.key, signal.filing_ids = f"{SRC_SENATE}:{uuid}:2", [filing_id]
    signal_id, _ = store.upsert_signal(signal)
    store.close()

    code, out = call(capsys, "explain", str(signal_id))
    rows = out.split(f"filing {uuid}")[1].splitlines()
    mine = next(line for line in rows if " ACME " in line)
    other = next(line for line in rows if " SMPLB " in line)
    assert code == 0 and mine.split()[0] == "2" and mine.rstrip().endswith("this signal's row")
    assert other.split()[0] == "1" and "this signal's row" not in other
    data = json.loads(call(capsys, "explain", str(signal_id), "--json")[1])
    assert [r["row"] for r in data["filings"][0]["rows"]] == ["2", "1"]


def test_a_broken_number_never_prints_as_inf(env, capsys):
    """A size or price that is not a finite number reads as missing ("n/a"), never "$inf"."""
    from factories import whale_signal

    signal = whale_signal()
    signal.amount_usd = signal.quantity = signal.entry_price = float("inf")
    store = Store(env)
    signal_id, _ = store.upsert_signal(signal)
    store.close()
    listed = call(capsys, "signals")[1]
    explained = call(capsys, "explain", str(signal_id))[1]
    assert "Whale cluster" in listed and "size n/a" in explained
    assert not re.search(r"\b(?:inf|nan)\b", listed + explained, re.IGNORECASE), listed + explained


# --- serve: a read-only view of an existing desk -----------------------------------------------------
def _cli_env(tmp_path: Path, db: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in config.ENV_VARS}
    env.update(INSIDERDESK_DB=str(db), INSIDERDESK_HOME=str(tmp_path), PRICE_PROVIDER="none")
    return env


def _named_as_module(words: str) -> tuple[str, ...]:
    """How a desk started with ``python -m insiderdesk.cli`` names one of its commands: with the python it
    runs on, by its name where the PATH leads to it, else by its path (plain ``insiderdesk`` may find
    nothing then)."""
    return tuple(
        f"{python} -m insiderdesk.cli {words}"
        for python in (os.path.basename(sys.executable), shlex.quote(sys.executable))
    )


def _start(tmp_path: Path, db: Path, *argv: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "insiderdesk.cli", *argv],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=_cli_env(tmp_path, db), cwd=tmp_path,
    )  # fmt: skip


def _get_json(port: int, path: str, proc: subprocess.Popen | None = None) -> dict | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(150):
        if proc is not None and proc.poll() is not None:
            return None
        try:
            return json.loads(opener.open(f"http://127.0.0.1:{port}{path}", timeout=2).read())
        except OSError:
            time.sleep(0.1)
    return None


def _stop(proc: subprocess.Popen, sig: int = signal.SIGTERM) -> str:
    try:
        if proc.poll() is None:
            proc.send_signal(sig)
        output, _ = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            output, _ = proc.communicate()
    return output


def test_serve_refuses_a_database_that_does_not_exist(tmp_path):
    """A mistyped path must not turn into a new, empty desk that looks as if nothing happened."""
    missing = tmp_path / "typo" / "desk.db"
    done = subprocess.run(
        [sys.executable, "-m", "insiderdesk.cli", "serve", "--port", str(_free_port())],
        capture_output=True, text=True, env=_cli_env(tmp_path, missing), cwd=tmp_path, timeout=30,
    )  # fmt: skip
    assert done.returncode == 2, done.stdout + done.stderr
    assert f"no database at {missing}" in done.stdout and "Traceback" not in done.stdout + done.stderr
    assert not missing.parent.exists()


def test_serve_shows_a_desk_without_changing_its_database(tmp_path, settings, capsys):
    db = tmp_path / "desk.db"
    settings.db_path = db
    store = Store(db)
    seed(settings, store)
    store.close()
    capsys.readouterr()
    # An older desk's file (rollback journal, an index it did not have yet): a read-only view opens it
    # as it is, where a writable open would switch the journal to WAL and add the index.
    raw = __import__("sqlite3").connect(db)
    raw.execute("PRAGMA journal_mode=DELETE")
    raw.execute("DROP INDEX filings_subject")
    raw.commit()
    raw.close()
    before = db.read_bytes()
    port = _free_port()
    proc = _start(tmp_path, db, "serve", "--port", str(port))
    try:
        body = _get_json(port, "/api/overview?window=all", proc)
        assert body is not None, "the terminal never came up"
        assert body["engine_attached"] is False and body["funnel"]["scanned"] == 3
    finally:
        output = _stop(proc)
    assert db.read_bytes() == before, "serve changed the database"
    assert proc.returncode == 0, output
    assert "read-only view" in output and "Traceback" not in output


def test_serve_refuses_a_database_from_an_earlier_version_and_says_how_to_upgrade_it(
    tmp_path, settings, capsys
):
    """The previous release's alerts had no status. A read-only view cannot add the column, and its
    overview answered 500; serve says why at the start instead, and leaves the file as it is."""
    db = tmp_path / "desk.db"
    settings.db_path = db
    store = Store(db)
    seed(settings, store)
    store.close()
    capsys.readouterr()
    raw = __import__("sqlite3").connect(db)
    raw.execute("PRAGMA journal_mode=DELETE")
    raw.execute("ALTER TABLE alerts DROP COLUMN status_reason")
    raw.execute("ALTER TABLE alerts DROP COLUMN status")
    raw.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    raw.commit()
    raw.close()
    before = db.read_bytes()
    command = [sys.executable, "-m", "insiderdesk.cli"]
    done = subprocess.run(
        [*command, "serve", "--port", str(_free_port())],
        capture_output=True, text=True, env=_cli_env(tmp_path, db), cwd=tmp_path, timeout=30,
    )  # fmt: skip
    assert done.returncode == 2, done.stdout + done.stderr
    assert (
        "written by an earlier version of insiderdesk: it has no alerts.status, alerts.status_reason"
        in done.stdout
    )
    assert any(named in done.stdout for named in _named_as_module("stats --db PATH")), done.stdout
    assert "Traceback" not in done.stdout + done.stderr
    assert db.read_bytes() == before, "serve changed the database"
    upgrade = subprocess.run(
        [*command, "stats", "--db", str(db)],
        capture_output=True, text=True, env=_cli_env(tmp_path, db), cwd=tmp_path, timeout=30,
    )  # fmt: skip
    assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr
    Store(db, readonly=True).close()  # the advice works: serve opens it now


# --- one desk per database ---------------------------------------------------------------------------
def test_a_second_desk_on_the_same_database_refuses_to_start(tmp_path):
    """Two desks on one file poll every source twice and post every brief twice. The second one must
    refuse, whatever port it is given, and say how to look at the running desk instead. The read-only
    view still opens beside it."""
    db = tmp_path / "var" / "desk.db"
    port = _free_port()
    desk = _start(tmp_path, db, "run", "--port", str(port), "--bots", "convergence,brief")
    try:
        assert _get_json(port, "/api/overview", desk) is not None, "the first desk never came up"
        for argv in (
            ["run", "--port", str(_free_port()), "--bots", "convergence,brief"],
            ["run", "--no-web", "--bots", "convergence,brief"],
            ["run", "--port", str(port), "--bots", "convergence,brief"],  # its port too: the desk is the news
            ["once", "--bots", "convergence,brief"],
        ):
            second = subprocess.run(
                [sys.executable, "-m", "insiderdesk.cli", *argv],
                capture_output=True, text=True, env=_cli_env(tmp_path, db), cwd=tmp_path, timeout=30,
            )  # fmt: skip
            assert second.returncode == 2, (argv, second.stdout, second.stderr)
            assert f"another desk is already running on {db} (process {desk.pid})" in second.stdout, argv
            assert any(named in second.stdout for named in _named_as_module("serve")), second.stdout
            assert "Traceback" not in second.stdout + second.stderr
        stats = subprocess.run(
            [sys.executable, "-m", "insiderdesk.cli", "stats", "--json"],
            capture_output=True, text=True, env=_cli_env(tmp_path, db), cwd=tmp_path, timeout=30,
        )  # fmt: skip
        assert (
            stats.returncode == 0 and json.loads(stats.stdout)["funnel"]["scanned"] == 0
        )  # reports still read
        view_port = _free_port()
        view = _start(tmp_path, db, "serve", "--port", str(view_port))
        try:
            body = _get_json(view_port, "/api/overview", view)
            assert body is not None and body["engine_attached"] is False
        finally:
            assert "Traceback" not in _stop(view)
        assert _get_json(port, "/api/overview", desk)["engine_attached"] is True  # the first desk runs on
    finally:
        output = _stop(desk)
    assert desk.returncode == 0, output
    after = subprocess.run(
        [sys.executable, "-m", "insiderdesk.cli", "once", "--bots", "convergence,brief", "--log-level", "ERROR"],
        capture_output=True, text=True, env=_cli_env(tmp_path, db), cwd=tmp_path, timeout=60,
    )  # fmt: skip
    assert after.returncode == 0, after.stdout + after.stderr  # the lock went with the desk


def test_a_desk_that_was_killed_leaves_no_lock_behind(tmp_path):
    """The kernel drops the lock with the process, so a desk killed outright (SIGKILL, power loss)
    never keeps the next one from starting, and the lock file it leaves is harmless."""
    db = tmp_path / "desk.db"
    port = _free_port()
    desk = _start(tmp_path, db, "run", "--port", str(port), "--bots", "convergence,brief")
    try:
        assert _get_json(port, "/api/overview", desk) is not None, "the desk never came up"
    finally:
        desk.kill()
        desk.communicate(timeout=15)
    assert Path(f"{db}.lock").exists()
    after = subprocess.run(
        [sys.executable, "-m", "insiderdesk.cli", "once", "--bots", "convergence,brief", "--log-level", "ERROR"],
        capture_output=True, text=True, env=_cli_env(tmp_path, db), cwd=tmp_path, timeout=60,
    )  # fmt: skip
    assert after.returncode == 0, after.stdout + after.stderr


# --- a kept sample desk is never run for real ---------------------------------------------------------
def test_a_desk_refuses_to_run_on_a_kept_sample_database(env, settings, capsys, monkeypatch):
    """``insiderdesk demo --keep`` writes fictional records to a real file. A desk started on that
    file would score them and post the briefs to the real channel; ``run`` and ``once`` refuse it
    and send nothing, and the read-only terminal labels it as a sample."""
    from datetime import datetime

    from fastapi.testclient import TestClient

    from insiderdesk import demo
    from insiderdesk.store import KV_SAMPLE_DESK
    from insiderdesk.web import create_app

    store = Store(env)
    demo.build(settings, store, now=datetime(2026, 12, 9, 15, 0))
    assert store.kv_get(KV_SAMPLE_DESK) is not None
    alerts = store.scalar("SELECT COUNT(*) FROM alerts")
    store.close()
    capsys.readouterr()
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/not-a-real-token")
    for argv in (["once", "--bots", "convergence,brief"], ["run", "--no-web", "--bots", "convergence,brief"]):
        code, out = call(capsys, *argv)
        assert code == 2, (argv, out)
        assert "fictional sample desk" in out and "demo --keep" in out, out
    reader = Store(env, readonly=True)
    try:
        assert reader.scalar("SELECT COUNT(*) FROM alerts") == alerts
        assert reader.scalar("SELECT COUNT(*) FROM bot_runs WHERE started_at > ?", ("2026-12-10",)) == 0
        body = (
            TestClient(create_app(settings, reader), base_url="http://127.0.0.1").get("/api/overview").json()
        )
        assert body["demo"] is True
    finally:
        reader.close()


def test_the_ledger_refuses_to_price_a_kept_sample_database(env, settings, capsys, monkeypatch):
    """`paper --refresh` on the file `demo --keep` wrote would send the fictional tickers and markets
    to the price sources and write real quotes into made-up positions: it refuses, and asks nothing.
    Plain `paper` still shows the sample's ledger."""
    from datetime import datetime

    from insiderdesk import demo
    from insiderdesk.store import KV_SAMPLE_DESK

    store = Store(env)
    demo.build(settings, store, now=datetime(2026, 12, 9, 15, 0))
    query = "SELECT id, status, note, entry_price, last_price, last_at FROM paper_positions ORDER BY id"
    before = store.query(query)
    store.close()
    capsys.readouterr()
    monkeypatch.setenv("PRICE_PROVIDER", "yahoo")  # the shipped default
    with respx.mock(assert_all_called=False) as router:
        asked = router.route().mock(return_value=httpx.Response(503))
        code, out = call(capsys, "paper", "--refresh")
    assert code == 2 and "fictional sample desk" in out and "real prices" in out, out
    assert asked.call_count == 0
    reader = Store(env, readonly=True)
    try:
        assert reader.query(query) == before
    finally:
        reader.close()
    code, out = call(capsys, "paper")
    assert code == 0 and "paper ledger" in out
    store = Store(env)
    store.kv_delete(KV_SAMPLE_DESK)  # any other database is refreshed as before
    store.close()
    with respx.mock(assert_all_called=False) as router:
        asked = router.route().mock(return_value=httpx.Response(503))
        code, out = call(capsys, "paper", "--refresh")
    assert code == 0 and "paper ledger" in out and asked.call_count > 0, out


def test_the_lag_line_says_how_many_amended_rows_were_left_out():
    lag = {"median": 24, "n": 221, "limit_days": 45, "over_limit_pct": 2.7, "amended_left_out": 3}
    assert cli._lag_text(lag) == "24d median, 2.7% over 45d (n=221; 3 amended rows left out)"
    assert (
        cli._lag_text({"median": 2, "n": 9, "amended_left_out": 1})
        == "2d median (n=9; 1 amended row left out)"
    )
    assert cli._lag_text({"median": 2, "n": 9, "amended_left_out": 0}) == "2d median (n=9)"
    # Dated rows, none counted: the line says why rather than nothing.
    nothing = {"n": 0, "negative": 0, "amended_left_out": 2, "limit_days": 45}
    assert cli._lag_text(nothing) == "none counted (2 amended rows left out)"
    assert (
        cli._lag_text({**nothing, "negative": 1})
        == "none counted (1 dated after its report; 2 amended rows left out)"
    )
    assert (
        cli._lag_text({"n": 0, "negative": 3, "amended_left_out": 0})
        == "none counted (3 dated after their report)"
    )


def test_alerts_say_which_briefs_will_never_be_sent(env, capsys):
    """A brief still being tried, one given up and one withdrawn are three different states: only
    the first may still go out, and the listing must not call the other two "not delivered yet".
    `explain` says the same of each signal's brief, and `stats` does not count the withdrawn one as a
    brief that was to be sent."""
    from factories import insider_signal

    store = Store(env)
    ids, signal_ids = [], []
    for n in range(3):
        s = insider_signal(accession=f"0000999001-26-00002{n}", owner_cik=f"000170000{n + 1}")
        sid, _ = store.upsert_signal(s)
        signal_ids.append(sid)
        ids.append(store.create_alert(sid, kind=s.kind, subject=s.subject, score=90.0, brief="line")[0])
    store.mark_alert_failed(ids[0], "HTTP 503")
    store.mark_alert_failed(ids[1], "HTTP 503")
    assert store.give_up_alert(ids[1], "no longer news; last error HTTP 503")
    assert store.withdraw_alert(
        ids[2], "withdrawn before it was sent: vetoed: the chain contradicts the fills"
    )
    store.close()
    out = call(capsys, "alerts")[1]
    assert out.count("NOT delivered yet") == 1 and "NOT delivered yet (1 attempt): HTTP 503" in out, out
    assert "given up after 1 attempt, never sent: no longer news; last error HTTP 503" in out, out
    assert "withdrawn before it was sent: vetoed: the chain contradicts the fills" in out, out
    items = json.loads(call(capsys, "alerts", "--json")[1])["items"]
    assert sorted(i["status"] for i in items) == ["given_up", "pending", "withdrawn"]
    explained = [call(capsys, "explain", str(sid))[1] for sid in signal_ids]
    assert "brief · NOT delivered yet (1 attempt): HTTP 503" in explained[0], explained[0]
    assert "brief · given up after 1 attempt, never sent: no longer news" in explained[1], explained[1]
    assert "brief · withdrawn before it was sent: vetoed: the chain" in explained[2], explained[2]
    stats = call(capsys, "stats")[1]
    assert "briefs sent 0 of 2 (1 waiting, 1 given up, 1 withdrawn)" in stats, stats


def test_a_database_that_cannot_be_opened_is_said_in_a_sentence(env, tmp_path, monkeypatch, capsys):
    """--db naming a folder (the desk's data folder, say), a loop of links or a file inside a file: one
    sentence that names the path and says what to do, never SQLite's traceback. Nothing is made."""
    folder = tmp_path / "desk-data"
    folder.mkdir()
    for argv in (("senate-agreement", "--db", str(folder)), ("stats", "--db", str(folder))):
        code, out = call(capsys, *argv)
        assert code == 2, argv
        assert out.strip() == (
            f"cannot open the database {folder}: it is a folder, not a database file. Point --db or "
            "INSIDERDESK_DB at a file in a folder of your own."
        )
    assert list(folder.iterdir()) == []
    loop = tmp_path / "loop.db"
    loop.symlink_to(loop)
    monkeypatch.setenv("INSIDERDESK_DB", str(loop))
    code, out = call(capsys, "stats")
    assert code == 2 and out.startswith(f"cannot open the database {loop}: ") and "Traceback" not in out
    inside_a_file = tmp_path / "note.txt"
    inside_a_file.write_text("not a folder\n")
    code, out = call(capsys, "stats", "--db", str(inside_a_file / "desk.db"))
    assert code == 2 and out.startswith(f"cannot open the database {inside_a_file / 'desk.db'}: ")


def test_after_a_sudo_run_the_desk_names_what_it_left_and_how_to_give_it_back(
    env, tmp_path, monkeypatch, capsys
):
    """One `sudo .venv/bin/insiderdesk stats` on a new desk leaves var/ root's, closed. run, stats and
    doctor then say so, with the chown line an install gives: never another database file, which would
    start an empty desk and strand the records."""
    import stat
    import types

    from insiderdesk import service, store

    home = Path(os.path.realpath(tmp_path)) / "home"
    var = home / "desk" / "var"
    var.mkdir(parents=True)
    db = var / "insiderdesk.db"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("INSIDERDESK_DB", str(db))
    real_stat = service._stat

    def as_after_sudo(path):
        path = Path(path)
        if var in path.parents:
            return None  # inside a folder you cannot look into
        if path == var:
            return types.SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o700)
        return real_stat(path)

    def refused(self, *, anchor=False):  # what SQLite says, run by anyone but root
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(service, "_stat", as_after_sudo)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != var)
    monkeypatch.setattr(service, "_euid", lambda: 501)
    monkeypatch.setattr(store.Store, "_connect", refused)
    words = (
        f"cannot open the database {db}: {var} belongs to root. A run with sudo most likely made it: make it "
        f'yours again with `sudo chown -R "$(id -un)" {var}`, then try again.'
    )
    code, out = call(capsys, "stats")
    assert code == 2 and out.strip() == words
    code, out = call(capsys, "doctor", "--offline")
    assert code == 1 and words in out and "DatabaseUnavailable" not in out
