"""Keep the desk running in the background: ``insiderdesk service install | uninstall | status``.

macOS: the desk becomes a per-user LaunchAgent. launchd starts it when you log in and again whenever
it stops, and it runs ``insiderdesk run --stay-awake``, which holds a sleep assertion (``caffeinate -s``)
so that a Mac on its power adapter does not go to sleep under it. A closed lid, or a Mac on battery,
still sleeps: the desk is suspended with the Mac and carries on when it wakes.

Linux: the desk becomes a systemd user unit, started at once and again whenever it stops. It keeps
running after you log out only while lingering is on for your user (``loginctl enable-linger``),
which ``install`` and ``status`` report.

The service inherits nothing from the shell that installed it. It reads its settings from the same
``.env`` files the desk always reads, as seen from its working folder, the project folder; the
service file holds paths and a command line, never a setting's value. Its output goes to a log
beside the database (``var/desk.log`` by default). ``uninstall`` stops the service and deletes its
file, and keeps the database and the log. Nothing here needs administrator rights, and it refuses
to run as root: the service belongs to your own user.
"""

from __future__ import annotations

import errno
import http.client
import logging
import os
import plistlib
import re
import shlex
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR

from . import config
from .config import ENV_VARS, Settings

LABEL = "local.insiderdesk"  # the LaunchAgent's label, and its file name
UNIT_NAME = "insiderdesk.service"
LOG_NAME = "desk.log"
CAFFEINATE = "/usr/bin/caffeinate"
MARKER = "Written by `insiderdesk service install`"
# A setting that says where the other settings are: the service is given the installing shell's value.
PASSTHROUGH = ("INSIDERDESK_HOME",)
# Not a setting: set only for the desk the service starts, so that it knows it is the service's.
SERVICE_MARK = "INSIDERDESK_SERVICE"
DATA_FOLDER = "insiderdesk-data"  # in the home folder: where the advice moves a database that cannot stay
RESTART_SECONDS = 60  # the least time between two starts of a desk that keeps failing
STOP_SECONDS = 25  # how long a stopping desk gets before it is killed (its terminal needs at most 10)
START_WAIT_SECONDS = 45  # how long install waits for the new desk to answer
# Folders macOS keeps a background program out of until the user allows it (privacy, "TCC").
PROTECTED = ("Desktop", "Documents", "Downloads", "Library/Mobile Documents", "Library/CloudStorage")
# What a path in a service file may not hold. launchd's XML takes any other character. A systemd
# unit expands % and $ and reads quotes and backslashes, and refuses a program path with a quote or
# a backslash in it ("Executable name contains special characters"): refusing them all here beats
# escaping them wrongly. A space is fine: ExecStart quotes every word.
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_UNIT_UNSAFE = re.compile(r"[\x00-\x1f\x7f\"'\\%$]")

Say = Callable[[str], None]
Runner = Callable[[list[str]], subprocess.CompletedProcess]

log = logging.getLogger("insiderdesk.service")

# Indirections the tests replace, so that a wait costs no real time, and so that the suite can play an
# ordinary user even where it runs as root (who may write anything).
_sleep = time.sleep
_monotonic = time.monotonic
_euid = os.geteuid if hasattr(os, "geteuid") else (lambda: -1)
_access = os.access


def _systemd_booted() -> bool:
    """Whether systemd started this system, as sd_booted() tells: without it (WSL without systemd, most
    containers), no user service manager runs here, so no unit can be installed or run."""
    return os.path.isdir("/run/systemd/system")


def run_command(cmd: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
    """Run a service manager's command and keep what it printed. A missing program or one that hangs
    is an answer too (127 and 124, as a shell would say), never an exception."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"{cmd[0]} did not finish within {timeout:.0f} s")
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 126, "", str(exc))


# --- keeping a Mac awake ------------------------------------------------------------------------------


def stay_awake() -> subprocess.Popen | None:
    """On macOS, hold a PreventSystemSleep assertion for as long as this process lives.

    ``caffeinate -s -w <pid>`` keeps a Mac that is on its power adapter from sleeping, and ends by
    itself when the process it watches ends, however that ends. Elsewhere this does nothing."""
    if sys.platform != "darwin":
        log.info("--stay-awake only does something on macOS")
        return None
    try:
        proc = subprocess.Popen(
            [CAFFEINATE, "-s", "-w", str(os.getpid())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        log.warning("cannot keep the Mac awake (%s): it may sleep, and the desk sleeps with it", exc)
        return None
    log.info(
        "keeping the Mac awake while it is on its power adapter (caffeinate -s); on battery or with "
        "the lid closed it still sleeps, and the desk carries on when it wakes"
    )
    return proc


def let_sleep(proc: subprocess.Popen | None) -> None:
    """Release the assertion :func:`stay_awake` took (it would end with this process anyway)."""
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass


# --- what the service runs ----------------------------------------------------------------------------


def desk_command() -> list[str]:
    """The command that starts this installation of the desk. ``sys.executable`` is made absolute
    but not resolved: a virtual environment's python is a symbolic link out of the environment, and
    only the link runs with the environment's packages."""
    python = Path(os.path.abspath(sys.executable))
    script = python.parent / "insiderdesk"
    if script.is_file() and os.access(script, os.X_OK):
        return [str(script)]
    return [str(python), "-m", "insiderdesk.cli"]


def _reachable(host: str) -> str:
    """Where this machine reaches a terminal that listens on ``host``."""
    if host in ("", "0.0.0.0"):
        return "127.0.0.1"
    if host == "::":
        return "[::1]"
    return f"[{host}]" if ":" in host else host


@dataclass
class Plan:
    """What ``install`` sets up, worked out before anything changes."""

    workdir: Path
    command: list[str]
    environment: dict[str, str]
    settings: Settings  # as the service will see them
    file_values: dict[str, str]  # what the .env files it reads say (never printed)
    db_path: Path
    log_path: Path
    db_given: bool

    @property
    def terminal_url(self) -> str:
        return f"http://{_reachable(self.settings.host)}:{self.settings.port}/"

    @property
    def health_url(self) -> str:
        return f"{self.terminal_url}healthz"


def make_plan(*, db: str | None, mac: bool) -> Plan:
    """The service's command, folders and settings. The settings are read the way the service will
    read them: from the .env files as seen from its working folder, with nothing from this shell
    except the settings that say where the files are (:data:`PASSTHROUGH`)."""
    workdir = Path(os.path.abspath(config.PROJECT_DIR))
    environment = {"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", SERVICE_MARK: "1"}
    for name in PASSTHROUGH:
        if os.environ.get(name):
            # As this install reads it: relative to where you typed it, not to the service's folder.
            environment[name] = os.path.abspath(os.path.expanduser(os.environ[name]))
    file_values: dict[str, str] = {}
    for path in reversed(config._env_files(cwd=workdir)):
        file_values.update(config._parse_env_file(path))
    file_values = {k: v for k, v in file_values.items() if k in ENV_VARS}
    view = {**file_values, **{k: v for k, v in environment.items() if k in ENV_VARS}}
    settings = Settings.load(view, use_files=False)  # a bad value stops the install here, not later
    command = [*desk_command(), "run"]
    if db:
        db_path = Path(os.path.abspath(Path(db).expanduser()))  # relative to where you typed it
        command += ["--db", str(db_path)]
    else:
        db_path = settings.db_path if settings.db_path.is_absolute() else workdir / settings.db_path
    settings.db_path = db_path
    if mac:
        command.append("--stay-awake")
    return Plan(
        workdir=workdir,
        command=command,
        environment=environment,
        settings=settings,
        file_values=file_values,
        db_path=db_path,
        log_path=db_path.parent / LOG_NAME,
        db_given=bool(db),
    )


# --- the service managers -----------------------------------------------------------------------------


@dataclass
class State:
    loaded: bool = False
    running: bool = False
    pid: int | None = None
    summary: str = "not loaded"
    problem: str = ""  # why the service manager could not be asked
    pending: bool = False  # not running now, but its service manager starts it again by itself
    absent: bool = False  # no such service manager on this system: nothing is installed or runs


class Launchd:
    """A per-user LaunchAgent in ``~/Library/LaunchAgents``, run in the logged-in user's GUI domain."""

    name = "launchd"
    title = "launchd (macOS)"

    def __init__(self, run: Runner = run_command, *, uid: int | None = None, home: Path | None = None):
        self.run = run
        self.uid = os.getuid() if uid is None else uid
        self.home = Path.home() if home is None else home

    @property
    def path(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"

    @property
    def target(self) -> str:
        return f"gui/{self.uid}/{LABEL}"

    def unsafe(self, plan: Plan) -> list[str]:
        paths = [plan.workdir, plan.log_path, *plan.command, *plan.environment.values()]
        return [str(p) for p in paths if _CONTROL.search(str(p))]

    def render(self, plan: Plan) -> bytes:
        job = {
            "Label": LABEL,
            "ProgramArguments": plan.command,
            "WorkingDirectory": str(plan.workdir),
            "EnvironmentVariables": plan.environment,
            "RunAtLoad": True,
            # Start it again whenever it ends, however it ends: launchd's manual leaves open whether a
            # process killed by a signal counts as a failed exit. `uninstall` (bootout) stops it for good.
            "KeepAlive": True,
            "ThrottleInterval": RESTART_SECONDS,
            "ExitTimeOut": STOP_SECONDS,
            "Umask": 0o077,
            "StandardOutPath": str(plan.log_path),
            "StandardErrorPath": str(plan.log_path),
        }
        return plistlib.dumps(job, sort_keys=False)

    def installed_log(self) -> Path | None:
        try:
            job = plistlib.loads(self.path.read_bytes())
        except Exception:  # missing, unreadable or not a property list
            return None
        value = job.get("StandardOutPath") if isinstance(job, dict) else None
        return Path(value) if isinstance(value, str) else None

    def state(self) -> State:
        answer = self.run(["launchctl", "print", self.target])
        if answer.returncode != 0:
            return State()
        fields: dict[str, str] = {}
        for line in answer.stdout.splitlines():
            match = re.match(r"^\t([a-z][a-z ]*?) = (.*)$", line)  # the job's own fields, one tab in
            if match and match.group(1) not in fields:
                fields[match.group(1)] = match.group(2).strip()
        # Apple: this output "is NOT API in any sense at all". What it says is shown; whether the desk
        # really runs is told by its lock file and its terminal (see install), not by this.
        pid = int(fields["pid"]) if fields.get("pid", "").isdigit() else None
        running = pid is not None and fields.get("state", "running") == "running"
        if running:
            summary = f"running, process {pid}"
        elif "state" not in fields:
            summary = "loaded (launchctl did not say whether it runs)"
        else:
            summary = f"loaded, {fields['state']}"
            last = fields.get("last exit code", "")
            if last and last != "(never exited)":
                summary += f" (last exit: {last})"
        return State(loaded=True, running=running, pid=pid, summary=summary, pending=not running)

    def reload(self) -> tuple[bool, str]:
        return True, ""

    def stop(self) -> None:
        self.run(["launchctl", "bootout", self.target])  # when it is not loaded this just fails
        deadline = _monotonic() + STOP_SECONDS + 5
        while self.state().loaded and _monotonic() < deadline:  # bootout can return before it is gone
            _sleep(0.5)

    def start(self) -> tuple[bool, str]:
        # A job switched off with `launchctl disable` would stay off: switch it on first.
        self.run(["launchctl", "enable", self.target])
        command = ["launchctl", "bootstrap", f"gui/{self.uid}", str(self.path)]
        answer = self.run(command)
        if answer.returncode != 0:  # once more, for a job that was still on its way out
            _sleep(2)
            answer = self.run(command)
        if answer.returncode == 0:
            return True, ""
        # launchctl may add "Try re-running the command as root for richer errors". That is about its
        # own command line, and this one refuses root: as root it would set the desk up for root.
        kept = [line for line in (answer.stderr or answer.stdout).splitlines() if "as root" not in line]
        said = _one_line(" ".join(kept)).rstrip(".") or f"exit status {answer.returncode}"
        if answer.returncode == 125 or "Domain does not support" in said or _over_ssh():
            hint = (
                "launchd only takes a LaunchAgent from someone logged in at the Mac itself: run this in "
                "Terminal on the Mac, not over ssh."
            )
        else:
            hint = (
                f"Run `{config.program()} service install` once more, as yourself (not with sudo); if it "
                f"says the same, run `launchctl bootout {self.target}` and then install again. If you "
                "switched the desk off under System Settings > General > Login Items & Extensions (Login "
                "Items on macOS 14 and earlier), switch it on there first."
            )
        return False, f"{said}. {hint}"

    def remove(self) -> None:
        self.stop()
        self.path.unlink(missing_ok=True)

    def start_commands(self) -> list[list[str]]:
        return [
            ["launchctl", "bootout", self.target],
            ["launchctl", "enable", self.target],
            ["launchctl", "bootstrap", f"gui/{self.uid}", str(self.path)],
        ]

    def remove_commands(self) -> list[list[str]]:
        return [["launchctl", "bootout", self.target], ["rm", str(self.path)]]

    def after_start(self) -> list[str]:
        return [
            "It starts again when you log in and whenever it stops, and it keeps this Mac awake while "
            "the Mac is on its power adapter. A closed lid, or a Mac on battery, still sleeps: the "
            "desk pauses with it and carries on when it wakes. After the Mac restarts, it begins once "
            "you have logged in.",
            'macOS may show a "Background Items Added" notice: that is this service. System Settings > '
            "General > Login Items & Extensions (Login Items on macOS 14 and earlier) lists it, perhaps "
            'as "insiderdesk" or under Python\'s name, with a switch that keeps it from starting.',
        ]

    def extra_status(self) -> list[tuple[str, str]]:
        return []


class Systemd:
    """A systemd user unit, run by your user's service manager, in the folder that manager reads unit
    files from (normally ``~/.config/systemd/user``)."""

    name = "systemd"
    title = "systemd (Linux)"

    def __init__(self, run: Runner = run_command, *, home: Path | None = None, user: str | None = None):
        self.run = run
        self.home = Path.home() if home is None else home
        self.user = user or os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        self._folder: tuple[Path, str] | None = None
        self._searched: list[Path] = []
        self._copies: list[Path] = []

    @property
    def path(self) -> Path:
        return self.folder / UNIT_NAME

    @property
    def copies(self) -> list[Path]:
        """The desk's unit files in the other folders looked in, when the manager could not say which it
        reads: either may be the one it starts, so uninstall removes them all."""
        self._unit_folder()
        return self._copies

    @property
    def folder(self) -> Path:
        return self._unit_folder()[0]

    @property
    def folder_from(self) -> str:
        """Where :attr:`folder` was learnt: "manager", "shell" (this shell's XDG_CONFIG_HOME) or "default"."""
        return self._unit_folder()[1]

    @property
    def searched(self) -> list[Path]:
        """The folders the unit file was looked for in: more than one when the manager could not say."""
        self._unit_folder()
        return self._searched

    def _shell_config(self) -> Path | None:
        """This shell's XDG_CONFIG_HOME, when it is yours: inside your home folder, or a folder you own.
        Over su (without "-"), a shell keeps the other user's, a folder of theirs."""
        base = os.environ.get("XDG_CONFIG_HOME", "")
        if not base or not Path(base).is_absolute():  # the XDG rules ignore a relative one
            return None
        if _under(Path(os.path.realpath(base)), Path(os.path.realpath(self.home))):
            return Path(base)
        info = _stat(Path(base))
        return Path(base) if info is not None and info.st_uid == _euid() else None

    def _unit_folder(self) -> tuple[Path, str]:
        """The folder your user's service manager reads the unit files you write from. The manager says:
        its search path (UnitPath) begins with that folder's ".control" twin. Only when it cannot be asked
        is this shell's XDG_CONFIG_HOME used, which the manager may not share (a shell's own settings
        never reach it), then ~/.config: the one that holds the unit file, which shows where an install
        that could ask put it. A folder closed to you comes after one seen to hold it: your service
        manager runs as you, and cannot read a unit in there either."""
        if self._folder is None:
            answer = self._systemctl("show", "--property=UnitPath", "--value")
            words = answer.stdout.split() if answer.returncode == 0 else []
            first = words[0] if words else ""
            if os.path.isabs(first) and first.endswith("/systemd/user.control"):
                self._folder = (Path(first[: -len(".control")]), "manager")
                self._searched = [self._folder[0]]
            else:
                default = self.home / ".config" / "systemd" / "user"
                guesses = [(default, "default")]
                shell = self._shell_config()
                # Another name for ~/.config (a link to it, or a path through "..") is the same folder.
                if shell is not None and os.path.realpath(shell / "systemd" / "user") != os.path.realpath(
                    default
                ):
                    guesses.insert(0, (shell / "systemd" / "user", "shell"))
                seen = [(guess, _presence(guess[0] / UNIT_NAME)) for guess in guesses]
                certain = [guess for guess, there in seen if there is True]
                unsure = [guess for guess, there in seen if there is None]
                self._folder = (certain or unsure or guesses)[0]
                self._searched = [folder for folder, _ in guesses]
                self._copies = [folder / UNIT_NAME for folder, _ in certain[1:] if _ours(folder / UNIT_NAME)]
        return self._folder

    def unsafe(self, plan: Plan) -> list[str]:
        paths = [plan.workdir, plan.log_path, *plan.command, *plan.environment.values()]
        return [str(p) for p in paths if _UNIT_UNSAFE.search(str(p))]

    def render(self, plan: Plan) -> bytes:
        # Every word quoted: a space or an apostrophe in a path would otherwise split it or open a
        # quote. unsafe() has refused what quoting does not cover (", \, % and $).
        exec_start = " ".join(f'"{arg}"' for arg in plan.command)
        lines = [
            f"# {MARKER}: `insiderdesk service uninstall` stops and removes it.",
            "# The desk reads its settings from its .env files, never from this file.",
            "[Unit]",
            "Description=insiderdesk: watches official insider, Congress and whale feeds "
            "(read-only, never trades)",
            "",
            "[Service]",
            "Type=simple",
            f"WorkingDirectory={plan.workdir}",
            f"ExecStart={exec_start}",
            *(f'Environment="{name}={value}"' for name, value in plan.environment.items()),
            "Restart=always",
            f"RestartSec={RESTART_SECONDS}",
            f"TimeoutStopSec={STOP_SECONDS}",
            "UMask=0077",
            "NoNewPrivileges=true",
            f"StandardOutput=append:{plan.log_path}",
            "StandardError=inherit",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
        return "\n".join(lines).encode()

    def installed_log(self) -> Path | None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        match = re.search(r"^StandardOutput=append:(.+)$", text, re.MULTILINE)
        return Path(match.group(1).strip()) if match else None

    def _systemctl(self, *args: str) -> subprocess.CompletedProcess:
        return self.run(["systemctl", "--user", *args])

    def state(self) -> State:
        answer = self._systemctl(
            "show", UNIT_NAME, "--property=LoadState,ActiveState,SubState,MainPID,NRestarts,ExecMainStatus"
        )
        if answer.returncode != 0:
            booted = _systemd_booted()
            if answer.returncode == 127 and booted:  # systemd runs: this shell's PATH lacks its command
                return State(problem=_NO_SYSTEMCTL)
            if answer.returncode == 127 or not booted:
                if not self._seen_installed():  # nothing to ask, and nothing of the desk's: nothing runs
                    return State(problem=_no_systemd(answer.returncode), absent=True)
                # Its unit is there: a systemd this shell cannot see (a container's host) may run it.
                return State(
                    problem=f"{_no_systemd(answer.returncode)}, as this shell sees it, though the desk's unit "
                    "file is there, which a systemd this shell cannot reach may run"
                )
            return State(problem=_one_line((answer.stderr or answer.stdout).strip()))
        props = dict(line.partition("=")[::2] for line in answer.stdout.splitlines() if "=" in line)
        pid = int(props.get("MainPID") or 0) or None
        active = props.get("ActiveState", "")
        # A unit whose file was removed while it ran stays with the manager, "not-found", until it stops.
        if props.get("LoadState") != "loaded" and pid is None and active in ("", "inactive", "failed"):
            return State()
        running = active == "active" and pid is not None
        summary = (
            f"running, process {pid}"
            if running
            else f"loaded, {active or '?'} ({props.get('SubState', '?')})"
        )
        if props.get("LoadState") == "not-found":
            summary += ", its unit file removed"
        if props.get("NRestarts", "0") not in ("", "0"):
            summary += f", restarted {props['NRestarts']} times"
        if not running and props.get("ExecMainStatus", "0") not in ("", "0"):
            summary += f" (last exit: {props['ExecMainStatus']})"
        pending = not running and active in (
            "activating",
            "reloading",
        )  # auto-restart: waiting to start again
        return State(loaded=True, running=running, pid=pid, summary=summary, pending=pending)

    def _seen_installed(self) -> bool:
        """Whether a unit file of the desk's, or the link that switched it on, is seen in a folder looked
        in. A folder closed to you shows nothing either way."""
        for path in (self.path, *self.copies):
            if _presence(path) is True or os.path.lexists(path.parent / "default.target.wants" / UNIT_NAME):
                return True
        return False

    def reload(self) -> tuple[bool, str]:
        answer = self._systemctl("daemon-reload")
        if answer.returncode == 0:
            return True, ""
        if answer.returncode == 127 and _systemd_booted():
            return (
                False,
                f"{_NO_SYSTEMCTL}. Add the folder that holds it (usually /usr/bin) to PATH, and run this again.",
            )
        if answer.returncode == 127 or not _systemd_booted():
            return False, (
                f"{_no_systemd(answer.returncode)}. Run the desk with Docker (deploy/docker-compose.yml "
                "restarts it) instead."
            )
        said = _one_line((answer.stderr or answer.stdout).strip()) or f"exit status {answer.returncode}"
        return False, (
            f"systemctl --user could not reach your user's service manager ({said}). Log in as this "
            "user directly (for example with ssh), not through su or sudo, and run this again."
        )

    def stop(self) -> None:
        self._systemctl("stop", UNIT_NAME)

    def start(self) -> tuple[bool, str]:
        for args in (("enable", UNIT_NAME), ("start", UNIT_NAME)):
            answer = self._systemctl(*args)
            if answer.returncode != 0:
                said = _one_line((answer.stderr or answer.stdout).strip()) or f"exit {answer.returncode}"
                return False, f"systemctl --user {' '.join(args)}: {said}"
        return True, ""

    def remove(self) -> None:
        self._systemctl("stop", UNIT_NAME)  # stops it even where switching it off fails
        self._systemctl("disable", "--now", UNIT_NAME)
        try:
            for path in (self.path, *self.copies):
                path.unlink(missing_ok=True)
                # A disable that could not reach the manager leaves the link that switched it on, now to
                # nothing.
                wants = path.parent / "default.target.wants" / UNIT_NAME
                try:
                    if os.path.islink(wants) and not os.path.exists(wants):
                        wants.unlink()
                except OSError:
                    pass  # it leads nowhere: the manager passes it over
        finally:  # stopped and switched off either way
            self._systemctl("daemon-reload")
            self._systemctl("reset-failed", UNIT_NAME)

    def start_commands(self) -> list[list[str]]:
        return [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "stop", UNIT_NAME],
            ["systemctl", "--user", "enable", UNIT_NAME],
            ["systemctl", "--user", "start", UNIT_NAME],
        ]

    def remove_commands(self) -> list[list[str]]:
        return [
            ["systemctl", "--user", "stop", UNIT_NAME],
            ["systemctl", "--user", "disable", "--now", UNIT_NAME],
            *(["rm", str(path)] for path in (self.path, *self.copies)),
            ["systemctl", "--user", "daemon-reload"],
        ]

    def linger(self) -> str:
        """'yes', 'no', or '' when loginctl cannot say."""
        if not self.user:
            return ""
        answer = self.run(["loginctl", "show-user", self.user, "--property=Linger", "--value"])
        return answer.stdout.strip() if answer.returncode == 0 else ""

    def after_start(self) -> list[str]:
        notes = ["It starts again whenever it stops, and when your user's service manager starts."]
        linger = self.linger()
        if linger == "yes":
            notes.append("Lingering is on for your user, so it also runs while you are logged out.")
        else:
            notes.append(
                "It stops when you log out unless lingering is on for your user. Turn it on once with "
                "`loginctl enable-linger` (add sudo in front if that asks for it); the desk then starts "
                "at boot and keeps running after you log out."
            )
        return notes

    def extra_status(self) -> list[tuple[str, str]]:
        linger = self.linger()
        if linger == "yes":
            return [("logged out", "keeps running (lingering is on)")]
        if linger == "no":
            return [("logged out", "stops (lingering is off: `loginctl enable-linger` turns it on)")]
        return []


def backend_for(platform: str | None = None, run: Runner = run_command) -> Launchd | Systemd | None:
    platform = sys.platform if platform is None else platform
    if platform == "darwin":
        return Launchd(run)
    if platform.startswith("linux"):
        return Systemd(run)
    return None


# --- small helpers ------------------------------------------------------------------------------------


def _one_line(text: str) -> str:
    return " ".join(text.split())


_NO_SYSTEMCTL = "systemctl was not found in this shell's PATH, though systemd runs here"


def _no_systemd(code: int) -> str:
    """Why no systemd unit can be installed or run here, in words."""
    if code == 127:
        return "systemctl was not found: this system does not run systemd"
    return "systemd did not start this system, so no service manager of yours runs here"


def _ours(path: Path) -> bool:
    """Whether the unit file at ``path`` is one ``insiderdesk service install`` wrote."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return MARKER in handle.readline()
    except OSError:
        return False


def _over_ssh() -> bool:
    """Whether this command was typed over ssh, where launchd does not take a LaunchAgent."""
    return bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))


def _answers(url: str, timeout: float = 2.0) -> bool:
    """Whether the terminal answers ``/healthz``. Straight to it: no proxy is asked about localhost."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return response.status == 200
    except (OSError, ValueError, http.client.HTTPException):
        return False


def _lock_file(db_path: Path) -> Path:
    return Path(f"{os.path.realpath(db_path)}.lock")  # where engine.DeskLock keeps it


def lock_holder(db_path: Path) -> int | None:
    """The process holding the desk's lock on ``db_path`` (-1 if it cannot be told), or None while
    no desk holds it. Takes the lock for a moment, so it is only asked while no service desk starts."""
    from .engine import DeskBusy, DeskLock

    lock = DeskLock(db_path)
    try:
        lock.acquire()
    except DeskBusy as exc:
        return exc.pid if exc.pid else -1
    finally:
        lock.release()
    return None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)  # signal 0: nothing is sent, only asked
    except ProcessLookupError:
        return False
    except PermissionError:  # it exists, as someone else
        return True
    except OSError:
        return False
    return True


def lock_pid(db_path: Path) -> int | None:
    """The process id a holder of the lock wrote into the lock file, without touching the lock."""
    try:
        text = _lock_file(db_path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return int(text) if text.isdigit() else None


def lock_probe(db_path: Path) -> int | None:
    """As :func:`lock_holder`, but it makes nothing and writes nothing: it tests the lock on the
    lock file, if there is one, and lets go at once. A process id left in the file by a desk that was
    killed is no holder: only a held lock counts."""
    try:
        import fcntl
    except ImportError:  # no flock here, so no desk locks either
        return None
    try:
        fd = os.open(_lock_file(db_path), os.O_RDONLY)
    except OSError:  # no lock file: no desk has held this database
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return lock_pid(db_path) or -1
    except OSError:  # a file system without flock: no desk can hold it either
        return None
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def tail(path: Path, lines: int = 8) -> list[str]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 16384))
            data = handle.read()
    except OSError:
        return []
    return [line for line in data.decode("utf-8", errors="replace").splitlines() if line.strip()][-lines:]


def _write(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Replace ``path`` in one step, so that the service manager never reads half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temporary, mode)  # whatever the umask
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _user_name(uid: int) -> str:
    try:
        import pwd

        return pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        return f"user {uid}"


@dataclass(frozen=True)
class Blocked:
    """A folder or file the desk or its service needs that you cannot use."""

    path: Path  # symbolic links followed: what a command given to fix it would change
    owner: int
    whole: bool = False  # a folder of the desk's own that you cannot even look into
    service: bool = False  # where the service file goes (its folder, or the folder it would be made in)
    records: bool = False  # the database, or its -wal or -shm file
    not_folder: bool = False  # a file, where a folder is needed


def _stat(path: Path) -> os.stat_result | None:
    try:
        return os.stat(path)
    except OSError:  # not there, or inside a folder that cannot be looked into
        return None


def _new_folder(home: Path, name: str = DATA_FOLDER, taken: tuple[Path, ...] = ()) -> Path:
    """A folder name that nothing in ``home`` has yet (``name``, or ``name-2`` and on), and that is not
    one of ``taken``: for records moved out of a folder they cannot stay in, or a project moved out of a
    guarded folder. The commands made with it for records create it with mkdir, which stops them if
    something has taken the name since: they never put a database beside, or over, another one."""
    for number in range(1, 100):
        candidate = Path(name if number == 1 else f"{name}-{number}")
        if candidate not in taken and not os.path.lexists(home / candidate):
            return candidate
    return Path(name)


# The copy of a database in a folder closed to you, run by root, who can see what you cannot. A database
# reached through a link has its -wal and -shm beside the file the link leads to (SQLite follows the link):
# the links are followed one by one (old macOS has no readlink -f), at most 40 of them as the system does,
# and the copies come from there, each under the name the desk knows (desk.db, desk.db-wal, ...). Only the
# database and the files SQLite keeps beside it are copied: anything else whose name starts the same way
# (desk.db.lock, a folder desk.db-old) is left where it is. No database there: it says so, and fails. It
# goes inside single quotes, so it holds none.
_COPY = (
    'f=$1; n=0; while [ -h "$f" ] && [ "$n" -lt 40 ]; do l=$(readlink -- "$f") || exit; '
    "case $l in /*) f=$l ;; *) f=${f%/*}/$l ;; esac; n=$((n + 1)); done; "
    '[ -f "$f" ] || { echo "no database at $f" >&2; exit 1; }; '
    'for s in "" -wal -shm -journal; do [ ! -e "$f$s" ] || cp -- "$f$s" "$2$s" || exit; done'
)


def _shown(path: Path, home: Path) -> str:
    """``path`` as the advice names it: from the home folder (``~/...``) when it lies inside it."""
    for folder in dict.fromkeys((home, Path(os.path.realpath(home)))):
        if _under(path, folder) and path != folder:
            return f"~/{path.relative_to(folder).as_posix()}"
    return str(path)


def _db_env_file(plan: Plan) -> Path:
    """The .env file to set INSIDERDESK_DB in for the service: the one it reads that value from (a line
    in another one would change nothing), else the project's."""
    source = config.env_file_with("INSIDERDESK_DB", plan.workdir)
    return Path(os.path.abspath(source)) if source is not None else plan.workdir / ".env"


def _fresh(folder: Path) -> str:
    """The shell steps that make ``~/<folder>`` new: an empty one left by an earlier try of the same
    command goes first (rmdir takes only an empty folder), so the command can be run again after a
    step of it failed; a folder with something in it stops it."""
    return f"rmdir ~/{folder} 2>/dev/null; mkdir ~/{folder}"


def _presence(path: Path) -> bool | None:
    """Whether ``path`` is there (a link that leads nowhere is), or None when that cannot be told,
    inside a folder closed to you."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:  # a loop of links on the way leads nowhere; a refusal tells nothing
        return False if exc.errno == errno.ELOOP else None
    return True


def _present(path: Path) -> bool:
    """Whether ``path`` is there; true when that cannot be told."""
    return _presence(path) is not False


def _under(path: Path, folder: Path) -> bool:
    """Whether ``path`` is ``folder`` or inside it (as written: no link is followed)."""
    return path == folder or folder in path.parents


def _made_in(path: Path) -> Path:
    """The folder ``path`` would be made in: the nearest of its folders that exists."""
    folder = path.parent
    while _stat(folder) is None and folder != folder.parent:
        folder = folder.parent
    return folder


def _blocked(plan: Plan, backend: Launchd | Systemd) -> list[Blocked]:
    """What the desk and its service need but you cannot use, found before anything is made: the
    database's folder and the log's (or the folder each would be made in), the desk's files, and the
    folder the service file goes in. Symbolic links are followed, as SQLite follows them, and the
    lock and the -wal and -shm files sit beside the real database. A run with sudo leaves such
    things behind."""
    real = Path(os.path.realpath(plan.db_path))
    home = Path(os.path.realpath(backend.home))
    # (path, access needed, what it is): "own" a folder of the desk's own, "made" the folder one would
    # be made in, "service" where the service file goes, "records" the database's files, "file" others.
    needs: list[tuple[Path, int, str]] = []
    for folder, service in ((real.parent, False), (plan.log_path.parent, False), (backend.path.parent, True)):
        if _stat(folder) is not None:
            kind = "service" if service else "own"
            needs.append((folder, os.W_OK | os.X_OK | (0 if service else os.R_OK), kind))
        else:
            needs.append((_made_in(folder), os.W_OK | os.X_OK, "service" if service else "made"))
    for path in (real, Path(f"{real}-wal"), Path(f"{real}-shm")):
        needs.append((path, os.R_OK | os.W_OK, "records"))
    for path in (plan.log_path, _lock_file(plan.db_path)):
        needs.append((path, os.R_OK | os.W_OK, "file"))
    return _found(needs, home)


def _found(needs: list[tuple[Path, int, str]], home: Path) -> list[Blocked]:
    """Which of ``needs`` (path, access needed, what it is) you cannot use, each once."""
    found: dict[Path, Blocked] = {}
    for path, need, kind in needs:
        info = _stat(path)
        if info is None:  # not there yet (the desk makes it), or inside a folder already listed
            continue
        key = Path(os.path.realpath(path))
        if kind in ("own", "made", "service") and not S_ISDIR(info.st_mode):
            item = Blocked(key, info.st_uid, service=kind == "service", not_folder=True)
        elif _access(path, need):
            continue
        else:
            whole = kind == "own" and key != home and not _access(path, os.R_OK | os.X_OK)
            item = Blocked(key, info.st_uid, whole, service=kind == "service", records=kind == "records")
        earlier = found.get(key)
        if earlier is not None:  # needed twice, as the database's folder and the log's for instance
            item = Blocked(
                key,
                item.owner,
                earlier.whole or item.whole,
                service=earlier.service or item.service,
                records=earlier.records or item.records,
                not_folder=earlier.not_folder or item.not_folder,
            )
        found[key] = item
    return list(found.values())


_CHOWN = 'sudo chown "$(id -un)"'
_CHOWN_ALL = 'sudo chown -R "$(id -un)"'
_ANY_FILE = "choose any file in a folder of your own."
_ELSEWHERE = "Point --db or INSIDERDESK_DB at a file in a folder of your own."


def _whose(blocked: list[Blocked], home: Path) -> tuple[list[Blocked], ...]:
    """``blocked`` sorted by what gives each back: (a file in the way, someone else's to take back with
    chown, yours to open with chmod, someone else's to leave alone). chown is only for what lies in your
    home folder or in a folder of your own, and for what lies inside a folder it gives back."""
    me = _euid()

    def yours_around(item: Blocked) -> bool:
        if _under(item.path, home):
            return True
        around = _stat(item.path.parent)
        return around is not None and around.st_uid == me

    in_the_way = [item for item in blocked if item.not_folder]
    closed = [item for item in blocked if not item.not_folder]
    theirs = [item for item in closed if item.owner != me and yours_around(item)]
    theirs += [
        item
        for item in closed
        if item.owner != me
        and item not in theirs
        and any(given.path in item.path.parents for given in theirs)
    ]
    mine = [item for item in closed if item.owner == me]
    elsewhere = [item for item in closed if item.owner != me and item not in theirs]
    return in_the_way, theirs, mine, elsewhere


def _copy_records(real: Path, home: Path) -> tuple[Path, str, str]:
    """For a database at ``real`` (links followed) that you cannot use where it is: a new folder in your
    home folder for its records, the copy there (as ``~/folder/file``), and the command that copies
    them, run by root, who can see what you cannot, and makes the copies yours."""
    folder = _new_folder(home)
    copy = f"~/{folder}/{shlex.quote(real.name)}"
    command = (
        f"{_fresh(folder)} && sudo sh -c '{_COPY}' sh {shlex.quote(str(real))} {copy} && {_CHOWN} {copy}*"
    )
    return folder, copy, command


def _database_needs(real: Path) -> list[tuple[Path, int, str]]:
    """What a database at ``real`` (links followed) needs, as :func:`_blocked` sees it: its folder, or
    the folder it would be made in, and its files (SQLite makes the -wal and -shm files beside it)."""
    folder = real.parent
    if _stat(folder) is not None:
        needs = [(folder, os.W_OK | os.X_OK | os.R_OK, "own")]
    else:
        needs = [(_made_in(folder), os.W_OK | os.X_OK, "made")]
    return needs + [
        (path, os.R_OK | os.W_OK, "records") for path in (real, Path(f"{real}-wal"), Path(f"{real}-shm"))
    ]


def _read_only_disk(path: Path) -> bool:
    """Whether ``path``, or the folder it would be made in, is on a disk mounted read-only."""
    try:
        return bool(os.statvfs(path if _stat(path) is not None else _made_in(path)).f_flag & os.ST_RDONLY)
    except (OSError, AttributeError):  # cannot be told, or no statvfs here
        return False


def unusable_database(db_path: Path) -> str | None:
    """Why the database at ``db_path`` cannot be opened and what gives it back, in one sentence for the
    command line, when a folder or file it needs belongs to someone else or is closed to you (a run with
    sudo leaves such things behind), or it is on a read-only disk; None when it is none of those. An
    install's rules hold: chown only inside your home folder or a folder of your own, and records
    anywhere else are copied into a folder of your own, never left behind for a new empty database."""
    me = _euid()
    if me < 0:  # no owners to tell apart here (Windows)
        return None
    real = Path(os.path.realpath(db_path))
    start = f"cannot open the database {db_path}:"
    if _read_only_disk(real):
        if not os.path.isfile(real):  # no records there to keep
            return f"{start} its folder is on a disk that is read-only here. {_ELSEWHERE}"
        return (
            f"{start} it is on a disk that is read-only here. Copy it, with the -wal and -shm files beside it, "
            "into a folder of your own, and point --db or INSIDERDESK_DB at the copy."
        )
    home = Path(os.path.realpath(Path.home()))
    blocked = _found(_database_needs(real), home)
    if not blocked:
        return None

    def listed(words: list[str]) -> str:
        return (
            words[0]
            if len(words) == 1
            else ", ".join(words[:-1]) + ("," if len(words) > 2 else "") + " and " + words[-1]
        )

    # The same reason said once for all it holds for: "X and Y belong to root".
    groups: dict[tuple[str, int], list[Blocked]] = {}
    for item in blocked:
        kind = "file" if item.not_folder else "closed" if item.owner == me else "theirs"
        groups.setdefault((kind, item.owner), []).append(item)
    reasons: list[str] = []
    for (kind, owner), items in groups.items():
        alone = len(items) == 1
        given = alone and items[0].path == Path(os.path.abspath(db_path))  # the database, no link on the way
        names = "it" if given else listed([str(item.path) for item in items])
        if kind == "file":
            reasons.append(f"{names} {'is a file' if alone else 'are files'}, where a folder is needed")
        elif kind == "closed":
            reasons.append(f"{names} {'is' if alone else 'are'} yours, but closed to you")
        else:
            reasons.append(f"{names} {'belongs' if alone else 'belong'} to {_user_name(owner)}")

    def them(items: list[Blocked]) -> str:
        return "it" if len(items) == 1 else "them"

    def commands(items: list[Blocked], whole: str, single: str) -> str:
        parts = [(whole, [str(item.path) for item in items if item.whole])]
        parts.append((single, [str(item.path) for item in items if not item.whole]))
        return " && ".join(f"{command} {shlex.join(paths)}" for command, paths in parts if paths)

    said = reasons[0] if len(reasons) == 1 else ", ".join(reasons[:-1]) + ", and " + reasons[-1]
    in_the_way, theirs, mine, elsewhere = _whose(blocked, home)
    sentences: list[str] = []
    if in_the_way:  # nothing to give back: a database cannot be made inside a file
        sentences.append("Point --db or INSIDERDESK_DB at a file in a folder instead.")
    gives: list[str] = []
    if theirs:
        gives.append(f"make {them(theirs)} yours again with `{commands(theirs, _CHOWN_ALL, _CHOWN)}`")
    if mine:
        gives.append(
            f"give yourself access to {them(mine)} again with `{commands(mine, 'chmod -R u+rwX', 'chmod u+rwX')}`"
        )
    if gives:
        given = " and ".join(gives)
        if any(item.owner == 0 for item in theirs):
            given = f"A run with sudo most likely made {them(theirs)}: {given}"
        sentences.append(f"{given[0].upper()}{given[1:]}, then try again.")
        if mine and sys.platform == "darwin":  # a locked file stays closed whatever its mode
            sentences.append(
                "Anything Finder shows as locked (File > Get Info > Locked) needs unlocking there as well."
            )
    if elsewhere:
        known = _stat(real) is not None
        # Its folder cannot be looked into: the nearest folder on the way that can be seen is closed.
        if known or not _access(_made_in(real), os.X_OK):
            _, copy, command = _copy_records(real, Path.home())
            sentences.append(
                f"The database {'holds' if known else 'may hold'} the desk's records: to keep them, copy it, with the "
                "-wal and -shm files beside it, into a new folder of your own while no desk runs on it, make the "
                f"copies yours, and point --db or INSIDERDESK_DB at the copy, {copy}: `{command}`."
            )
            if not known:
                sentences.append(
                    f"If that says there is no database there, there are no records to keep: {_ANY_FILE}"
                )
        else:  # nothing there to keep
            sentences.append(_ELSEWHERE)
    return f"{start} {said}. {' '.join(sentences)}"


def _say_blocked(blocked: list[Blocked], plan: Plan, backend: Launchd | Systemd, say: Say) -> None:
    """What stops the install, and the commands that give each thing back. Someone else's folder or
    file is given back with chown only inside your home folder, or inside a folder of your own:
    anywhere else, the desk should use a folder of your own instead, with its records copied there."""
    me = _euid()
    home = Path(os.path.realpath(backend.home))
    say("")
    say("cannot install yet: the desk needs these, and you cannot use them:")
    for item in blocked:
        if item.not_folder:
            whose = "a file, where a folder is needed"
        elif item.owner == me:
            whose = "yours, but closed to you"
        else:
            whose = f"belongs to {_user_name(item.owner)}"
        say(f"  {item.path} ({whose})")
    in_the_way, theirs, mine, elsewhere = _whose(blocked, home)
    if in_the_way:  # no access to give: a folder cannot be made where a file is
        desk = any(not item.service for item in in_the_way)
        say(
            f"Move {'that file' if len(in_the_way) == 1 else 'those files'} out of the way"
            + (", or point --db or INSIDERDESK_DB at a file in another folder." if desk else ".")
        )
    if theirs:
        them = "it" if len(theirs) == 1 else "them"
        why = f" A run with sudo most likely made {them}." if any(item.owner == 0 for item in theirs) else ""
        say(f"Make {them} yours again:{why}")
        whole = [str(item.path) for item in theirs if item.whole]
        single = [str(item.path) for item in theirs if not item.whole]
        if whole:  # everything in it is the desk's too, and cannot even be seen from here
            say(f'  sudo chown -R "$(id -un)" {shlex.join(whole)}')
        if single:
            say(f'  sudo chown "$(id -un)" {shlex.join(single)}')
    if mine:
        say(f"Give yourself access to {'it' if len(mine) == 1 else 'them'} again:")
        whole = [str(item.path) for item in mine if item.whole]
        single = [str(item.path) for item in mine if not item.whole]
        if whole:
            say(f"  chmod -R u+rwX {shlex.join(whole)}")
        if single:
            say(f"  chmod u+rwX {shlex.join(single)}")
        if backend.name == "launchd":  # a locked file stays closed whatever its mode
            say("Anything Finder shows as locked (File > Get Info > Locked) needs unlocking there as well.")
    # Never advise taking over a folder or file outside your home folder: choose another place instead.
    last = "Then install again."
    real = Path(os.path.realpath(plan.db_path))
    known = _stat(real) is not None
    # Its folder cannot be looked into, or a folder above it closed to you hides even that one: the
    # nearest folder on the way that can be seen is closed. One that is not there yet holds nothing.
    unseen = not known and not _access(_made_in(real), os.X_OK)
    if any(not item.service for item in elsewhere) and (known or unseen):
        # A new place alone would start the desk again from an empty database: copy the records there.
        folder, copy, command = _copy_records(real, backend.home)
        say(
            f"The database there {'holds' if known else 'may hold'} the desk's records. To keep them, copy it, "
            "with the -wal and -shm files beside it, into a new folder of your own while no desk runs on it, "
            "and make the copies yours:"
        )
        say(f"  {command}")
        if not known:
            say(f"If that says there is no database there, there are no records to keep: {_ANY_FILE}")
        if plan.db_given:
            last = f"Then install again with --db pointing at the copy: `{config.program()} service install --db {copy}`."
        else:
            line = config.env_line("INSIDERDESK_DB", f"~/{folder}/{real.name}")
            last = f"Then set {line} in {_shown(_db_env_file(plan), backend.home)}, and install again."
    elif any(not item.service for item in elsewhere):
        say("Point --db or INSIDERDESK_DB at a file in a folder of your own.")
    if any(item.service for item in elsewhere):
        where = backend.path.parent
        if backend.name == "systemd" and getattr(backend, "folder_from", "") == "shell":
            # Its user's service manager could not be asked, so the folder came from this shell, whose
            # XDG_CONFIG_HOME the manager does not see: it reads ~/.config unless told otherwise at login.
            say(
                f"The service file goes in {where} because this shell sets XDG_CONFIG_HOME "
                f"({os.environ.get('XDG_CONFIG_HOME', '')}). Your user's service manager reads unit files from "
                "~/.config/systemd/user unless it was told otherwise at login: run `unset XDG_CONFIG_HOME`."
            )
        else:
            say(
                f"The service file goes in {where}, which leads to a folder that is not yours: make {where} "
                "a folder of your own."
            )
    say(last)


def _checkout(folder: Path, top: Path) -> Path:
    """The git checkout ``folder`` belongs to (the folder holding ``.git``), looked for below ``top``
    only (the guarded folder): a .git in ``top`` or above it, such as a home folder kept in git, is
    not this project's. Else ``folder``."""
    for candidate in (folder, *folder.parents):
        if top not in candidate.parents:
            break
        if os.path.lexists(candidate / ".git"):  # one that cannot be looked at counts as none
            return candidate
    return folder


def _private_log(path: Path) -> None:
    """Create the log folder (yours only) and the log file (yours only), unless they exist."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))


def _notes(plan: Plan, backend: Launchd | Systemd) -> list[str]:
    notes: list[str] = []
    env_file = plan.workdir / ".env"
    if not plan.settings.sec_contact_declared:
        notes.append(
            f"SEC_USER_AGENT is not set in a .env file the service reads, so FORM 4 WATCH will be "
            f"off. Add your name and e-mail address to {env_file} (see .env.example) and install again."
        )
    shell_only = sorted(
        name
        for name in ENV_VARS
        if name not in PASSTHROUGH
        and not (name == "INSIDERDESK_DB" and plan.db_given)
        and os.environ.get(name, "") != ""
        and plan.file_values.get(name) != os.environ[name]
    )
    if shell_only:
        notes.append(
            f"Set in this shell but not, or not the same, in the .env files the service reads: "
            f"{', '.join(shell_only)}. The service inherits nothing from this shell: put what it "
            f"needs in {env_file}."
        )
    if plan.settings.host not in ("127.0.0.1", "localhost", "::1"):
        notes.append(
            f"The terminal will listen on {plan.settings.host}. It has no login: keep it on 127.0.0.1 "
            "unless your own authenticating proxy is in front of it."
        )
    if backend.name == "launchd":
        notes.extend(_mac_notes(plan, backend, env_file))
    return notes


def _mac_notes(plan: Plan, backend: Launchd | Systemd, env_file: Path) -> list[str]:
    """The folders macOS guards (:data:`PROTECTED`): where the desk, its database or its settings
    folder stands in one, what to move where, and the commands that set the service up again after.
    Symbolic links are followed, as the desk follows them. A database note comes before the desk's own
    note: followed in the order printed, the records are in their new place before the service is set
    up there."""
    notes: list[str] = []
    homes = list(dict.fromkeys((backend.home, Path(os.path.realpath(backend.home)))))

    def guarded(where: Path) -> tuple[str, Path] | None:
        """The guarded folder ``where`` is in: its name, and the home folder it was found in."""
        for home in homes:
            for name in PROTECTED:
                if _under(where, home / name):
                    return name, home
        return None

    guard = (
        "which macOS keeps background programs out of until you allow them: it may ask, or the "
        "service may fail to start"
    )
    command = config.program()
    python = f"python{sys.version_info[0]}.{sys.version_info[1]}"  # the one this desk runs on
    real_db = Path(os.path.realpath(plan.db_path))
    given_db = Path(os.path.realpath(plan.db_path.parent)) / plan.db_path.name  # a link at the end kept
    env_db = plan.file_values.get("INSIDERDESK_DB", "")
    env_db_fixed = (
        not plan.db_given and Path(env_db).expanduser().is_absolute()
    )  # stays when the project moves
    data = _new_folder(backend.home)

    def env_db_line(value: str) -> str:
        return config.env_line("INSIDERDESK_DB", value)

    def typed(path: Path) -> str:
        """``path`` for a command to paste: from the home folder when it lies inside it."""
        for home in homes:
            if _under(path, home) and path != home:
                return f"~/{shlex.quote(path.relative_to(home).as_posix())}"
        return shlex.quote(str(path))

    db_env = _db_env_file(plan)  # the .env the service reads INSIDERDESK_DB from (or will)
    env_now = _shown(db_env, backend.home)
    moved: Path | None = None  # what the desk's own note says to move into the home folder
    goes: Path | None = None  # what surely goes with it: all of a checkout, of loose files the desk's own
    new = Path()  # its place in the home folder
    project = guarded(plan.workdir)
    if project:
        name, home = project
        top = home / name
        if "/" in name and plan.workdir != top:  # cloud drives: each drive's own folder is the top
            top = top / plan.workdir.relative_to(top).parts[0]
        checkout = _checkout(plan.workdir, top)
        if checkout == top:  # the project's files lie loose in the guarded folder itself
            moved, new, goes = top, _new_folder(backend.home, "insiderdesk", (data,)), plan.workdir / "var"
            move = (
                f"move the project's files out of ~/{top.relative_to(home).as_posix()} into a folder of their own"
                + (", its var folder with the database too" if _under(real_db, goes) else "")
            )
        else:
            moved, new, goes = checkout, _new_folder(backend.home, checkout.name, (data,)), checkout
            move = f"move the whole project ({checkout}) into your home folder"

    def moves(path: Path) -> bool:
        """Whether ``path`` moves with the project."""
        return goes is not None and _under(path, goes)

    def same_after_move(path: Path) -> bool:
        """Whether ``path``, as the desk is given it, leads to the same file once the project has moved:
        written from the project folder, it stays inside what moves (no ".." out of it and back in, by a
        name the move may change) and meets no link on the way (a link may lead to the old place)."""
        try:
            parts = path.relative_to(plan.workdir).parts
        except ValueError:
            return False
        here = plan.workdir
        for part in parts:
            here = here.parent if part == ".." else here / part
            if not moves(here) or os.path.islink(here):
                return False
        return True

    # The database holds the desk's records. One that moves with the project needs no note of its own.
    db_note = ""
    db_instead = ""  # the place that note points --db at, for the desk's own note to use as well
    db_moves_out = False  # that note moves the records
    db_shown = str(plan.db_path) if plan.db_path == real_db else f"{plan.db_path}, which leads to {real_db}"
    found = None if moves(real_db) else guarded(real_db)
    # A link in a guarded folder on the way to it: the path as written, the file itself or a folder above
    # it (a ".." is never a link: a path that only passes through and out again leads past no link there).
    link = next(
        (path for path in (plan.db_path, *plan.db_path.parents) if os.path.islink(path) and guarded(path)),
        None,
    )
    through = None if found or moves(real_db) or moves(given_db) or link is None else guarded(link)
    if found or through:
        if through:  # a link in a guarded folder, to a file outside them
            what = f"The database ({db_shown}) is reached through ~/{through[0]}, {guard}."
            plain, db_instead = str(real_db), shlex.quote(str(real_db))
        else:
            target = data / real_db.name
            plain, db_instead = f"~/{target.as_posix()}", f"~/{shlex.quote(target.as_posix())}"
            what = (
                f"The database ({db_shown}) "
                + ("is" if _present(real_db) else "would be made")
                + f" inside ~/{found[0]}, {guard}."
            )
        if through or not _present(real_db):  # nothing to move: another place is enough
            if plan.db_given:
                point = "at the file itself" if through else "at a file outside it"
                how = f"Install again with --db pointing {point}: `{command} service install --db {db_instead}`."
            elif through:
                how = (
                    f"Set {env_db_line(plain)} in {env_now}, the file itself, and install again: "
                    f"`{command} service install`."
                )
            else:
                how = (
                    f"Set INSIDERDESK_DB in {env_now} to a file outside it, such as {env_db_line(plain)}, "
                    f"and install again: `{command} service install`."
                )
            db_note = f"{what} {how}"
        else:  # it holds the records: a new place alone would start again from an empty database
            db_moves_out = True
            # mkdir, not mkdir -p: a folder with something in it stops it all before anything is moved.
            steps = (
                f"{_fresh(data)} && {command} service uninstall && mv {shlex.quote(str(real_db))}* ~/{data}/"
            )
            if plan.db_given:
                how = f"`{steps} && {command} service install --db {db_instead}`."
            else:
                how = f"`{steps}`, then set {env_db_line(plain)} in {env_now} and run `{command} service install`."
            db_note = (
                f"{what} To move it, with the files beside it that start with its name, into a new folder "
                f"~/{data}: {how}"
            )
    if db_note:
        notes.append(db_note)

    settings_home = plan.environment.get("INSIDERDESK_HOME", "")
    real_settings = Path(os.path.realpath(settings_home)) if settings_home else None
    settings_inside = (guarded(real_settings) or guarded(Path(settings_home))) if real_settings else None
    # INSIDERDESK_HOME in what the desk's note moves (as written, or the folder it leads to): once moved,
    # the service and every command are to read the new place, which no one tells them but this note.
    settings_after: Path | None = None
    if settings_home and real_settings is not None:
        written_settings = Path(os.path.abspath(os.path.expanduser(settings_home)))
        for there in (written_settings, real_settings):
            if moves(there) and moved is not None:
                settings_after = new / there.relative_to(moved)
                break

    # A settings file that leads into a guarded folder (a link, or a folder on its way that is one): macOS may
    # keep the service from reading it, which then runs without those settings, and nothing would say so.
    for path in config._env_files(cwd=plan.workdir):
        written = Path(os.path.abspath(path))
        if not os.path.isfile(written):  # none there: a link to nothing is read as none
            continue
        real = Path(os.path.realpath(written))
        inside = guarded(real)
        # No link on its way: it is the project's own (the desk's note moves it) or INSIDERDESK_HOME's.
        if not inside or real == written or (moves(written) and same_after_move(written)):
            continue
        if settings_inside and written.parent == Path(settings_home):  # the INSIDERDESK_HOME note says it
            continue
        # A link itself, in a folder that is not guarded or leaves with the project: a copy of what it leads
        # to, put in its place, is read wherever the link was.
        if os.path.islink(written) and (moves(written) or not guarded(written.parent)):
            spare = written.with_name(f"{written.name}.new")
            own = f"cp {typed(written)} {typed(spare)} && mv {typed(spare)} {typed(written)}"
            # The desk reads its settings when it starts, and this install starts it now: without the move
            # (whose own install comes after), install again once the copy is in place.
            how = (
                f"before you move the project: `{own}`."
                if moves(written)
                else f"and install again: `{own} && {command} service install`."
            )
            notes.append(
                f"The settings file {_shown(written, backend.home)} leads to {_shown(real, backend.home)}, inside "
                f"~/{inside[0]}, {guard}. The service may then run without the settings in it. Make it a file of "
                f"its own {how}"
            )
        else:
            notes.append(
                f"The settings file {_shown(written, backend.home)} is reached through a link into ~/{inside[0]} "
                f"({_shown(real, backend.home)}), {guard}. The service may then run without the settings in it: "
                f"put them in a file outside ~/{inside[0]}."
            )

    if project and moved is not None:
        dest = new / plan.workdir.relative_to(moved)
        # The .env that names the database, once the project has moved: at its new place when it goes along.
        if db_env == plan.workdir / ".env" or moves(db_env):
            env_after = f"~/{(new / db_env.relative_to(moved)).as_posix()}"
        else:
            env_after = env_now
        db_arg, env_step = "", ""
        if moves(real_db):  # the records go along: name their new place
            new_db = new / real_db.relative_to(moved)
            if plan.db_given:
                db_arg = f" --db ~/{shlex.quote(new_db.as_posix())}"
            elif env_db_fixed:
                env_step = (
                    f", and set {env_db_line(f'~/{new_db.as_posix()}')} in {env_after}: the one there now names "
                    "the old place"
                )
            elif not same_after_move(plan.db_path):
                env_step = (
                    f", and set {env_db_line(f'~/{new_db.as_posix()}')} in {env_after}, the file itself: the way "
                    "the desk reaches it now, through a link or out of the project and back, may lead to the "
                    "old place once the project has moved"
                )
        elif plan.db_given:  # they stay: name the file itself, a link to it may move or go
            db_arg = f" --db {db_instead or shlex.quote(str(real_db))}"
        elif not db_note and (moves(plan.db_path) or moves(given_db) or (env_db and not env_db_fixed)):
            # They stay, and the desk reaches them through the project folder (a link in it, or an
            # INSIDERDESK_DB taken from it): after the move, that way leads elsewhere.
            env_step = (
                f", and set {env_db_line(str(real_db))} in {env_after}, the file itself: the desk now reaches it "
                "through the project folder, which moves"
            )
        # venv --clear empties the folder a .venv link leads to, outside the project perhaps, and then cannot
        # make the .venv where the link is: rm takes away the link alone.
        linked = os.path.islink(plan.workdir / ".venv")
        # Only a link is taken away, and a folder an earlier try made is left to --clear, so the command can
        # be run again after a later step failed. Grouped, never after a ";": a failed cd stops it all.
        venv = (
            f"{{ [ ! -L .venv ] || rm .venv; }} && {python} -m venv --clear .venv"
            if linked
            else f"{python} -m venv --clear .venv"
        )
        home_step = home_set = ""
        if settings_after is not None:  # the service keeps the INSIDERDESK_HOME it is installed with
            home_step = (
                f"{', ' if env_step else ', and '}point INSIDERDESK_HOME at ~/{settings_after.as_posix()} "
                "where you set it (such as ~/.zshrc)"
            )
            home_set = f"INSIDERDESK_HOME=~/{shlex.quote(settings_after.as_posix())} "
        again = (
            f"cd ~/{shlex.quote(dest.as_posix())} && {venv} && "
            f".venv/bin/pip install -e . && {home_set}.venv/bin/insiderdesk service install{db_arg}"
        )
        start = (
            "Once the database is moved as the note above says, run" if db_moves_out else "To avoid that, run"
        )
        remake = (
            " (your .venv is a link: rm takes away the link alone, not the folder it leads to)"
            if linked
            else ""
        )
        notes.append(
            f"The desk is inside ~/{project[0]}, {guard}. {start} `{command} service uninstall`, then {move}, "
            f"for example to ~/{new}{home_step}{env_step}. A .venv does not survive a move, so then make it "
            f"again{remake} "
            f"and install from there: `{again}`"
        )
        env_file = Path(f"~/{(dest / '.env').as_posix()}")  # where the project's .env is once moved

    # The desk reads the .env there first: macOS may keep the service from reading it. A folder the desk's
    # note moves is out of the guarded folder once moved, and that note points INSIDERDESK_HOME there.
    if settings_inside and not (real_settings is not None and moves(real_settings) and settings_after):
        shown = (
            settings_home
            if Path(settings_home) == real_settings
            else f"{settings_home}, which leads to {real_settings}"
        )
        notes.append(
            f"INSIDERDESK_HOME ({shown}) is inside ~/{settings_inside[0]}, {guard}. The service may then run "
            f"without the settings in the .env there. Move that folder out of ~/{settings_inside[0]} and point "
            "INSIDERDESK_HOME at its new place, or remove INSIDERDESK_HOME and put the settings in "
            f"{env_file}. The service keeps the INSIDERDESK_HOME it was installed with: after you change "
            "it (where you set it, such as ~/.zshrc), install again from a new Terminal window."
        )
    return notes


# --- the three actions --------------------------------------------------------------------------------


def _describe(plan: Plan, backend: Launchd | Systemd, say: Say) -> None:
    say(f"insiderdesk service: {backend.title}")
    for label, value in (
        ("service file", backend.path),
        ("runs", shlex.join(plan.command)),
        ("in", plan.workdir),
        ("database", plan.db_path),
        ("log", plan.log_path),
        ("terminal", plan.terminal_url),
    ):
        say(f"  {label:<14} {value}")


def install(
    backend: Launchd | Systemd,
    plan: Plan,
    *,
    say: Say,
    dry_run: bool = False,
    answers: Callable[[str], bool] = _answers,
) -> int:
    _describe(plan, backend, say)
    unsafe = backend.unsafe(plan)
    if unsafe:
        say("")
        say(
            f"cannot write a {backend.name} service for this path: {unsafe[0]!r} holds a character the "
            "service file cannot carry safely. Move the desk to a folder without it and install again."
        )
        return 2
    blocked = _blocked(plan, backend)
    if blocked:
        _say_blocked(blocked, plan, backend, say)
        return 2
    current = backend.state()
    if current.problem:
        say("")
        say(f"cannot ask {backend.name} about the service: {current.problem}")
    notes = _notes(plan, backend)
    if current.running and lock_pid(plan.db_path) == current.pid:
        holder = None  # the service's own desk
    elif dry_run:  # a dry run makes no lock file and holds no lock: it tests the lock for a moment
        holder = lock_probe(plan.db_path)
    else:
        holder = lock_holder(plan.db_path)
    if holder is not None:
        which = f" (process {holder})" if holder > 0 else ""
        if current.loaded and current.pid is None:  # the service manager named no process: it may be its own
            notes.append(
                f"A desk is running on this database{which}. Unless it is the service's own, stop it with "
                f"Control-C in the window it runs in: the service starts within {RESTART_SECONDS} seconds "
                "after that."
            )
        else:
            notes.append(
                f"Another desk is running on this database{which}, probably in a Terminal window. Stop it "
                f"there with Control-C: the service starts within {RESTART_SECONDS} seconds after that."
            )
    if notes:
        say("")
        for note in notes:
            say(f"note: {note}")
    content = backend.render(plan)
    if dry_run:
        say("")
        say(f"would write {backend.path}:")
        say(content.decode())
        say("and would run:")
        for command in backend.start_commands():
            say(f"  {shlex.join(command)}")
        say("Nothing was changed (--dry-run).")
        return 0

    existed = _present(backend.path)
    try:
        before = backend.path.read_bytes() if existed else None
    except OSError:
        before = None
    try:
        _private_log(plan.log_path)
        _write(backend.path, content)
    except OSError as exc:  # what _blocked could not foresee, such as a full disk
        say("")
        where = f" ({exc.filename})" if exc.filename else ""
        say(f"could not install the service: {exc.strerror or exc}{where}.")
        return 1
    ok, problem = backend.reload()
    if not ok:
        # A failed install leaves nothing behind: neither a new file nor a changed one, which the
        # service manager would read at its next start.
        if not existed:
            backend.path.unlink(missing_ok=True)
        elif before is not None and before != content:
            try:
                _write(backend.path, before)
            except OSError:
                pass
        say("")
        say(f"could not install the service: {problem}")
        return 1
    if current.loaded:
        backend.stop()  # the old desk lets go of the database before the new one starts
        deadline = _monotonic() + STOP_SECONDS
        while (
            current.pid is not None and lock_holder(plan.db_path) == current.pid and _monotonic() < deadline
        ):
            _sleep(0.5)
    ok, problem = backend.start()
    if not ok:
        say("")
        say(f"could not start the service: {problem}")
        if existed:
            say(
                f"{backend.path} stays in place, so the service is tried again when you next log in. "
                f"`{config.program()} service uninstall` removes it."
            )
        else:
            backend.remove()  # a failed install leaves nothing behind
            say(f"Nothing was left installed: {backend.path} was removed again.")
        return 1

    def started(state: State) -> int | None:
        """The new desk's process id once it holds the database and its terminal answers. The lock
        file names the desk that holds the database; when the service manager names a process too,
        it must be that one, and when it cannot (launchctl's output is no API), a desk that was
        already running before the install (``holder``) must not be taken for the new one."""
        pid = lock_pid(plan.db_path)
        if pid is None or not _alive(pid) or not answers(plan.health_url):
            return None
        if state.pid is not None:
            return pid if pid == state.pid else None
        return pid if pid != holder else None  # a desk that was there before is not the new one

    say("")
    deadline = _monotonic() + START_WAIT_SECONDS
    state = backend.state()
    answered = False
    while True:
        pid = started(state)
        if pid is not None:
            say(
                f"started: the desk is running (process {pid}) and its terminal answers at {plan.terminal_url}"
            )
            answered = True
            break
        if _monotonic() >= deadline:
            say(f"installed, but the desk has not answered at {plan.terminal_url} yet ({state.summary}).")
            for line in tail(plan.log_path):
                say(f"  {line}")
            say(f"`{config.program()} service status` shows how it is doing.")
            break
        _sleep(1)
        state = backend.state()
    for note in backend.after_start():
        say(note)
    name = config.program()
    say(
        f"Its log: {plan.log_path}. How it is doing: `{name} service status`. To remove it: "
        f"`{name} service uninstall`."
    )
    return 0 if answered else 1  # installed either way; 1 says the desk has not answered yet


def _looked_in(backend: Launchd | Systemd) -> str:
    """Where the service file was looked for, in words."""
    folders = getattr(backend, "searched", None) or [backend.path.parent]
    shell = getattr(backend, "folder_from", "") == "shell" or len(folders) > 1
    named = [
        f"{folder} (where this shell's XDG_CONFIG_HOME leads)" if shell and index == 0 else str(folder)
        for index, folder in enumerate(folders)
    ]
    return " or in ".join(named)


def uninstall(backend: Launchd | Systemd, *, say: Say, dry_run: bool = False) -> int:
    state = backend.state()
    seen = _presence(backend.path)  # None: its folder is closed to you, so it may be there
    present = seen is not False
    if not present and not state.loaded:
        # The manager could say what it runs; without it, no file found is no proof. Where there is no
        # such manager at all, nothing runs: not installed, for certain.
        if state.problem and not state.absent:
            say(
                f"insiderdesk service: could not ask {backend.name} whether the service is installed or runs "
                f"({state.problem}), and found no {backend.path.name} in {_looked_in(backend)}. In a login of "
                f"your own (the console, or ssh), not through su or sudo, `{config.program_anywhere()} service "
                "uninstall` stops the service and removes it, if it is there."
            )
            return 1
        say(f"insiderdesk service: not installed ({backend.path} does not exist), nothing to remove.")
        return 0
    copies = list(getattr(backend, "copies", []))  # the desk's unit in another folder looked in, too
    if dry_run:
        if state.absent:
            summary = state.problem
        else:
            summary = f"cannot ask {backend.name}: {state.problem}" if state.problem else state.summary
        say(f"insiderdesk service: {backend.title}, {summary}. Would run:")
        for command in backend.remove_commands():
            say(f"  {shlex.join(command)}")
        say("Nothing was changed (--dry-run).")
        return 0
    log_path = backend.installed_log()
    kept: OSError | None = None
    try:
        backend.remove()
    except OSError as exc:  # its folder closed to you, for instance
        kept = exc
    after = backend.state()  # what happened, not what was asked for
    # No service manager here: nothing can run. Unless one was seen to be there before the unit file went:
    # the manager that could not be asked then still cannot be, and may still run the desk.
    nothing_runs = after.absent and state.absent
    if nothing_runs:
        problem = ""
    else:  # the reason seen before the file went, when no unit file is left now to say it
        problem = (state.problem or after.problem) if after.absent else after.problem
    if after.running or after.pending or problem or kept is not None:
        failed = Path(kept.filename) if kept is not None and kept.filename else backend.path
        path = shlex.quote(str(failed))
        # -f: it removes the file if it is there, and does not fail where it was not after all.
        if backend.name == "launchd":
            stop = f"launchctl bootout gui/{getattr(backend, 'uid', os.getuid())}/{LABEL}"
            back = "the service starts again when you next log in"
            remove = f"`sudo rm -f {path}`"
        elif nothing_runs:  # no service manager here to start it, or to reload
            stop = ""
            back = "nothing here starts it: no service manager of yours runs here"
            remove = f"`sudo rm -f {path}`"
        else:
            stop = f"systemctl --user stop {UNIT_NAME}"
            back = "the service may start again when your user's service manager starts"
            remove = f"`sudo rm -f {path}`, then `systemctl --user daemon-reload`"
        if after.running:
            say(f"insiderdesk service: the desk still runs ({after.summary}). `{stop}` stops it.")
        elif after.pending:
            say(
                f"insiderdesk service: the service is still loaded ({after.summary}) and starts the desk again "
                f"by itself. `{stop}` stops it."
            )
        elif problem:
            say(
                f"insiderdesk service: could not ask {backend.name} whether the desk still runs "
                f"({problem}). If it does, `{stop}` stops it: run that in a login of your own (the "
                "console, or ssh), not through su or sudo."
            )
        if kept is not None:
            # "stopped" only for a service that was loaded: one that is not loaded has nothing to stop.
            done = "stopped, but " if state.loaded and not (after.running or after.pending or problem) else ""
            if (
                seen is None and failed == backend.path
            ):  # a folder on the way closed to you: it may not be there
                say(
                    f"insiderdesk service: {done}could not look for {failed} ({kept.strerror or kept}): "
                    "a folder on the way is closed to you, so it may or may not be there."
                )
                say(f"If it is, {back}. Remove it with {remove}.")
            else:
                say(f"insiderdesk service: {done}could not remove {failed}: {kept.strerror or kept}.")
                say(f"While it is there, {back}. Remove it with {remove}.")
        else:
            gone = " and ".join(str(path) for path in (backend.path, *copies))
            say(
                f"{gone} {'were' if copies else 'was'} removed, so once stopped the desk does not start again by itself."
            )
        # A unit left behind where no service manager runs starts nothing: the desk is off for certain.
        return 0 if nothing_runs and not (after.running or after.pending) else 1
    removed = " and ".join(str(path) for path in ([backend.path] if present else []) + copies)
    if present and state.loaded:
        say(f"insiderdesk service: stopped, and removed {removed}.")
    elif present:
        say(f"insiderdesk service: removed {removed} (the service was not loaded).")
    else:  # its file was gone already, the desk still running
        also = f", and removed {removed}" if copies else ""
        say(f"insiderdesk service: stopped ({backend.path} was gone already){also}.")
    say(
        "The database"
        + (f" and the log ({log_path})" if log_path else " and the log")
        + f" are kept. `{config.program()} run` still opens the desk by hand."
    )
    return 0


def status(
    backend: Launchd | Systemd,
    plan: Plan,
    *,
    say: Say,
    answers: Callable[[str], bool] = _answers,
) -> int:
    say(f"insiderdesk service: {backend.title}")
    state = backend.state()
    present = _present(backend.path)
    if not present and not state.loaded:
        if state.absent:  # no such service manager here: nothing can be installed or run
            say(f"  installed      no ({state.problem})")
            return 3
        if state.problem:  # no file where it was looked for, but the manager could still run one
            say(
                f"  installed      unknown: {backend.name} cannot be asked ({state.problem}), and no "
                f"{backend.path.name} is in {_looked_in(backend)}"
            )
            return 1
        say(f"  installed      no (`{config.program()} service install` sets it up)")
        return 3
    say(f"  service file   {backend.path}{'' if present else ' (missing)'}")
    if state.absent:
        shown = f"not running: {state.problem}"
    else:
        shown = state.summary if not state.problem else "unknown: " + state.problem
    say(f"  state          {shown}")
    up = answers(plan.health_url)
    say(f"  terminal       {plan.terminal_url} {'answers' if up else 'does not answer'}")
    for label, value in backend.extra_status():
        say(f"  {label:<14} {value}")
    log_path = backend.installed_log() or plan.log_path
    lines = tail(log_path)
    say(f"  log            {log_path}" + (", last lines:" if lines else " (empty)"))
    for line in lines:
        say(f"    {line}")
    return 0 if state.running and up else 1


def main(action: str, *, db: str | None, dry_run: bool, say: Say) -> int:
    backend = backend_for()
    if backend is None:
        say(
            "insiderdesk service sets the desk up with launchd on macOS or systemd on Linux. Here, run it "
            f"with Docker (deploy/docker-compose.yml restarts it), or keep `{config.program()} run` open."
        )
        return 2
    if _euid() == 0:
        if os.environ.get("SUDO_USER"):
            say(
                "insiderdesk service: run it without sudo. The service belongs to your own user: as root "
                "it would be set up for root, and would leave files in the project that your desk cannot "
                "use."
            )
        else:  # logged in as root: no sudo to leave out
            say(
                "insiderdesk service: run it as an ordinary user, not as root. It sets the desk up for "
                "one user's own login; on a server, the Docker setup in docs/ALWAYS_ON.md keeps the desk "
                "running instead."
            )
        return 2
    if action == "uninstall":
        return uninstall(backend, say=say, dry_run=dry_run)
    plan = make_plan(db=db, mac=backend.name == "launchd")
    if action == "status":
        return status(backend, plan, say=say)
    return install(backend, plan, say=say, dry_run=dry_run)
