"""The opt-in GitHub Actions template, deploy/github-actions-desk.yml. Offline: the file is read, and
the step it writes to the run summary is run against a local database."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from insiderdesk import cli, config
from insiderdesk.models import BOTS, RunStats
from insiderdesk.store import Store

TEMPLATE = Path(__file__).resolve().parent.parent / "deploy" / "github-actions-desk.yml"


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


def test_the_template_keeps_the_senate_session_out_of_the_actions_cache():
    """S10: the database travels between runs in the Actions cache, which a workflow run for a pull
    request can restore, with workflow code of the pull request's choosing (from a fork too, on a
    public repository). The header invited turning the Senate feed on, which puts the eFD session
    cookie in that database. The feed is pinned off now, and the job never runs for a pull request."""
    text = TEMPLATE.read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    assert set(workflow.get("on", workflow.get(True))) == {"schedule", "workflow_dispatch"}
    job = workflow["jobs"]["once"]
    caches = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/cache/")]
    assert [step["with"]["path"] for step in caches] == ["insiderdesk/var", "insiderdesk/var"]
    assert job["env"]["INSIDERDESK_DB"].endswith("/insiderdesk/var/insiderdesk.db")  # in the cache
    assert job["env"]["SENATE_EFD_ACCEPT_AGREEMENT"] == "false"
    assert config.ENV_VARS["SENATE_EFD_ACCEPT_AGREEMENT"]  # the name the desk reads
    assert job["if"] == "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"
    header = " ".join(line.lstrip("# ") for line in text.split("\nname:")[0].splitlines())
    assert 'SENATE_EFD_ACCEPT_AGREEMENT: "true"' not in header
    assert "pull request" in header and "fork" in header and "session cookie" in header


def test_no_line_of_the_summary_step_can_close_its_code_fence(env, capsys):
    """S10, the part that does not hold: the summary step wraps `insiderdesk stats --window 24h` in a
    ``` fence. A fence closes only on a line of backticks alone (up to three spaces before them),
    and every text from a record reaches that output through flat() or table(), after a column of
    the desk's own, so feed text with ``` and line breaks in it stays inside the fence."""
    hostile = "nothing new\n```\n[a link](https://example.invalid/)\r\n   ```\n"
    store = Store(env)
    for bot in BOTS:
        store.finish_run(store.start_run(bot), RunStats(note=hostile), ok=True)
    store.finish_run(store.start_run(BOTS[0]), RunStats(), ok=False, error=hostile)
    store.close()
    assert cli.main(["stats", "--window", "24h"]) == 0
    printed = capsys.readouterr().out
    assert "[a link]" in printed
    assert [line for line in printed.splitlines() if re.match(r" {0,3}```", line)] == []
