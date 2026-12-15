"""Settings: thresholds, cadences, paths and credentials.

Every value comes from the environment or an optional ``.env`` file; nothing is hard-wired to a person.
Lookup order for each variable: real environment > ``$INSIDERDESK_HOME/.env`` > ``./.env`` >
``<project>/.env`` > ``~/.config/insiderdesk/.env``. No third-party dotenv dependency.

Two values are sensitive and are never logged or rendered: ``SEC_USER_AGENT`` (it carries the
operator's contact address, and is only ever sent to sec.gov hosts) and ``DISCORD_WEBHOOK_URL``
(anyone holding it can post to the channel).
"""

from __future__ import annotations

import math
import os
import re
import shlex
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__

PACKAGE_DIR = Path(__file__).resolve().parent
DATA_DIR = PACKAGE_DIR / "data"
STATIC_DIR = PACKAGE_DIR / "web" / "static"
# Project dir = the folder that holds pyproject.toml when running from a checkout.
PROJECT_DIR = (
    PACKAGE_DIR.parent.parent if (PACKAGE_DIR.parent.parent / "pyproject.toml").exists() else Path.cwd()
)

GENERIC_USER_AGENT = f"insiderdesk/{__version__} (public filings monitor)"
# 100 years, as the rubric's cool-down: a longer limit is no different in practice, and the date
# arithmetic that counts it from a publication time must stay inside the calendar.
MAX_ALERT_AGE_HOURS = 876_000.0
# A source polled, or the wallet list rebuilt, less often than weekly leaves the desk days behind,
# and the engine must still be able to write down when the next pass is due.
MAX_INTERVAL_SECONDS = 604_800.0  # 7 days
MAX_WINDOW_SECONDS = 2 * MAX_INTERVAL_SECONDS  # 14 days: a whale window must outlast the poll interval
# Day counts (cluster spans, the backfill, wallet activity, the paper hold), as the age limit: the
# date arithmetic that counts them from today must stay inside the calendar.
MAX_DAYS = 36_500  # 100 years
_WEEK = f"at most {MAX_INTERVAL_SECONDS:.0f} (7 days)"
_CENTURY = f"at most {MAX_DAYS} (100 years)"

# name -> (default, description). Keep in sync with .env.example and README.md.
ENV_VARS: dict[str, tuple[str, str]] = {
    # --- identity / credentials -------------------------------------------------------------
    "SEC_USER_AGENT": (
        "",
        "REQUIRED for Form 4 Watch. SEC fair-access policy: 'Name contact@email' declared as the "
        "User-Agent. Sent to sec.gov hosts only. Example: 'Jane Doe jane@example.com'.",
    ),
    "INSIDERDESK_USER_AGENT": (
        GENERIC_USER_AGENT,
        "User-Agent for every non-SEC host (no personal details).",
    ),
    "DISCORD_WEBHOOK_URL": ("", "Discord webhook for briefs. Empty = briefs print to the console only."),
    "SENATE_EFD_ACCEPT_AGREEMENT": (
        "false",
        "Set to 'true' to enable the Senate feed. By doing so YOU accept the eFD site's agreement on the "
        "statutory limits on obtaining and using the reports (shown by `insiderdesk senate-agreement`).",
    ),
    "SENATE_EFD_AGREEMENT_SHA256": (
        "a28497d13861e886c61c800339d2956bc3cdcab9e3610e973f0c74952ba5a9d8",
        "Fingerprint of the agreement text your acceptance covers (default: the text as of 2026-12-13, "
        "printed in docs/SENATE_AGREEMENT.md). If the site changes its text the Senate feed switches itself "
        "off until you read the new text (`insiderdesk senate-agreement`) and set this to its fingerprint.",
    ),
    # --- bot 1: FORM 4 WATCH ----------------------------------------------------------------
    "FORM4_MIN_USD": (
        "250000",
        "Keep only open-market purchases (code P) totalling at least this many dollars.",
    ),
    "FORM4_POLL_SECONDS": (
        "300",
        f"How often to pull the EDGAR current-filings feed while EDGAR is open. At least 30, {_WEEK}.",
    ),
    "FORM4_CLUSTER_DAYS": (
        "14",
        f"Days either side of a purchase for counting distinct insiders buying the same issuer. At least "
        f"1, {_CENTURY}.",
    ),
    # --- bot 2: CONGRESS RADAR --------------------------------------------------------------
    "HOUSE_POLL_SECONDS": (
        "600",
        f"How often to re-check the House Clerk disclosure index. At least 60, {_WEEK}.",
    ),
    "SENATE_POLL_SECONDS": ("900", f"How often to re-check the Senate eFD search. At least 120, {_WEEK}."),
    "CONGRESS_MIN_USD": (
        "15001",
        "Ignore PTR rows whose amount range tops out below this (lowest bracket is $1,001-$15,000).",
    ),
    "CONGRESS_CLUSTER_DAYS": (
        "30",
        "Days either side of a trade for counting distinct members trading the same ticker the same way. "
        f"At least 1, {_CENTURY}.",
    ),
    "CONGRESS_BACKFILL_DAYS": (
        "45",
        "Days of PTRs, by filing date, that each listing reads. On first start, reports in that window "
        "published more than ALERT_MAX_AGE_HOURS earlier (a day more for a date-only stamp) are loaded "
        f"as context and never alerted; newer ones are news and can alert. At most {MAX_DAYS} (100 years).",
    ),
    # --- bot 3: WHALE TRACKER ---------------------------------------------------------------
    "WHALE_TOP_N": (
        "50",
        "Track this many wallets, taken in rank order from the Polymarket profit leaderboard after the "
        "two filters below.",
    ),
    "WHALE_LEADERBOARD_PERIOD": (
        "all",
        "Which profit leaderboard ranks the wallets: 'all' (all-time), 'month', 'week' or 'day'.",
    ),
    "WHALE_ACTIVE_DAYS": (
        "30",
        "Track only wallets that traded within this many days (most all-time leaders are dormant). "
        f"At most {MAX_DAYS} (100 years); 0 = no activity requirement.",
    ),
    "WHALE_MIN_PROFIT_RATIO": (
        "0.02",
        "Skip wallets that earned less than this many dollars of profit per share traded (leaderboard "
        "profit divided by leaderboard volume). Accounts far below it earn spreads on huge volume, "
        "which is market making, not betting with a view. A heuristic, not a margin. 0 = keep everyone.",
    ),
    "WHALE_POLL_SECONDS": (
        "60",
        "How often to pull recent trades for the tracked wallets. At least 30 (never more than two "
        f"polling rounds a minute), {_WEEK}.",
    ),
    "WHALE_WINDOW_SECONDS": (
        "900",
        "Cluster window: wallets must buy the same outcome within this many seconds. Must be longer "
        "than WHALE_POLL_SECONDS, or every poll starts cold and no live signal can appear. At most "
        f"{MAX_WINDOW_SECONDS:.0f} (14 days).",
    ),
    "WHALE_MIN_WALLETS": (
        "3",
        "Fire when at least this many distinct tracked wallets buy the same outcome in the window. "
        "At most WHALE_TOP_N.",
    ),
    "WHALE_MIN_TRADE_USD": (
        "100",
        "A wallet counts toward a cluster when its net buying of the outcome inside the window is at "
        "least this many dollars.",
    ),
    "WHALE_LEADERBOARD_REFRESH_SECONDS": (
        "3600",
        f"How often to rebuild the tracked wallet list. At least 300, {_WEEK}.",
    ),
    # --- bot 4: CONVERGENCE -----------------------------------------------------------------
    "CONVERGENCE_THRESHOLD": ("80", "Signals scoring below this (0-100) die and are never briefed."),
    "INSIDERDESK_SCORING": ("", "Path to a scoring.yaml overriding the packaged rubric."),
    # --- bot 5: BRIEF -----------------------------------------------------------------------
    "ALERT_MAX_AGE_HOURS": (
        "48",
        "Never brief a signal whose official publication is older than this (startup backlog protection). "
        f"At most {MAX_ALERT_AGE_HOURS:g} (100 years); 0 turns the limit off.",
    ),
    # --- optional helpers -------------------------------------------------------------------
    "PRICE_PROVIDER": (
        "yahoo",
        "'yahoo' (keyless, unofficial quote API) or 'none'. Used by the paper ledger and by CONGRESS "
        "RADAR: a congressional brief shows the close on the trade date and the latest price, and a "
        "report row the price data lists as a fund or ETF is killed. 'none' turns all of it off.",
    ),
    "POLYGON_RPC_URL": (
        "",
        "Polygon JSON-RPC endpoint used to confirm whale fills on-chain before an alert. Empty = a "
        "keyless public endpoint; 'none' = no confirmation. Treated as a secret: such addresses "
        "usually contain an API key.",
    ),
    "PAPER_STAKE_USD": (
        "100",
        "Notional stake per delivered brief in the paper ledger (it never places a real order). "
        "0 = ledger off.",
    ),
    "PAPER_HOLD_DAYS": (
        "90",
        "The paper ledger closes a stock position this many calendar days after entry. "
        f"At most {MAX_DAYS} (100 years); 0 = never close.",
    ),
    # --- runtime ----------------------------------------------------------------------------
    "INSIDERDESK_DB": ("", "Path of the SQLite database (default: <project>/var/insiderdesk.db)."),
    "INSIDERDESK_HOME": ("", "Folder holding a .env file with the variables above."),
    "INSIDERDESK_HOST": ("127.0.0.1", "Bind address of the terminal web UI."),
    "INSIDERDESK_PORT": ("8765", "Port of the terminal web UI."),
    "INSIDERDESK_ALLOWED_HOSTS": (
        "",
        "Comma-separated host names the terminal also answers to, besides 127.0.0.1, localhost, [::1] and "
        "INSIDERDESK_HOST: the name in the address bar when it is reached through your own proxy. Any other "
        "Host header gets 400, which keeps DNS rebinding out.",
    ),
    "INSIDERDESK_BOTS": (
        "",
        "Comma-separated subset of bots to run (form4,congress,whales,convergence,brief). Empty = all.",
    ),
    "INSIDERDESK_LOG_LEVEL": ("INFO", "Logging level."),
}

# A Discord webhook address, https://discord.com/api/webhooks/<id>/<token>: discordapp.com is
# Discord's former name, ptb. and canary. its test builds. Anything else is refused before use.
DISCORD_WEBHOOK_RE = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/\d+/[A-Za-z0-9_.\-]+/?$"
)
DISCORD_WEBHOOK_HOSTS = frozenset(
    f"{build}discord{old}.com" for build in ("", "ptb.", "canary.") for old in ("", "app")
)


MODULE = "insiderdesk.cli"  # what ``python -m`` runs


def _as_module() -> bool:
    """Whether this desk was started as ``python -m insiderdesk.cli``: Python then puts that file's path
    first in sys.argv."""
    started = sys.argv[0] if sys.argv else ""
    try:
        return bool(started) and os.path.samefile(started, PACKAGE_DIR / "cli.py")
    except OSError:
        return False


def _found_as(name: str, path: str) -> bool:
    """Whether typing ``name`` runs ``path``: the PATH leads to that same file."""
    found = shutil.which(name)
    try:
        return bool(found) and os.path.samefile(found, path)
    except OSError:
        return False


def _python() -> str:
    """The python this desk runs on, as typed: its name alone where the PATH leads to it, else its path.
    A virtual environment's python is a link to the base python's file, and only the link runs with the
    environment's packages: there, only the PATH leading to the link itself counts."""
    python = sys.executable
    name = os.path.basename(python)
    found = shutil.which(name)
    if found and os.path.abspath(found) == os.path.abspath(python):
        return name
    if found and sys.prefix == sys.base_prefix and _found_as(name, python):  # no virtual environment
        return name
    return shlex.quote(python)


def program() -> str:
    """The command to name in a message that says what to run next: the program as it was started
    (``.venv/bin/insiderdesk``, or a full path under the background service), so that it runs when
    typed. Plain ``insiderdesk`` when that name finds this same program, or when the desk was not
    started as ``insiderdesk`` at all (a test runner). Started with ``python -m insiderdesk.cli``, that,
    with the python it runs on: plain ``insiderdesk`` may find nothing then."""
    started = sys.argv[0] if sys.argv else ""
    if _as_module():
        return f"{_python()} -m {MODULE}"
    if os.path.basename(started) != "insiderdesk" or os.sep not in started:
        return "insiderdesk"
    if _found_as("insiderdesk", started):
        return "insiderdesk"
    return shlex.quote(started)


def program_anywhere() -> str:
    """:func:`program` by its full path, for a message that sends you to another login: that one starts
    in another folder (the home folder), perhaps without this shell's PATH, where a path as typed here
    finds nothing. For the terminal only: the path names your folders."""
    if _as_module():
        return f"{shlex.quote(os.path.abspath(sys.executable))} -m {MODULE}"
    started = sys.argv[0] if sys.argv else ""
    if os.path.basename(started) != "insiderdesk":  # not started as the desk's script (a test runner)
        return "insiderdesk"
    found = started if os.sep in started else shutil.which(started)
    return shlex.quote(os.path.abspath(found)) if found else "insiderdesk"


def _desk_checkout(folder: Path) -> bool:
    """Whether ``folder`` is a checkout of the desk (where ``pip install -e .`` was run)."""
    return (folder / "pyproject.toml").is_file() and (folder / "src" / "insiderdesk").is_dir()


def _inside(path: str, folder: Path) -> str | None:
    """``path`` relative to ``folder``, when it lies inside it (as written first, then with links
    followed: a .venv that is a link to a folder elsewhere is still the project's .venv), else None."""
    for candidate in (os.path.abspath(path), os.path.realpath(path)):
        try:
            inside = Path(candidate).relative_to(folder)
        except ValueError:
            continue
        if ".." not in inside.parts and inside.parts:
            return inside.as_posix()
    return None


def _user_script() -> str | None:
    """The desk's script where ``pip install --user`` put it (``~/.local/bin/insiderdesk``, or
    ``~/Library/Python/3.X/bin`` on a Mac), when this package was installed that way; else None."""
    import site
    import sysconfig

    try:
        user_site = site.getusersitepackages()
        scripts = sysconfig.get_path("scripts", sysconfig.get_preferred_scheme("user"))
    except (AttributeError, KeyError, ValueError):  # no user scheme in this Python
        return None
    if not user_site or not scripts or Path(os.path.realpath(user_site)) not in PACKAGE_DIR.parents:
        return None
    script = os.path.join(scripts, "insiderdesk")
    if not (os.path.isfile(script) and os.access(script, os.X_OK)):
        return None
    # Another Python's pip --user may have written it since (on Linux all their scripts share one folder):
    # only a script that runs this very Python runs this desk.
    try:
        with open(script, "rb") as handle:
            first = handle.readline(4096).decode("utf-8", "replace")
        words = first[2:].split() if first.startswith("#!") else []
        return script if words and os.path.samefile(words[0], sys.executable) else None
    except OSError:
        return None


def _named_from(folder: Path) -> str | None:
    """This program as typed in ``folder``: a path inside it, named from there, or None."""
    if _as_module():  # the virtual environment's python, the one the desk runs on
        inside = _inside(sys.executable, folder)
        venv = folder / ".venv"
        if (
            inside is None
            and os.path.lexists(venv)
            and os.path.realpath(venv) == os.path.realpath(sys.prefix)
        ):
            inside = f".venv/bin/{os.path.basename(sys.executable)}"  # a .venv that leads elsewhere
        if inside is None and (script := _user_script()) is not None:
            # Installed with pip --user, and run as a module (the background service does when no script
            # sits beside python): its script runs this same desk, and is found where python is not.
            found = _inside(script, folder)
            return None if found is None else shlex.quote(found)
        return None if inside is None else f"{shlex.quote(inside)} -m {MODULE}"
    started = sys.argv[0] if sys.argv else ""
    inside = _inside(started, folder)
    if inside is None:
        # The service runs the script where the virtual environment really is, which a .venv link in
        # the project leads to: that is still the project's .venv/bin/insiderdesk.
        script = folder / ".venv" / "bin" / "insiderdesk"
        try:
            if os.path.lexists(script) and os.path.samefile(script, started):
                inside = ".venv/bin/insiderdesk"
        except OSError:
            pass
    return None if inside is None else shlex.quote(inside)


def _activated() -> bool:
    """Whether this desk runs in a virtual environment that this shell activated (VIRTUAL_ENV names it):
    its programs are found by name here, but not in a new window, which has not activated it."""
    venv = os.environ.get("VIRTUAL_ENV", "")
    return (
        bool(venv)
        and sys.prefix != sys.base_prefix
        and os.path.realpath(venv) == os.path.realpath(sys.prefix)
    )


def program_for_others() -> tuple[str, str, Path]:
    """:func:`program`, for words that may leave this computer (the web terminal, the brief), with the
    folder to type it in: ``(name, folder, base)``. Never a path outside that folder, and never a full
    path, which would name the home folder and with it the user. A program inside a checkout of the
    desk, such as ``.venv/bin/insiderdesk``, is named from the project folder; any other inside the home
    folder (a virtual environment elsewhere in it, a pip --user install) from the home folder. Else the
    plain name, with no folder. ``base`` is the folder the command runs in: with no folder named, the
    home folder, where a new window opens."""
    name = program()
    home = Path(os.path.realpath(Path.home()))
    plain = "/" not in name and os.sep not in name
    started = sys.argv[0] if sys.argv else ""
    # Found by its name only through an environment activated here: a new window finds it by its path.
    ours = _as_module() or os.path.basename(started) == "insiderdesk"
    if plain and not (_activated() and ours):  # the PATH finds it wherever it is typed
        return name, "", home
    if _desk_checkout(PROJECT_DIR) and (named := _named_from(PROJECT_DIR)):
        return named, "the project folder", PROJECT_DIR
    # No checkout: the desk reads the .env of the folder it started in, which a command typed elsewhere
    # does not. One in the home folder that holds the program too: named from there, its settings read.
    start = _inside(str(PROJECT_DIR), home)  # None for the home folder itself, or a folder outside it
    if start is not None and not _desk_checkout(PROJECT_DIR) and (PROJECT_DIR / ".env").is_file():
        if named := _named_from(PROJECT_DIR):
            return named, f"~/{shlex.quote(start)}", PROJECT_DIR
    if named := _named_from(home):
        return named, "your home folder", home
    return (name if plain else "insiderdesk"), "", home


def db_value(raw: str, base: Path | None = None) -> str:
    """INSIDERDESK_DB as the desk opens it ("" for none). A line end (the carriage return a Windows editor
    or script leaves) is never part of a name. Spaces at its ends are only where the file is there by
    that name, or its folder is, and not without them: env_line keeps such a name whole, in quotes. A
    space typed by mistake beside the desk's file never makes a new, empty desk. ``base``: the folder a
    relative name is read from (the process's own when None)."""
    value = raw.strip("\r\n")
    stripped = value.strip()
    if not stripped or stripped == value:
        return stripped

    def found(name: str) -> Path:
        path = Path(name).expanduser()
        return path if path.is_absolute() or base is None else base / path

    as_written, without = found(value), found(stripped)
    if os.path.lexists(without):
        return stripped
    return value if os.path.lexists(as_written) or os.path.isdir(as_written.parent) else stripped


def shown_path(path: Path | str) -> str:
    """A path as a line shows it: in quotes when a space at an end would not show."""
    text = str(path)
    return repr(text) if text != text.strip() else text


def _plain_db(base: Path) -> Path:
    """The database a desk command typed in ``base`` opens with no --db and nothing set in the shell but
    INSIDERDESK_HOME (which :func:`command_for_others` says the command needs): the INSIDERDESK_DB of
    the .env files it reads there, else the usual place."""
    values: dict[str, str] = {}
    # Without a checkout, a desk's project folder is wherever it starts: for a command typed in base, base.
    checkout = _desk_checkout(PROJECT_DIR)
    for path in reversed(_env_files(cwd=base)):
        if checkout or path != PROJECT_DIR / ".env" or base == PROJECT_DIR:
            values.update(_parse_env_file(path))
    value = db_value(values.get("INSIDERDESK_DB", ""), base)
    if not value:
        return (PROJECT_DIR if _desk_checkout(PROJECT_DIR) else base) / "var" / "insiderdesk.db"
    path = Path(value).expanduser()
    return path if path.is_absolute() else base / path


def command_for_others(words: str, db_path: Path | None = None) -> str:
    """``<program> <words>`` as words that may leave this computer, in backticks, with where to type it
    (see :func:`program_for_others`). Given the database this desk uses (``db_path``, as the desk was
    started with it), the command reaches the same one: as typed there it opens the one its .env files
    name, so another one is named with --db, from that folder when it lies inside it, else as a step
    for the reader (its path may name the user). A desk given INSIDERDESK_HOME reads its settings
    there, which a new window may not have: the command is said to need it too (see :func:`_home_step`)."""
    name, folder, base = program_for_others()
    where = f" in {folder}" if folder else ""
    steps: list[str] = []
    if db_path is not None:
        actual = os.path.abspath(db_path)  # as the desk opened it, from the folder it was started in
        if os.path.realpath(actual) != os.path.realpath(_plain_db(base)):
            inside = _inside(actual, base) if folder else None
            if inside is not None:
                words = f"{words} --db {shlex.quote(inside)}"
            else:
                steps.append("with --db and the full path of the database this desk uses")
    if raw := os.environ.get("INSIDERDESK_HOME"):
        steps.append(_home_step(raw))
    extra = "".join(f", {'and ' if index else ''}{step}" for index, step in enumerate(steps))
    return f"`{name} {words}`{where}{extra}"


def _home_step(raw: str) -> str:
    """The step that gives a command this desk's INSIDERDESK_HOME. A relative one was read from the folder
    the desk was started in, which may not be where the command is typed: it is named from the home folder
    instead, as words that may leave this computer carry no full path."""
    given = os.path.expanduser(raw)
    if os.path.isabs(given):
        return "with INSIDERDESK_HOME set as it is for this desk"
    try:
        inside = _inside(given, Path(os.path.realpath(Path.home())))
    except OSError:  # the folder this desk was started in is gone: nothing can be read from it
        inside = None
    if inside is not None:
        return f"with INSIDERDESK_HOME=~/{shlex.quote(inside)}"
    return "with INSIDERDESK_HOME set to the full path of this desk's settings folder"


def started_with_db() -> bool:
    """Whether this desk was started with --db (the parser takes no abbreviation of it): then a command
    it tells you to run in the same window needs that --db too."""
    return any(arg == "--db" or arg.startswith("--db=") for arg in sys.argv[1:])


def webhook_problem(url: str) -> str | None:
    """Why ``url`` is not a Discord webhook address, or None when it is one. The words never repeat
    any part of the address: the address is the credential."""
    text = url.strip()
    if DISCORD_WEBHOOK_RE.match(text):
        return None
    if not text.startswith("https://"):
        return "it does not start with https://"
    try:
        parts = urlsplit(text)
    except ValueError:
        return "it is not a valid web address"
    if parts.netloc not in DISCORD_WEBHOOK_HOSTS:
        if parts.netloc.rpartition("@")[2].partition(":")[0] in DISCORD_WEBHOOK_HOSTS:
            return "it adds a port or a user name to the host; a webhook address has neither"
        return "its host is not discord.com or discordapp.com (or their ptb. and canary. hosts)"
    if parts.path.startswith("/channels/"):
        return "it is the link of a channel, not of a webhook (a webhook is made in the channel's Integrations settings)"
    if parts.query or parts.fragment or text.endswith(("?", "#")):
        return "it has something after the token (a ? or # part)"
    return "its path is not /api/webhooks/<id>/<token>"


# Values that are credentials or personal: shown only as "(set)" / "(not set)".
SENSITIVE = {"SEC_USER_AGENT", "DISCORD_WEBHOOK_URL", "POLYGON_RPC_URL"}
WHALE_PERIODS = ("all", "month", "week", "day")
_TRUE = {"1", "true", "yes", "on", "y"}
_OFF = {"none", "off", "no", "false", "0"}

# Placeholder values shown in .env.example for variables whose default is empty.
_EXAMPLE_VALUES = {
    "SEC_USER_AGENT": "Your Name you@example.com",
    "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/<id>/<token>",
}
_SECTIONS = {
    "SEC_USER_AGENT": "Identity and credentials",
    "FORM4_MIN_USD": "Bot 1 - FORM 4 WATCH",
    "HOUSE_POLL_SECONDS": "Bot 2 - CONGRESS RADAR",
    "WHALE_TOP_N": "Bot 3 - WHALE TRACKER",
    "CONVERGENCE_THRESHOLD": "Bot 4 - CONVERGENCE",
    "ALERT_MAX_AGE_HOURS": "Bot 5 - BRIEF",
    "PRICE_PROVIDER": "Optional helpers",
    "INSIDERDESK_DB": "Runtime",
}


def _wrap(text: str, width: int = 96) -> list[str]:
    lines, line = [], ""
    for word in text.split():
        if line and len(line) + 1 + len(word) > width:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    if line:
        lines.append(line)
    return lines


def env_example() -> str:
    """The text of ``.env.example``, generated from :data:`ENV_VARS` so the two cannot drift."""
    out = [
        "# insiderdesk settings. Copy this file to .env and uncomment what you want to change.",
        "# Every line is optional: the value shown is the default. Real environment variables win over .env.",
        "# Never commit your .env: SEC_USER_AGENT carries your contact address and the Discord webhook",
        "# URL lets anyone who holds it post to your channel.",
    ]
    for name, (default, description) in ENV_VARS.items():
        if name in _SECTIONS:
            out += ["", f"# --- {_SECTIONS[name]} " + "-" * max(4, 72 - len(_SECTIONS[name]))]
        out.append("")
        out += [f"# {line}" for line in _wrap(description)]
        out.append(f"# {name}={_EXAMPLE_VALUES.get(name, default)}")
    return "\n".join(out) + "\n"


def settings_markdown() -> str:
    """The settings tables in README.md, generated from :data:`ENV_VARS` so the two cannot drift."""
    out: list[str] = []
    for name, (default, description) in ENV_VARS.items():
        if name in _SECTIONS:
            out += ["", f"**{_SECTIONS[name]}**", "", "| Setting | Default | What it does |", "|---|---|---|"]
        shown = f"`{default}`" if default else "*(empty)*"
        out.append(f"| `{name}` | {shown} | {description.replace('|', '/')} |")
    return "\n".join(out).strip() + "\n"


def _env_value(written: str) -> str:
    """The value a .env line holds after its ``=``: in matching quotes, what is between them (nothing in
    there is special); else up to a `` #``, which starts a comment."""
    value = written.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    if " #" in value:
        return value.split(" #", 1)[0].rstrip()
    return value


def env_line(name: str, value: str) -> str:
    """``NAME=value`` as a .env file must hold it to give ``value`` back unchanged: in double quotes
    when a `` #``, quotes around it or a space at an end would change it otherwise."""
    return f"{name}={value}" if _env_value(value) == value else f'{name}="{value}"'


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, _, value = line.partition("=")
        values[key.strip()] = _env_value(value)
    return values


def env_file_with(name: str, cwd: Path | None = None) -> Path | None:
    """The .env file that decides ``name`` for a desk started in ``cwd``: the first of :func:`_env_files`
    that holds it at all (an empty value there hides the others' too), or None when none does. A line
    written to another one changes nothing."""
    for path in _env_files(cwd=cwd):
        if name in _parse_env_file(path):
            return path
    return None


def _env_files(cwd: Path | None = None) -> list[Path]:
    """The .env files a desk started in ``cwd`` (default: this process's folder) reads, highest
    priority first. ``insiderdesk service`` asks with the folder its service will start in."""
    files: list[Path] = []
    home = os.environ.get("INSIDERDESK_HOME")
    if home:
        files.append(Path(home).expanduser() / ".env")
    if cwd is None:
        try:
            cwd = Path.cwd()
        except OSError:  # the folder it was started in is gone: there is no .env there
            pass
    if cwd is not None:
        files.append(cwd / ".env")
    files.append(PROJECT_DIR / ".env")
    files.append(Path.home() / ".config" / "insiderdesk" / ".env")
    seen: set[Path] = set()
    out: list[Path] = []
    for f in files:
        try:
            r = f.resolve() if f.exists() else f
        except OSError:  # in a folder closed to you: it cannot be read, so it is read as none
            r = f
        if r not in seen:
            seen.add(r)
            out.append(f)
    return out


def load_env(environ: dict[str, str] | None = None, *, use_files: bool = True) -> dict[str, str]:
    """Merged view of env files (lowest priority first) overlaid with the real environment."""
    environ = dict(os.environ) if environ is None else environ
    merged: dict[str, str] = {}
    if use_files:
        for f in reversed(_env_files()):
            merged.update(_parse_env_file(f))
    merged.update({k: v for k, v in environ.items() if k in ENV_VARS})
    return {k: v for k, v in merged.items() if v != "" and k in ENV_VARS}


def _num(
    env: dict[str, str], key: str, cast=float, minimum: float | None = None, maximum: float | None = None
):
    raw = env.get(key, ENV_VARS[key][0])
    try:
        value = cast(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key}={raw!r} is not a valid {cast.__name__}") from exc
    if isinstance(value, float) and not math.isfinite(value):
        # inf, nan, 1e999: no setting means anything by them, NaN passes every bound unseen, and the
        # time arithmetic of intervals, windows and age limits overflows on them.
        raise ValueError(f"{key}={raw!r} must be a finite number")
    if minimum is not None and value < minimum:
        raise ValueError(f"{key}={raw!r} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{key}={raw!r} must be <= {maximum:.15g}")
    return value


@dataclass
class Settings:
    """Resolved configuration. Build with :meth:`Settings.load`; tests may construct it directly."""

    # identity / credentials
    sec_user_agent: str = ""
    user_agent: str = GENERIC_USER_AGENT
    discord_webhook_url: str = ""
    senate_accept_agreement: bool = False
    senate_agreement_sha256: str = "a28497d13861e886c61c800339d2956bc3cdcab9e3610e973f0c74952ba5a9d8"
    # bot 1
    form4_min_usd: float = 250_000.0
    form4_poll_seconds: float = 300.0
    form4_cluster_days: int = 14
    # bot 2
    house_poll_seconds: float = 600.0
    senate_poll_seconds: float = 900.0
    congress_min_usd: float = 15_001.0
    congress_cluster_days: int = 30
    congress_backfill_days: int = 45
    # bot 3
    whale_top_n: int = 50
    whale_leaderboard_period: str = "all"
    whale_active_days: int = 30
    whale_min_profit_ratio: float = 0.02
    whale_poll_seconds: float = 60.0
    whale_window_seconds: float = 900.0
    whale_min_wallets: int = 3
    whale_min_trade_usd: float = 100.0
    whale_leaderboard_refresh_seconds: float = 3600.0
    # bot 4
    convergence_threshold: float = 80.0
    scoring_path: Path | None = None
    # bot 5
    alert_max_age_hours: float = 48.0
    # helpers
    price_provider: str = "yahoo"
    polygon_rpc_url: str = ""
    paper_stake_usd: float = 100.0
    paper_hold_days: int = 90
    # runtime
    db_path: Path = field(default_factory=lambda: PROJECT_DIR / "var" / "insiderdesk.db")
    host: str = "127.0.0.1"
    port: int = 8765
    allowed_hosts: tuple[str, ...] = ()
    bots: tuple[str, ...] = ()
    log_level: str = "INFO"

    @classmethod
    def load(cls, environ: dict[str, str] | None = None, *, use_files: bool = True) -> Settings:
        env = load_env(environ, use_files=use_files)

        def text(key: str) -> str:
            return env.get(key, ENV_VARS[key][0]).strip()

        # A file's name may end in a space, which a .env holds in quotes (see env_line): see db_value.
        db = db_value(env.get("INSIDERDESK_DB", ENV_VARS["INSIDERDESK_DB"][0]))
        scoring = text("INSIDERDESK_SCORING")
        bots = tuple(b.strip().lower() for b in text("INSIDERDESK_BOTS").split(",") if b.strip())
        provider = text("PRICE_PROVIDER").lower() or "none"
        if provider not in {"yahoo", "none"}:
            raise ValueError(f"PRICE_PROVIDER={provider!r} must be 'yahoo' or 'none'")
        period = text("WHALE_LEADERBOARD_PERIOD").lower() or "all"
        if period not in WHALE_PERIODS:
            raise ValueError(f"WHALE_LEADERBOARD_PERIOD={period!r} must be one of {', '.join(WHALE_PERIODS)}")
        rpc = text("POLYGON_RPC_URL")
        threshold = _num(env, "CONVERGENCE_THRESHOLD", float, 0)
        if threshold > 100:
            raise ValueError("CONVERGENCE_THRESHOLD must be between 0 and 100")
        whale_poll = _num(env, "WHALE_POLL_SECONDS", float, 30, MAX_INTERVAL_SECONDS)
        whale_window = _num(env, "WHALE_WINDOW_SECONDS", float, 60, MAX_WINDOW_SECONDS)
        if whale_window <= whale_poll:
            # The engine pauses the poll interval after each run, so two polls of one wallet are
            # always further apart than that: every poll would start cold and every row be history.
            raise ValueError(
                f"WHALE_WINDOW_SECONDS={whale_window:g} must be longer than WHALE_POLL_SECONDS="
                f"{whale_poll:g}: otherwise every poll starts cold and no whale signal can be live"
            )
        whale_top_n = _num(env, "WHALE_TOP_N", int, 1)
        whale_min_wallets = _num(env, "WHALE_MIN_WALLETS", int, 2)
        if whale_top_n < whale_min_wallets:
            raise ValueError(
                f"WHALE_TOP_N={whale_top_n} must be at least WHALE_MIN_WALLETS={whale_min_wallets}: "
                "the tracked list alone could never make a cluster"
            )
        return cls(
            sec_user_agent=text("SEC_USER_AGENT"),
            user_agent=text("INSIDERDESK_USER_AGENT") or GENERIC_USER_AGENT,
            discord_webhook_url=text("DISCORD_WEBHOOK_URL"),
            senate_accept_agreement=text("SENATE_EFD_ACCEPT_AGREEMENT").lower() in _TRUE,
            senate_agreement_sha256=text("SENATE_EFD_AGREEMENT_SHA256").lower(),
            form4_min_usd=_num(env, "FORM4_MIN_USD", float, 0),
            form4_poll_seconds=_num(env, "FORM4_POLL_SECONDS", float, 30, MAX_INTERVAL_SECONDS),
            form4_cluster_days=_num(env, "FORM4_CLUSTER_DAYS", int, 1, MAX_DAYS),
            house_poll_seconds=_num(env, "HOUSE_POLL_SECONDS", float, 60, MAX_INTERVAL_SECONDS),
            senate_poll_seconds=_num(env, "SENATE_POLL_SECONDS", float, 120, MAX_INTERVAL_SECONDS),
            congress_min_usd=_num(env, "CONGRESS_MIN_USD", float, 0),
            congress_cluster_days=_num(env, "CONGRESS_CLUSTER_DAYS", int, 1, MAX_DAYS),
            congress_backfill_days=_num(env, "CONGRESS_BACKFILL_DAYS", int, 0, MAX_DAYS),
            whale_top_n=whale_top_n,
            whale_leaderboard_period=period,
            whale_active_days=_num(env, "WHALE_ACTIVE_DAYS", int, 0, MAX_DAYS),
            whale_min_profit_ratio=_num(env, "WHALE_MIN_PROFIT_RATIO", float, 0),
            whale_poll_seconds=whale_poll,
            whale_window_seconds=whale_window,
            whale_min_wallets=whale_min_wallets,
            whale_min_trade_usd=_num(env, "WHALE_MIN_TRADE_USD", float, 0),
            whale_leaderboard_refresh_seconds=_num(
                env, "WHALE_LEADERBOARD_REFRESH_SECONDS", float, 300, MAX_INTERVAL_SECONDS
            ),
            convergence_threshold=threshold,
            scoring_path=Path(scoring).expanduser() if scoring else None,
            alert_max_age_hours=_num(env, "ALERT_MAX_AGE_HOURS", float, 0, MAX_ALERT_AGE_HOURS),
            price_provider=provider,
            polygon_rpc_url="none" if rpc.lower() in _OFF else rpc,
            paper_stake_usd=_num(env, "PAPER_STAKE_USD", float, 0),
            paper_hold_days=_num(env, "PAPER_HOLD_DAYS", int, 0, MAX_DAYS),
            db_path=Path(db).expanduser() if db else PROJECT_DIR / "var" / "insiderdesk.db",
            host=text("INSIDERDESK_HOST") or "127.0.0.1",
            port=_num(env, "INSIDERDESK_PORT", int, 1),
            allowed_hosts=tuple(
                h.strip().lower() for h in text("INSIDERDESK_ALLOWED_HOSTS").split(",") if h.strip()
            ),
            bots=bots,
            log_level=text("INSIDERDESK_LOG_LEVEL").upper() or "INFO",
        )

    # -- safe views ------------------------------------------------------------------------------
    @property
    def sec_contact_declared(self) -> bool:
        """True when SEC_USER_AGENT looks like the 'Name contact@host' declaration SEC asks for."""
        ua = self.sec_user_agent
        return bool(ua) and "@" in ua and " " in ua.strip()

    @property
    def discord_webhook_problem(self) -> str | None:
        """Why ``DISCORD_WEBHOOK_URL`` cannot be used, or None: also when it is not set (briefs then
        print to the console)."""
        url = self.discord_webhook_url.strip()
        return webhook_problem(url) if url else None

    @property
    def polygon_rpc_mode(self) -> str:
        """``off`` (no on-chain confirmation), ``custom`` (the operator's endpoint) or ``default``."""
        if self.polygon_rpc_url.strip().lower() in _OFF:
            return "off"
        return "custom" if self.polygon_rpc_url.strip() else "default"

    def public_view(self) -> dict[str, object]:
        """Configuration safe to show in logs, the CLI and the web UI: secrets are reduced to booleans."""
        return {
            "sec_user_agent_set": self.sec_contact_declared,
            "discord_webhook_set": bool(self.discord_webhook_url),
            "senate_agreement_accepted": self.senate_accept_agreement,
            "form4_min_usd": self.form4_min_usd,
            "form4_poll_seconds": self.form4_poll_seconds,
            "form4_cluster_days": self.form4_cluster_days,
            "house_poll_seconds": self.house_poll_seconds,
            "senate_poll_seconds": self.senate_poll_seconds,
            "congress_min_usd": self.congress_min_usd,
            "congress_cluster_days": self.congress_cluster_days,
            "congress_backfill_days": self.congress_backfill_days,
            "whale_top_n": self.whale_top_n,
            "whale_leaderboard_period": self.whale_leaderboard_period,
            "whale_active_days": self.whale_active_days,
            "whale_min_profit_ratio": self.whale_min_profit_ratio,
            "whale_poll_seconds": self.whale_poll_seconds,
            "whale_window_seconds": self.whale_window_seconds,
            "whale_min_wallets": self.whale_min_wallets,
            "whale_min_trade_usd": self.whale_min_trade_usd,
            "convergence_threshold": self.convergence_threshold,
            "alert_max_age_hours": self.alert_max_age_hours,
            "price_provider": self.price_provider,
            "polygon_rpc": self.polygon_rpc_mode,
            "paper_stake_usd": self.paper_stake_usd,
            "paper_hold_days": self.paper_hold_days,
            "bots": list(self.bots),
        }

    def __repr__(self) -> str:  # never leak the contact address or the webhook into logs
        return f"Settings({self.public_view()!r})"
