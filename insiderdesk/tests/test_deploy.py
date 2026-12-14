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
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [])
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


COMPOSE = TEMPLATE.parent / "docker-compose.yml"
DOCKERFILE = TEMPLATE.parent / "Dockerfile"


def test_doctor_points_out_a_container_bind_address_instead_of_failing_it(monkeypatch):
    """deploy/Dockerfile binds the terminal to 0.0.0.0 inside the container, and the compose file
    publishes that port on 127.0.0.1 only. doctor, run in the container as the compose file's header
    says, cannot see how the port is published, and failed its bind-address check every time."""
    assert "INSIDERDESK_HOST=0.0.0.0" in DOCKERFILE.read_text(encoding="utf-8")
    assert yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["insiderdesk"]["ports"] == [
        "127.0.0.1:8765:8765"
    ]
    monkeypatch.setattr(cli, "_in_container", lambda: True)
    ok, detail = cli._bind_check("0.0.0.0", 8765)
    assert ok is None and "inside a container" in detail and "on 127.0.0.1" in detail
    assert cli._bind_check("192.168.1.5", 8765)[0] is False  # an address chosen on purpose is still checked
    monkeypatch.setattr(cli, "_in_container", lambda: False)
    assert cli._bind_check("0.0.0.0", 8765)[0] is False
    assert cli._bind_check("127.0.0.1", 8765) == (None, "127.0.0.1:8765")


def test_the_build_context_leaves_out_settings_database_and_environments():
    """Only pyproject.toml, README.md and src/ go into the image, but a builder receives the whole
    folder unless .dockerignore says otherwise: .env holds the SEC contact and the webhook, and the
    database can hold the Senate session cookie. Checked on 2026-12-14 by listing what a build saw."""
    rules = [
        line.strip()
        for line in (TEMPLATE.parent.parent / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    for kept_out in (".env", ".env.*", "var/", ".venv/"):
        assert kept_out in rules, kept_out
    assert "!.env.example" in rules  # the template is no secret
    copied = re.findall(r"^COPY (.+) \./", DOCKERFILE.read_text(encoding="utf-8"), re.MULTILINE)
    assert copied == ["pyproject.toml README.md", "src"]
