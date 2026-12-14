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

from . import config
from .config import ENV_VARS, Settings

LABEL = "local.insiderdesk"  # the LaunchAgent's label, and its file name
UNIT_NAME = "insiderdesk.service"
LOG_NAME = "desk.log"
CAFFEINATE = "/usr/bin/caffeinate"
MARKER = "Written by `insiderdesk service install`"
# A setting that says where the other settings are: the service is given the installing shell's value.
PASSTHROUGH = ("INSIDERDESK_HOME",)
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
    environment = {"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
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
        return State(loaded=True, running=running, pid=pid, summary=summary)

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
        said = (answer.stderr or answer.stdout).strip() or f"exit status {answer.returncode}"
        hint = (
            "launchd only takes a LaunchAgent from someone logged in at the Mac itself: run this in "
            "Terminal on the Mac, not over ssh."
            if answer.returncode == 125 or "Domain does not support" in said
            else "If you switched it off under System Settings > General > Login Items & Extensions, "
            "switch it on there and install again. Otherwise run `insiderdesk service install` once more; "
            f"if it says the same, run `launchctl bootout {self.target}` and then install again."
        )
        return False, f"{_one_line(said)}. {hint}"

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
            "General > Login Items & Extensions lists it, perhaps under Python's name, with a switch "
            "that keeps it from starting.",
        ]

    def extra_status(self) -> list[tuple[str, str]]:
        return []


class Systemd:
    """A systemd user unit in ``~/.config/systemd/user``, run by your user's service manager."""

    name = "systemd"
    title = "systemd (Linux)"

    def __init__(self, run: Runner = run_command, *, home: Path | None = None, user: str | None = None):
        self.run = run
        self.home = Path.home() if home is None else home
        self.user = user or os.environ.get("USER") or os.environ.get("LOGNAME") or ""

    @property
    def path(self) -> Path:
        base = os.environ.get("XDG_CONFIG_HOME", "")
        root = Path(base) if base and Path(base).is_absolute() else self.home / ".config"
        return root / "systemd" / "user" / UNIT_NAME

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
            return State(problem=_one_line((answer.stderr or answer.stdout).strip()))
        props = dict(line.partition("=")[::2] for line in answer.stdout.splitlines() if "=" in line)
        if props.get("LoadState") != "loaded":
            return State()
        pid = int(props.get("MainPID") or 0) or None
        running = props.get("ActiveState") == "active" and pid is not None
        summary = (
            f"running, process {pid}"
            if running
            else f"loaded, {props.get('ActiveState', '?')} ({props.get('SubState', '?')})"
        )
        if props.get("NRestarts", "0") not in ("", "0"):
            summary += f", restarted {props['NRestarts']} times"
        if not running and props.get("ExecMainStatus", "0") not in ("", "0"):
            summary += f" (last exit: {props['ExecMainStatus']})"
        return State(loaded=True, running=running, pid=pid, summary=summary)

    def reload(self) -> tuple[bool, str]:
        answer = self._systemctl("daemon-reload")
        if answer.returncode == 0:
            return True, ""
        if answer.returncode == 127:
            return False, (
                "systemctl was not found: this system does not run systemd. Run the desk with Docker "
                "(deploy/docker-compose.yml restarts it) instead."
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
        self._systemctl("disable", "--now", UNIT_NAME)
        self.path.unlink(missing_ok=True)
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
            ["systemctl", "--user", "disable", "--now", UNIT_NAME],
            ["rm", str(self.path)],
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
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(temporary, mode)  # whatever the umask
    os.replace(temporary, path)


def _user_name(uid: int) -> str:
    try:
        import pwd

        return pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        return f"user {uid}"


def _unusable(plan: Plan) -> list[tuple[Path, str]]:
    """The desk's folder and files that exist but that you cannot read and write, each with its
    owner. A run with sudo leaves them behind; the service could not log, lock or open the database."""
    db = str(plan.db_path)
    needs = (
        (plan.db_path.parent, os.R_OK | os.W_OK | os.X_OK),
        (plan.log_path, os.R_OK | os.W_OK),
        (plan.db_path, os.R_OK | os.W_OK),
        (Path(f"{db}-wal"), os.R_OK | os.W_OK),
        (Path(f"{db}-shm"), os.R_OK | os.W_OK),
        (_lock_file(plan.db_path), os.R_OK | os.W_OK),
    )
    found: list[tuple[Path, str]] = []
    for path, need in needs:
        try:
            owner = path.stat().st_uid
        except OSError:  # not there yet (the desk makes it), or inside a folder already listed
            continue
        if not _access(path, need):
            found.append((path, _user_name(owner)))
    return found


def _checkout(folder: Path) -> Path:
    """The git checkout ``folder`` belongs to (the folder holding ``.git``), else ``folder``."""
    for candidate in (folder, *folder.parents):
        if (candidate / ".git").exists():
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
        home = backend.home

        def guarded(where: Path) -> list[str]:
            return [name for name in PROTECTED if where == home / name or (home / name) in where.parents]

        guard = (
            "which macOS keeps background programs out of until you allow them: it may ask, or the "
            "service may fail to start"
        )
        for name in guarded(plan.workdir):
            checkout = _checkout(plan.workdir)
            inner = plan.workdir.relative_to(checkout)
            there = "in it" if str(inner) == "." else f"in its {inner} folder"
            notes.append(
                f"The desk is inside ~/{name}, {guard}. To avoid that, move the whole project "
                f"({checkout}) into your home folder, for example to ~/{checkout.name}. A .venv does not "
                f"survive a move, so make it again {there} (`rm -rf .venv && python3 -m venv .venv && "
                ".venv/bin/pip install -e .`) and install from there."
            )
        for name in guarded(plan.db_path.parent):
            if name not in guarded(plan.workdir):
                notes.append(
                    f"The database is inside ~/{name}, {guard}. Point --db or INSIDERDESK_DB at a file "
                    "outside it."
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
    unusable = _unusable(plan)
    if unusable:
        paths = [str(path) for path, _ in unusable]
        owners = sorted({owner for _, owner in unusable})
        why = ", most likely from a run with sudo" if "root" in owners else ""
        say("")
        say(
            f"cannot install yet: the desk could not use {', '.join(paths)}, which belong"
            f"{'s' if len(paths) == 1 else ''} to {' and '.join(owners)}{why}."
        )
        home = backend.home
        if all(home in path.parents for path, _ in unusable):
            # Inside your home folder, the files are the desk's own: give them back, one by one.
            say(f"Make {'it' if len(paths) == 1 else 'them'} yours again, then install again:")
            say(f'  sudo chown "$(id -un)" {shlex.join(paths)}')
        else:  # never advise taking over a folder outside your home: choose another place instead
            say("Point --db or INSIDERDESK_DB at a file in a folder of your own, then install again.")
        return 2
    current = backend.state()
    if current.problem:
        say("")
        say(f"cannot ask {backend.name} about the service: {current.problem}")
    notes = _notes(plan, backend)
    if current.running and lock_pid(plan.db_path) == current.pid:
        holder = None  # the service's own desk
    elif dry_run:  # a dry run takes no lock and makes no file: it only reads the lock file
        pid = lock_pid(plan.db_path)
        holder = pid if pid is not None and _alive(pid) else None
    else:
        holder = lock_holder(plan.db_path)
    if holder is not None:
        notes.append(
            f"Another desk is running on this database{f' (process {holder})' if holder > 0 else ''}, "
            "probably in a Terminal window. Stop it there with Control-C: the service starts within "
            f"{RESTART_SECONDS} seconds after that."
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

    _private_log(plan.log_path)
    existed = backend.path.exists()
    _write(backend.path, content)
    ok, problem = backend.reload()
    if not ok:
        if not existed:
            backend.path.unlink(missing_ok=True)  # a failed install leaves nothing behind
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
                "`insiderdesk service uninstall` removes it."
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
        return pid if holder is None else None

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
            say("`insiderdesk service status` shows how it is doing.")
            break
        _sleep(1)
        state = backend.state()
    for note in backend.after_start():
        say(note)
    say(
        f"Its log: {plan.log_path}. How it is doing: insiderdesk service status. To remove it: insiderdesk service uninstall."
    )
    return 0 if answered else 1  # installed either way; 1 says the desk has not answered yet


def uninstall(backend: Launchd | Systemd, *, say: Say, dry_run: bool = False) -> int:
    state = backend.state()
    present = backend.path.exists()
    if not present and not state.loaded:
        say(f"insiderdesk service: not installed ({backend.path} does not exist), nothing to remove.")
        return 0
    if dry_run:
        say(f"insiderdesk service: {backend.title}, {state.summary}. Would run:")
        for command in backend.remove_commands():
            say(f"  {shlex.join(command)}")
        say("Nothing was changed (--dry-run).")
        return 0
    log_path = backend.installed_log()
    backend.remove()
    say(f"insiderdesk service: stopped, and removed {backend.path}.")
    say(
        "The database"
        + (f" and the log ({log_path})" if log_path else " and the log")
        + " are kept. `insiderdesk run` still opens the desk by hand."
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
    present = backend.path.exists()
    if not present and not state.loaded:
        say(
            f"  installed      no ({'cannot ask: ' + state.problem if state.problem else 'insiderdesk service install sets it up'})"
        )
        return 3
    say(f"  service file   {backend.path}{'' if present else ' (missing)'}")
    say(f"  state          {state.summary if not state.problem else 'unknown: ' + state.problem}")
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
            "with Docker (deploy/docker-compose.yml restarts it), or keep `insiderdesk run` open."
        )
        return 2
    if _euid() == 0:
        say(
            "insiderdesk service: run it without sudo. The service belongs to your own user: as root it "
            "would be set up for root, and would leave files in the project that your desk cannot use."
        )
        return 2
    if action == "uninstall":
        return uninstall(backend, say=say, dry_run=dry_run)
    plan = make_plan(db=db, mac=backend.name == "launchd")
    if action == "status":
        return status(backend, plan, say=say)
    return install(backend, plan, say=say, dry_run=dry_run)
