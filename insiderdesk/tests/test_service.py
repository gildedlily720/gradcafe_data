"""``insiderdesk service`` and ``insiderdesk run --stay-awake``: the LaunchAgent and the systemd unit it
writes, the commands it gives launchctl and systemctl, and what it says. Offline: no service manager
is asked; stand-ins answer the way launchctl, systemctl and loginctl do."""

from __future__ import annotations

import os
import plistlib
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
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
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
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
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
    assert f"move the whole project ({checkout})" in notes[0] and "~/gradcafe_data" in notes[0]
    assert "in its insiderdesk folder" in notes[0] and "python3 -m venv .venv" in notes[0]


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
    for action in ("install", "status", "uninstall"):
        lines: list[str] = []
        assert service.main(action, db=None, dry_run=False, say=lines.append) == 2
        assert "without sudo" in said(lines)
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
    lock_file(plan.db_path).write_text(f"{os.getpid()}\n")  # a desk that runs: named from its lock file
    lines.clear()
    service.install(mac(project, Launchctl(plan.db_path)), plan, say=lines.append, dry_run=True)
    assert f"Another desk is running on this database (process {os.getpid()})" in said(lines)


def test_a_busy_desk_names_the_service_once_one_is_installed(project, capsys):
    from insiderdesk.engine import DeskBusy

    assert cli._desk_busy(DeskBusy(project / "var" / "insiderdesk.db", 77)) == 2
    assert "service" not in capsys.readouterr().out
    backend = service.backend_for()
    if backend is None:
        pytest.skip("no service manager on this platform")
    backend.path.parent.mkdir(parents=True, exist_ok=True)
    backend.path.write_text("installed\n")
    cli._desk_busy(DeskBusy(project / "var" / "insiderdesk.db", 77))
    text = capsys.readouterr().out
    assert "insiderdesk service uninstall" in text and "starts it again" in text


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
