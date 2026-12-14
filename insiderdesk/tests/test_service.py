"""``insiderdesk service`` and ``insiderdesk run --stay-awake``: the LaunchAgent and the systemd unit it
writes, the commands it gives launchctl and systemctl, and what it says. Offline: no service manager
is asked; stand-ins answer the way launchctl, systemctl and loginctl do."""

from __future__ import annotations

import errno
import os
import plistlib
import shlex
import stat
import subprocess
import types
from pathlib import Path

import pytest

from insiderdesk import cli, config, service
from insiderdesk.engine import DeskLock

WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno"
CONTACT = "Test Person test@example.com"
UID = 501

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

    def __init__(self, db: Path, unit: Path, *, reload=(0, "", ""), linger="no"):
        self.db, self.unit, self.reload_answer, self.linger = db, unit, reload, linger
        self.loaded = self.active = False
        self.pid = None
        self.calls: list[list[str]] = []

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        if cmd[0] == "loginctl":
            return answer(cmd, out=f"{self.linger}\n")
        assert cmd[:2] == ["systemctl", "--user"], cmd
        verb = cmd[2]
        if verb == "show":
            if not self.loaded:
                return answer(
                    cmd, out="LoadState=not-found\nActiveState=inactive\nSubState=dead\nMainPID=0\n"
                )
            state = (
                "ActiveState=active\nSubState=running"
                if self.active
                else "ActiveState=inactive\nSubState=dead"
            )
            return answer(
                cmd,
                out=f"LoadState=loaded\n{state}\nMainPID={self.pid or 0}\nNRestarts=0\nExecMainStatus=0\n",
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
    monkeypatch.setattr(service, "_euid", lambda: UID)  # an ordinary user, even where the suite runs as root
    return now


def mac(project: Path, manager) -> service.Launchd:
    return service.Launchd(manager, uid=UID, home=project.parent)


def linux(project: Path, manager) -> service.Systemd:
    return service.Systemd(manager, home=project.parent, user="me")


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
    assert len(notes) == 1 and "The database is inside ~/Desktop" in notes[0] and "--db" in notes[0]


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

    db = project / "var" / "insiderdesk.db"
    launchctl = Launchctl(db)
    backend = mac(project, launchctl)
    monkeypatch.setattr(service, "backend_for", lambda platform=None, run=None: backend)
    assert cli._desk_busy(DeskBusy(db, 77)) == 2
    assert "service" not in capsys.readouterr().out  # none installed
    backend.path.parent.mkdir(parents=True)
    backend.path.write_text("installed\n")
    cli._desk_busy(DeskBusy(db, 77))  # installed, but not running
    text = capsys.readouterr().out
    assert "It may be the background service" in text and "insiderdesk service uninstall" in text
    assert "starts it again" in text
    launchctl.loaded, launchctl.pid = True, 77  # the service's desk is the one in the way
    cli._desk_busy(DeskBusy(db, 77))
    text = capsys.readouterr().out
    assert "It is the background service: `insiderdesk service uninstall` stops it" in text
    launchctl.pid = 78  # the service runs, but another desk holds the database
    cli._desk_busy(DeskBusy(db, 77))
    assert "It may be the background service" in capsys.readouterr().out


def test_the_services_own_desk_does_not_point_at_the_service(project, monkeypatch, capsys):
    """Refused by a desk opened by hand, the service's desk writes into its log, and install and
    status show that log: there it must not say that the service is the desk in the way."""
    from insiderdesk.engine import DeskBusy

    def no_service_manager(platform=None, run=None):
        raise AssertionError("the service's own desk does not ask the service manager about itself")

    monkeypatch.setattr(service, "backend_for", no_service_manager)
    monkeypatch.setenv(service.SERVICE_MARK, "1")
    assert cli._desk_busy(DeskBusy(project / "var" / "insiderdesk.db", 77)) == 2
    text = capsys.readouterr().out
    assert "This is the background service's desk" in text and "Control-C" in text
    assert "uninstall" not in text and "serve" not in text


def test_a_folder_outside_the_home_folder_is_never_handed_to_chown(project, tmp_path, monkeypatch):
    elsewhere = tmp_path / "system"
    elsewhere.mkdir()
    plan = service.make_plan(db=str(elsewhere / "desk.db"), mac=True)
    monkeypatch.setattr(service, "_access", lambda path, mode: Path(path) != elsewhere)
    lines: list[str] = []
    assert service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append) == 2
    text = said(lines)
    assert "cannot install yet" in text and str(elsewhere) in text
    assert "chown" not in text and "Point --db or INSIDERDESK_DB at a file in a folder of your own" in text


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
        return types.SimpleNamespace(st_uid=0) if path == var else real_stat(path)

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
    assert "chown" not in text and "Point --db or INSIDERDESK_DB at a file in a folder of your own" in text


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
        "move the project's files out of ~/Downloads into a folder of their own, for example to "
        "~/insiderdesk." in notes[0]
    )
    assert "`cd ~/insiderdesk && " in notes[0]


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
    assert "With no desk running, move it out of ~/Desktop, with the desk.db-wal and -shm files" in notes[0]
    assert "point --db or INSIDERDESK_DB at its new place" in notes[0]


def test_a_settings_folder_in_a_guarded_folder_is_pointed_out(project, monkeypatch):
    settings_home = project.parent / "Documents" / "desk-settings"
    settings_home.mkdir(parents=True)
    monkeypatch.setenv("INSIDERDESK_HOME", str(settings_home))
    notes = notes_of(project, service.make_plan(db=None, mac=True))
    assert len(notes) == 1 and f"INSIDERDESK_HOME ({settings_home}) is inside ~/Documents" in notes[0]
    assert f"or put the settings in {project / '.env'}" in notes[0]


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
