"""Settings that cannot work are refused when they are read, with a sentence that names them."""

from __future__ import annotations

import re

import pytest

from insiderdesk.config import ENV_VARS, Settings


def load(**env: str) -> Settings:
    return Settings.load(env, use_files=False)


def test_the_defaults_load():
    settings = load()
    assert settings.whale_poll_seconds == 60 and settings.whale_window_seconds == 900
    assert settings.whale_top_n >= settings.whale_min_wallets


def test_whales_are_polled_at_most_twice_a_minute():
    assert load(WHALE_POLL_SECONDS="30").whale_poll_seconds == 30
    with pytest.raises(ValueError, match="WHALE_POLL_SECONDS"):
        load(WHALE_POLL_SECONDS="10")


@pytest.mark.parametrize(("poll", "window"), [("60", "60"), ("120", "90"), ("300", "300")])
def test_a_window_no_longer_than_the_poll_interval_is_refused(poll, window):
    # The engine pauses the poll interval after each run, so with such a window every poll would
    # start cold, every row would be history and no whale signal could ever be live.
    with pytest.raises(ValueError, match="WHALE_WINDOW_SECONDS.*longer than WHALE_POLL_SECONDS"):
        load(WHALE_POLL_SECONDS=poll, WHALE_WINDOW_SECONDS=window)


def test_a_window_longer_than_the_poll_interval_is_accepted():
    settings = load(WHALE_POLL_SECONDS="120", WHALE_WINDOW_SECONDS="121")
    assert (settings.whale_poll_seconds, settings.whale_window_seconds) == (120, 121)


def test_a_tracked_list_smaller_than_a_cluster_is_refused():
    with pytest.raises(ValueError, match="WHALE_TOP_N=2 must be at least WHALE_MIN_WALLETS=3"):
        load(WHALE_TOP_N="2", WHALE_MIN_WALLETS="3")
    assert load(WHALE_TOP_N="3", WHALE_MIN_WALLETS="3").whale_top_n == 3


# Every numeric setting: a default that reads as a number.
NUMERIC = [name for name, (default, _) in ENV_VARS.items() if re.fullmatch(r"\d+(\.\d+)?", default)]


@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "1e999"])
def test_a_number_that_is_not_finite_is_refused_for_every_numeric_setting(raw):
    """NaN passes every minimum unseen and infinity passes any minimum; neither means anything for a
    setting, and the time arithmetic of intervals, windows and age limits overflows on them (R6M-02).
    Each is refused when the settings are read, by name."""
    assert len(NUMERIC) >= 20 and "ALERT_MAX_AGE_HOURS" in NUMERIC
    accepted = []
    for name in NUMERIC:
        try:
            load(**{name: raw})
        except ValueError as exc:
            assert str(exc).startswith(f"{name}={raw!r} "), exc
        else:
            accepted.append(name)
    assert not accepted, f"{raw} accepted for {', '.join(accepted)}"


def test_the_alert_age_limit_has_a_finite_maximum():
    """Past 876,000 hours (100 years, as the rubric's cool-down) a limit is no different in practice,
    and counting it from a publication time leaves the calendar: CONVERGENCE then failed to score
    every signal (score_error), so nothing could be briefed. 0 still turns the limit off."""
    assert load(ALERT_MAX_AGE_HOURS="876000").alert_max_age_hours == 876_000
    assert load(ALERT_MAX_AGE_HOURS="0").alert_max_age_hours == 0
    for raw in ("876000.5", "1000000000", "1e9"):
        with pytest.raises(ValueError, match=rf"^ALERT_MAX_AGE_HOURS='{re.escape(raw)}' must be <= 876000$"):
            load(ALERT_MAX_AGE_HOURS=raw)
    assert "At most 876000 (100 years); 0 turns the limit off." in ENV_VARS["ALERT_MAX_AGE_HOURS"][1]


@pytest.mark.parametrize("raw", ["inf", "nan", "1000000000"])
def test_doctor_names_an_alert_age_limit_it_cannot_use(raw, tmp_path, monkeypatch, capsys):
    from insiderdesk import cli, config

    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [])
    for name in config.ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INSIDERDESK_DB", str(tmp_path / "desk.db"))
    monkeypatch.setenv("PRICE_PROVIDER", "none")
    monkeypatch.setenv("ALERT_MAX_AGE_HOURS", raw)
    assert cli.main(["doctor", "--offline"]) == 2
    out = capsys.readouterr().out
    assert out.startswith(f"configuration error: ALERT_MAX_AGE_HOURS={raw!r} must be "), out
    assert not (tmp_path / "desk.db").exists()


# Every poll and refresh interval, the whale window and every day count: (name, minimum, maximum).
LIMITS = [
    ("FORM4_POLL_SECONDS", 30, 604_800),
    ("HOUSE_POLL_SECONDS", 60, 604_800),
    ("SENATE_POLL_SECONDS", 120, 604_800),
    ("WHALE_POLL_SECONDS", 30, 604_800),
    ("WHALE_LEADERBOARD_REFRESH_SECONDS", 300, 604_800),
    ("WHALE_WINDOW_SECONDS", 60, 1_209_600),
    ("FORM4_CLUSTER_DAYS", 1, 36_500),
    ("CONGRESS_CLUSTER_DAYS", 1, 36_500),
    ("CONGRESS_BACKFILL_DAYS", 0, 36_500),
    ("WHALE_ACTIVE_DAYS", 0, 36_500),
    ("PAPER_HOLD_DAYS", 0, 36_500),
]


@pytest.mark.parametrize(("name", "minimum", "maximum"), LIMITS, ids=[name for name, _, _ in LIMITS])
def test_every_interval_and_day_count_has_a_documented_maximum(name, minimum, maximum):
    """A finite but huge value broke the time arithmetic it feeds: a poll interval of 1e12 seconds
    closed the desk after its first pass, and a day count past the calendar failed every pass
    (R8M-04). The maximum is a week for a poll or refresh interval, two for the whale window (which
    must outlast the poll) and 100 years for a day count. It loads and the help text states it;
    anything past it is refused by name, and the minimum is as it was."""
    # a whale poll interval needs a longer window, and a short window a shorter poll
    pair = {"WHALE_POLL_SECONDS": "WHALE_WINDOW_SECONDS", "WHALE_WINDOW_SECONDS": "WHALE_POLL_SECONDS"}
    other = {pair[name]: "1209600" if name == "WHALE_POLL_SECONDS" else "30"} if name in pair else {}
    for raw in (str(minimum), str(maximum)):
        assert getattr(load(**{name: raw}, **other), name.lower()) == int(raw)
    for raw in (str(maximum + 1), "1e12" if name.endswith("_SECONDS") else "1000000"):
        with pytest.raises(ValueError, match=rf"^{name}='{re.escape(raw)}' must be <= {maximum}$"):
            load(**{name: raw}, **other)
    with pytest.raises(ValueError, match=rf"^{name}='{minimum - 1}' must be >= {minimum}$"):
        load(**{name: str(minimum - 1)}, **other)
    assert re.search(rf"\b[Aa]t most {maximum} \(", ENV_VARS[name][1]), ENV_VARS[name][1]


@pytest.mark.parametrize(
    ("name", "raw", "maximum"),
    [("FORM4_POLL_SECONDS", "1e12", 604800), ("WHALE_LEADERBOARD_REFRESH_SECONDS", "300000000000", 604800),
     ("PAPER_HOLD_DAYS", "1000000", 36500)],
)  # fmt: skip
def test_doctor_names_an_interval_or_day_count_past_its_maximum(
    name, raw, maximum, tmp_path, monkeypatch, capsys
):
    from insiderdesk import cli, config

    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [])
    for var in config.ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("INSIDERDESK_DB", str(tmp_path / "desk.db"))
    monkeypatch.setenv("PRICE_PROVIDER", "none")
    monkeypatch.setenv(name, raw)
    assert cli.main(["doctor", "--offline"]) == 2
    out = capsys.readouterr().out
    assert out.startswith(f"configuration error: {name}={raw!r} must be <= {maximum}\n"), out
    assert not (tmp_path / "desk.db").exists()


def test_convergence_and_brief_work_at_the_largest_alert_age_limit(settings, store, capsys):
    """The maximum itself keeps every deadline inside the calendar: a fresh signal is scored and
    briefed, with no score error."""
    from factories import insider_signal
    from helpers import no_sleep, run
    from insiderdesk.bots.base import Context
    from insiderdesk.bots.brief import Brief
    from insiderdesk.bots.convergence import Convergence
    from insiderdesk.http import Http
    from insiderdesk.timeutil import iso, utcnow

    settings.alert_max_age_hours = load(ALERT_MAX_AGE_HOURS="876000").alert_max_age_hours
    now = utcnow()
    ctx = Context(settings=settings, store=store, http=Http(settings, store, sleep=no_sleep), now=lambda: now)
    sid, _ = store.upsert_signal(insider_signal(published_at=iso(now)))
    stats = run(Convergence(ctx).run_once())
    assert (stats.errors, store.get_signal(sid)["status"]) == (0, "passed")
    assert run(Brief(ctx).run_once()).errors == 0
    assert store.get_signal(sid)["status"] == "briefed" and "INSIDER BUY" in capsys.readouterr().out


# --- a value written into a .env file ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "value",
    [
        "~/insiderdesk-data/desk.db",
        "~/insiderdesk-data/desk #1.db",  # " #" would start a comment
        "/Users/me/Job Search #2/desk.db",
        "~/my folder/desk.db",
        "'quoted'.db",  # quotes at both ends would be taken off
        '"quoted".db',
        "desk.db ",  # a space at an end would be cut
        "it's a desk.db",
        "#desk.db",
    ],
)
def test_a_printed_env_line_gives_the_value_back_unchanged(value, tmp_path):
    """The lines the desk tells you to put in your .env are read back as the value they name: in double
    quotes where the .env reader would otherwise change it."""
    from insiderdesk import config

    line = config.env_line("INSIDERDESK_DB", value)
    env = tmp_path / ".env"
    env.write_text(f"SEC_USER_AGENT=me\n{line}\n")
    assert config._parse_env_file(env)["INSIDERDESK_DB"] == value
    if " #" not in value and value == value.strip() and not (value[0] == value[-1] and value[0] in "'\""):
        assert line == f"INSIDERDESK_DB={value}"  # quotes only where they are needed


# --- the commands named for others ------------------------------------------------------------------------
def test_a_command_for_others_reaches_the_desks_own_database(tmp_path, monkeypatch):
    """The words that name a command for the web terminal or the brief carry what it needs to open the
    database this desk uses: nothing when a plain run in the project folder opens that one, --db from
    there for one inside it, and for one elsewhere a word to give its full path (which may name the
    user, so it is not in them)."""
    from pathlib import Path

    from insiderdesk import config

    home = tmp_path / "home"
    project = home / "gradcafe_data" / "insiderdesk"
    (project / "src" / "insiderdesk").mkdir(parents=True)
    (project / "pyproject.toml").write_text("")
    (project / ".venv" / "bin").mkdir(parents=True)
    (project / ".venv" / "bin" / "insiderdesk").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(config, "PROJECT_DIR", project)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [project / ".env"])
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    monkeypatch.setattr(config.sys, "argv", [".venv/bin/insiderdesk", "run"])
    monkeypatch.chdir(project)
    named = "`.venv/bin/insiderdesk senate-agreement` in the project folder"
    assert config.command_for_others("senate-agreement", project / "var" / "insiderdesk.db") == named
    assert config.command_for_others("senate-agreement", Path("var/insiderdesk.db")) == named
    assert config.command_for_others("senate-agreement", Path("var/other.db")) == (
        "`.venv/bin/insiderdesk senate-agreement --db var/other.db` in the project folder"
    )
    # A relative --db typed in another folder is another file in the project folder: given in full.
    monkeypatch.chdir(home / "gradcafe_data")
    monkeypatch.setattr(config.sys, "argv", ["insiderdesk/.venv/bin/insiderdesk", "run", "--db", "desk.db"])
    words = config.command_for_others("senate-agreement", Path("desk.db"))
    assert words == f"{named}, with --db and the full path of the database this desk uses"
    assert str(home) not in words
    # INSIDERDESK_DB set in the shell only: a new window does not have it, so the command is given it.
    monkeypatch.chdir(project)
    monkeypatch.setattr(config.sys, "argv", [".venv/bin/insiderdesk", "run"])
    monkeypatch.setenv("INSIDERDESK_DB", str(home / "data" / "desk.db"))
    words = config.command_for_others("senate-agreement", home / "data" / "desk.db")
    assert words == f"{named}, with --db and the full path of the database this desk uses"
    # The project's .env names it: a plain run there opens it, so nothing is added.
    (project / ".env").write_text(f"INSIDERDESK_DB={home / 'data' / 'desk.db'}\n")
    assert config.command_for_others("senate-agreement", home / "data" / "desk.db") == named
    (project / ".env").write_text("INSIDERDESK_DB=../data.db\n")
    assert config.command_for_others("senate-agreement", project.parent / "data.db") == named
