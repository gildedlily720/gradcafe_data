"""The command line: every read-only report, the one-shot pass, and the things it must never print."""

from __future__ import annotations

import json
import os
import signal
import socket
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
from insiderdesk.config import env_example
from insiderdesk.store import Store
from seeding import seed

PROJECT = Path(__file__).resolve().parent.parent
WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A clean environment: no developer .env, no inherited settings, a private database."""
    monkeypatch.setattr(config, "_env_files", lambda: [])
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
    assert "no alerts yet" in call(capsys, "paper")[1]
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


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_run_serves_the_terminal_and_shuts_down_cleanly(tmp_path, sig):
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if k not in config.ENV_VARS}
    env.update(
        INSIDERDESK_DB=str(tmp_path / "desk.db"), INSIDERDESK_HOME=str(tmp_path), PRICE_PROVIDER="none"
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "insiderdesk.cli", "run", "--port", str(port), "--bots", "convergence,brief"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, cwd=tmp_path,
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
