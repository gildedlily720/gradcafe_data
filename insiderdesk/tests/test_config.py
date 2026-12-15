"""Settings that cannot work are refused when they are read, with a sentence that names them."""

from __future__ import annotations

import os
import re
import subprocess

import pytest

from insiderdesk import config as _config
from insiderdesk.config import ENV_VARS, Settings

REAL_ENV_FILES = _config._env_files  # as the desk has it, before any test replaces it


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


def _a_home_with_a_checkout(tmp_path, monkeypatch):
    """A home folder with a checkout of the desk in it (its pyproject.toml and its package), as the README
    makes it, and a shell that finds no insiderdesk on its PATH."""
    from insiderdesk import config

    home = tmp_path / "home"
    project = home / "gradcafe_data" / "insiderdesk"
    (project / "src" / "insiderdesk").mkdir(parents=True)
    (project / "pyproject.toml").write_text("")
    monkeypatch.setenv("HOME", str(home))
    for name in ("INSIDERDESK_HOME", "INSIDERDESK_DB", "VIRTUAL_ENV"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "PROJECT_DIR", project)
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    monkeypatch.setattr(config, "_user_script", lambda: None)
    monkeypatch.chdir(project)
    return home, project


def test_a_program_outside_the_project_is_named_from_the_home_folder(tmp_path, monkeypatch):
    """A checkout whose virtual environment lies elsewhere in the home folder (~/venvs/desk): the program
    is named from the home folder, however the desk was started, the background service too. A new
    window opens there, and finds nothing by the plain name."""
    from insiderdesk import config

    home, project = _a_home_with_a_checkout(tmp_path, monkeypatch)
    venv = home / "venvs" / "desk"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "insiderdesk").write_text("")
    named = "`venvs/desk/bin/insiderdesk senate-agreement` in your home folder"
    db = project / "var" / "insiderdesk.db"  # the usual one, which the desk opens wherever it is typed
    for started in (str(venv / "bin" / "insiderdesk"), "../../venvs/desk/bin/insiderdesk"):
        monkeypatch.setattr(config.sys, "argv", [started, "run"])
        assert config.command_for_others("senate-agreement", db) == named
    monkeypatch.chdir(home)
    monkeypatch.setattr(config.sys, "argv", ["venvs/desk/bin/insiderdesk", "run"])
    assert config.command_for_others("senate-agreement", db) == named
    # As a module, with the python of that environment.
    monkeypatch.chdir(project)
    monkeypatch.setattr(config.sys, "argv", [str(config.PACKAGE_DIR / "cli.py"), "run"])
    monkeypatch.setattr(config.sys, "executable", str(venv / "bin" / "python3"))
    assert config.command_for_others("senate-agreement", db) == (
        "`venvs/desk/bin/python3 -m insiderdesk.cli senate-agreement` in your home folder"
    )
    # Activated in this shell: found by its name here, but a new window has not activated it.
    script = str(venv / "bin" / "insiderdesk")
    monkeypatch.setattr(config.sys, "argv", [script, "run"])
    monkeypatch.setattr(config.shutil, "which", lambda name: script if name == "insiderdesk" else None)
    monkeypatch.setattr(config.sys, "prefix", str(venv))
    monkeypatch.setattr(config.sys, "base_prefix", str(tmp_path / "usr"))
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    assert config.program() == "insiderdesk"  # in this window, the name finds it
    assert config.command_for_others("senate-agreement", db) == named
    # On the PATH of every window (no environment activated, as pipx puts it): the name is enough.
    monkeypatch.delenv("VIRTUAL_ENV")
    assert config.command_for_others("senate-agreement", db) == "`insiderdesk senate-agreement`"


def test_a_desk_with_no_checkout_is_named_for_the_folder_a_new_window_opens_in(tmp_path, monkeypatch):
    """Installed with pip, no checkout: the desk's database is in the folder it was started in, and a
    command with no folder named is typed where a new window opens, the home folder. There a plain run
    opens another database, so the command is given the desk's; a program inside the home folder is
    named from there."""
    from insiderdesk import config

    home = tmp_path / "home"
    started_in = home / "desk-data"
    started_in.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for name in ("INSIDERDESK_HOME", "INSIDERDESK_DB", "VIRTUAL_ENV"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "PROJECT_DIR", started_in)
    monkeypatch.setattr(config, "_user_script", lambda: None)
    monkeypatch.chdir(started_in)
    db = started_in / "var" / "insiderdesk.db"
    script = home / ".local" / "bin" / "insiderdesk"
    script.parent.mkdir(parents=True)
    script.write_text("")
    monkeypatch.setattr(config.sys, "argv", [str(script), "run"])
    # On the PATH: the plain name, and the database to give it.
    monkeypatch.setattr(config.shutil, "which", lambda name: str(script) if name == "insiderdesk" else None)
    words = config.command_for_others("senate-agreement", db)
    assert (
        words == "`insiderdesk senate-agreement`, with --db and the full path of the database this desk uses"
    )
    assert config.command_for_others("senate-agreement", home / "var" / "insiderdesk.db") == (
        "`insiderdesk senate-agreement`"  # the one a plain run in the home folder opens
    )
    # Not on the PATH: named from the home folder, the database too.
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    assert config.command_for_others("senate-agreement", db) == (
        "`.local/bin/insiderdesk senate-agreement --db desk-data/var/insiderdesk.db` in your home folder"
    )
    # A virtual environment of its own in that folder, no checkout: named from the home folder too.
    app = home / "insiderdesk-app"
    (app / ".venv" / "bin").mkdir(parents=True)
    (app / ".venv" / "bin" / "insiderdesk").write_text("")
    monkeypatch.setattr(config, "PROJECT_DIR", app)
    monkeypatch.chdir(app)
    monkeypatch.setattr(config.sys, "argv", [".venv/bin/insiderdesk", "run"])
    words = config.command_for_others("senate-agreement", app / "var" / "insiderdesk.db")
    assert words == (
        "`insiderdesk-app/.venv/bin/insiderdesk senate-agreement --db insiderdesk-app/var/insiderdesk.db` "
        "in your home folder"
    )
    assert str(home) not in words


def test_a_pip_user_install_run_as_a_module_is_named_by_its_script(tmp_path, monkeypatch):
    """The background service runs a pip --user install as python -m (no script beside python), with a
    python outside the home folder that launchd's PATH may not find: its script, in the user scheme's
    folder for scripts, runs the same desk and is named from the home folder."""
    import site
    import sysconfig

    from insiderdesk import config

    home = tmp_path / "home"
    user_site = home / ".local" / "lib" / "python3.13" / "site-packages"
    (user_site / "insiderdesk").mkdir(parents=True)
    scripts = home / ".local" / "bin"
    scripts.mkdir(parents=True)
    python = tmp_path / "usr" / "local" / "bin" / "python3.13"  # outside the home folder
    python.parent.mkdir(parents=True)
    python.write_text("")
    monkeypatch.setattr(config.sys, "executable", str(python))
    script = scripts / "insiderdesk"
    script.write_text(f"#!{python}\n")
    script.chmod(0o755)
    monkeypatch.setattr(site, "getusersitepackages", lambda: str(user_site))
    monkeypatch.setattr(sysconfig, "get_path", lambda name, scheme=None, *args, **kwargs: str(scripts))
    monkeypatch.setattr(config, "PACKAGE_DIR", user_site / "insiderdesk")
    assert config._user_script() == str(script)
    # Written since by another Python's pip --user (all share ~/.local/bin on Linux): it runs another
    # installation, so it is not named. A link to this Python is this Python.
    other = tmp_path / "usr" / "bin" / "python3.10"
    other.parent.mkdir(parents=True)
    other.write_text("")
    for shebang, named in ((f"#!{other}\n", False), ("#!/bin/sh\n", False), ("print()\n", False)):
        script.write_text(shebang)
        assert (config._user_script() == str(script)) is named, shebang
    (tmp_path / "usr" / "bin" / "python3").symlink_to(python)
    script.write_text(f"#!{tmp_path / 'usr' / 'bin' / 'python3'}\n")
    assert config._user_script() == str(script)
    script.chmod(0o644)  # not a program
    assert config._user_script() is None
    script.chmod(0o755)
    monkeypatch.setattr(config, "PACKAGE_DIR", tmp_path / "venv" / "lib" / "site-packages" / "insiderdesk")
    assert config._user_script() is None  # this package was not installed with --user
    monkeypatch.setattr(config, "PACKAGE_DIR", user_site / "insiderdesk")
    # The service's desk: python -m, in the home folder, its python outside it and not on the PATH.
    monkeypatch.setenv("HOME", str(home))
    for name in ("INSIDERDESK_HOME", "INSIDERDESK_DB", "VIRTUAL_ENV"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "PROJECT_DIR", home)
    monkeypatch.chdir(home)
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    monkeypatch.setattr(config, "_as_module", lambda: True)
    assert config.command_for_others("senate-agreement", home / "var" / "insiderdesk.db") == (
        "`.local/bin/insiderdesk senate-agreement` in your home folder"
    )


def test_a_desk_given_its_settings_folder_says_the_command_needs_it_too(tmp_path, monkeypatch):
    """INSIDERDESK_HOME set for this desk (by the shell it started in, or kept by its service) and not in
    a new window: the .env there, read first, decides the database and the Senate settings, so the command
    is said to need it as well."""
    from insiderdesk import config

    home, project = _a_home_with_a_checkout(tmp_path, monkeypatch)
    (project / ".venv" / "bin").mkdir(parents=True)
    (project / ".venv" / "bin" / "insiderdesk").write_text("")
    monkeypatch.setattr(config.sys, "argv", [".venv/bin/insiderdesk", "run"])
    settings = home / "desk-settings"
    settings.mkdir()
    (settings / ".env").write_text(f"INSIDERDESK_DB={home / 'desk-data' / 'home.db'}\n")
    monkeypatch.setenv("INSIDERDESK_HOME", str(settings))
    named = "`.venv/bin/insiderdesk senate-agreement` in the project folder"
    # With INSIDERDESK_HOME as it is for this desk, a plain run opens the one its .env names.
    words = config.command_for_others("senate-agreement", home / "desk-data" / "home.db")
    assert words == f"{named}, with INSIDERDESK_HOME set as it is for this desk"
    words = config.command_for_others("senate-agreement", home / "other.db")
    assert words == (
        f"{named}, with --db and the full path of the database this desk uses, and with INSIDERDESK_HOME "
        "set as it is for this desk"
    )
    assert str(settings) not in words and str(home) not in words
    # Given as a relative folder, it was read from the folder the desk was started in, which need not be
    # where the command is typed: it is named from the home folder, never with a full path.
    monkeypatch.chdir(home)
    monkeypatch.setattr(config.sys, "argv", ["gradcafe_data/insiderdesk/.venv/bin/insiderdesk", "run"])
    monkeypatch.setenv("INSIDERDESK_HOME", "desk-settings")
    words = config.command_for_others("senate-agreement", home / "desk-data" / "home.db")
    assert words == f"{named}, with INSIDERDESK_HOME=~/desk-settings"
    typed = subprocess.run(
        [
            "sh",
            "-c",
            'cd "$1" && INSIDERDESK_HOME=~/desk-settings sh -c \'cat "$INSIDERDESK_HOME/.env"\'',
            "sh",
            project,
        ],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert typed.stdout == (settings / ".env").read_text()  # typed in the project folder, it reads the same
    (tmp_path / "out of home").mkdir()
    monkeypatch.chdir(tmp_path / "out of home")
    monkeypatch.setattr(config.sys, "argv", [str(project / ".venv" / "bin" / "insiderdesk"), "run"])
    monkeypatch.setenv("INSIDERDESK_HOME", "../desk-settings")
    words = config.command_for_others("senate-agreement")
    assert words == f"{named}, with INSIDERDESK_HOME set to the full path of this desk's settings folder"
    monkeypatch.delenv("INSIDERDESK_HOME")
    assert config.command_for_others("senate-agreement", project / "var" / "insiderdesk.db") == named


def test_a_database_name_ending_in_a_space_is_kept_as_the_env_line_writes_it(tmp_path, monkeypatch):
    """env_line puts a name with a space at an end in quotes, so the .env reader gives it back whole: the
    settings keep it too where that file (or its folder) is there and none without the space is, and
    the desk opens that file. A value of spaces only is no name: the usual place."""
    from pathlib import Path

    from insiderdesk import config

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "home" / "insiderdesk-data").mkdir(parents=True)
    (tmp_path / "home" / "insiderdesk-data" / "desk.db ").write_bytes(b"")
    for value in (f"{data}/desk.db ", "~/insiderdesk-data/desk.db "):
        env = tmp_path / ".env"
        env.write_text(config.env_line("INSIDERDESK_DB", value) + "\n")
        written = config._parse_env_file(env)["INSIDERDESK_DB"]
        assert (
            config.Settings.load({"INSIDERDESK_DB": written}, use_files=False).db_path
            == Path(value).expanduser()
        )
    blank = config.Settings.load({"INSIDERDESK_DB": "   "}, use_files=False)
    assert blank.db_path == config.PROJECT_DIR / "var" / "insiderdesk.db"
    assert config.shown_path(Path(f"{data}/desk.db ")) == repr(f"{data}/desk.db ")


def test_a_line_end_or_a_stray_space_never_starts_an_empty_desk(tmp_path, monkeypatch):
    """A carriage return a Windows editor or a script left at the end of INSIDERDESK_DB, or a space typed
    by mistake beside the desk's real file: the desk opens its records, not a new empty database. A
    space at the start, before a folder that is nowhere, is a mistake too."""
    from insiderdesk import config

    records = tmp_path / "desk.db"
    records.write_bytes(b"")
    for value in (f"{records}\r", f"{records}\r\n", f"{records} ", f" {records}", f"\t{records}\r"):
        assert config.Settings.load({"INSIDERDESK_DB": value}, use_files=False).db_path == records, repr(
            value
        )
    assert config.db_value(f"{tmp_path}/new.db\r") == f"{tmp_path}/new.db"
    # A relative name is read from the folder given: there, too, the records win over a stray space.
    assert config.db_value("desk.db ", tmp_path) == "desk.db"


def test_the_env_file_that_decides_a_setting_is_the_first_that_holds_it(tmp_path, monkeypatch):
    """A line written to a .env read later changes nothing: the one to name is the first that holds the
    setting at all, an empty value included (it hides the others' too)."""
    from insiderdesk import config

    first, second = tmp_path / "a" / ".env", tmp_path / "b" / ".env"
    for path in (first, second):
        path.parent.mkdir()
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [first, second])
    second.write_text("INSIDERDESK_DB=b.db\n")
    assert config.env_file_with("INSIDERDESK_DB") == second
    first.write_text("SEC_USER_AGENT=me\n")
    assert config.env_file_with("INSIDERDESK_DB") == second
    first.write_text("INSIDERDESK_DB=\n")
    assert config.env_file_with("INSIDERDESK_DB") == first
    assert config.env_file_with("PRICE_PROVIDER") is None


def test_settings_files_in_a_folder_closed_to_you_or_gone_are_read_as_none(tmp_path, monkeypatch):
    """A desk started in a folder it may not look into, or in one that was removed since, reads its other
    settings files as usual instead of failing before it starts."""
    from pathlib import Path

    from insiderdesk import config

    closed = tmp_path / "closed"
    closed.mkdir()
    (tmp_path / "settings").mkdir()
    (tmp_path / "settings" / ".env").write_text("FORM4_MIN_USD=12345\n")
    monkeypatch.setenv("INSIDERDESK_HOME", str(tmp_path / "settings"))
    real_exists = Path.exists

    def exists(self, *args, **kwargs):
        if closed in self.parents:
            raise PermissionError(13, "Permission denied", str(self))
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)
    files = config._env_files(cwd=closed)
    assert closed / ".env" in files and tmp_path / "settings" / ".env" in files
    assert config.load_env({}).get("FORM4_MIN_USD") == "12345"
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    assert all(path.parent != gone for path in config._env_files())
    assert config.load_env({}).get("FORM4_MIN_USD") == "12345"


def test_a_desk_with_no_checkout_that_reads_the_env_of_its_folder_is_named_from_there(tmp_path, monkeypatch):
    """Installed with pip into a folder of its own (~/insiderdesk-app/.venv), no checkout, started there:
    the desk reads ~/insiderdesk-app/.env, which a command typed in the home folder never reads. The
    command is named from that folder, so it opens the same database with the same settings. A program
    outside it is named from the home folder, given the database by --db: the start folder's .env does
    not count for a command typed elsewhere."""
    from insiderdesk import config

    home = tmp_path / "home"
    app = home / "insiderdesk-app"
    (app / ".venv" / "bin").mkdir(parents=True)
    (app / ".venv" / "bin" / "insiderdesk").write_text("")
    (app / "data").mkdir()
    (app / ".env").write_text(
        f"SENATE_EFD_ACCEPT_AGREEMENT=true\nINSIDERDESK_DB={app / 'data' / 'desk.db'}\n"
    )
    monkeypatch.setenv("HOME", str(home))
    for name in ("INSIDERDESK_HOME", "INSIDERDESK_DB", "VIRTUAL_ENV"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "PROJECT_DIR", app)
    monkeypatch.setattr(config, "_env_files", REAL_ENV_FILES)
    monkeypatch.setattr(config, "_user_script", lambda: None)
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    monkeypatch.chdir(app)
    monkeypatch.setattr(config.sys, "argv", [".venv/bin/insiderdesk", "run"])
    db = app / "data" / "desk.db"
    assert (
        config.command_for_others("senate-agreement", db)
        == "`.venv/bin/insiderdesk senate-agreement` in ~/insiderdesk-app"
    )
    # Its program outside that folder: named from the home folder, and the database given with --db.
    script = home / ".local" / "bin" / "insiderdesk"
    script.parent.mkdir(parents=True)
    script.write_text("")
    monkeypatch.setattr(config.sys, "argv", [str(script), "run"])
    assert config.command_for_others("senate-agreement", db) == (
        "`.local/bin/insiderdesk senate-agreement --db insiderdesk-app/data/desk.db` in your home folder"
    )
