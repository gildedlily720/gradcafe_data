"""``insiderdesk service`` and ``insiderdesk run --stay-awake``: the LaunchAgent and the systemd unit it
writes, the commands it gives launchctl and systemctl, and what it says. Offline: no service manager
is asked; stand-ins answer the way launchctl, systemctl and loginctl do."""

from __future__ import annotations

import errno
import os
import plistlib
import shlex
import shutil
import stat
import subprocess
import types
from pathlib import Path

import pytest

from insiderdesk import cli, config, service
from insiderdesk.engine import DeskLock

# The desk's own list of the .env files it reads, before the project fixture puts its stand-in there.
REAL_ENV_FILES = config._env_files

WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno"
CONTACT = "Test Person test@example.com"
UID = 501
# The user the code under test takes itself to be: never the one running the suite (501 on many Macs), so
# that the files the suite makes belong to someone else, as files a run with sudo leaves behind do.
ME = UID if os.geteuid() != UID else UID + 1

# What `launchctl print gui/<uid>/<label>` prints for a running job (abridged): the job's own fields
# sit one tab in, the nested blocks deeper.
LAUNCHCTL_PRINT = """gui/501/local.insiderdesk = {
\tactive count = 1
\tpath = /Users/me/Library/LaunchAgents/local.insiderdesk.plist
\ttype = LaunchAgent
\tstate = running

\tprogram = /Users/me/desk/.venv/bin/insiderdesk
\targuments = {
\t\t/Users/me/desk/.venv/bin/insiderdesk
\t\trun
\t\t--stay-awake
\t}

\tdefault environment = {
\t\tPATH => /usr/bin:/bin:/usr/sbin:/sbin
\t}

\tenvironment = {
\t\tPYTHONUNBUFFERED => 1
\t\tpid = 1
\t}

\tdomain = gui/501 [100005]
\truns = 1
\tpid = PID
\timmediate reason = speculative
\tlast exit code = (never exited)
}
"""


def answer(cmd, code=0, out="", err=""):
    return subprocess.CompletedProcess(cmd, code, out, err)


def lock_file(db: Path) -> Path:
    return Path(f"{os.path.realpath(db)}.lock")


class Launchctl:
    """Answers as launchctl does, and keeps the one job's state."""

    def __init__(self, db: Path, *, pid: int | None = None, bootstrap=(0, "", ""), takes_lock=True):
        self.db, self.pid, self.loaded = db, pid, pid is not None
        self.bootstrap, self.takes_lock = bootstrap, takes_lock
        self.calls: list[list[str]] = []
        self.next_pid = 5151

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        assert cmd[0] == "launchctl", cmd
        verb = cmd[1]
        if verb == "print":
            if not self.loaded:
                return answer(
                    cmd, 113, err='Could not find service "local.insiderdesk" in domain for user gui: 501\n'
                )
            text = LAUNCHCTL_PRINT.replace("PID", str(self.pid))
            return answer(
                cmd, out=text if self.pid else text.replace("state = running", "state = not running")
            )
        if verb == "bootout":
            if not self.loaded:
                return answer(cmd, 3, err="Boot-out failed: 3: No such process\n")
            self.loaded, self.pid = False, None
            return answer(cmd)
        if verb == "enable":
            return answer(cmd)
        if verb == "bootstrap":
            code, out, err = self.bootstrap
            if code:
                return answer(cmd, code, out, err)
            self.loaded, self.pid = True, self.next_pid
            if self.takes_lock:  # the new desk takes its lock and writes its process id there
                lock_file(self.db).write_text(f"{self.pid}\n")
            return answer(cmd)
        raise AssertionError(f"unexpected launchctl command: {cmd}")

    def verbs(self) -> list[str]:
        return [c[1] for c in self.calls if c[1] != "print"]


class Systemctl:
    """Answers as systemctl --user and loginctl do, for the one unit."""

    def __init__(
        self, db: Path, unit: Path, *, reload=(0, "", ""), linger="no", unit_path: str | None = None
    ):
        self.db, self.unit, self.reload_answer, self.linger = db, unit, reload, linger
        self.unit_path = unit_path  # the manager's search path for unit files; None: it cannot say
        self.loaded = self.active = False
        self.pid = None
        self.calls: list[list[str]] = []

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        if cmd[0] == "loginctl":
            return answer(cmd, out=f"{self.linger}\n")
        assert cmd[:2] == ["systemctl", "--user"], cmd
        verb = cmd[2]
        if verb == "show" and "--property=UnitPath" in cmd:  # the manager itself, not the unit
            if self.unit_path is None:
                return answer(cmd, 1, err="Failed to connect to bus: No medium found\n")
            return answer(cmd, out=f"{self.unit_path}\n")
        if verb == "show":
            if not self.loaded and not self.active:
                return answer(
                    cmd, out="LoadState=not-found\nActiveState=inactive\nSubState=dead\nMainPID=0\n"
                )
            state = (
                "ActiveState=active\nSubState=running"
                if self.active
                else "ActiveState=inactive\nSubState=dead"
            )
            load = "loaded" if self.loaded else "not-found"  # running on, its file gone
            return answer(
                cmd,
                out=f"LoadState={load}\n{state}\nMainPID={self.pid or 0}\nNRestarts=0\nExecMainStatus=0\n",
            )
        if verb == "daemon-reload":
            code, out, err = self.reload_answer
            if code:
                return answer(cmd, code, out, err)
            self.loaded = self.unit.exists()
            return answer(cmd)
        if verb == "stop" or (verb == "disable" and "--now" in cmd):
            self.active, self.pid = False, None
            return answer(cmd)
        if verb in ("enable", "reset-failed"):
            return answer(cmd)
        if verb == "start":
            self.active, self.pid = True, 4321
            lock_file(self.db).write_text(f"{self.pid}\n")
            return answer(cmd)
        raise AssertionError(f"unexpected systemctl command: {cmd}")


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A checkout in a home folder, with a .env holding a contact and a webhook, and a clean shell."""
    home = tmp_path / "home"
    root = home / "desk"
    root.mkdir(parents=True)
    (root / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\nDISCORD_WEBHOOK_URL={WEBHOOK}\n")
    monkeypatch.setattr(config, "PROJECT_DIR", root)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [root / ".env"])
    for name in config.ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    for name in ("XDG_CONFIG_HOME", "SSH_CONNECTION", "SSH_TTY", service.SERVICE_MARK):
        monkeypatch.delenv(name, raising=False)
    return root


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Waits cost no time: sleeping moves a clock that only the service code reads."""
    now = [1000.0]
    monkeypatch.setattr(service, "_monotonic", lambda: now[0])
    monkeypatch.setattr(service, "_sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(service, "_alive", lambda pid: True)  # the stand-ins' process ids are made up
    monkeypatch.setattr(service, "_euid", lambda: ME)  # an ordinary user, even where the suite runs as root
    # A system systemd started, as a Linux desk's usually is, wherever the suite runs (a container is not).
    monkeypatch.setattr(service, "_systemd_booted", lambda: True)
    return now


def mac(project: Path, manager) -> service.Launchd:
    return service.Launchd(manager, uid=UID, home=project.parent)


def no_manager(cmd):
    """A service manager that cannot be reached yet: the tests that start with it put one in later."""
    return answer(cmd, 1, err="Failed to connect to bus: No medium found\n")


def linux(project: Path, manager) -> service.Systemd:
    return service.Systemd(manager or no_manager, home=project.parent, user="me")


def owned_by_me(info: os.stat_result | None) -> os.stat_result | None:
    """What os.stat says of a file, as if it were the user's who runs the desk (ME)."""
    if info is None:
        return None
    return os.stat_result((info.st_mode, info.st_ino, info.st_dev, info.st_nlink, ME, *tuple(info)[5:10]))


def said(lines: list[str]) -> str:
    return "\n".join(lines)


# --- the LaunchAgent ----------------------------------------------------------------------------------


def test_the_launchagent_runs_this_desk_and_carries_no_setting_value(project):
    plan = service.make_plan(db=None, mac=True)
    data = mac(project, Launchctl(plan.db_path)).render(plan)
    job = plistlib.loads(data)
    assert job == {
        "Label": "local.insiderdesk",
        "ProgramArguments": [*service.desk_command(), "run", "--stay-awake"],
        "WorkingDirectory": str(project),
        # The mark is no setting: it tells the desk it is the service's (see _desk_busy).
        "EnvironmentVariables": {
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            "INSIDERDESK_SERVICE": "1",
        },
        "RunAtLoad": True,
        "KeepAlive": True,  # again whenever it stops, however it stopped
        "ThrottleInterval": 60,
        "ExitTimeOut": 25,
        "Umask": 0o077,
        "StandardOutPath": str(project / "var" / "desk.log"),
        "StandardErrorPath": str(project / "var" / "desk.log"),
    }
    assert plan.settings.sec_contact_declared  # read from the .env file, as the service will read it
    for secret in (CONTACT, WEBHOOK, "test@example.com"):
        assert secret.encode() not in data


def test_the_desk_command_stays_inside_the_virtual_environment():
    """sys.executable in a virtual environment is a symbolic link out of it: resolving it would run
    the desk without the environment's packages."""
    command = service.desk_command()
    venv_bin = Path(os.path.abspath(os.sys.executable)).parent
    assert Path(command[0]).parent == venv_bin
    assert command == [str(venv_bin / "insiderdesk")] or command[1:] == ["-m", "insiderdesk.cli"]


def test_install_on_a_mac_writes_the_agent_and_starts_it(project):
    plan = service.make_plan(db=None, mac=True)
    launchctl = Launchctl(plan.db_path)
    backend = mac(project, launchctl)
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 0
    path = project.parent / "Library" / "LaunchAgents" / "local.insiderdesk.plist"
    assert backend.path == path and path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert plistlib.loads(path.read_bytes())["Label"] == "local.insiderdesk"
    assert ["launchctl", "enable", f"gui/{UID}/local.insiderdesk"] in launchctl.calls
    assert ["launchctl", "bootstrap", f"gui/{UID}", str(path)] in launchctl.calls
    assert launchctl.verbs() == ["enable", "bootstrap"]  # nothing was loaded, so nothing to boot out
    log = project / "var" / "desk.log"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert stat.S_IMODE(log.parent.stat().st_mode) == 0o700
    text = said(lines)
    assert "started: the desk is running (process 5151)" in text
    assert "http://127.0.0.1:8765/" in text
    assert "Background Items Added" in text and "power adapter" in text and "lid" in text
    assert "note:" not in text  # contact set, nothing else in the way


def test_installing_again_stops_the_running_desk_first(project):
    plan = service.make_plan(db=None, mac=True)
    plan.log_path.parent.mkdir(parents=True)
    lock_file(plan.db_path).write_text("4242\n")  # the desk the agent runs now
    launchctl = Launchctl(plan.db_path, pid=4242)
    lines: list[str] = []
    assert service.install(mac(project, launchctl), plan, say=lines.append, answers=lambda url: True) == 0
    assert launchctl.verbs() == ["bootout", "enable", "bootstrap"]
    assert "started: the desk is running (process 5151)" in said(lines)
    assert "Another desk" not in said(lines)


def test_a_dry_run_changes_nothing(project):
    plan = service.make_plan(db=None, mac=True)
    launchctl = Launchctl(plan.db_path)
    backend = mac(project, launchctl)
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, dry_run=True) == 0
    assert not backend.path.exists() and not (project / "var").exists()
    assert launchctl.verbs() == []  # it only asked whether the job is loaded
    text = said(lines)
    assert f"would write {backend.path}" in text and "<string>local.insiderdesk</string>" in text
    assert f"launchctl bootstrap gui/{UID} {backend.path}" in text
    assert "Nothing was changed (--dry-run)." in text


def test_launchd_refusing_the_agent_is_reported_with_what_to_do(project):
    plan = service.make_plan(db=None, mac=True)
    refused = (125, "", "Bootstrap failed: 125: Domain does not support specified action\n")
    launchctl = Launchctl(plan.db_path, bootstrap=refused)
    lines: list[str] = []
    assert service.install(mac(project, launchctl), plan, say=lines.append, answers=lambda url: True) == 1
    text = said(lines)
    assert "could not start the service: Bootstrap failed: 125" in text
    assert "not over ssh" in text
    assert launchctl.verbs() == ["enable", "bootstrap", "bootstrap", "bootout"]  # tried twice, then undone
    path = project.parent / "Library" / "LaunchAgents" / "local.insiderdesk.plist"
    assert not path.exists()  # nothing would start the desk at the next login behind the person's back
    assert "Nothing was left installed" in text


def test_a_desk_left_running_in_a_terminal_is_named_and_the_wait_ends(project, clock):
    plan = service.make_plan(db=None, mac=True)
    plan.log_path.parent.mkdir(parents=True)
    other = DeskLock(plan.db_path)
    assert other.acquire()  # a desk opened by hand holds the database
    try:
        launchctl = Launchctl(plan.db_path, takes_lock=False)  # so the service's desk cannot take it
        lines: list[str] = []
        start = clock[0]
        code = service.install(mac(project, launchctl), plan, say=lines.append, answers=lambda url: True)
    finally:
        other.release()
    assert code == 1  # installed, but not answering: a script reading $? must not take it as running
    text = said(lines)
    assert f"Another desk is running on this database (process {os.getpid()})" in text
    assert "Control-C" in text
    assert "installed, but the desk has not answered" in text
    assert clock[0] - start >= service.START_WAIT_SECONDS


def test_uninstall_stops_the_agent_and_keeps_the_database(project):
    plan = service.make_plan(db=None, mac=True)
    launchctl = Launchctl(plan.db_path)
    backend = mac(project, launchctl)
    assert service.install(backend, plan, say=lambda line: None, answers=lambda url: True) == 0
    plan.db_path.write_bytes(b"database")
    lines: list[str] = []
    assert service.uninstall(backend, say=lines.append) == 0
    assert not backend.path.exists() and not launchctl.loaded
    assert plan.db_path.read_bytes() == b"database" and plan.log_path.exists()
    assert f"removed {backend.path}" in said(lines) and str(plan.log_path) in said(lines)
    lines.clear()
    assert service.uninstall(backend, say=lines.append) == 0  # again: nothing to do
    assert "not installed" in said(lines)


def test_status_says_whether_it_runs_and_shows_the_end_of_the_log(project):
    plan = service.make_plan(db=None, mac=True)
    launchctl = Launchctl(plan.db_path)
    backend = mac(project, launchctl)
    lines: list[str] = []
    assert service.status(backend, plan, say=lines.append, answers=lambda url: False) == 3
    assert "installed      no" in said(lines)
    service.install(backend, plan, say=lambda line: None, answers=lambda url: True)
    plan.log_path.write_text("12:00:00 INFO    insiderdesk.engine: desk open\nlast line\n")
    lines.clear()
    assert service.status(backend, plan, say=lines.append, answers=lambda url: True) == 0
    text = said(lines)
    assert "state          running, process 5151" in text
    assert "answers" in text and "    last line" in text
    lines.clear()
    assert service.status(backend, plan, say=lines.append, answers=lambda url: False) == 1
    assert "does not answer" in said(lines)


def test_launchctl_print_is_read_at_the_jobs_own_level():
    backend = service.Launchd(lambda cmd: answer(cmd, out=LAUNCHCTL_PRINT.replace("PID", "777")), uid=UID)
    state = backend.state()
    assert (state.loaded, state.running, state.pid) == (True, True, 777)  # not the nested "pid = 1"
    stopped = LAUNCHCTL_PRINT.replace("\tstate = running", "\tstate = not running").replace(
        "\tpid = PID\n", ""
    )
    stopped = stopped.replace("(never exited)", "2")
    backend = service.Launchd(lambda cmd: answer(cmd, out=stopped), uid=UID)
    state = backend.state()
    assert (state.loaded, state.running, state.pid) == (True, False, None)
    assert state.summary == "loaded, not running (last exit: 2)"


def test_a_folder_macos_guards_is_pointed_out_with_a_move_that_keeps_the_desk_working(project, monkeypatch):
    """A .venv does not survive a move (its scripts and its editable install hold absolute paths), and
    the desk is a folder inside a git checkout: the note says to move the checkout and remake .venv."""
    checkout = project.parent / "Documents" / "gradcafe_data"
    guarded = checkout / "insiderdesk"
    guarded.mkdir(parents=True)
    (checkout / ".git").mkdir()
    (guarded / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\n")
    monkeypatch.setattr(config, "PROJECT_DIR", guarded)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [guarded / ".env"])
    plan = service.make_plan(db=None, mac=True)
    lines: list[str] = []
    service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append, dry_run=True)
    notes = [line for line in lines if line.startswith("note:")]
    assert len(notes) == 1 and "~/Documents" in notes[0]
    assert (
        f"move the whole project ({checkout})" in notes[0] and "for example to ~/gradcafe_data." in notes[0]
    )
    # Where to make the .venv again is part of the command (pasted in a new window, which opens in the
    # home folder, it must not delete a ~/.venv), with the python this desk runs on.
    python = f"python{os.sys.version_info[0]}.{os.sys.version_info[1]}"
    assert f"`cd ~/gradcafe_data/insiderdesk && {python} -m venv --clear .venv && " in notes[0]
    assert ".venv/bin/pip install -e . && .venv/bin/insiderdesk service install`" in notes[0]


def test_a_database_in_a_guarded_folder_is_pointed_out_on_its_own(project):
    plan = service.make_plan(db=str(project.parent / "Desktop" / "desk.db"), mac=True)
    lines: list[str] = []
    service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append, dry_run=True)
    notes = [line for line in lines if line.startswith("note:")]
    assert len(notes) == 1 and f"The database ({plan.db_path}) would be made inside ~/Desktop" in notes[0]
    assert "`insiderdesk service install --db ~/insiderdesk-data/desk.db`" in notes[0]


# --- what the notes say, on either system -------------------------------------------------------------


def test_a_missing_contact_is_pointed_out(project):
    (project / ".env").write_text(f"DISCORD_WEBHOOK_URL={WEBHOOK}\n")
    plan = service.make_plan(db=None, mac=False)
    lines: list[str] = []
    service.install(linux(project, Systemctl(plan.db_path, project)), plan, say=lines.append, dry_run=True)
    assert any(line.startswith("note: SEC_USER_AGENT is not set") for line in lines)


def test_settings_only_in_the_shell_are_named_and_never_shown(project, monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK + "-shell")  # differs from the .env value
    monkeypatch.setenv("FORM4_MIN_USD", "250000")  # not in the .env at all
    plan = service.make_plan(db=None, mac=False)
    assert plan.settings.discord_webhook_url == WEBHOOK  # the service's view: the .env file only
    lines: list[str] = []
    service.install(linux(project, Systemctl(plan.db_path, project)), plan, say=lines.append, dry_run=True)
    text = said(lines)
    assert "DISCORD_WEBHOOK_URL, FORM4_MIN_USD" in text
    assert WEBHOOK not in text and "250000" not in text


def test_a_relative_db_option_is_taken_from_where_it_was_typed(project, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    plan = service.make_plan(db="elsewhere/desk.db", mac=False)
    assert plan.db_path == tmp_path / "elsewhere" / "desk.db"
    assert plan.command[-3:] == ["run", "--db", str(tmp_path / "elsewhere" / "desk.db")]
    assert plan.log_path == tmp_path / "elsewhere" / "desk.log"


# --- the systemd unit ---------------------------------------------------------------------------------


def test_the_unit_runs_this_desk_and_carries_no_setting_value(project):
    plan = service.make_plan(db=None, mac=False)
    data = linux(project, Systemctl(plan.db_path, project)).render(plan)
    text = data.decode()
    exe = service.desk_command()
    assert f"ExecStart={' '.join(f'{chr(34)}{w}{chr(34)}' for w in [*exe, 'run'])}\n" in text
    for line in (
        f"WorkingDirectory={project}",
        "Restart=always",
        "RestartSec=60",
        "TimeoutStopSec=25",
        "UMask=0077",
        f"StandardOutput=append:{project / 'var' / 'desk.log'}",
        "WantedBy=default.target",
    ):
        assert f"\n{line}\n" in text, line
    assert "--stay-awake" not in text
    for secret in (CONTACT, WEBHOOK):
        assert secret not in text


def test_install_on_linux_enables_the_unit_and_points_out_lingering(project):
    plan = service.make_plan(db=None, mac=False)
    backend = linux(project, None)
    systemctl = Systemctl(plan.db_path, backend.path)
    backend.run = systemctl
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 0
    assert backend.path == project.parent / ".config" / "systemd" / "user" / "insiderdesk.service"
    verbs = [c[2] for c in systemctl.calls if c[0] == "systemctl" and c[2] != "show"]
    assert verbs == ["daemon-reload", "enable", "start"]
    text = said(lines)
    assert "started: the desk is running (process 4321)" in text
    assert "loginctl enable-linger" in text
    lines.clear()
    assert service.status(backend, plan, say=lines.append, answers=lambda url: True) == 0
    assert "lingering is off" in said(lines)


def test_without_a_user_service_manager_nothing_is_left_behind(project):
    plan = service.make_plan(db=None, mac=False)
    backend = linux(project, None)
    backend.run = Systemctl(
        plan.db_path, backend.path, reload=(1, "", "Failed to connect to bus: No medium found\n")
    )
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 1
    assert not backend.path.exists()
    assert "not through su or sudo" in said(lines)


def test_an_install_that_cannot_reach_the_manager_leaves_an_installed_unit_as_it_was(project, monkeypatch):
    """The unit an earlier install put in ~/.config/systemd/user, where the manager reads it, is found
    there from a shell whose XDG_CONFIG_HOME leads elsewhere. An install from that shell that cannot
    reach the manager says it could not install, and leaves that unit as it was: the manager would
    otherwise start the desk on the new settings at its next start."""
    home = project.parent
    default = home / ".config" / "systemd" / "user"
    unit = default / service.UNIT_NAME
    unit.parent.mkdir(parents=True)
    unit.write_bytes(b"[Unit]\nDescription=the unit an earlier install wrote\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "myconf"))
    plan = service.make_plan(db=str(home / "other.db"), mac=False)
    backend = linux(project, None)
    assert backend.path == unit
    backend.run = Systemctl(plan.db_path, unit, reload=(1, "", "Failed to connect to bus: No medium found\n"))
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 1
    assert "could not install the service" in said(lines)
    assert unit.read_bytes() == b"[Unit]\nDescription=the unit an earlier install wrote\n"
    assert not (home / "myconf").exists() and sorted(p.name for p in default.iterdir()) == [unit.name]


def test_a_path_a_unit_cannot_carry_is_refused_before_anything_is_written(project, monkeypatch):
    odd = project.parent / "John's desk"
    odd.mkdir()
    monkeypatch.setattr(config, "PROJECT_DIR", odd)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [])
    plan = service.make_plan(db=None, mac=False)
    backend = linux(project, Systemctl(plan.db_path, project))
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append) == 2
    assert not backend.path.exists()
    assert "cannot write a systemd service for this path" in said(lines)


# --- run --stay-awake and the command line ------------------------------------------------------------


def test_stay_awake_holds_caffeinate_for_this_process_on_a_mac(monkeypatch):
    started = []
    fake = types.SimpleNamespace(
        Popen=lambda cmd, **kw: started.append(cmd) or "proc", DEVNULL=subprocess.DEVNULL
    )
    monkeypatch.setattr(service, "subprocess", fake)
    monkeypatch.setattr(service, "sys", types.SimpleNamespace(platform="darwin"))
    assert service.stay_awake() == "proc"
    assert started == [["/usr/bin/caffeinate", "-s", "-w", str(os.getpid())]]


def test_stay_awake_does_nothing_elsewhere(monkeypatch):
    monkeypatch.setattr(service, "sys", types.SimpleNamespace(platform="linux"))
    monkeypatch.setattr(service, "subprocess", None)  # anything it tried to start would fail loudly
    assert service.stay_awake() is None


def test_run_with_stay_awake_lets_the_mac_sleep_again_when_the_desk_ends(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [])
    monkeypatch.setenv("INSIDERDESK_DB", str(tmp_path / "desk.db"))
    events = []
    monkeypatch.setattr(service, "stay_awake", lambda: events.append("awake") or "proc")
    monkeypatch.setattr(service, "let_sleep", lambda proc: events.append(("sleep", proc)))

    async def desk(settings, bots, *, web):
        events.append("desk")
        return 0

    monkeypatch.setattr(cli, "_run", desk)
    assert cli.main(["run", "--stay-awake"]) == 0
    assert events == ["awake", "desk", ("sleep", "proc")]
    events.clear()
    assert cli.main(["run"]) == 0
    assert events == ["desk"]


def test_the_service_command_defaults_to_status(monkeypatch):
    calls = []
    monkeypatch.setattr(service, "main", lambda action, **kw: calls.append((action, kw)) or 0)
    assert cli.main(["service"]) == 0
    assert cli.main(["service", "install", "--dry-run", "--db", "x.db"]) == 0
    assert calls[0][0] == "status" and calls[0][1]["dry_run"] is False
    assert calls[1][0] == "install" and calls[1][1]["dry_run"] is True and calls[1][1]["db"] == "x.db"


def test_elsewhere_it_says_what_to_use_instead(monkeypatch):
    monkeypatch.setattr(service, "backend_for", lambda platform=None, run=None: None)
    lines: list[str] = []
    assert service.main("install", db=None, dry_run=False, say=lines.append) == 2
    assert "docker-compose.yml" in said(lines)


def test_a_launchctl_that_prints_less_is_not_read_as_stopped():
    """launchctl's output "is NOT API in any sense at all" (its manual): a process id without a state
    line still means a running job, and no state line at all is said as such, not as stopped."""
    no_state = LAUNCHCTL_PRINT.replace("\tstate = running\n", "").replace("PID", "888")
    state = service.Launchd(lambda cmd: answer(cmd, out=no_state), uid=UID).state()
    assert (state.running, state.pid) == (True, 888)
    bare = "gui/501/local.insiderdesk = {\n\tpath = /x.plist\n}\n"
    state = service.Launchd(lambda cmd: answer(cmd, out=bare), uid=UID).state()
    assert (state.loaded, state.running) == (True, False)
    assert state.summary == "loaded (launchctl did not say whether it runs)"


def test_a_desk_is_taken_as_started_by_its_lock_and_its_terminal(project):
    """When the service manager names no process, the desk holding the lock counts as the new one,
    unless a desk already held the database before the install."""
    plan = service.make_plan(db=None, mac=True)
    quiet = Launchctl(plan.db_path)
    backend = mac(project, quiet)

    def without_pid(cmd):
        result = quiet(cmd)
        if cmd[1] == "print" and result.returncode == 0:
            result = answer(cmd, out=result.stdout.replace(f"\tpid = {quiet.pid}\n", ""))
        return result

    backend.run = without_pid
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 0
    assert "started: the desk is running (process 5151)" in said(lines)


# --- what the review of the first version found -------------------------------------------------------


def test_it_refuses_to_run_as_root(project, monkeypatch):
    """With sudo it would aim launchctl at root's domain and leave root-owned files in the project that
    the person's own desk could not use later."""
    monkeypatch.setattr(service, "_euid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "me")
    for action in ("install", "status", "uninstall"):
        lines: list[str] = []
        assert service.main(action, db=None, dry_run=False, say=lines.append) == 2
        assert "without sudo" in said(lines)
    monkeypatch.delenv("SUDO_USER")  # logged in as root: there is no sudo to leave out
    lines = []
    assert service.main("install", db=None, dry_run=False, say=lines.append) == 2
    assert "as an ordinary user, not as root" in said(lines) and "sudo" not in said(lines)
    assert "Docker" in said(lines)
    assert not (project / "var").exists()
    assert not (project.parent / "Library").exists() and not (project.parent / ".config").exists()


def test_files_the_desk_cannot_use_stop_the_install_and_say_how_to_fix_them(project, monkeypatch):
    plan = service.make_plan(db=None, mac=True)
    plan.log_path.parent.mkdir(parents=True)
    plan.log_path.write_text("")
    plan.db_path.write_bytes(b"")
    blocked = {plan.log_path, plan.db_path}
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) not in blocked)
    launchctl = Launchctl(plan.db_path)
    backend = mac(project, launchctl)
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 2
    text = said(lines)
    assert "cannot install yet" in text and str(plan.log_path) in text and str(plan.db_path) in text
    assert 'sudo chown "$(id -un)"' in text
    assert not backend.path.exists() and launchctl.verbs() == []


def test_a_failed_restart_keeps_the_service_file_and_says_how_to_remove_it(project):
    plan = service.make_plan(db=None, mac=True)
    plan.log_path.parent.mkdir(parents=True)
    lock_file(plan.db_path).write_text("4242\n")
    refused = (5, "", "Bootstrap failed: 5: Input/output error\n")
    launchctl = Launchctl(plan.db_path, pid=4242, bootstrap=refused)
    backend = mac(project, launchctl)
    backend.path.parent.mkdir(parents=True)
    backend.path.write_bytes(backend.render(plan))  # installed before
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 1
    text = said(lines)
    assert backend.path.exists()
    assert "stays in place" in text and "insiderdesk service uninstall" in text
    assert "Login Items & Extensions" in text  # a switch turned off there keeps launchd from loading it


def test_a_relative_settings_folder_reaches_the_service_as_an_absolute_path(project, tmp_path, monkeypatch):
    typed_in = tmp_path / "elsewhere"
    typed_in.mkdir()
    monkeypatch.chdir(typed_in)
    monkeypatch.setenv("INSIDERDESK_HOME", "conf")
    plan = service.make_plan(db=None, mac=True)
    assert plan.environment["INSIDERDESK_HOME"] == str(typed_in / "conf")


def test_a_dry_run_takes_no_lock_and_makes_no_lock_file(project):
    plan = service.make_plan(db=None, mac=True)
    plan.db_path.parent.mkdir(parents=True)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append, dry_run=True) == 0
    assert not lock_file(plan.db_path).exists()
    # A desk killed by a signal leaves its process id in the file, and the number may by now be another
    # process's (this one's, here): with no lock held, no desk is named.
    lock_file(plan.db_path).write_text(f"{os.getpid()}\n")
    lines.clear()
    service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append, dry_run=True)
    assert "Another desk" not in said(lines)
    other = DeskLock(plan.db_path)
    assert other.acquire()  # a desk that runs: it holds the lock
    try:
        lines.clear()
        service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append, dry_run=True)
        assert lock_file(plan.db_path).read_text() == f"{os.getpid()}\n"  # the dry run wrote nothing
    finally:
        other.release()
    assert f"Another desk is running on this database (process {os.getpid()})" in said(lines)


def test_a_busy_desk_names_the_service_once_one_is_installed(project, monkeypatch, capsys):
    from insiderdesk.engine import DeskBusy

    monkeypatch.setattr(config.sys, "argv", ["insiderdesk", "run"])
    db = project / "var" / "insiderdesk.db"
    launchctl = Launchctl(db)
    backend = mac(project, launchctl)
    monkeypatch.setattr(service, "backend_for", lambda platform=None, run=None: backend)
    settings = types.SimpleNamespace(port=8765)
    assert cli._desk_busy(DeskBusy(db, 77), settings) == 2
    text = capsys.readouterr().out
    assert "service" not in text  # none installed
    # The desk in the way serves its terminal on the usual port: a view beside it needs another.
    assert "`insiderdesk serve --port 8766` for a read-only view beside it" in text
    backend.path.parent.mkdir(parents=True)
    backend.path.write_text("installed\n")
    cli._desk_busy(DeskBusy(db, 77), settings)  # installed, but not running
    text = capsys.readouterr().out
    assert "It may be the background service" in text and "insiderdesk service uninstall" in text
    assert "starts it again" in text
    launchctl.loaded, launchctl.pid = True, 77  # the service's desk is the one in the way
    cli._desk_busy(DeskBusy(db, 77), settings)
    text = capsys.readouterr().out
    assert "It is the background service: `insiderdesk service uninstall` stops it" in text
    launchctl.pid = 78  # the service runs, but another desk holds the database
    cli._desk_busy(DeskBusy(db, 77), types.SimpleNamespace(port=65535))
    text = capsys.readouterr().out
    assert "It may be the background service" in text and "serve --port 65534`" in text


def test_a_view_beside_a_busy_desk_opens_the_same_database(project, monkeypatch, capsys):
    """A desk started with --db suggests a view of that same database, not of the usual one."""
    from insiderdesk.engine import DeskBusy

    db = project.parent / "data" / "my desk.db"
    backend = mac(project, Launchctl(db))
    monkeypatch.setattr(service, "backend_for", lambda platform=None, run=None: backend)
    view = f"`insiderdesk serve --port 8766 --db {shlex.quote(str(db))}` for a read-only view beside it"
    for argv in (["insiderdesk", "run", "--db", str(db)], ["insiderdesk", "once", f"--db={db}"]):
        monkeypatch.setattr(config.sys, "argv", argv)
        cli._desk_busy(DeskBusy(db, 77), types.SimpleNamespace(port=8765))
        assert view in capsys.readouterr().out
    monkeypatch.setattr(config.sys, "argv", ["insiderdesk", "run"])
    cli._desk_busy(DeskBusy(db, 77), types.SimpleNamespace(port=8765))
    assert "`insiderdesk serve --port 8766` for a read-only view beside it" in capsys.readouterr().out


def test_the_services_own_desk_does_not_point_at_the_service(project, monkeypatch, capsys):
    """Refused by a desk opened by hand, the service's desk writes into its log, and install and
    status show that log: there it must not say that the service is the desk in the way."""
    from insiderdesk.engine import DeskBusy

    def no_service_manager(platform=None, run=None):
        raise AssertionError("the service's own desk does not ask the service manager about itself")

    monkeypatch.setattr(service, "backend_for", no_service_manager)
    monkeypatch.setenv(service.SERVICE_MARK, "1")
    settings = types.SimpleNamespace(port=8765)
    assert cli._desk_busy(DeskBusy(project / "var" / "insiderdesk.db", 77), settings) == 2
    text = capsys.readouterr().out
    assert "This is the background service's desk" in text and "Control-C" in text
    assert "uninstall" not in text and "serve" not in text


def test_a_service_set_up_before_the_mark_still_knows_its_own_desk(project, monkeypatch, capsys):
    """A service installed by an earlier version starts its desk without the mark: the service manager
    naming this very process tells the same."""
    from insiderdesk.engine import DeskBusy

    db = project / "var" / "insiderdesk.db"
    launchctl = Launchctl(db, pid=os.getpid())
    backend = mac(project, launchctl)
    backend.path.parent.mkdir(parents=True)
    backend.path.write_text("installed\n")
    monkeypatch.setattr(service, "backend_for", lambda platform=None, run=None: backend)
    assert cli._desk_busy(DeskBusy(db, 77), types.SimpleNamespace(port=8765)) == 2
    text = capsys.readouterr().out
    assert "This is the background service's desk" in text
    assert "uninstall" not in text and "serve" not in text


def test_a_folder_outside_the_home_folder_is_never_handed_to_chown(project, tmp_path, monkeypatch):
    elsewhere = tmp_path / "system"
    elsewhere.mkdir()
    plan = service.make_plan(db=str(elsewhere / "desk.db"), mac=True)
    # You may look into it, but not write there: it holds no database, so another place is enough.
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != elsewhere or not mode & os.W_OK)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    text = said(lines)
    assert "cannot install yet" in text and str(elsewhere) in text
    assert "chown" not in text and "Point --db or INSIDERDESK_DB at a file in a folder of your own" in text


def test_a_closed_folder_outside_the_home_folder_may_hold_records_and_they_are_copied(
    project, tmp_path, monkeypatch
):
    """A folder you cannot even look into may hold a database: its records are copied into a new folder
    of your own, and only the copies are made yours."""
    elsewhere = tmp_path / "system"
    elsewhere.mkdir()
    plan = service.make_plan(db=str(elsewhere / "desk.db"), mac=True)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != elsewhere)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    text = said(lines)
    assert f'chown "$(id -un)" {elsewhere}' not in text and "chown -R" not in text
    assert "The database there may hold the desk's records" in text
    assert (
        f"  rmdir ~/insiderdesk-data 2>/dev/null; mkdir ~/insiderdesk-data && sudo sh -c '{service._COPY}' sh "
        f'{shlex.quote(str(plan.db_path))} ~/insiderdesk-data/desk.db && sudo chown "$(id -un)" '
        "~/insiderdesk-data/desk.db*" in text
    )
    assert "If that says there is no database there, there are no records to keep" in text
    assert text.endswith(
        "Then install again with --db pointing at the copy: "
        "`insiderdesk service install --db ~/insiderdesk-data/desk.db`."
    )


# --- what the second review found ---------------------------------------------------------------------


def notes_of(project: Path, plan: service.Plan) -> list[str]:
    lines: list[str] = []
    service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append, dry_run=True)
    return [line for line in lines if line.startswith("note:")]


def test_a_folder_a_sudo_run_left_closed_is_given_back_with_all_that_is_in_it(project, monkeypatch):
    """After a first `sudo .venv/bin/insiderdesk run`, var/ is root's with mode 0700: what is inside
    cannot even be looked at from here, so one `chown -R` gives back the folder and all in it at once."""
    plan = service.make_plan(db=None, mac=True)
    var = plan.db_path.parent
    var.mkdir(parents=True)
    plan.db_path.write_bytes(b"")
    real_stat = service._stat

    def as_after_sudo(path):
        path = Path(path)
        if var in path.parents:
            return None  # inside a folder you cannot look into
        return (
            types.SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o700) if path == var else real_stat(path)
        )

    monkeypatch.setattr(service, "_stat", as_after_sudo)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != var)
    launchctl = Launchctl(plan.db_path)
    backend = mac(project, launchctl)
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 2
    text = said(lines)
    assert f"  {var} (belongs to root)" in text
    assert "Make it yours again: A run with sudo most likely made it." in text
    assert f'  sudo chown -R "$(id -un)" {shlex.quote(str(var))}' in text
    assert not backend.path.exists() and launchctl.verbs() == []


def test_a_database_a_sudo_run_left_to_root_is_given_back_in_one_sentence(project, monkeypatch):
    """What `run`, `stats` and doctor say when the database cannot be opened: the same cause and the same
    command as an install, in one sentence. var/ left closed is given back whole; a database file of
    root's in a folder of yours alone; two things of root's are named together."""
    var = project / "var"
    var.mkdir()
    db = var / "insiderdesk.db"
    db.write_bytes(b"")
    real_stat = service._stat
    owners: dict[Path, int] = {}
    closed: set[Path] = set()

    def as_after_sudo(path):
        path = Path(path)
        if any(folder in path.parents and folder in closed for folder in owners):
            return None  # inside a folder you cannot look into
        info = owned_by_me(real_stat(path))
        if path in owners and info is not None:
            mode = (info.st_mode & ~0o777) | (0o700 if path in closed else 0o644)
            return types.SimpleNamespace(st_uid=owners[path], st_mode=mode)
        return info

    monkeypatch.setattr(service, "_stat", as_after_sudo)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) not in owners)
    owners[var] = 0
    closed.add(var)
    assert service.unusable_database(db) == (
        f"cannot open the database {db}: {var} belongs to root. A run with sudo most likely made it: make it "
        f'yours again with `sudo chown -R "$(id -un)" {var}`, then try again.'
    )
    owners.clear()
    closed.clear()
    owners[db] = 0
    assert service.unusable_database(db) == (
        f"cannot open the database {db}: it belongs to root. A run with sudo most likely made it: make it "
        f'yours again with `sudo chown "$(id -un)" {db}`, then try again.'
    )
    owners[Path(f"{db}-wal")] = 0
    Path(f"{db}-wal").write_bytes(b"")
    assert service.unusable_database(db) == (
        f"cannot open the database {db}: {db} and {db}-wal belong to root. A run with sudo most likely made "
        f'them: make them yours again with `sudo chown "$(id -un)" {db} {db}-wal`, then try again.'
    )
    owners.clear()
    owners[db] = ME + 1  # someone else's, not root's: chown still, but no word about sudo
    words = service.unusable_database(db)
    assert words is not None and "sudo most likely" not in words
    assert words.endswith(f'Make it yours again with `sudo chown "$(id -un)" {db}`, then try again.')
    owners.clear()
    assert service.unusable_database(db) is None  # nothing it needs is closed: the store's own words stand


def test_a_database_closed_to_you_elsewhere_is_copied_never_left_behind(project, tmp_path, monkeypatch):
    """Root's database outside your home folder is not taken over: its records are copied into a folder
    of your own, and the desk is pointed at the copy. A closed folder may hold them; an open folder with
    no database in it holds nothing, and another file is all it takes."""
    srv = tmp_path / "srv"
    srv.mkdir()
    db = srv / "desk.db"
    db.write_bytes(b"")
    real_stat = service._stat
    hidden: set[Path] = set()

    def roots(path):
        path = Path(path)
        if any(folder in path.parents for folder in hidden):
            return None
        info = real_stat(path)
        if info is not None and (path == srv or srv in path.parents):
            return types.SimpleNamespace(st_uid=0, st_mode=info.st_mode)
        return owned_by_me(info) if project.parent in path.parents else info  # the folders around: not yours

    monkeypatch.setattr(service, "_stat", roots)

    def access(path, mode):  # root's folder and file, 0755 and 0644: you may look, not write
        path = Path(path)
        if not (path == srv or srv in path.parents):
            return True
        return not hidden and not mode & os.W_OK

    monkeypatch.setattr(service, "_access", access)
    _, copy, command = service._copy_records(db, project.parent)
    words = service.unusable_database(db)
    expected = (
        f"cannot open the database {db}: {srv} and {db} belong to root. The database holds the desk's records: "
        "to keep them, copy it, with the -wal and -shm files beside it, into a new folder of your own while no "
        f"desk runs on it, make the copies yours, and point --db or INSIDERDESK_DB at the copy, {copy}: "
        f"`{command}`."
    )
    assert words == expected
    assert copy == "~/insiderdesk-data/desk.db" and "chown -R" not in words
    hidden.add(srv)  # a folder closed to you: what is in it cannot be seen
    words = service.unusable_database(db)
    assert words is not None and words.startswith(f"cannot open the database {db}: {srv} belongs to root. ")
    assert "The database may hold the desk's records" in words
    assert words.endswith(
        "If that says there is no database there, there are no records to keep: choose any file in a folder of "
        "your own."
    )
    hidden.clear()
    db.unlink()
    assert service.unusable_database(db) == (
        f"cannot open the database {db}: {srv} belongs to root. Point --db or INSIDERDESK_DB at a file in a "
        "folder of your own."
    )
    # In a folder of your own, root's folder is given back with chown, and the database in it with it.
    db.write_bytes(b"")
    monkeypatch.setattr(
        service, "_stat", lambda path: roots(path) if Path(path) != tmp_path else owned_by_me(real_stat(path))
    )
    assert service.unusable_database(db) == (
        f"cannot open the database {db}: {srv} and {db} belong to root. A run with sudo most likely made them: "
        f'make them yours again with `sudo chown "$(id -un)" {srv} {db}`, then try again.'
    )


def test_a_database_in_a_file_or_on_a_read_only_disk_is_said_so(project, monkeypatch):
    """A file where the database's folder should be holds no database: another file is the way. A disk
    mounted read-only: the records are copied off it, or, with none there, another file is used."""
    var = project / "var"
    var.write_text("not a folder\n")
    monkeypatch.setattr(
        service, "_stat", lambda path: owned_by_me(service.os.stat(path)) if os.path.lexists(path) else None
    )
    db = var / "insiderdesk.db"
    assert service.unusable_database(db) == (
        f"cannot open the database {db}: {var} is a file, where a folder is needed. Point --db or "
        "INSIDERDESK_DB at a file in a folder instead."
    )
    var.unlink()
    var.mkdir()
    db.write_bytes(b"")
    monkeypatch.setattr(service.os, "statvfs", lambda path: types.SimpleNamespace(f_flag=os.ST_RDONLY))
    assert service.unusable_database(db) == (
        f"cannot open the database {db}: it is on a disk that is read-only here. Copy it, with the -wal and -shm "
        "files beside it, into a folder of your own, and point --db or INSIDERDESK_DB at the copy."
    )
    db.unlink()
    assert service.unusable_database(db) == (
        f"cannot open the database {db}: its folder is on a disk that is read-only here. Point --db or "
        "INSIDERDESK_DB at a file in a folder of your own."
    )


def test_your_own_files_that_are_closed_to_you_are_opened_with_chmod(project, monkeypatch):
    """chown changes nothing on what is already yours: a file of yours you cannot write is opened with
    chmod, without sudo."""
    monkeypatch.setattr(service, "_euid", lambda: os.stat(project).st_uid)  # the files here are yours
    plan = service.make_plan(db=None, mac=True)
    plan.log_path.parent.mkdir(parents=True)
    plan.db_path.write_bytes(b"")
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != plan.db_path)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    text = said(lines)
    assert f"  {plan.db_path} (yours, but closed to you)" in text
    assert f"  chmod u+rwX {shlex.quote(str(plan.db_path))}" in text
    assert "chown" not in text and "sudo" not in text


def test_a_database_behind_a_symbolic_link_is_checked_where_it_really_is(project, tmp_path, monkeypatch):
    """SQLite follows the link and keeps its -wal and -shm files beside the real file, and the desk
    keeps its lock there: those must be usable. A folder outside the home folder is never handed to
    chown, even when a link in the home folder leads there."""
    elsewhere = tmp_path / "system"
    elsewhere.mkdir()
    real = elsewhere / "desk.db"
    real.write_bytes(b"")
    Path(f"{real}-wal").write_bytes(b"")
    plan = service.make_plan(db=None, mac=True)
    plan.db_path.parent.mkdir(parents=True)
    plan.db_path.symlink_to(real)
    closed = {real, Path(f"{real}-wal")}
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(os.path.realpath(path)) not in closed)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    text = said(lines)
    assert f"  {real} (" in text and f"  {real}-wal (" in text and f"  {plan.db_path} (" not in text
    assert f'chown "$(id -un)" {real}' not in text and "chown -R" not in text  # never taken over
    # It holds the records: pointing elsewhere alone would start again from an empty database.
    assert "The database there holds the desk's records" in text
    assert (
        f"  rmdir ~/insiderdesk-data 2>/dev/null; mkdir ~/insiderdesk-data && sudo sh -c '{service._COPY}' sh "
        f'{shlex.quote(str(real))} ~/insiderdesk-data/desk.db && sudo chown "$(id -un)" '
        "~/insiderdesk-data/desk.db*" in text
    )
    assert "If that says there is no database there" not in text  # it is known to be there
    assert text.endswith(
        "Then set INSIDERDESK_DB=~/insiderdesk-data/desk.db in ~/desk/.env, and install again."
    )


def test_a_service_folder_you_cannot_write_stops_the_install_before_anything_is_made(project, monkeypatch):
    """~/Library/LaunchAgents left to root: the agent cannot be written there, and that is said before
    the log is made or launchctl is asked, not as a traceback."""
    plan = service.make_plan(db=None, mac=True)
    launchctl = Launchctl(plan.db_path)
    backend = mac(project, launchctl)
    agents = backend.path.parent
    agents.mkdir(parents=True)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != agents)
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 2
    text = said(lines)
    assert f"  {agents} (belongs to " in text
    assert f'  sudo chown "$(id -un)" {shlex.quote(str(agents))}' in text
    assert "chown -R" not in text  # it holds other programs' agents too: the folder alone is given back
    assert not (project / "var").exists() and launchctl.verbs() == []
    agents.rmdir()  # not there yet: the folder it would be made in is checked
    library = agents.parent
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != library)
    lines.clear()
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 2
    assert f"  {library} (belongs to " in said(lines) and not agents.exists()


def test_a_database_folder_still_to_be_made_is_checked_where_it_would_be_made(project, tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    plan = service.make_plan(db=str(shared / "desks" / "desk.db"), mac=True)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != shared)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    assert f"  {shared} (" in said(lines) and not (shared / "desks").exists()


def test_a_write_that_fails_anyway_is_said_plainly(project, monkeypatch):
    """What the check cannot foresee, such as a full disk, ends in one sentence, not a traceback."""

    def full(path, data, mode=0o644):
        raise OSError(errno.ENOSPC, "No space left on device", str(path))

    monkeypatch.setattr(service, "_write", full)
    plan = service.make_plan(db=None, mac=True)
    launchctl = Launchctl(plan.db_path)
    backend = mac(project, launchctl)
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append, answers=lambda url: True) == 1
    assert f"could not install the service: No space left on device ({backend.path})." in said(lines)
    assert launchctl.verbs() == []


def test_a_service_file_that_cannot_be_put_in_place_leaves_no_half_written_file(tmp_path, monkeypatch):
    def refuse(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(service.os, "replace", refuse)
    with pytest.raises(OSError):
        service._write(tmp_path / "local.insiderdesk.plist", b"<plist/>")
    assert list(tmp_path.iterdir()) == []


def test_launchctls_advice_to_run_it_as_root_is_left_out(project):
    """launchctl may add "Try re-running the command as root": the service refuses root, and as root it
    would be set up for root, so that line is not passed on."""
    plan = service.make_plan(db=None, mac=True)
    refused = (
        5,
        "",
        "Bootstrap failed: 5: Input/output error\nTry re-running the command as root for richer errors.\n",
    )
    lines: list[str] = []
    launchctl = Launchctl(plan.db_path, bootstrap=refused)
    assert service.install(mac(project, launchctl), plan, say=lines.append, answers=lambda url: True) == 1
    text = said(lines)
    assert (
        "could not start the service: Bootstrap failed: 5: Input/output error. Run `insiderdesk service "
        "install` once more, as yourself (not with sudo)" in text
    )
    assert "as root" not in text and "not over ssh" not in text


def test_over_ssh_a_failed_start_says_to_install_at_the_mac_itself(project, monkeypatch):
    """Over ssh launchctl may answer 5 as well as 125: either way the Mac's own Terminal is needed."""
    monkeypatch.setenv("SSH_CONNECTION", "192.0.2.1 50000 192.0.2.2 22")
    plan = service.make_plan(db=None, mac=True)
    launchctl = Launchctl(plan.db_path, bootstrap=(5, "", "Bootstrap failed: 5: Input/output error\n"))
    lines: list[str] = []
    service.install(mac(project, launchctl), plan, say=lines.append, answers=lambda url: True)
    assert "run this in Terminal on the Mac, not over ssh" in said(lines)


def test_a_git_folder_above_the_guarded_folder_is_not_taken_for_the_project(project, monkeypatch):
    """A home folder kept in git, and a ~/Documents that is a repository: the note must not say to move
    the home folder, or ~/Documents into the home folder. The project is the desk's own folder then."""
    home = project.parent
    (home / ".git").mkdir()
    (home / "Documents" / ".git").mkdir(parents=True)
    guarded = home / "Documents" / "insiderdesk"
    guarded.mkdir()
    (guarded / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\n")
    monkeypatch.setattr(config, "PROJECT_DIR", guarded)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [guarded / ".env"])
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1
    assert (
        f"move the whole project ({guarded}) into your home folder, for example to ~/insiderdesk." in notes[0]
    )
    assert "`cd ~/insiderdesk && " in notes[0]


def test_project_files_lying_loose_in_a_guarded_folder_go_into_a_folder_of_their_own(project, monkeypatch):
    loose = project.parent / "Downloads"
    loose.mkdir()
    (loose / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\n")
    monkeypatch.setattr(config, "PROJECT_DIR", loose)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [loose / ".env"])
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1  # the database is in there too: one note says it all
    assert (
        "move the project's files out of ~/Downloads into a folder of their own, its var folder with the "
        "database too, for example to ~/insiderdesk." in notes[0]
    )
    assert "`cd ~/insiderdesk && " in notes[0]


def test_a_database_beside_loose_project_files_is_not_taken_to_move_with_them(project, monkeypatch):
    """Loose files in a guarded folder: only the desk's own var folder surely goes along. A database
    elsewhere in that folder gets a note of its own, which comes first: followed in the order printed,
    the records are in their new place before the service is set up there."""
    loose = project.parent / "Downloads"
    loose.mkdir()
    (loose / "old.db").write_bytes(b"")
    (loose / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\nINSIDERDESK_DB=old.db\n")
    monkeypatch.setattr(config, "PROJECT_DIR", loose)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [loose / ".env"])
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 2
    assert notes[0].startswith(f"note: The database ({loose / 'old.db'}) is inside ~/Downloads")
    assert (
        f"`rmdir ~/insiderdesk-data 2>/dev/null; mkdir ~/insiderdesk-data && insiderdesk service uninstall && mv {loose / 'old.db'}* "
        "~/insiderdesk-data/`, then set INSIDERDESK_DB=~/insiderdesk-data/old.db in ~/Downloads/.env"
        in notes[0]
    )
    assert "its var folder" not in notes[1]
    assert (
        "Once the database is moved as the note above says, run `insiderdesk service uninstall`" in notes[1]
    )


@pytest.mark.parametrize(
    "drive", ["Library/CloudStorage/Dropbox", "Library/Mobile Documents/com~apple~CloudDocs"]
)
def test_a_cloud_drive_is_never_taken_for_the_project(project, monkeypatch, drive):
    """Files lying loose at the top of a cloud drive: the note must not say to move the drive itself."""
    loose = project.parent / drive
    loose.mkdir(parents=True)
    (loose / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\n")
    monkeypatch.setattr(config, "PROJECT_DIR", loose)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [loose / ".env"])
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1 and "move the whole project" not in notes[0]
    assert f"move the project's files out of ~/{drive} into a folder of their own" in notes[0]
    inside = loose / "insiderdesk"  # in a folder of its own on the drive: that folder is the project
    inside.mkdir()
    (inside / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\n")
    monkeypatch.setattr(config, "PROJECT_DIR", inside)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [inside / ".env"])
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert (
        f"move the whole project ({inside}) into your home folder, for example to ~/insiderdesk." in notes[0]
    )


def test_a_database_already_in_a_guarded_folder_is_moved_with_its_side_files(project):
    """Pointing --db somewhere new, and nothing more, would start the desk again on an empty database."""
    desktop = project.parent / "Desktop"
    desktop.mkdir()
    (desktop / "desk.db").write_bytes(b"")
    notes = notes_of(project, service.make_plan(db=str(desktop / "desk.db"), mac=True))
    assert len(notes) == 1
    db = shlex.quote(str(desktop / "desk.db"))
    # The service lets go of it first, and comes back on it at its new place.
    assert (
        f"The database ({desktop / 'desk.db'}) is inside ~/Desktop, which macOS keeps background programs "
        "out of" in notes[0]
    )
    assert (
        "To move it, with the files beside it that start with its name, into a new folder ~/insiderdesk-data: "
        f"`rmdir ~/insiderdesk-data 2>/dev/null; mkdir ~/insiderdesk-data && insiderdesk service uninstall && mv {db}* ~/insiderdesk-data/ && "
        "insiderdesk service install --db ~/insiderdesk-data/desk.db`." in notes[0]
    )
    (project / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\nINSIDERDESK_DB={desktop / 'desk.db'}\n")
    notes = notes_of(project, service.make_plan(db=None, mac=True))  # named in the .env instead
    assert (
        "~/insiderdesk-data/`, then set INSIDERDESK_DB=~/insiderdesk-data/desk.db in ~/desk/.env and run "
        "`insiderdesk service install`." in notes[0]
    )


def moving_steps(note: str) -> str:
    """The note's command, with the desk's own commands left out: what the shell does with the files."""
    command = note.split("`")[1]
    command = command.replace("insiderdesk service uninstall", "true")
    return command.split(" && insiderdesk service install", 1)[0]


def test_the_move_command_takes_the_database_and_its_side_files(project, tmp_path):
    """What the note says to run moves the database with its -wal and -shm files and the lock, all
    together, into a folder it makes: one that is there already stops it before anything is moved, so
    it never puts a database beside, or over, another one."""
    home = project.parent
    folder = home / "Desktop" / "my desk"
    folder.mkdir(parents=True)
    for name in ("desk.db", "desk.db-wal", "desk.db-shm", "desk.db.lock", "desk.log"):
        (folder / name).write_text(name)
    plan = service.make_plan(db=str(folder / "desk.db"), mac=True)
    steps = moving_steps(notes_of(project, plan)[0])
    assert (
        steps.startswith("rmdir ~/insiderdesk-data 2>/dev/null; mkdir ~/insiderdesk-data && true && mv ")
        and "-i" not in steps.split()
    )
    run = {"env": {**os.environ, "HOME": str(home)}, "stdin": subprocess.DEVNULL, "capture_output": True}
    assert subprocess.run(["bash", "-c", steps], **run).returncode == 0
    moved = sorted(path.name for path in (home / "insiderdesk-data").iterdir())
    assert moved == ["desk.db", "desk.db-shm", "desk.db-wal", "desk.db.lock"]
    assert sorted(path.name for path in folder.iterdir()) == ["desk.log"]
    # The same command once more, with a new database where the old one was: nothing moves now.
    for name in ("desk.db", "desk.db-wal"):
        (folder / name).write_text(f"new {name}")
    assert subprocess.run(["bash", "-c", steps], **run).returncode != 0
    assert (home / "insiderdesk-data" / "desk.db").read_text() == "desk.db"
    assert (folder / "desk.db-wal").read_text() == "new desk.db-wal"
    # The next install names a folder that is not there yet.
    assert "~/insiderdesk-data-2/" in moving_steps(notes_of(project, plan)[0])


def test_the_copy_command_keeps_the_records_of_a_database_you_cannot_use(project, tmp_path, monkeypatch):
    """The copy that the advice for a database outside the home folder gives: the database with its side
    files, into a new folder of your own (run here without sudo, which the suite does not need)."""
    home = project.parent
    elsewhere = tmp_path / "system"
    elsewhere.mkdir()
    for name in ("desk.db", "desk.db-wal", "desk.db-shm"):
        (elsewhere / name).write_text(name)
    plan = service.make_plan(db=str(elsewhere / "desk.db"), mac=True)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != elsewhere)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    (line,) = [line.strip() for line in lines if line.startswith("  rmdir ")]
    run = {"env": {**os.environ, "HOME": str(home)}, "stdin": subprocess.DEVNULL, "capture_output": True}
    assert subprocess.run(["bash", "-c", line.replace("sudo ", "")], **run).returncode == 0
    copied = sorted(path.name for path in (home / "insiderdesk-data").iterdir())
    assert copied == ["desk.db", "desk.db-shm", "desk.db-wal"]
    assert sorted(path.name for path in elsewhere.iterdir()) == copied  # copied, not moved
    assert (
        subprocess.run(["bash", "-c", line.replace("sudo ", "")], **run).returncode != 0
    )  # never over a copy


def test_a_settings_folder_in_a_guarded_folder_is_pointed_out(project, monkeypatch):
    settings_home = project.parent / "Documents" / "desk-settings"
    settings_home.mkdir(parents=True)
    monkeypatch.setenv("INSIDERDESK_HOME", str(settings_home))
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1 and f"INSIDERDESK_HOME ({settings_home}) is inside ~/Documents" in notes[0]
    assert f"or remove INSIDERDESK_HOME and put the settings in {project / '.env'}" in notes[0]
    # The service keeps the value it was installed with, and a Terminal window keeps the old one.
    assert "install again from a new Terminal window" in notes[0]


def test_a_reinstall_is_seen_through_when_launchctl_names_no_process(project):
    """launchctl's output is no API: when it names no process, the desk that held the database before
    the install (here the old service desk) is not taken for the new one, nor said to be in a Terminal
    window for certain, and a new process holding the database is the new desk."""
    plan = service.make_plan(db=None, mac=True)
    plan.log_path.parent.mkdir(parents=True)
    quiet = Launchctl(plan.db_path, pid=4242)
    backend = mac(project, quiet)

    def without_pid(cmd):
        result = quiet(cmd)
        if cmd[1] == "print" and result.returncode == 0:
            result = answer(cmd, out=result.stdout.replace(f"\tpid = {quiet.pid}\n", ""))
        return result

    backend.run = without_pid
    old = DeskLock(plan.db_path)
    assert old.acquire()  # the old service desk holds the database until it is booted out
    stop = backend.stop
    backend.stop = lambda: (old.release(), stop())
    lines: list[str] = []
    try:
        code = service.install(backend, plan, say=lines.append, answers=lambda url: True)
    finally:
        old.release()
    text = said(lines)
    assert code == 0 and "started: the desk is running (process 5151)" in text
    assert "Unless it is the service's own" in text and "probably in a Terminal window" not in text


def test_commands_in_messages_are_named_the_way_the_desk_was_started(monkeypatch, tmp_path):
    """The virtual environment is never activated, so a bare `insiderdesk` may not be found: messages
    name the program as it was started, and the bare name only where it finds this same program."""
    program = tmp_path / "desk" / ".venv" / "bin" / "insiderdesk"
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\n")
    monkeypatch.setattr(config.sys, "argv", [str(program), "service", "install"])
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    assert config.program() == str(program)
    monkeypatch.setattr(config.shutil, "which", lambda name: str(program))  # this one is on the PATH
    assert config.program() == "insiderdesk"
    monkeypatch.setattr(config.shutil, "which", lambda name: str(tmp_path / "other" / "insiderdesk"))
    assert config.program() == str(program)  # another one is
    spaced = tmp_path / "my desk" / "insiderdesk"
    spaced.parent.mkdir()
    spaced.write_text("")
    monkeypatch.setattr(config.sys, "argv", [str(spaced)])
    assert config.program() == shlex.quote(str(spaced))  # pasted as it is, it still runs
    for started in ([".venv/bin/python", "-m"], ["/x/.venv/bin/insiderdesk-dev"], [], ["insiderdesk"]):
        monkeypatch.setattr(config.sys, "argv", started)
        assert config.program() == "insiderdesk"


# --- what the third review found ----------------------------------------------------------------------


def guarded_checkout(project: Path, monkeypatch, env: str = "") -> Path:
    """A checkout in ~/Documents, the desk in its insiderdesk folder, as a clone into Documents makes."""
    checkout = project.parent / "Documents" / "gradcafe_data"
    (checkout / ".git").mkdir(parents=True)
    desk = checkout / "insiderdesk"
    desk.mkdir()
    (desk / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\n{env}")
    monkeypatch.setattr(config, "PROJECT_DIR", desk)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [desk / ".env"])
    return desk


def again_of(note: str) -> str:
    return note.split("install from there: `", 1)[1].split("`", 1)[0]


def test_the_command_after_a_move_keeps_the_database_the_desk_was_given(project, tmp_path, monkeypatch):
    """Installed with --db, the service set up again after the move must use the same records: at their
    new place when they moved with the project, where they are when they did not."""
    desk = guarded_checkout(project, monkeypatch)
    inside = desk / "data" / "my desk.db"
    notes = notes_of(project, service.make_plan(db=str(inside), mac=True))
    assert len(notes) == 1  # the database moves with the project: no note of its own
    assert (
        notes[0].startswith("note: The desk is inside ~/Documents") and "service uninstall`, then" in notes[0]
    )
    python = "python{}.{}".format(*os.sys.version_info[:2])
    assert again_of(notes[0]) == (
        f"cd ~/gradcafe_data/insiderdesk && {python} -m venv --clear .venv && .venv/bin/pip install -e . "
        "&& .venv/bin/insiderdesk service install --db ~/'gradcafe_data/insiderdesk/data/my desk.db'"
    )
    outside = tmp_path / "data" / "desk.db"
    notes = notes_of(project, service.make_plan(db=str(outside), mac=True))
    assert again_of(notes[0]).endswith(f"service install --db {outside}")
    notes = notes_of(project, service.make_plan(db=None, mac=True))  # the usual place, in the project
    assert again_of(notes[0]).endswith(".venv/bin/insiderdesk service install")


def test_the_command_after_a_move_follows_the_database_out_of_a_guarded_folder(project, monkeypatch):
    """The project and, apart from it, the database both in a guarded folder: both notes point at the
    same new place for the database, and the database's note comes first, so that the records are in
    their new place before the service is set up there."""
    guarded_checkout(project, monkeypatch)
    other = project.parent / "Documents" / "desk.db"
    other.write_bytes(b"")
    notes = notes_of(project, service.make_plan(db=str(other), mac=True))
    assert len(notes) == 2
    assert notes[0].startswith(f"note: The database ({other}) is inside ~/Documents")
    assert notes[0].endswith("insiderdesk service install --db ~/insiderdesk-data/desk.db`.")
    assert (
        "Once the database is moved as the note above says, run `insiderdesk service uninstall`" in notes[1]
    )
    assert again_of(notes[1]).endswith("service install --db ~/insiderdesk-data/desk.db")


def test_a_database_named_with_its_full_path_in_the_env_file_is_pointed_out_after_a_move(
    project, monkeypatch
):
    desk = project.parent / "Documents" / "gradcafe_data" / "insiderdesk"
    guarded_checkout(project, monkeypatch, env=f"INSIDERDESK_DB={desk / 'var' / 'desk.db'}\n")
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1
    # Said before the command that installs again, which would otherwise start on the old place.
    assert (
        "for example to ~/gradcafe_data, and set INSIDERDESK_DB=~/gradcafe_data/insiderdesk/var/desk.db in "
        "~/gradcafe_data/insiderdesk/.env: the one there now names the old place. A .venv does not survive"
        in notes[0]
    )
    assert "--db" not in again_of(notes[0])


def test_a_database_reached_through_a_link_is_checked_where_it_really_is(project):
    """The desk follows links: a database that leads into a guarded folder is in it, and a link in a
    guarded folder leading out of it needs only the file's own path."""
    documents = project.parent / "Documents"
    documents.mkdir()
    real = documents / "desk.db"
    real.write_bytes(b"")
    var = project / "var"
    var.mkdir()
    (var / "insiderdesk.db").symlink_to(real)
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1
    assert notes[0].startswith(
        f"note: The database ({var / 'insiderdesk.db'}, which leads to {real}) is inside ~/Documents"
    )
    assert f" && mv {real}* ~/insiderdesk-data/`" in notes[0]
    desktop = project.parent / "Desktop"
    desktop.mkdir()
    outside = project.parent / "data" / "desk.db"
    outside.parent.mkdir()
    outside.write_bytes(b"")
    (desktop / "desk.db").symlink_to(outside)
    notes = notes_of(project, service.make_plan(db=str(desktop / "desk.db"), mac=True))
    assert len(notes) == 1
    assert "is reached through ~/Desktop, which macOS keeps" in notes[0]
    assert notes[0].endswith(f"`insiderdesk service install --db {outside}`.")
    assert "mv " not in notes[0]  # nothing to move: the file itself is outside


def test_a_settings_folder_in_a_guarded_folder_is_pointed_out_beside_the_project_and_through_links(
    project, monkeypatch
):
    """Two notes, though both are in ~/Documents: moving the project does not move the settings folder,
    and INSIDERDESK_HOME would still lead there."""
    guarded_checkout(project, monkeypatch)
    settings_home = project.parent / "Documents" / "desk-settings"
    settings_home.mkdir()
    monkeypatch.setenv("INSIDERDESK_HOME", str(settings_home))
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 2 and f"INSIDERDESK_HOME ({settings_home}) is inside ~/Documents" in notes[1]
    link = project.parent / "settings"
    link.symlink_to(settings_home)
    monkeypatch.setenv("INSIDERDESK_HOME", str(link))
    monkeypatch.setattr(config, "PROJECT_DIR", project)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [project / ".env"])
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert notes == [
        next(
            note
            for note in notes
            if note.startswith(f"note: INSIDERDESK_HOME ({link}, which leads to {settings_home})")
        )
    ]


@pytest.mark.parametrize("system", ["launchd", "systemd"])
def test_a_service_file_that_cannot_be_removed_is_said_plainly(project, monkeypatch, system):
    """~/Library/LaunchAgents closed to you: uninstall stops the desk and says what is left, and how to
    remove it, instead of ending in a traceback."""
    plan = service.make_plan(db=None, mac=system == "launchd")
    if system == "launchd":
        manager = Launchctl(plan.db_path, pid=4242)
        backend = mac(project, manager)
    else:
        manager = Systemctl(plan.db_path, project / "unit")
        backend = linux(project, manager)
        manager.unit = backend.path
    backend.path.parent.mkdir(parents=True)
    backend.path.write_bytes(backend.render(plan))
    if system == "systemd":
        manager.loaded = manager.active = True
    real_unlink = Path.unlink

    def refuse(self, missing_ok=False):
        if self == backend.path:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)
    lines: list[str] = []
    assert service.uninstall(backend, say=lines.append) == 1
    text = said(lines)
    assert f"stopped, but could not remove {backend.path}: Permission denied." in text
    assert f"`sudo rm -f {shlex.quote(str(backend.path))}`" in text
    if system == "launchd":
        assert "starts again when you next log in" in text and manager.verbs() == ["bootout"]
    else:
        assert "the service may start again when your user's service manager starts" in text
        assert "systemctl --user daemon-reload" in text
        verbs = [call[2] for call in manager.calls if call[0] == "systemctl" and call[2] != "show"]
        # Stopped first, then switched off all the same.
        assert verbs == ["stop", "disable", "daemon-reload", "reset-failed"]


@pytest.mark.parametrize("system", ["launchd", "systemd"])
def test_uninstall_says_so_when_the_desk_still_runs(project, monkeypatch, system):
    """Uninstall asks the service manager afterwards, and reports what it says, not what was asked for."""
    plan = service.make_plan(db=None, mac=system == "launchd")
    if system == "launchd":
        manager = Launchctl(plan.db_path, pid=4242)

        def stubborn(cmd):
            if cmd[1] == "bootout":
                manager.calls.append(list(cmd))
                return answer(cmd, 5, err="Boot-out failed: 5: Input/output error\n")
            return manager(cmd)

        backend = mac(project, stubborn)
        stop = f"`launchctl bootout gui/{UID}/local.insiderdesk` stops it."
    else:
        manager = Systemctl(plan.db_path, project / "unit")

        def stubborn(cmd):
            if cmd[0] == "systemctl" and cmd[2] in ("stop", "disable"):
                manager.calls.append(list(cmd))
                return answer(cmd, 1, err="Job failed\n")
            return manager(cmd)

        backend = linux(project, stubborn)
        manager.unit = backend.path
        stop = "`systemctl --user stop insiderdesk.service` stops it."
    backend.path.parent.mkdir(parents=True)
    backend.path.write_bytes(backend.render(plan))
    if system == "systemd":
        manager.loaded, manager.active, manager.pid = True, True, 4242
    lines: list[str] = []
    assert service.uninstall(backend, say=lines.append) == 1
    text = said(lines)
    assert "the desk still runs (running, process 4242" in text and stop in text
    assert f"{backend.path} was removed, so once stopped the desk does not start again by itself." in text
    assert "stopped, and removed" not in text


@pytest.mark.parametrize("system", ["launchd", "systemd"])
def test_uninstall_says_so_when_the_service_waits_to_start_the_desk_again(project, system):
    """A desk that keeps failing is mostly not running, between two starts: if the service could not be
    stopped, it starts the desk again by itself, and uninstall must not call it stopped."""
    plan = service.make_plan(db=None, mac=system == "launchd")
    if system == "launchd":
        manager = Launchctl(plan.db_path)
        manager.loaded = True  # loaded, waiting out ThrottleInterval: launchctl names no process

        def stubborn(cmd):
            if cmd[1] == "bootout":
                manager.calls.append(list(cmd))
                return answer(cmd, 5, err="Boot-out failed: 5: Input/output error\n")
            return manager(cmd)

        backend = mac(project, stubborn)
    else:
        unit = project.parent / ".config" / "systemd" / "user" / "insiderdesk.service"

        def stubborn(cmd):
            if cmd[0] == "systemctl" and cmd[2] == "show" and "--property=UnitPath" not in cmd:
                return answer(
                    cmd, out="LoadState=not-found\nActiveState=activating\nSubState=auto-restart\nMainPID=0\n"
                )
            return Systemctl(plan.db_path, unit)(cmd)

        backend = linux(project, stubborn)
    backend.path.parent.mkdir(parents=True)
    backend.path.write_bytes(backend.render(plan))
    lines: list[str] = []
    assert service.uninstall(backend, say=lines.append) == 1
    text = said(lines)
    assert "the service is still loaded (" in text and "starts the desk again by itself" in text
    assert "stopped, and removed" not in text and not backend.path.exists()


def test_uninstall_says_so_when_the_service_manager_cannot_be_asked(project):
    """systemctl --user cannot reach your user's service manager (over su, for instance): the file is
    removed, and nothing is claimed about the desk."""
    plan = service.make_plan(db=None, mac=False)
    backend = linux(project, None)
    backend.path.parent.mkdir(parents=True)
    backend.path.write_bytes(backend.render(plan))
    lines: list[str] = []
    assert service.uninstall(backend, say=lines.append) == 1
    text = said(lines)
    assert (
        "could not ask systemd whether the desk still runs (Failed to connect to bus: No medium found). If it "
        "does, `systemctl --user stop insiderdesk.service` stops it: run that in a login of your own" in text
    )
    assert not backend.path.exists() and "stopped, and removed" not in text
    wants = backend.path.parent / "default.target.wants" / "insiderdesk.service"
    assert not os.path.lexists(wants)


def test_uninstall_removes_the_link_a_failed_disable_left(project):
    """systemctl --user disable could not reach the manager: the link in default.target.wants, which
    would lead nowhere once the unit file is gone, goes too. Another unit's link stays."""
    plan = service.make_plan(db=None, mac=False)
    backend = linux(project, None)
    backend.path.parent.mkdir(parents=True)
    backend.path.write_bytes(backend.render(plan))
    wants = backend.path.parent / "default.target.wants"
    wants.mkdir()
    (wants / "insiderdesk.service").symlink_to(backend.path)
    (wants / "other.service").symlink_to(backend.path.parent / "other.service")  # not ours
    assert service.uninstall(backend, say=[].append) == 1
    assert sorted(path.name for path in wants.iterdir()) == ["other.service"]


def test_uninstall_stops_a_desk_whose_unit_file_is_gone(project):
    """The unit file removed while the desk runs: the manager keeps the unit, "not-found" but active
    (as systemd 255 does). Status shows it, and uninstall stops it, instead of saying nothing is there."""
    plan = service.make_plan(db=None, mac=False)
    backend = linux(project, None)
    manager = Systemctl(plan.db_path, backend.path)
    backend.run = manager
    manager.active, manager.pid = True, 4242  # running, its file never written or since removed
    lines: list[str] = []
    service.status(backend, plan, say=lines.append, answers=lambda url: True)
    text = said(lines)
    assert f"service file   {backend.path} (missing)" in text
    assert "state          running, process 4242, its unit file removed" in text
    lines.clear()
    assert service.uninstall(backend, say=lines.append) == 0
    assert said(lines).startswith(f"insiderdesk service: stopped ({backend.path} was gone already).")
    assert not manager.active


def test_presence_is_taken_for_granted_where_it_cannot_be_told(tmp_path, monkeypatch):
    """A file in a folder closed to you may be there: install and uninstall must not take it for gone."""
    assert service._present(tmp_path) and not service._present(tmp_path / "none")
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    assert service._present(tmp_path / "dangling")  # a link that leads nowhere is there all the same
    (tmp_path / "file").write_text("")
    assert not service._present(tmp_path / "file" / "inside")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    assert not service._present(tmp_path / "loop" / "inside")

    def refuse(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(service.os, "lstat", refuse)
    assert service._present(tmp_path / "closed" / "local.insiderdesk.plist")


def test_records_in_a_folder_that_is_not_yours_are_copied_even_when_only_the_folder_is_closed(
    project, tmp_path, monkeypatch
):
    """The database itself usable, its folder not (the lock and the -wal file are made there): the
    records are copied to a folder of your own all the same."""
    elsewhere = tmp_path / "system"
    elsewhere.mkdir()
    (elsewhere / "desk.db").write_bytes(b"")
    plan = service.make_plan(db=str(elsewhere / "desk.db"), mac=True)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != elsewhere)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    text = said(lines)
    assert (
        "The database there holds the desk's records" in text and f'chown "$(id -un)" {elsewhere}' not in text
    )
    assert text.endswith("`insiderdesk service install --db ~/insiderdesk-data/desk.db`.")


def test_what_sudo_left_in_a_folder_of_your_own_outside_the_home_folder_is_given_back(
    project, tmp_path, monkeypatch
):
    """Your own folder outside the home folder (on another disk, say), with a lock file a sudo run left:
    that file is yours to take back."""
    mine = tmp_path / "volume" / "desk"
    mine.mkdir(parents=True)
    plan = service.make_plan(db=str(mine / "desk.db"), mac=True)
    lock = lock_file(plan.db_path)
    lock.write_text("")
    real_stat = service._stat

    def owned(path):
        info = real_stat(path)
        if info is not None and Path(path) == mine:
            return types.SimpleNamespace(st_uid=ME, st_mode=info.st_mode)
        return info

    monkeypatch.setattr(service, "_stat", owned)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != lock)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    text = said(lines)
    assert f'  sudo chown "$(id -un)" {shlex.quote(str(lock))}' in text
    assert "copy" not in text and text.endswith("Then install again.")


def test_a_link_in_a_moving_project_to_records_elsewhere_is_named_by_the_file_itself(
    project, tmp_path, monkeypatch
):
    """The project moves out of ~/Documents; its var/insiderdesk.db is a link to records elsewhere, which
    stay. A relative link would lead elsewhere after the move: the commands name the file itself."""
    desk = guarded_checkout(project, monkeypatch)
    records = tmp_path / "data" / "desk.db"
    records.parent.mkdir()
    records.write_bytes(b"")
    (desk / "var").mkdir()
    (desk / "var" / "insiderdesk.db").symlink_to(os.path.relpath(records, desk / "var"))
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1
    assert (
        f"for example to ~/gradcafe_data, and set INSIDERDESK_DB={records} in ~/gradcafe_data/insiderdesk/.env, "
        "the file itself: "
        "the desk now reaches it through the project folder, which moves. A .venv" in notes[0]
    )
    notes = notes_of(project, service.make_plan(db=str(desk / "var" / "insiderdesk.db"), mac=True))
    assert len(notes) == 1 and again_of(notes[0]).endswith(f"service install --db {records}")
    # Named in the .env relative to the project, but outside it: after the move it would lead elsewhere.
    (desk / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\nINSIDERDESK_DB={os.path.relpath(records, desk)}\n")
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1
    assert f"set INSIDERDESK_DB={records} in ~/gradcafe_data/insiderdesk/.env, the file itself" in notes[0]


def test_the_unit_goes_where_the_service_manager_reads_it(project, tmp_path, monkeypatch):
    """The user's service manager reads unit files from its own XDG_CONFIG_HOME, which a shell's setting
    never reaches: it is asked (its search path begins with that folder's ".control" twin). This shell's
    XDG_CONFIG_HOME counts only when the manager cannot be asked, and only when it is yours (inside your
    home folder, or a folder you own): over su without "-", a shell keeps the other user's. Then
    ~/.config."""
    home = project.parent
    db = project / "var" / "insiderdesk.db"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "shell-config"))
    searched = (
        f"{home}/.config/systemd/user.control /run/user/{UID}/systemd/user.control "
        f"/run/user/{UID}/systemd/transient /run/user/{UID}/systemd/generator.early {home}/.config/systemd/user "
        "/etc/systemd/user /usr/lib/systemd/user"
    )
    backend = linux(project, Systemctl(db, project / "unit", unit_path=searched))
    assert backend.path == home / ".config" / "systemd" / "user" / "insiderdesk.service"
    assert backend.folder_from == "manager"
    elsewhere = tmp_path / "manager-config"
    backend = linux(
        project, Systemctl(db, project / "unit", unit_path=f"{elsewhere}/systemd/user.control /x")
    )
    assert backend.path == elsewhere / "systemd" / "user" / "insiderdesk.service"
    # A search path that does not begin as expected (an old systemd, SYSTEMD_UNIT_PATH): not taken.
    old = "/etc/systemd/user /usr/lib/systemd/user"
    backend = linux(project, Systemctl(db, project / "unit", unit_path=old))
    assert backend.path == home / "shell-config" / "systemd" / "user" / "insiderdesk.service"
    assert backend.folder_from == "shell"
    # Outside the home folder, and someone else's (kept from their login over su): passed over.
    theirs = tmp_path / "other-user" / ".config"
    theirs.mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(theirs))
    backend = linux(project, Systemctl(db, project / "unit", unit_path=old))
    assert backend.path == home / ".config" / "systemd" / "user" / "insiderdesk.service"
    assert backend.folder_from == "default" and backend.searched == [backend.path.parent]
    # Outside the home folder, but a folder you own: taken.
    real_stat = service._stat
    monkeypatch.setattr(
        service, "_stat", lambda path: owned_by_me(real_stat(path)) if path == theirs else real_stat(path)
    )
    backend = linux(project, Systemctl(db, project / "unit", unit_path=old))
    assert (
        backend.path == theirs / "systemd" / "user" / "insiderdesk.service" and backend.folder_from == "shell"
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/config")  # not absolute: the XDG rules ignore it
    backend = linux(project, Systemctl(db, project / "unit"))
    assert backend.path == home / ".config" / "systemd" / "user" / "insiderdesk.service"
    assert backend.folder_from == "default"


def test_the_deployed_unit_marks_its_desk_as_the_services(project):
    """The unit in deploy/ starts the desk as a service too: a busy database must not send its log
    to `insiderdesk service`, which did not set it up."""
    unit = Path(__file__).resolve().parent.parent / "deploy" / "insiderdesk.service"
    lines = unit.read_text().splitlines()
    service_section = lines[lines.index("[Service]") : lines.index("[Install]")]
    assert f"Environment={service.SERVICE_MARK}=1" in service_section


def test_a_file_where_a_folder_is_needed_is_said_to_be_in_the_way(project, monkeypatch):
    """No access to give: a folder cannot be made where a file is, so no chmod or chown is offered."""
    plan = service.make_plan(db=None, mac=True)
    (project / "var").write_text("not a folder\n")
    launchctl = Launchctl(plan.db_path)
    backend = mac(project, launchctl)
    lines: list[str] = []
    assert service.install(backend, plan, say=lines.append) == 2
    text = said(lines)
    assert f"  {project / 'var'} (a file, where a folder is needed)" in text
    assert (
        "Move that file out of the way, or point --db or INSIDERDESK_DB at a file in another folder." in text
    )
    assert "chmod" not in text and "chown" not in text and launchctl.verbs() == []
    (project / "var").unlink()
    agents = backend.path.parent
    agents.parent.mkdir(parents=True)
    agents.write_text("not a folder\n")
    lines.clear()
    assert service.install(backend, plan, say=lines.append) == 2
    text = said(lines)
    assert f"  {agents} (a file, where a folder is needed)" in text
    assert "Move that file out of the way.\nThen install again." in text and "--db" not in text


def test_a_service_folder_outside_the_home_folder_is_never_taken_over(project, tmp_path, monkeypatch):
    """XDG_CONFIG_HOME, or a link, can put the service file's folder outside the home folder: the advice
    is about that folder, not about the database."""
    xdg = tmp_path / "xdg"
    units = xdg / "systemd" / "user"
    units.mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    real_stat = service._stat
    with monkeypatch.context() as patch:  # a folder of yours, with someone else's folder inside it
        patch.setattr(
            service, "_stat", lambda path: owned_by_me(real_stat(path)) if path == xdg else real_stat(path)
        )
        plan = service.make_plan(db=None, mac=False)
        backend = linux(project, Systemctl(plan.db_path, project / "unit"))
        assert backend.path.parent == units
        patch.setattr(service, "_access", lambda path, mode: Path(path) != units)
        lines: list[str] = []
        assert service.install(backend, plan, say=lines.append) == 2
    text = said(lines)
    assert f"  {units} (belongs to " in text and "chown" not in text and "--db" not in text
    # The service manager could not be asked where it reads unit files: this shell's setting, which the
    # manager does not see, put the folder there.
    assert (
        f"The service file goes in {units} because this shell sets XDG_CONFIG_HOME ({xdg}). "
        "Your user's service manager reads unit files from ~/.config/systemd/user unless it was told "
        "otherwise at login: run `unset XDG_CONFIG_HOME`." in text
    )
    # Someone else's folder outside the home folder, the one a shell keeps over su: never used at all.
    backend = linux(project, Systemctl(plan.db_path, project / "unit"))
    assert backend.path.parent == project.parent / ".config" / "systemd" / "user"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    shared = tmp_path / "agents"
    shared.mkdir()
    backend = mac(project, Launchctl(plan.db_path))
    backend.path.parent.parent.mkdir(parents=True)
    backend.path.parent.symlink_to(shared)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(os.path.realpath(path)) != shared)
    lines.clear()
    assert service.install(backend, service.make_plan(db=None, mac=True), say=lines.append) == 2
    text = said(lines)
    assert f"  {shared} (belongs to " in text and "chown" not in text and "--db" not in text
    agents = backend.path.parent
    assert (
        f"The service file goes in {agents}, which leads to a folder that is not yours: make {agents} a"
        in text
    )


def test_the_home_folder_itself_is_given_back_but_never_with_all_in_it(project, monkeypatch):
    """With neither ~/Library nor the database's folder there yet, both would be made in the home folder:
    a home folder you cannot write is inside your home folder, and chown -R is never offered for it."""
    home = project.parent
    plan = service.make_plan(db=str(home / "desk.db"), mac=True)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != home)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    text = said(lines)
    assert f'  sudo chown "$(id -un)" {shlex.quote(str(home))}' in text
    assert "chown -R" not in text and "Point --db" not in text


# --- what the fifth review found ----------------------------------------------------------------------


def test_the_move_command_can_be_run_again_after_a_step_of_it_failed(project):
    """A step after mkdir failed (uninstall could not stop the desk, or the command was typed where the
    program is not found): the folder it made is left empty, and the same command, run again, makes it
    anew and moves the records. A folder with something in it still stops it."""
    home = project.parent
    desktop = home / "Desktop"
    desktop.mkdir()
    for name in ("desk.db", "desk.db-wal", "desk.db-shm"):
        (desktop / name).write_text(name)
    plan = service.make_plan(db=str(desktop / "desk.db"), mac=True)
    command = notes_of(project, plan)[0].split("`")[1].split(" && insiderdesk service install", 1)[0]
    run = {"env": {**os.environ, "HOME": str(home)}, "stdin": subprocess.DEVNULL, "capture_output": True}
    failed = command.replace("insiderdesk service uninstall", "false")
    assert subprocess.run(["bash", "-c", failed], **run).returncode != 0
    assert list((home / "insiderdesk-data").iterdir()) == []  # made, then left empty
    again = command.replace("insiderdesk service uninstall", "true")
    assert subprocess.run(["bash", "-c", again], **run).returncode == 0
    moved = sorted(path.name for path in (home / "insiderdesk-data").iterdir())
    assert moved == ["desk.db", "desk.db-shm", "desk.db-wal"]
    assert subprocess.run(["bash", "-c", again], **run).returncode != 0  # never beside or over them
    assert sorted(path.name for path in (home / "insiderdesk-data").iterdir()) == moved
    # The copy for a database you cannot use is made the same way.
    elsewhere = project.parent.parent / "system"
    elsewhere.mkdir()
    (elsewhere / "desk.db").write_text("desk.db")
    plan = service.make_plan(db=str(elsewhere / "desk.db"), mac=True)
    lines: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service, "_access", lambda path, mode: Path(path) != elsewhere)
        assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    (line,) = [line.strip() for line in lines if line.startswith("  rmdir ")]
    assert line.startswith("rmdir ~/insiderdesk-data-2 2>/dev/null; mkdir ~/insiderdesk-data-2 && sudo ")


def test_an_absolute_link_in_a_moving_project_is_named_by_the_file_at_its_new_place(project, monkeypatch):
    """var/insiderdesk.db is a link, written with its full path, to records that move with the project:
    after the move it would still lead to the old place, and the desk would find nothing there. The note
    names the file at its new place, the same for a link of any kind on the way."""
    desk = guarded_checkout(project, monkeypatch)
    records = desk / "data" / "desk.db"
    records.parent.mkdir()
    records.write_bytes(b"")
    (desk / "var").mkdir()
    (desk / "var" / "insiderdesk.db").symlink_to(records)
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1
    assert (
        "for example to ~/gradcafe_data, and set INSIDERDESK_DB=~/gradcafe_data/insiderdesk/data/desk.db in "
        "~/gradcafe_data/insiderdesk/.env, the file itself: the way the desk reaches it now, through a link or "
        "out of the project "
        "and back, may lead to the old place once the project has moved. A .venv" in notes[0]
    )
    assert again_of(notes[0]).endswith(".venv/bin/insiderdesk service install")
    # The var folder itself a link to the folder with the records, by its full path or not.
    (desk / "var" / "insiderdesk.db").unlink()
    (desk / "var").rmdir()
    records.rename(desk / "data" / "insiderdesk.db")
    for target in (desk / "data", Path("data")):
        if os.path.lexists(desk / "var"):
            (desk / "var").unlink()
        (desk / "var").symlink_to(target)
        notes = notes_of(project, service.make_plan(db=None, mac=True))
        new_env = "~/gradcafe_data/insiderdesk/.env"
        assert f"set INSIDERDESK_DB=~/gradcafe_data/insiderdesk/data/insiderdesk.db in {new_env}" in notes[0]
    # No link on the way: the plain path leads to the records after the move too.
    (desk / "var").unlink()
    (desk / "var").mkdir()
    (desk / "data" / "insiderdesk.db").rename(desk / "var" / "insiderdesk.db")
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1 and "INSIDERDESK_DB" not in notes[0]


def test_a_database_name_with_a_comment_mark_is_written_in_quotes(project, monkeypatch, tmp_path):
    """The .env reader takes " #" for the start of a comment: a line printed for it with such a name is
    in double quotes, so that it is read back whole."""
    home = project.parent
    folder = home / "Desktop" / "my folder"
    folder.mkdir(parents=True)
    (folder / "desk #1.db").write_bytes(b"")
    (project / ".env").write_text(f'SEC_USER_AGENT={CONTACT}\nINSIDERDESK_DB="{folder / "desk #1.db"}"\n')
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1
    line = 'INSIDERDESK_DB="~/insiderdesk-data/desk #1.db"'
    assert f"then set {line} in ~/desk/.env and run" in notes[0]
    (tmp_path / "moved.env").write_text(line + "\n")
    assert config._parse_env_file(tmp_path / "moved.env")["INSIDERDESK_DB"] == "~/insiderdesk-data/desk #1.db"


def test_the_new_place_of_the_project_is_one_that_is_free(project, monkeypatch):
    """Another folder of the same name in the home folder: the project is moved to a name that is free,
    and installed from there, never from the other one."""
    guarded_checkout(project, monkeypatch)
    other = project.parent / "gradcafe_data" / "insiderdesk"
    other.mkdir(parents=True)
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert "for example to ~/gradcafe_data-2. A .venv" in notes[0]
    assert again_of(notes[0]).startswith("cd ~/gradcafe_data-2/insiderdesk && ")
    # Files loose in a guarded folder, with ~/insiderdesk taken too.
    downloads = project.parent / "Downloads"
    downloads.mkdir()
    (downloads / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\n")
    monkeypatch.setattr(config, "PROJECT_DIR", downloads)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [downloads / ".env"])
    (project.parent / "insiderdesk").mkdir()
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert "for example to ~/insiderdesk-2. A .venv" in notes[0]
    assert again_of(notes[0]).startswith("cd ~/insiderdesk-2 && ")


def test_a_settings_folder_inside_the_moved_project_is_pointed_at_its_new_place(project, monkeypatch):
    """INSIDERDESK_HOME inside the project that the desk's note moves: once moved, the service would keep
    the old place (gone) and run on a new, empty database. The note says to point INSIDERDESK_HOME at the
    new place, and its install uses it; no note sends you to move a folder that has already moved."""
    desk = guarded_checkout(project, monkeypatch)
    monkeypatch.setattr(config, "_env_files", REAL_ENV_FILES)
    monkeypatch.chdir(desk)
    settings = desk / "settings"
    settings.mkdir()
    (desk / "data").mkdir()
    (desk / "data" / "desk.db").write_bytes(b"records")
    (settings / ".env").write_text(f"INSIDERDESK_DB={desk / 'data' / 'desk.db'}\nCONGRESS_MIN_USD=22222\n")
    monkeypatch.setenv("INSIDERDESK_HOME", str(settings))
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    after = "~/gradcafe_data/insiderdesk"
    assert len(notes) == 1 and notes[0].startswith("note: The desk is inside ~/Documents")
    assert (
        f"for example to ~/gradcafe_data, point INSIDERDESK_HOME at {after}/settings where you set it (such as "
        f"~/.zshrc), and set INSIDERDESK_DB={after}/data/desk.db in {after}/settings/.env: the one there now "
        "names the old place." in notes[0]
    )
    again = again_of(notes[0])
    assert again.endswith(f" && INSIDERDESK_HOME={after}/settings .venv/bin/insiderdesk service install")
    # Followed: the project moved, the line written where the note says, and the install as printed reads
    # the settings at their new place, and with them the records.
    home = project.parent
    (home / "Documents" / "gradcafe_data").rename(home / "gradcafe_data")
    moved = home / "gradcafe_data" / "insiderdesk"
    (moved / "settings" / ".env").write_text(f"INSIDERDESK_DB={after}/data/desk.db\nCONGRESS_MIN_USD=22222\n")
    monkeypatch.setattr(config, "PROJECT_DIR", moved)
    monkeypatch.chdir(moved)
    # The install as printed, with a stand-in that says what the program it starts would be given.
    install = again.rsplit(" && ", 1)[1]
    shown = install.replace(".venv/bin/insiderdesk service install", "sh -c 'echo \"$INSIDERDESK_HOME\"'")
    set_by_command = subprocess.run(
        ["sh", "-c", shown],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    ).stdout.strip()
    assert set_by_command == str(moved / "settings")
    monkeypatch.setenv("INSIDERDESK_HOME", set_by_command)
    plan = service.make_plan(db=None, mac=True)
    assert plan.db_path.resolve() == (moved / "data" / "desk.db").resolve()
    assert plan.environment["INSIDERDESK_HOME"] == str(moved / "settings")
    assert notes_of(project, plan) == []


def test_the_settings_note_names_the_env_file_at_the_projects_new_place(project, monkeypatch):
    """The settings folder's note comes after the desk's own note, which moves the project: the .env it
    says to put the settings in is the moved one, which the service set up there reads."""
    guarded_checkout(project, monkeypatch)
    settings_home = project.parent / "Documents" / "desk-settings"
    settings_home.mkdir()
    monkeypatch.setenv("INSIDERDESK_HOME", str(settings_home))
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 2 and notes[0].startswith("note: The desk is inside ~/Documents")
    assert "or remove INSIDERDESK_HOME and put the settings in ~/gradcafe_data/insiderdesk/.env." in notes[1]
    # The project's files loose in the guarded folder: the folder they are moved into.
    downloads = project.parent / "Downloads"
    downloads.mkdir()
    (downloads / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\n")
    monkeypatch.setattr(config, "PROJECT_DIR", downloads)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [downloads / ".env"])
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert "put the settings in ~/insiderdesk/.env." in notes[-1]
    # A project that stays where it is: its own .env.
    monkeypatch.setattr(config, "PROJECT_DIR", project)
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [project / ".env"])
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert notes == [next(note for note in notes if f"put the settings in {project / '.env'}." in note)]


def test_uninstall_and_status_find_the_unit_where_an_install_that_could_ask_put_it(project, monkeypatch):
    """An install that could ask your user's service manager put the unit in ~/.config/systemd/user,
    where the manager reads it, though this shell's XDG_CONFIG_HOME leads elsewhere. From a shell that
    cannot ask the manager (over su), status and uninstall look there too, and find it."""
    plan = service.make_plan(db=None, mac=False)
    home = project.parent
    default = home / ".config" / "systemd" / "user"
    unit = default / service.UNIT_NAME
    asked = linux(project, Systemctl(plan.db_path, unit, unit_path=f"{default}.control"))
    unit.parent.mkdir(parents=True)
    unit.write_bytes(asked.render(plan))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "myconf"))
    backend = linux(project, None)  # the manager cannot be asked
    assert backend.path == unit
    lines: list[str] = []
    assert service.status(backend, plan, say=lines.append, answers=lambda url: False) == 1
    text = said(lines)
    assert f"  service file   {unit}" in text and "unknown: Failed to connect to bus: No medium found" in text
    lines.clear()
    assert service.uninstall(backend, say=lines.append, dry_run=True) == 0
    assert (
        "systemd (Linux), cannot ask systemd: Failed to connect to bus: No medium found. Would run:"
        in said(lines)
    )
    lines.clear()
    assert service.uninstall(backend, say=lines.append) == 1
    assert "could not ask systemd whether the desk still runs" in said(lines) and not unit.exists()


def test_uninstall_and_status_say_when_they_cannot_tell_whether_the_service_is_there(project, monkeypatch):
    """No unit file where it was looked for, and the manager cannot be asked: it may still run one (its
    file removed while it ran, or written where this shell does not look). Neither says "not installed":
    each names the folders it looked in, and says where to ask."""
    plan = service.make_plan(db=None, mac=False)
    home = project.parent
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "myconf"))
    backend = linux(project, None)
    looked = (
        f"{home / 'myconf' / 'systemd' / 'user'} (where this shell's XDG_CONFIG_HOME leads) or in "
        f"{home / '.config' / 'systemd' / 'user'}"
    )
    for dry_run in (False, True):
        lines: list[str] = []
        assert service.uninstall(backend, say=lines.append, dry_run=dry_run) == 1
        text = said(lines)
        assert (
            "insiderdesk service: could not ask systemd whether the service is installed or runs (Failed to "
            f"connect to bus: No medium found), and found no insiderdesk.service in {looked}. In a login of "
            "your own (the console, or ssh), not through su or sudo, `insiderdesk service uninstall` stops "
            "the service and removes it, if it is there." in text
        )
        assert "not installed" not in text
    lines = []
    assert service.status(backend, plan, say=lines.append) == 1
    assert (
        "  installed      unknown: systemd cannot be asked (Failed to connect to bus: No medium found), and "
        f"no insiderdesk.service is in {looked}" in said(lines)
    )
    # No XDG_CONFIG_HOME in this shell: the one folder.
    monkeypatch.delenv("XDG_CONFIG_HOME")
    lines = []
    assert service.uninstall(linux(project, None), say=lines.append) == 1
    assert f"found no insiderdesk.service in {home / '.config' / 'systemd' / 'user'}. In a login" in said(
        lines
    )
    # A manager that answers: nothing is installed, for certain.
    lines = []
    backend = linux(project, Systemctl(plan.db_path, home / ".config" / "systemd" / "user" / "x.service"))
    assert service.uninstall(backend, say=lines.append) == 0 and "not installed" in said(lines)


@pytest.mark.parametrize("system", ["launchd", "systemd"])
def test_a_closed_service_folder_that_may_not_hold_the_file_is_said_so(project, monkeypatch, system):
    """The folder of the service file closed to you, and nothing loaded: the file cannot be seen, so it
    may or may not be there. The command given removes it either way, and nothing is said to be
    stopped."""
    plan = service.make_plan(db=None, mac=system == "launchd")
    if system == "launchd":
        backend = mac(project, Launchctl(plan.db_path))
    else:
        backend = linux(project, Systemctl(plan.db_path, project / "unit"))
    path = backend.path
    real_lstat = os.lstat

    def closed(target, *args, **kwargs):
        if Path(target) == path:
            raise PermissionError(errno.EACCES, "Permission denied", str(target))
        return real_lstat(target, *args, **kwargs)

    real_unlink = Path.unlink

    def refuse(self, missing_ok=False):
        if self == path:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(os, "lstat", closed)
    monkeypatch.setattr(Path, "unlink", refuse)
    lines: list[str] = []
    assert service.uninstall(backend, say=lines.append) == 1
    text = said(lines)
    assert (
        f"insiderdesk service: could not look for {path} (Permission denied): a folder on the way is closed "
        "to you, so it may or may not be there." in text
    )
    assert f"Remove it with `sudo rm -f {shlex.quote(str(path))}`" in text and "stopped" not in text


def test_a_closed_folder_above_the_databases_own_folder_may_hold_records_too(project, tmp_path, monkeypatch):
    """A folder closed to you above the database's folder hides even that folder: the records may be
    there all the same. They are copied, not left behind for a desk on an empty database."""
    closed = tmp_path / "system" / "closed"
    (closed / "sub").mkdir(parents=True)
    plan = service.make_plan(db=str(closed / "sub" / "desk.db"), mac=True)
    real_stat = service._stat
    monkeypatch.setattr(
        service, "_stat", lambda path: None if closed in Path(path).parents else real_stat(path)
    )
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != closed)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    text = said(lines)
    assert "The database there may hold the desk's records" in text
    assert (
        f"sudo sh -c '{service._COPY}' sh {shlex.quote(str(plan.db_path))} ~/insiderdesk-data/desk.db" in text
    )
    assert "Point --db or INSIDERDESK_DB at a file in a folder of your own." not in text
    # A database not made yet, in a folder you can look into: nothing to copy.
    open_folder = tmp_path / "open"
    open_folder.mkdir()
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != closed / "x")
    plan = service.make_plan(db=str(open_folder / "new" / "desk.db"), mac=True)
    lines.clear()
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append, dry_run=True) == 0
    assert "may hold the desk's records" not in said(lines)


# --- what the sixth review found ----------------------------------------------------------------------


def no_systemctl(cmd):
    """No systemctl on this system at all: run_command answers 127, as a shell would."""
    return answer(cmd, 127, err=f"[Errno 2] No such file or directory: '{cmd[0]}'")


@pytest.mark.parametrize("why", ["no systemctl", "not booted"])
def test_where_systemd_does_not_run_nothing_is_installed_for_certain(project, monkeypatch, why):
    """No systemctl and no systemd, or a system systemd did not start (a container, WSL without systemd):
    no service manager can be asked, and none could run the desk. status and uninstall say "not
    installed" with their usual exit codes, never "could not ask": that sends you to a login of your
    own, where the answer is the same."""
    monkeypatch.setattr(service, "_systemd_booted", lambda: False)
    if why == "no systemctl":
        manager, reason = no_systemctl, "systemctl was not found: this system does not run systemd"
    else:
        manager = no_manager
        reason = "systemd did not start this system, so no service manager of yours runs here"
    plan = service.make_plan(db=None, mac=False)
    backend = linux(project, manager)
    lines: list[str] = []
    assert service.status(backend, plan, say=lines.append, answers=lambda url: False) == 3
    assert said(lines).endswith(f"  installed      no ({reason})")
    for dry_run in (True, False):
        lines.clear()
        assert service.uninstall(backend, say=lines.append, dry_run=dry_run) == 0
        assert said(lines) == (
            f"insiderdesk service: not installed ({backend.path} does not exist), nothing to remove."
        )
    lines.clear()
    assert service.install(backend, plan, say=lines.append) == 1
    assert f"could not install the service: {reason}. Run the desk with Docker" in said(lines)
    assert not backend.path.exists()


@pytest.mark.parametrize("why", ["no systemctl", "not booted"])
def test_a_unit_file_seen_where_systemd_cannot_be_seen_may_still_run(project, monkeypatch, why):
    """A container that shares the home folder but not /run/systemd, or a shell whose PATH lacks
    systemctl: the systemd that runs the desk is out of sight, not gone. With the desk's unit file there,
    status says it cannot tell, and uninstall removes the file and gives the command that stops the desk
    where it runs, with exit status 1, never "removed (not loaded)"."""
    monkeypatch.setattr(service, "_systemd_booted", lambda: False)
    manager = no_systemctl if why == "no systemctl" else no_manager
    first = (
        "systemctl was not found: this system does not run systemd"
        if why == "no systemctl"
        else "systemd did not start this system, so no service manager of yours runs here"
    )
    reason = (
        f"{first}, as this shell sees it, though the desk's unit file is there, which a systemd this shell "
        "cannot reach may run"
    )
    plan = service.make_plan(db=None, mac=False)
    backend = linux(project, manager)
    backend.path.parent.mkdir(parents=True, exist_ok=True)
    backend.path.write_text(f"# {service.MARKER}: `insiderdesk service uninstall` stops and removes it.\n")
    lines: list[str] = []
    assert service.status(backend, plan, say=lines.append, answers=lambda url: False) == 1
    assert f"  state          unknown: {reason}" in said(lines)
    lines.clear()
    assert service.uninstall(backend, say=lines.append, dry_run=True) == 0
    assert said(lines).startswith(
        f"insiderdesk service: systemd (Linux), cannot ask systemd: {reason}. Would run:"
    )
    assert backend.path.exists()
    lines.clear()
    assert service.uninstall(backend, say=lines.append) == 1
    assert not backend.path.exists()
    text = said(lines)
    assert f"could not ask systemd whether the desk still runs ({reason})" in text
    assert f"If it does, `systemctl --user stop {service.UNIT_NAME}` stops it" in text
    assert f"{backend.path} was removed, so once stopped the desk does not start again by itself." in text
    assert "not loaded" not in text


def test_systemctl_missing_from_this_path_is_not_a_system_without_systemd(project):
    """systemd runs, but this shell's PATH lacks systemctl: "could not ask", and an install says how to
    reach it, never to run the desk with Docker instead."""
    plan = service.make_plan(db=None, mac=False)
    backend = linux(project, no_systemctl)
    lines: list[str] = []
    assert service.status(backend, plan, say=lines.append, answers=lambda url: False) == 1
    assert said(lines).endswith(
        "  installed      unknown: systemd cannot be asked (systemctl was not found in this shell's PATH, though "
        f"systemd runs here), and no {service.UNIT_NAME} is in {backend.path.parent}"
    )
    lines.clear()
    assert service.uninstall(backend, say=lines.append) == 1
    assert "could not ask systemd whether the service is installed or runs (systemctl was not found" in said(
        lines
    )
    lines.clear()
    assert service.install(backend, plan, say=lines.append) == 1
    text = said(lines)
    assert "Add the folder that holds it (usually /usr/bin) to PATH, and run this again." in text
    assert "Docker" not in text and not backend.path.exists()


def test_a_unit_left_in_a_closed_folder_where_no_systemd_runs_starts_nothing(project, monkeypatch):
    """No systemd here, and the unit folder closed to you: whatever is in it, nothing here starts it. The
    desk is off for certain (exit status 0), and the file is tidied with rm alone, no daemon-reload."""
    monkeypatch.setattr(service, "_systemd_booted", lambda: False)
    backend = linux(project, no_systemctl)
    units = backend.path.parent
    real_lstat = os.lstat

    def closed(path, *args, **kwargs):
        if Path(path).parent == units:
            raise PermissionError(13, "Permission denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(service.os, "lstat", closed)
    monkeypatch.setattr(Path, "unlink", lambda self, missing_ok=False: closed(self))
    lines: list[str] = []
    assert service.uninstall(backend, say=lines.append) == 0
    text = said(lines)
    assert "If it is, nothing here starts it: no service manager of yours runs here." in text
    assert f"Remove it with `sudo rm -f {shlex.quote(str(backend.path))}`." in text
    assert "daemon-reload" not in text and "may start again" not in text


def test_another_name_for_the_config_folder_is_looked_in_once(project, monkeypatch):
    """XDG_CONFIG_HOME naming ~/.config another way (a link to it, or a path through ".."): the same
    folder, so the unit is listed and removed once, and a dry run's commands all work."""
    home = project.parent
    (home / ".config" / "systemd" / "user").mkdir(parents=True)
    (home / "cfg").symlink_to(home / ".config")
    unit = home / ".config" / "systemd" / "user" / service.UNIT_NAME
    for other in (home / "cfg", home / "desk" / ".." / ".config"):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(other))
        # Installed earlier from a login of its own, so there before the desk looks: seen under both names.
        unit.write_text(f"# {service.MARKER}: `insiderdesk service uninstall` stops and removes it.\n")
        backend = linux(project, no_manager)
        assert backend.copies == [] and os.path.samefile(backend.path, unit)
        removals = [command for command in backend.remove_commands() if command[0] == "rm"]
        assert len(removals) == 1, removals
        lines: list[str] = []
        assert service.uninstall(backend, say=lines.append) == 1  # the manager could not be asked
        assert not backend.path.exists()
        assert (
            said(lines).count(service.UNIT_NAME) >= 1 and " and " not in said(lines).split("was removed")[0]
        )


def test_the_command_for_another_login_names_the_program_by_its_full_path(project, monkeypatch):
    """A login of your own starts in the home folder, perhaps without this shell's PATH or its activated
    environment: `.venv/bin/insiderdesk` as typed here finds nothing there. The command names the program
    by its full path, which only this terminal sees."""
    monkeypatch.chdir(project)
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    script = project / ".venv" / "bin" / "insiderdesk"
    full = shlex.quote(str(script))
    for started in (".venv/bin/insiderdesk", str(script)):
        monkeypatch.setattr(config.sys, "argv", [started, "service", "uninstall"])
        lines: list[str] = []
        assert service.uninstall(linux(project, no_manager), say=lines.append) == 1
        assert f"not through su or sudo, `{full} service uninstall` stops the service" in said(lines)
    # Found by its name in this shell (an activated environment): still by its full path.
    monkeypatch.setattr(config.shutil, "which", lambda name: str(script) if name == "insiderdesk" else None)
    monkeypatch.setattr(config.sys, "argv", ["insiderdesk", "service", "uninstall"])
    assert config.program() == "insiderdesk" and config.program_anywhere() == full
    monkeypatch.setattr(config.sys, "argv", [str(config.PACKAGE_DIR / "cli.py"), "service", "uninstall"])
    assert (
        config.program_anywhere() == f"{shlex.quote(os.path.abspath(os.sys.executable))} -m insiderdesk.cli"
    )
    monkeypatch.setattr(config.sys, "argv", ["pytest"])  # not started as the desk at all
    assert config.program_anywhere() == "insiderdesk"


def test_a_venv_that_is_a_link_is_made_again_without_emptying_what_it_leads_to(project, monkeypatch):
    """venv --clear follows a .venv that is a link, empties the folder it leads to (outside the project,
    perhaps another tool's), and then cannot make the .venv where the link is: rm takes the link alone."""
    desk = guarded_checkout(project, monkeypatch)
    python = "python{}.{}".format(*os.sys.version_info[:2])
    (desk / ".venv").mkdir()  # a folder of its own: made again with --clear
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert f" && {python} -m venv --clear .venv && " in again_of(notes[0]) and "is a link" not in notes[0]
    (desk / ".venv").rmdir()
    elsewhere = project.parent / "venvs" / "desk"
    (elsewhere / "bin").mkdir(parents=True)
    (elsewhere / "other-tool").write_text("another tool's file\n")
    (desk / ".venv").symlink_to(elsewhere)
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    again = again_of(notes[0])
    assert again.startswith(
        f"cd ~/gradcafe_data/insiderdesk && {{ [ ! -L .venv ] || rm .venv; }} && {python} -m venv --clear .venv && "
    )
    assert (
        "so then make it again (your .venv is a link: rm takes away the link alone, not the folder it leads "
        "to) and install from there" in notes[0]
    )
    # Typed as printed at the new place: the link goes, never the folder it led to. A later step that fails
    # (pip offline; here no pip at all) leaves .venv a folder, and the same command then runs again from its
    # start, which --clear makes new. A cd that fails stops it all: nothing made or emptied where you are.
    home = project.parent
    moved = home / "gradcafe_data" / "insiderdesk"
    moved.mkdir(parents=True)
    shims = home / "shims"
    shims.mkdir()
    log = home / "venv.log"
    (shims / python).write_text(
        '#!/bin/sh\n[ ! -L "$4" ] || echo "the link is still there" >> "$LOG"\n'
        'echo "$*" >> "$LOG"; rm -rf "$4"; mkdir -p "$4/bin"\n'
    )
    (shims / python).chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(home),
        "LOG": str(log),
        "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
    }
    run = {"env": env, "cwd": home, "stdin": subprocess.DEVNULL, "capture_output": True}
    for shell in [s for s in ("sh", "bash", "zsh") if shutil.which(s)]:
        log.write_text("")
        (moved / ".venv").symlink_to(elsewhere)
        for _ in range(2):
            assert subprocess.run([shell, "-c", again], **run).returncode == 127  # .venv/bin/pip: none
        assert log.read_text() == "-m venv --clear .venv\n" * 2, shell
        assert (moved / ".venv" / "bin").is_dir() and not (moved / ".venv").is_symlink()
        assert (elsewhere / "other-tool").read_text() == "another tool's file\n"
        shutil.rmtree(moved / ".venv")
    shutil.rmtree(moved)
    (home / ".venv").mkdir()  # another project's, where the shell happens to be
    (home / ".venv" / "mine").write_text("kept\n")
    log.write_text("")
    assert subprocess.run(["sh", "-c", again], **run).returncode != 0
    assert log.read_text() == "" and (home / ".venv" / "mine").read_text() == "kept\n"


def test_a_unit_file_seen_comes_before_a_folder_that_cannot_be_looked_into(project, monkeypatch):
    """The manager cannot say where it reads unit files: a folder closed to you (this shell's
    XDG_CONFIG_HOME, over su) may hold the unit, but one seen to hold it is the one to name. Only when
    none is seen does the closed one come first."""
    home = project.parent
    db = project / "var" / "insiderdesk.db"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "shell-config"))
    shell = home / "shell-config" / "systemd" / "user"
    default = home / ".config" / "systemd" / "user"
    default.mkdir(parents=True)
    (default / UNIT).write_text(
        f"# {service.MARKER}: `insiderdesk service uninstall` stops and removes it.\n"
    )
    real_presence = service._presence
    monkeypatch.setattr(
        service, "_presence", lambda path: None if path.parent == shell else real_presence(path)
    )
    backend = linux(project, Systemctl(db, project / "unit"))
    assert backend.path == default / UNIT and backend.copies == [] and backend.searched == [shell, default]
    (default / UNIT).unlink()
    backend = linux(project, Systemctl(db, project / "unit"))
    assert backend.path == shell / UNIT  # may be there: nothing seen anywhere else


UNIT = service.UNIT_NAME


def test_the_desks_unit_in_both_folders_looked_in_is_removed_from_both(project, monkeypatch):
    """The manager cannot say which folder it reads, and the desk's unit is in both looked in: either may
    be the one it starts, so uninstall removes both, with the links that switched them on. A unit of that
    name that the desk did not write is left alone."""
    home = project.parent
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "shell-config"))
    shell = home / "shell-config" / "systemd" / "user"
    default = home / ".config" / "systemd" / "user"
    for folder in (shell, default):
        (folder / "default.target.wants").mkdir(parents=True)
        (folder / UNIT).write_text(
            f"# {service.MARKER}: `insiderdesk service uninstall` stops and removes it.\n"
        )
        (folder / "default.target.wants" / UNIT).symlink_to(folder / UNIT)
    systemctl = Systemctl(project / "var" / "insiderdesk.db", shell / UNIT)
    systemctl.loaded = True
    backend = linux(project, systemctl)
    assert backend.path == shell / UNIT and backend.copies == [default / UNIT]
    commands = backend.remove_commands()
    assert ["rm", str(shell / UNIT)] in commands and ["rm", str(default / UNIT)] in commands
    lines: list[str] = []
    assert service.uninstall(backend, say=lines.append) == 0
    for folder in (shell, default):
        assert not os.path.lexists(folder / UNIT) and not os.path.lexists(
            folder / "default.target.wants" / UNIT
        )
    assert f"insiderdesk service: stopped, and removed {shell / UNIT} and {default / UNIT}." in said(lines)
    (shell / UNIT).write_text(f"# {service.MARKER}: `insiderdesk service uninstall` stops and removes it.\n")
    (default / UNIT).write_text("[Unit]\nDescription=a service of the same name, not the desk's\n")
    backend = linux(project, Systemctl(project / "var" / "insiderdesk.db", shell / UNIT))
    assert backend.copies == []
    lines.clear()
    assert service.uninstall(backend, say=lines.append) == 0
    assert not (shell / UNIT).exists() and (default / UNIT).exists()


def test_the_copy_line_takes_the_side_files_from_beside_the_file_a_link_leads_to(tmp_path):
    """SQLite keeps the -wal and -shm of a database reached through a link beside the file the link leads
    to, where the last records may still be: the copy line follows the link first (run as root, it can),
    so they come along, under the name of the copy. With nothing to copy, it fails."""
    data = tmp_path / "srv" / "data"
    data.mkdir(parents=True)
    for suffix in ("", "-wal", "-shm"):
        (data / f"desk.db{suffix}").write_text(f"records{suffix}")
    closed = tmp_path / "srv" / "closed" / "sub"
    closed.mkdir(parents=True)
    (closed / "desk.db").symlink_to(data / "desk.db")
    (closed / "desk.db-wal").write_text("not the database's")  # beside the link: never taken for its own
    copies = tmp_path / "home" / "insiderdesk-data"

    def copy(source: Path, name: str) -> subprocess.CompletedProcess:
        copies.mkdir(parents=True, exist_ok=True)
        return subprocess.run(
            ["sh", "-c", service._COPY, "sh", str(source), str(copies / name)],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )

    done = copy(closed / "desk.db", "desk.db")
    assert done.returncode == 0, done.stderr
    assert sorted(path.name for path in copies.iterdir()) == ["desk.db", "desk.db-shm", "desk.db-wal"]
    assert (copies / "desk.db-wal").read_text() == "records-wal"
    for path in copies.iterdir():
        path.unlink()
    done = copy(data / "desk.db", "my desk.db")  # no link on the way, another name for the copy
    assert done.returncode == 0, done.stderr
    assert sorted(path.name for path in copies.iterdir()) == [
        "my desk.db",
        "my desk.db-shm",
        "my desk.db-wal",
    ]
    assert copy(tmp_path / "srv" / "none.db", "x.db").returncode != 0


def test_the_copy_line_takes_only_the_database_and_its_side_files(tmp_path):
    """Only the database and the files SQLite keeps beside it are copied: a folder whose name starts the
    same way (desk.db-old, which sorts before -shm and -wal) and the lock file stay, and stop nothing. A
    relative link and a link to a link are followed, without readlink -f (old macOS has none); a loop
    of links ends, with nothing copied; no database there is said, and fails."""
    data = tmp_path / "srv" / "data"
    data.mkdir(parents=True)
    for suffix in ("", "-wal", "-shm"):
        (data / f"desk.db{suffix}").write_text(f"records{suffix}")
    (data / "desk.db-old").mkdir()
    (data / "desk.db.lock").write_text("123")
    closed = tmp_path / "srv" / "closed"
    closed.mkdir()
    (closed / "link.db").symlink_to("../data/desk.db")  # relative, to the folder the link is in
    (closed / "desk.db").symlink_to(closed / "link.db")  # a link to that link
    (closed / "loop.db").symlink_to("loop.db")
    tools = tmp_path / "tools"  # a readlink that knows no -f, as on macOS before 12.3
    tools.mkdir()
    (tools / "readlink").write_text(
        '#!/bin/sh\ncase $1 in -f*) echo "readlink: illegal option -- f" >&2; exit 1 ;; esac\n'
        'exec /usr/bin/env -u PATH "$(command -v -p readlink)" "$@"\n'
    )
    (tools / "readlink").chmod(0o755)
    copies = tmp_path / "home" / "insiderdesk-data"

    def copy(source: Path) -> subprocess.CompletedProcess:
        copies.mkdir(parents=True, exist_ok=True)
        return subprocess.run(
            ["sh", "-c", service._COPY, "sh", str(source), str(copies / "desk.db")],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
            timeout=20,
        )

    done = copy(closed / "desk.db")
    assert done.returncode == 0, done.stderr
    assert sorted(path.name for path in copies.iterdir()) == ["desk.db", "desk.db-shm", "desk.db-wal"]
    assert (copies / "desk.db-shm").read_text() == "records-shm"
    for path in copies.iterdir():
        path.unlink()
    done = copy(closed / "loop.db")
    assert done.returncode != 0 and "no database at" in done.stderr and list(copies.iterdir()) == []
    done = copy(closed / "none.db")
    assert done.returncode != 0 and f"no database at {closed / 'none.db'}" in done.stderr
    assert "'" not in service._COPY  # it goes inside single quotes


def test_the_settings_file_named_is_the_one_the_database_is_read_from(project, monkeypatch):
    """INSIDERDESK_DB in the .env of INSIDERDESK_HOME, read before the project's: a line written to the
    project's .env would change nothing, and the service would open the old place. The notes name the
    file it is read from, before and after a move of the project, and so does the advice for a database
    in someone else's folder."""
    home = project.parent
    monkeypatch.setattr(config, "_env_files", REAL_ENV_FILES)
    settings = home / ".insiderdesk"
    settings.mkdir()
    monkeypatch.setenv("INSIDERDESK_HOME", str(settings))
    desktop = home / "Desktop"
    desktop.mkdir()
    (desktop / "desk.db").write_bytes(b"")
    (settings / ".env").write_text(f"INSIDERDESK_DB={desktop / 'desk.db'}\n")
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1
    assert "then set INSIDERDESK_DB=~/insiderdesk-data/desk.db in ~/.insiderdesk/.env and run" in notes[0]
    (settings / ".env").write_text("PRICE_PROVIDER=none\n")  # not there: the project's own decides
    (project / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\nINSIDERDESK_DB={desktop / 'desk.db'}\n")
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert "then set INSIDERDESK_DB=~/insiderdesk-data/desk.db in ~/desk/.env and run" in notes[0]
    # Someone else's folder, outside the home folder: the copy's line goes in the same file.
    elsewhere = home.parent / "system"
    elsewhere.mkdir()
    (elsewhere / "desk.db").write_bytes(b"")
    (project / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\n")
    (settings / ".env").write_text(f"INSIDERDESK_DB={elsewhere / 'desk.db'}\n")
    plan = service.make_plan(db=None, mac=True)
    lines: list[str] = []
    with monkeypatch.context() as patch:
        patch.setattr(service, "_access", lambda path, mode: Path(path) != elsewhere)
        assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    assert said(lines).endswith(
        "Then set INSIDERDESK_DB=~/insiderdesk-data/desk.db in ~/.insiderdesk/.env, and install again."
    )
    # The project moves out of ~/Documents with the records, which that .env names by their full path.
    desk = guarded_checkout(project, monkeypatch)
    monkeypatch.setattr(config, "_env_files", REAL_ENV_FILES)
    (settings / ".env").write_text(f"INSIDERDESK_DB={desk / 'var' / 'desk.db'}\n")
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1
    assert (
        "and set INSIDERDESK_DB=~/gradcafe_data/insiderdesk/var/desk.db in ~/.insiderdesk/.env: the one there "
        "now names the old place" in notes[0]
    )


def test_a_database_name_ending_in_a_space_is_followed_to_the_same_file(project):
    """A database whose name ends in a space: the printed line keeps it (in quotes), the settings keep it
    too, and after the move the desk opens the moved file, not an empty one without the space."""
    home = project.parent
    desktop = home / "Desktop"
    desktop.mkdir()
    (desktop / "desk.db ").write_bytes(b"records")
    (project / ".env").write_text(f'SEC_USER_AGENT={CONTACT}\nINSIDERDESK_DB="{desktop / "desk.db "}"\n')
    plan = service.make_plan(db=None, mac=True)
    assert plan.db_path == desktop / "desk.db "
    notes = notes_of(project, plan)
    line = 'INSIDERDESK_DB="~/insiderdesk-data/desk.db "'
    assert f"then set {line} in ~/desk/.env and run" in notes[0]
    run = {"env": {**os.environ, "HOME": str(home)}, "stdin": subprocess.DEVNULL, "capture_output": True}
    assert subprocess.run(["bash", "-c", moving_steps(notes[0])], **run).returncode == 0
    (project / ".env").write_text(f"SEC_USER_AGENT={CONTACT}\n{line}\n")
    moved = service.make_plan(db=None, mac=True).db_path
    assert moved == home / "insiderdesk-data" / "desk.db " and moved.read_bytes() == b"records"


def test_a_settings_file_that_leads_into_a_guarded_folder_is_pointed_out(project, monkeypatch):
    """A .env that is a link into ~/Documents: macOS may keep the service from reading it, which then runs
    without those settings (on another database, with no contact for the SEC), and nothing would say
    so. A link itself is made a file of its own; one reached through a linked folder is to be moved."""
    home = project.parent
    documents = home / "Documents"
    documents.mkdir()
    real = documents / "desk.env"
    real.write_text(f"SEC_USER_AGENT={CONTACT}\nINSIDERDESK_DB=~/records/desk.db\n")
    (project / ".env").unlink()
    (project / ".env").symlink_to(real)
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert notes == [
        "note: The settings file ~/desk/.env leads to ~/Documents/desk.env, inside ~/Documents, which macOS "
        "keeps background programs out of until you allow them: it may ask, or the service may fail to start. "
        "The service may then run without the settings in it. Make it a file of its own and install again: "
        "`cp ~/desk/.env ~/desk/.env.new && mv ~/desk/.env.new ~/desk/.env && insiderdesk service install`."
    ]
    # The desk reads its settings when it starts, and this install has started it: the install at the end
    # starts it again with the settings now in a file of its own. The copy itself, typed as printed:
    copy, install = notes[0].split("`")[1].rsplit(" && ", 1)
    assert install == "insiderdesk service install"
    run = {"env": {**os.environ, "HOME": str(home)}, "stdin": subprocess.DEVNULL, "capture_output": True}
    assert subprocess.run(["bash", "-c", copy], **run).returncode == 0
    assert not (project / ".env").is_symlink() and (project / ".env").read_text() == real.read_text()
    assert notes_of(project, service.make_plan(db=None, mac=True)) == []
    # A folder on the way that is a link (~/.config/insiderdesk into ~/Documents): to be moved out.
    folder = documents / "insiderdesk-config"
    folder.mkdir()
    (folder / ".env").write_text("PRICE_PROVIDER=none\n")
    (home / ".config").mkdir()
    (home / ".config" / "insiderdesk").symlink_to(folder)
    monkeypatch.setattr(config, "_env_files", REAL_ENV_FILES)
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1
    assert notes[0].startswith(
        "note: The settings file ~/.config/insiderdesk/.env is reached through a link into ~/Documents "
        "(~/Documents/insiderdesk-config/.env), which macOS keeps"
    )
    assert notes[0].endswith(
        "The service may then run without the settings in it: put them in a file outside ~/Documents."
    )
    # The project's own .env in a project inside ~/Documents is moved with it: no note of its own.
    (home / ".config" / "insiderdesk").unlink()
    guarded_checkout(project, monkeypatch)
    monkeypatch.setattr(config, "_env_files", REAL_ENV_FILES)
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1 and notes[0].startswith("note: The desk is inside ~/Documents")
    assert "settings file" not in notes[0]
    # Its .env a link out of the project: made a file of its own before the move, whose install follows.
    desk = config.PROJECT_DIR
    (desk / ".env").unlink()
    (desk / ".env").symlink_to(real)
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    env = "~/Documents/gradcafe_data/insiderdesk/.env"
    assert len(notes) == 2 and notes[0].endswith(
        f"Make it a file of its own before you move the project: `cp {env} {env}.new && mv {env}.new {env}`."
    )
    assert notes[1].startswith("note: The desk is inside ~/Documents") and notes[1].endswith(
        "service install`"
    )
