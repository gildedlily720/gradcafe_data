"""Command line: ``insiderdesk <command>``.

``run`` opens the desk (five bots plus the terminal web UI in one process); ``once`` does a single
pass and exits (cron, GitHub Actions); everything else reads what the desk has recorded.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shlex
import signal
import socket
import sys
import textwrap
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__
from .briefing import BIDI_CONTROLS, number, plain, usd
from .config import ENV_VARS, SENSITIVE, Settings, env_example, program, shown_path, started_with_db
from .models import BOT_TITLES, BOTS, KIND_CONGRESS_TRADE, SIGNAL_KINDS

if TYPE_CHECKING:
    from .engine import DeskLock

log = logging.getLogger("insiderdesk")

OK, FAIL, INFO = "ok  ", "FAIL", "--  "
# How long a closing terminal waits for requests in flight: well under the unit's TimeoutStopSec=25,
# which must also cover the bots closing.
TERMINAL_GRACE_SECONDS = 10


# --- small text helpers -----------------------------------------------------------------------------
# What the console never receives: control characters other than newline and tab, the
# bidirectional embedding, override and isolate controls and the direction marks (the brief's own
# list, briefing.BIDI_CONTROLS, so the two cannot drift apart).
_TERMINAL_UNSAFE = re.compile(rf"[\x00-\x08\x0b-\x1f\x7f-\x9f{BIDI_CONTROLS}]")
# What breaks a line or moves to the next column. Inside one value it would start a line of its own
# (a forged table row, say), so ``flat`` turns each into a space; ``out`` keeps the layout's own.
_LINE_BREAKS = re.compile(r"\r\n|[\t\n\v\f\r\x1c-\x1e\x85\u2028\u2029]")


def out(text: str = "") -> None:
    """Print one block. A control character or a bidirectional control is printed as U+FFFD instead of
    reaching the terminal. Newlines and tabs pass, because they lay out the block: a value from a
    record (a name, a title, a remark, an error) goes into a line through :func:`flat`, or into a
    :func:`table`, so that its own line breaks cannot start a line of their own."""
    print(_TERMINAL_UNSAFE.sub("\ufffd", str(text)), flush=True)


def flat(value: Any) -> str:
    """``value`` as text for one line: each line break or tab in it becomes a space (None is "")."""
    return _LINE_BREAKS.sub(" ", "" if value is None else str(value))


def table(
    rows: Sequence[Sequence[Any]], headers: Sequence[str] | None = None, *, right: Sequence[int] = ()
) -> str:
    """Plain aligned columns, one line per row: every cell goes through :func:`flat`. ``right`` lists
    the column indexes to right-align."""
    data = [[flat(c) for c in row] for row in rows]
    if headers:
        data.insert(0, [flat(h) for h in headers])
    if not data:
        return ""
    widths = [max(len(row[i]) for row in data if i < len(row)) for i in range(max(len(r) for r in data))]
    lines = []
    for n, row in enumerate(data):
        cells = [
            (cell.rjust(widths[i]) if i in right else cell.ljust(widths[i])) for i, cell in enumerate(row)
        ]
        lines.append("  ".join(cells).rstrip())
        if headers and n == 0:
            lines.append("  ".join("-" * w for w in widths))
    return "\n".join(lines)


def _clip(text: Any, width: int) -> str:
    value = "" if text is None else str(text)
    return value if len(value) <= width else value[: width - 1] + "…"


def _dump(value: Any) -> None:
    out(json.dumps(value, indent=2, sort_keys=False, default=str))


def _figure(value: Any, spec: str) -> str:
    """A table figure: blank when the record gives none, "n/a" when it is not a usable number."""
    if value is None:
        return ""
    amount = number(value)
    return "n/a" if amount is None else format(amount, spec)


def _signal_row(data: dict[str, Any], filing: dict[str, Any]) -> str | None:
    """The report's own number of the row a congressional signal came from, when ``filing`` is the
    report its key names (``details.report_id``, ``details.row``)."""
    details = data.get("details") if isinstance(data.get("details"), dict) else {}
    report, row = details.get("report_id"), details.get("row")
    if data.get("kind") != KIND_CONGRESS_TRADE or report is None or row is None:
        return None
    return str(row) if str(report) == str(filing.get("ext_id")) else None


def _row_why(row: dict[str, Any], mine: str | None) -> str:
    """A filing row's "why" cell: a mark on the row the signal came from, then its kill reason."""
    mark = "this signal's row" if mine is not None and str(row.get("row")) == mine else None
    return _clip("; ".join(part for part in (mark, row["kill_reason_label"]) if part), 46)


def _size(row: dict[str, Any]) -> str:
    if row.get("amount_usd") is not None:
        return usd(row["amount_usd"])
    if row.get("amount_min") is not None:
        high = row.get("amount_max")
        return f"{usd(row['amount_min'])}-{usd(high)}" if high is not None else f"{usd(row['amount_min'])}+"
    return ""


# --- settings ---------------------------------------------------------------------------------------
def load_settings(args: argparse.Namespace) -> Settings:
    settings = Settings.load()
    if getattr(args, "db", None):
        settings.db_path = Path(args.db).expanduser()
    if getattr(args, "host", None):
        settings.host = args.host
    if getattr(args, "port", None):
        settings.port = int(args.port)
    if getattr(args, "log_level", None):
        settings.log_level = args.log_level.upper()
    return settings


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _bot_names(args: argparse.Namespace) -> list[str] | None:
    raw = getattr(args, "bots", None)
    if not raw:
        return None
    names = [b.strip().lower() for b in raw.split(",") if b.strip()]
    unknown = [b for b in names if b not in BOTS]
    if unknown:
        raise SystemExit(f"unknown bot(s): {', '.join(unknown)}; choose from {', '.join(BOTS)}")
    return names


def _open_store(settings: Settings):
    from .store import Store

    return Store(settings.db_path)


# --- run / once / serve -----------------------------------------------------------------------------
def _bind(host: str, port: int) -> socket.socket:
    """Bind the terminal's listening socket up front, so a busy port fails before any bot starts."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(True)
    return sock


def _desk_banner(engine: Any, settings: Settings, url: str | None) -> None:
    out(f"insiderdesk {__version__} - reads public filings, never places a trade")
    for name in BOTS:
        bot = engine.bots.get(name)
        if bot is None:
            why = engine.load_errors.get(name, "not selected")
            out(f"  {BOT_TITLES[name]:<15} {'off':<5}  {flat(why)}")
            continue
        try:
            enabled, why = bot.enabled()
        except Exception as exc:
            enabled, why = False, f"{type(exc).__name__}: {exc}"
        state = "on" if enabled else "error" if _local_failure(bot) else "off"
        out(f"  {BOT_TITLES[name]:<15} {state:<5}  {flat(why)}".rstrip())  # reasons in one column
    out(f"  database        {shown_path(settings.db_path)}")
    if url:
        out(f"  terminal        {url}")
    out("")


def _local_failure(bot: Any) -> bool:
    """Whether a check the bot can make without the network fails (a setting that cannot work)."""
    try:
        return any(check.ok is False for check in bot.local_checks())
    except Exception:
        return False


def _desk_busy(exc: Exception, settings: Settings) -> int:
    from . import service

    out(f"{exc}.")
    marked = bool(os.environ.get(service.SERVICE_MARK))  # set for the desk the background service starts
    installed, service_pid = (True, None) if marked else _service_desk()
    if marked or service_pid == os.getpid():  # the second: a service set up before the mark existed
        out(
            f"This is the background service's desk: it tries again within {service.RESTART_SECONDS} "
            "seconds, and starts once the other desk has stopped. If that one is open in a Terminal "
            "window, stop it there with Control-C."
        )
        return 2
    name = program()
    # The desk in the way most likely serves its terminal on the usual port: a view beside it takes another.
    port = settings.port + 1 if settings.port < 65535 else settings.port - 1
    db = getattr(exc, "db", None)
    # The view must open the same database: name it when this desk was not on the usual one.
    on_db = f" --db {shlex.quote(str(db))}" if db is not None and started_with_db() else ""
    out(
        f"Stop that desk first. To look at it meanwhile, open its terminal if it serves one, or run "
        f"`{name} serve --port {port}{on_db}` for a read-only view beside it."
    )
    if installed and service_pid is not None and service_pid == getattr(exc, "pid", None):
        out(
            f"It is the background service: `{name} service uninstall` stops it, and `{name} service "
            "status` shows how it is doing. Ending its process does not stop it: the service starts it again."
        )
    elif installed:
        out(
            f"It may be the background service: `{name} service status` shows it, and `{name} service "
            "uninstall` stops it. Ending its process does not: the service starts it again."
        )
    return 2


def _service_desk() -> tuple[bool, int | None]:
    """Whether `insiderdesk service install` has left its file for this user, and the process its
    desk runs as, when the service manager says so."""
    from . import service

    try:
        backend = service.backend_for()
        if backend is None or not backend.path.exists():
            return False, None
        state = backend.state()
    except OSError:
        return False, None
    return True, state.pid if state.running else None


def _stop_signals() -> list[int]:
    """The signals that close a desk cleanly: Control-C, a service manager's stop, and SIGHUP, which a
    Terminal window sends as it closes. Under nohup SIGHUP is ignored, and stays so."""
    signals = [signal.SIGINT, signal.SIGTERM]
    hangup = getattr(signal, "SIGHUP", None)
    if hangup is not None and signal.getsignal(hangup) == signal.SIG_DFL:
        signals.append(hangup)
    return signals


def _sample_desk(
    store: Any, settings: Settings, harm: str = "A desk on it would score and brief made-up records."
) -> bool:
    """True, after saying why, when the database holds the fictional sample desk."""
    from .store import KV_SAMPLE_DESK

    if store.kv_get(KV_SAMPLE_DESK) is None:
        return False
    out(f"{settings.db_path} holds the fictional sample desk written by `{program()} demo --keep`.")
    out(f"{harm} Point --db or INSIDERDESK_DB at another file.")
    return True


async def _run(settings: Settings, bot_names: list[str] | None, *, web: bool) -> int:
    from .engine import DeskBusy, DeskLock

    lock = DeskLock(settings.db_path)
    try:
        lock.acquire()  # before the port or the database: a second desk changes nothing
        return await _open_desk(settings, bot_names, web=web, lock=lock)
    except DeskBusy as exc:
        return _desk_busy(exc, settings)
    finally:
        lock.release()


async def _open_desk(settings: Settings, bot_names: list[str] | None, *, web: bool, lock: DeskLock) -> int:
    from .engine import Engine

    sock = None
    if web:
        try:
            sock = _bind(settings.host, settings.port)
        except OSError as exc:
            out(f"cannot open the terminal on {settings.host}:{settings.port}: {exc}")
            # Not a desk on this database: the lock above would have said so.
            out(
                "Another program is using that port; pick another one with --port, or with "
                "INSIDERDESK_PORT in the .env file (the only way for the background service)."
            )
            return 2
    engine = Engine(settings, bot_names=bot_names)
    try:
        lock.acquire()  # a new database: its folder exists now
    except BaseException:
        await engine.aclose()
        if sock is not None:
            sock.close()
        raise
    if _sample_desk(engine.store, settings):
        await engine.aclose()
        if sock is not None:
            sock.close()
        return 2
    url = f"http://{settings.host}:{settings.port}/" if web else None
    _desk_banner(engine, settings, url)

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in _stop_signals():
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows: Ctrl-C arrives as KeyboardInterrupt
            pass

    tasks = [asyncio.create_task(engine.run_forever(), name="engine")]
    server = None
    if web:
        import uvicorn

        from .web import create_app

        config = uvicorn.Config(
            create_app(settings, engine.store, engine),
            log_level="warning",
            access_log=False,
            lifespan="off",
            timeout_graceful_shutdown=TERMINAL_GRACE_SECONDS,
        )
        server = uvicorn.Server(config)
        tasks.append(asyncio.create_task(server.serve(sockets=[sock]), name="terminal"))
    waiter = asyncio.create_task(stop.wait(), name="stop")
    code = 0
    try:
        done, _ = await asyncio.wait([*tasks, waiter], return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task is not waiter and not task.cancelled() and task.exception() is not None:
                log.error("%s stopped: %r", task.get_name(), task.exception())
                code = 1
    finally:
        log.info("closing the desk")
        engine.stop()
        if server is not None:
            server.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)
        waiter.cancel()
        await engine.aclose()
        if sock is not None:
            sock.close()
    return code


def cmd_run(args: argparse.Namespace) -> int:
    settings = load_settings(args)
    setup_logging(settings.log_level)
    bots = _bot_names(args)
    awake = None
    if getattr(args, "stay_awake", False):
        from .service import stay_awake

        awake = stay_awake()
    try:
        return asyncio.run(_run(settings, bots, web=not args.no_web))
    except KeyboardInterrupt:
        return 130
    finally:
        if awake is not None:
            from .service import let_sleep

            let_sleep(awake)


def cmd_service(args: argparse.Namespace) -> int:
    from . import service

    return service.main(args.action, db=args.db, dry_run=args.dry_run, say=out)


def _stats_line(name: str, stats: Any, state: dict[str, Any]) -> list[Any]:
    title = BOT_TITLES.get(name, name)
    if stats is None:
        if not state.get("enabled", True):
            return [title, "off", "", "", "", "", "", "", state.get("reason", "")]
        return [title, "FAILED", "", "", "", "", "", "", "see the log above"]
    return [
        title,
        "ok",
        stats.scanned,
        stats.kept,
        stats.killed,
        stats.unparsed,  # records that exist but could not be read
        stats.errors,  # failed requests and other errors: nothing was read
        stats.signals,
        stats.note,
    ]


async def _once(settings: Settings, bot_names: list[str] | None, *, strict: bool, as_json: bool) -> int:
    from .engine import DeskBusy, DeskLock, Engine

    lock = DeskLock(settings.db_path)  # a pass beside a running desk would poll and brief twice
    try:
        lock.acquire()
        engine = Engine(settings, bot_names=bot_names)
        try:
            lock.acquire()  # a new database: its folder exists now
            if _sample_desk(engine.store, settings):
                return 2
            results = await engine.run_cycle()
            ledger = engine.ledger_state.get("last")
        finally:
            await engine.aclose()
    except DeskBusy as exc:
        return _desk_busy(exc, settings)
    finally:
        lock.release()
    rows = [_stats_line(name, stats, engine.state.get(name, {})) for name, stats in results.items()]
    failed = [n for n, s in results.items() if s is None and engine.state.get(n, {}).get("enabled", True)]
    ran = [n for n, s in results.items() if s is not None]
    if as_json:
        _dump(
            {
                "bots": {
                    name: (
                        {
                            "ok": True,
                            **{
                                k: getattr(stats, k)
                                for k in (
                                    "scanned",
                                    "kept",
                                    "killed",
                                    "unparsed",
                                    "errors",
                                    "signals",
                                    "requests",
                                    "note",
                                )
                            },
                        }
                        if stats is not None
                        else {
                            "ok": False,
                            "enabled": engine.state.get(name, {}).get("enabled", True),
                            "reason": engine.state.get(name, {}).get("reason", ""),
                        }
                    )
                    for name, stats in results.items()
                },
                "ledger": ledger,
                "load_errors": engine.load_errors,
            }
        )
    else:
        out(
            table(
                rows,
                ["bot", "run", "scanned", "kept", "killed", "unread", "errors", "signals", "note"],
                right=(2, 3, 4, 5, 6, 7),
            )
        )
        for name, err in engine.load_errors.items():
            out(f"{BOT_TITLES.get(name, name)}: could not load ({flat(err)})")
        if ledger:
            out(f"paper ledger: {', '.join(f'{k} {v}' for k, v in ledger.items() if v) or 'nothing to do'}")
    if not ran:
        return 2
    return 1 if (strict and (failed or engine.load_errors)) else 0


def cmd_once(args: argparse.Namespace) -> int:
    settings = load_settings(args)
    setup_logging(settings.log_level)
    return asyncio.run(_once(settings, _bot_names(args), strict=args.strict, as_json=args.json))


def cmd_serve(args: argparse.Namespace) -> int:
    """The terminal over an existing desk's database, opened read-only: beside a running desk, on a
    copy, or on a file this user may only read. A path with no database is refused, not created."""
    import sqlite3

    import uvicorn

    from .store import OutdatedDatabase, Store
    from .web import create_app

    settings = load_settings(args)
    setup_logging(settings.log_level)
    try:
        store = Store(settings.db_path, readonly=True)
    except FileNotFoundError:
        out(f"no database at {settings.db_path}: serve only shows the database of an existing desk.")
        out(f"Point --db or INSIDERDESK_DB at it, or start a desk with `{program()} run`.")
        return 2
    except OutdatedDatabase as exc:
        missing = ", ".join(exc.missing)
        out(f"{settings.db_path} was written by an earlier version of insiderdesk: it has no {missing}.")
        out("serve never changes the database, so it cannot bring it up to date. Start the desk once")
        name = program()
        out(f"with this version (`{name} run`, or restart its service): it upgrades the file as it")
        out(f"opens it. To upgrade a copy without running the bots, run `{name} stats --db PATH` on")
        out("it once. Then serve it again.")
        return 2
    except sqlite3.Error as exc:
        out(f"cannot read {settings.db_path}: {exc}")
        return 2
    try:
        sock = _bind(settings.host, settings.port)
    except OSError as exc:
        store.close()
        out(f"cannot open the terminal on {settings.host}:{settings.port}: {exc}")
        out("Another program is using that port; pick another one with --port or INSIDERDESK_PORT.")
        return 2
    try:
        out(
            f"insiderdesk terminal (read-only view of {settings.db_path}): http://{settings.host}:{settings.port}/"
        )
        config = uvicorn.Config(
            create_app(settings, store),
            log_level="warning",
            access_log=False,
            lifespan="off",
            timeout_graceful_shutdown=TERMINAL_GRACE_SECONDS,
        )
        try:
            asyncio.run(_serve_until_stopped(uvicorn.Server(config), sock))
        except KeyboardInterrupt:
            pass
    finally:
        store.close()
        sock.close()
    return 0


async def _serve_until_stopped(server: Any, sock: socket.socket) -> None:
    """Serve until SIGINT or SIGTERM, or SIGHUP (see :func:`_stop_signals`). While it serves, uvicorn
    takes SIGINT and SIGTERM itself; once shut down it puts back the handlers it found and raises the
    signal again. These handlers receive it, so the caller's cleanup runs: without them SIGTERM would
    end the process by its default action."""
    loop = asyncio.get_running_loop()
    for sig in _stop_signals():
        try:
            loop.add_signal_handler(sig, setattr, server, "should_exit", True)
        except (NotImplementedError, RuntimeError):  # Windows: Ctrl-C arrives as KeyboardInterrupt
            pass
    await server.serve(sockets=[sock])


def cmd_demo(args: argparse.Namespace) -> int:
    """Open the terminal on a throwaway database of fictional sample records. No network access."""
    import tempfile

    import uvicorn

    from . import demo
    from .store import Store
    from .web import create_app

    settings = load_settings(args)
    setup_logging(settings.log_level)
    settings.discord_webhook_url = ""  # a sample desk never sends anything anywhere
    holder = None
    if args.keep:
        path = Path(args.keep).expanduser()
        if path.exists():
            out(f"{path} already exists; --keep needs a new file so sample records never mix with real ones")
            return 2
    else:
        holder = tempfile.TemporaryDirectory(prefix="insiderdesk-demo-")
        path = Path(holder.name) / "demo.db"
    settings.db_path = path
    try:
        sock = _bind(settings.host, settings.port)
    except OSError as exc:
        out(f"cannot open the terminal on {settings.host}:{settings.port}: {exc}")
        return 2
    store = Store(path)
    try:
        built = demo.build(settings, store)
        out(demo.BANNER)
        out(", ".join(f"{n} {what}" for what, n in built.items()))
        out(f"sample terminal: http://{settings.host}:{settings.port}/   (Ctrl-C to close)")
        config = uvicorn.Config(
            create_app(settings, store, demo=True), log_level="warning", access_log=False, lifespan="off"
        )
        try:
            asyncio.run(_serve_until_stopped(uvicorn.Server(config), sock))
        except KeyboardInterrupt:
            pass
    finally:
        store.close()
        sock.close()
        if holder is not None:
            holder.cleanup()
    return 0


# --- doctor -----------------------------------------------------------------------------------------
def _mark(ok: bool | None) -> str:
    return INFO if ok is None else (OK if ok else FAIL)


def _in_container() -> bool:
    """Whether this process runs in a Docker or Podman container (each leaves its marker file)."""
    return any(Path(marker).exists() for marker in ("/.dockerenv", "/run/.containerenv"))


def _bind_check(host: str, port: int) -> tuple[bool | None, str]:
    """doctor's verdict on the terminal's bind address. Inside a container every address is the
    container's own: 0.0.0.0 there is reached only through the port the container publishes, which
    the container cannot see, so it is pointed out instead of failed."""
    if host in {"127.0.0.1", "localhost", "::1"}:
        return None, f"{host}:{port}"
    if host in {"0.0.0.0", "::", ""} and _in_container():
        return None, (
            f"{host}:{port} inside a container: only its published port reaches the terminal. Publish it "
            "on 127.0.0.1 (as deploy/docker-compose.yml does), never on every address: the terminal has no login"
        )
    return (
        False,
        f"{host}:{port} - the terminal has no login; bind to 127.0.0.1 unless a reverse proxy protects it",
    )


def _last_run(runs: dict[str, Any] | None) -> Any:
    """A bot's latest run as the desk recorded it (``bot_runs``): one that failed is a failure."""
    from .bots import Check

    last, good = (runs or {}).get("last_run"), (runs or {}).get("last_ok")
    if not last:
        return Check("last run", None, "none on record yet")
    if not last.get("finished_at"):
        return Check(
            "last run", None, f"started {last['started_at']}, not finished (running, or the desk stopped)"
        )
    went = (
        f"the last that went through ended {good['finished_at']}" if good else "none on record went through"
    )
    if last.get("ok"):
        note = flat(last.get("note") or "")
        return Check("last run", True, f"ended {last['finished_at']}" + (f": {note[:200]}" if note else ""))
    if last.get("error") == "cancelled":
        return Check(
            "last run", None, f"ended {last['finished_at']}, cancelled when the desk stopped; {went}"
        )
    error = flat(last.get("error") or "no error recorded")[:300]
    return Check("last run", False, f"ended {last['finished_at']}, failed: {error}; {went}")


async def _doctor(settings: Settings, *, offline: bool) -> int:
    from .bots import Check
    from .engine import Engine
    from .scoring import load_rubric
    from .scoring.rubric import RubricError
    from .store import DatabaseUnavailable

    checks: list[tuple[str, Check]] = []

    def add(group: str, name: str, ok: bool | None, detail: str) -> None:
        checks.append((group, Check(name, ok, detail)))

    add("setup", "version", None, f"insiderdesk {__version__}, Python {sys.version.split()[0]}")
    try:
        rubric = load_rubric(settings)
        add(
            "setup",
            "scoring rubric",
            True,
            f"version {rubric.version}, alert threshold {rubric.threshold:g}/100 ({rubric.path})",
        )
    except RubricError as exc:
        add("setup", "scoring rubric", False, str(exc))
    try:
        engine = Engine(settings)
    except DatabaseUnavailable as exc:  # it names the database itself
        add("setup", "database", False, unavailable_words(exc))
        _print_checks(checks)
        return 1
    except Exception as exc:
        add("setup", "database", False, f"{settings.db_path}: {type(exc).__name__}: {exc}")
        _print_checks(checks)
        return 1
    try:
        store = engine.store
        add("setup", "database", True, f"{shown_path(settings.db_path)} ({store.scalar('SELECT COUNT(*) FROM filings')} filings, "
            f"{store.scalar('SELECT COUNT(*) FROM whale_trades')} fills, {store.scalar('SELECT COUNT(*) FROM alerts')} alerts)")  # fmt: skip
        add("setup", "bind address", *_bind_check(settings.host, settings.port))
        try:
            runs = store.bot_status()
        except Exception as exc:
            runs = {}
            add("setup", "run records", False, f"{type(exc).__name__}: {exc}")
        for name in BOTS:
            title = BOT_TITLES[name]
            bot = engine.bots.get(name)
            if bot is None:
                if name in engine.load_errors:
                    add(title, "load", False, engine.load_errors[name])
                else:
                    add(title, "status", None, "off - not selected (INSIDERDESK_BOTS)")
                continue
            try:
                enabled, why = bot.enabled()
            except Exception as exc:
                enabled, why = False, f"{type(exc).__name__}: {exc}"
            add(title, "status", True if enabled else None, "on" if enabled else f"off - {why}")
            if enabled:
                checks.append((title, _last_run(runs.get(name))))
            try:  # offline: only what needs no network (the settings, what the desk recorded)
                for check in bot.local_checks() if offline else await bot.doctor():
                    checks.append((title, check))
            except Exception as exc:
                add(title, "check" if offline else "live check", False, f"{type(exc).__name__}: {exc}")
    finally:
        await engine.aclose()
    _print_checks(checks)
    failed = sum(1 for _, c in checks if c.ok is False)
    out("")
    out("all checks passed" if not failed else f"{failed} check(s) failed")
    if offline:
        out("(network checks skipped: --offline)")
    return 1 if failed else 0


def _print_checks(checks: list[tuple[str, Any]]) -> None:
    group = None
    for g, check in checks:
        if g != group:
            out("" if group is not None else "")
            out(g.upper() if g == "setup" else g)
            group = g
        out(f"  {_mark(check.ok)} {flat(check.name):<18} {flat(check.detail)}")


def cmd_doctor(args: argparse.Namespace) -> int:
    settings = load_settings(args)
    setup_logging("WARNING")
    return asyncio.run(_doctor(settings, offline=args.offline))


# --- read-only reports ------------------------------------------------------------------------------
def _lag_text(lag: dict[str, Any]) -> str:
    """'24d median, 2.7% over 45d (n=221)': the measured gap between a trade and its disclosure;
    'none counted (3 amended rows left out)' when the source has dated rows but none counts."""
    if not lag:
        return ""
    k = int(lag.get("amended_left_out") or 0)
    amended = [f"{k:,} amended row{'' if k == 1 else 's'} left out"] if k else []
    if not lag.get("n"):
        bad = int(lag.get("negative") or 0)
        why = [f"{bad:,} dated after {'its' if bad == 1 else 'their'} report"] if bad else []
        return "none counted" + (f" ({'; '.join(why + amended)})" if why or amended else "")
    late = f", {lag['over_limit_pct']}% over {lag['limit_days']}d" if lag.get("limit_days") else ""
    counted = "; ".join([f"{lag['n']:,}", *amended])
    return f"{lag['median']}d median{late} (n={counted})"


# Why a candidate was killed, in the few words of the stats line (models.KILL_REASONS has the long
# labels). A veto is stored as score_below_threshold with "vetoed" in the score, so it is told apart.
_CANDIDATE_KILLS = {
    "score_below_threshold": "below the threshold",
    "vetoed": "vetoed",
    "stale_at_first_sight": "too old to brief when scored",
    "score_error": "could not be scored or briefed",
}


def _killed_candidates(store: Any, since: str | None) -> str:
    """The window's killed candidates by why they died, under the funnel's window rule (history is
    left out): '15 below the threshold · 1 vetoed · 1 too old to brief when scored'."""
    from .models import kill_label

    where, params = "status = 'killed' AND is_backfill = 0", []
    if since:
        where, params = f"{where} AND created_at >= ?", [since]
    sql = f"SELECT kill_reason, COUNT(*) AS n FROM signals WHERE {where} GROUP BY kill_reason"
    counts: dict[str | None, int] = {row["kill_reason"]: row["n"] for row in store.query(sql, params)}
    sql = f"SELECT score_detail FROM signals WHERE {where} AND kill_reason = 'score_below_threshold'"
    vetoed = sum(
        1
        for row in store.query(sql + " AND score_detail LIKE '%\"vetoed\"%'", params)
        if isinstance(row["score_detail"], dict) and row["score_detail"].get("vetoed") is True
    )
    if vetoed:
        counts["score_below_threshold"] -= vetoed
        counts["vetoed"] = vetoed
    order = list(_CANDIDATE_KILLS)
    ranked = sorted(
        ((code, n) for code, n in counts.items() if n),
        key=lambda kv: (order.index(kv[0]) if kv[0] in order else len(order), -kv[1]),
    )
    return " · ".join(
        f"{n:,} {_CANDIDATE_KILLS.get(code or '') or kill_label(code) or 'no reason recorded'}"
        for code, n in ranked
    )


def cmd_stats(args: argparse.Namespace) -> int:
    from .web.app import overview

    settings = load_settings(args)
    store = _open_store(settings)
    try:
        data = overview(store, settings, None, args.window)
        killed_as = "" if args.json else _killed_candidates(store, data["window"]["since"])
    finally:
        store.close()
    if args.json:
        _dump(data)
        return 0
    funnel = data["funnel"]
    pct = funnel["noise_killed_pct"]
    out(f"insiderdesk funnel - {data['window']['label']}")
    out(
        f"scanned {funnel['scanned']:,} official records · noise killed {funnel['killed']:,}"
        + (f" ({pct}%)" if pct is not None else "")
        + f" · kept {funnel['kept']:,} · unreadable {funnel['unparsed']:,} · errors {funnel['errors']:,}"
    )
    sig, alerts = funnel["signals"], funnel["alerts"]
    waiting = f" · not yet scored {sig['new']:,}" if sig.get("new") else ""
    # A withdrawn brief was taken back before it went out; the rest were to be sent.
    unsent = [f"{alerts[k]:,} {label}" for k, label in UNSENT if alerts.get(k)]
    out(
        f"candidates {sig['total']:,} · killed {sig.get('killed', 0):,}{waiting} · passed {sig.get('passed', 0) + sig.get('briefed', 0):,}"
        f" · suppressed duplicates {sig.get('suppressed', 0):,} · briefs sent {alerts['delivered']:,} of {alerts['total'] - alerts['withdrawn']:,}"
        + (f" ({', '.join(unsent)})" if unsent else "")
    )
    if killed_as:
        out(f"killed candidates: {killed_as}")
    out("")
    rows = []
    for s in data["sources"]:
        lag = s.get("lag_days") or {}
        rows.append(
            [
                s["label"],
                s["scanned"],
                s["kept"],
                s["killed"],
                s["unparsed"],
                s["errors"],
                "" if s["noise_killed_pct"] is None else f"{s['noise_killed_pct']}%",
                _lag_text(lag),
            ]  # fmt: skip
        )
    out(
        table(
            rows,
            ["source", "scanned", "kept", "killed", "unread", "errors", "killed %", "disclosure lag"],
            right=(1, 2, 3, 4, 5, 6),
        )
    )
    if data["kill_reasons"]:
        out("")
        out("why records were killed")
        out(table([[r["n"], r["label"]] for r in data["kill_reasons"]], right=(0,)))
    out("")
    rows = []
    for b in data["bots"]:
        last = b.get("last_run") or {}
        state = "never ran" if not last else ("ok" if last.get("ok") else "failed")
        rows.append(
            [
                b["title"],
                state,
                last.get("finished_at") or last.get("started_at") or "",
                _clip(last.get("error") or last.get("note") or "", 70),
            ]
        )
    out(table(rows, ["bot", "last run", "at (UTC)", "note"]))
    return 0


def cmd_signals(args: argparse.Namespace) -> int:
    from .web.app import signals

    settings = load_settings(args)
    store = _open_store(settings)
    try:
        data = signals(
            store, status=args.status, kind=args.kind, limit=args.limit, include_backfill=args.backfill
        )
        hidden = 0  # history signals the same filters would show with --backfill
        if not data["items"] and not args.backfill:
            hidden = len(
                signals(store, status=args.status, kind=args.kind, limit=500, include_backfill=True)["items"]
            )
    finally:
        store.close()
    if args.json:
        _dump(data)
        return 0
    rows = []
    for s in data["items"]:
        score = "" if s["score"] is None else f"{s['score']:g}"
        rows.append(
            [
                s["id"],
                s["kind_label"],
                s["subject"],
                _clip(s["actor"], 28),
                s["direction"],
                _size(s),
                score,
                s["status"],
                _clip(s["kill_reason_label"], 44),
                (s["published_at"] or "")[:16],
            ]  # fmt: skip
        )
    if not rows:
        if hidden:
            many = "500 or more" if hidden >= 500 else str(hidden)
            out(
                f"no live signals; {many} history signal{'' if hidden == 1 else 's'} hidden (loaded as "
                "context when the desk first read its sources, never briefed): --backfill lists them"
            )
        elif args.status or args.kind:
            out("no signals match these filters")
        else:
            out("no signals recorded yet")
        return 0
    out(
        table(
            rows,
            ["id", "kind", "subject", "who", "side", "size", "score", "status", "why", "published"],
            right=(0, 5, 6),
        )
    )
    out("")
    out(f"`{program()} explain <id>` shows the full score and the evidence behind it.")
    return 0


UNSENT = (("pending", "waiting"), ("given_up", "given up"), ("withdrawn", "withdrawn"))


def _undelivered(a: dict[str, Any]) -> str:
    """Why a brief has not gone out: still being tried, or given up or withdrawn and never sent."""
    tries = f"{a['attempts']} attempt{'' if a['attempts'] == 1 else 's'}"
    reason = re.sub(r"(?i)^withdrawn before it was sent:\s*", "", a.get("status_reason") or "")
    if a.get("status") == "withdrawn":
        return "withdrawn before it was sent" + (f": {flat(reason)}" if reason else "")
    if a.get("status") == "given_up":
        return f"given up after {tries}, never sent: {flat(reason or a['delivery_error']) or 'no reason recorded'}"
    return f"NOT delivered yet ({tries}): {flat(a['delivery_error']) or 'waiting'}"


def cmd_alerts(args: argparse.Namespace) -> int:
    from .web.app import alerts

    settings = load_settings(args)
    store = _open_store(settings)
    try:
        data = alerts(store, args.limit)
    finally:
        store.close()
    if args.json:
        _dump(data)
        return 0
    if not data["items"]:
        out("no briefs yet - nothing has cleared the threshold")
        return 0
    for a in data["items"]:
        if a["delivered_at"]:
            delivery = f"sent via {flat(a['channel'])} at {flat(a['delivered_at'])}"
        else:
            delivery = _undelivered(a)
        out(f"#{a['id']} · signal {a['signal_id']} · created {flat(a['created_at'])} · {delivery}")
        for line in a["lines"]:
            out(f"  {flat(line)}")
        out("")
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    from .web.app import signal_detail

    settings = load_settings(args)
    store = _open_store(settings)
    try:
        data = signal_detail(store, args.signal_id)
    finally:
        store.close()
    if data is None:
        out(f"no signal with id {args.signal_id}")
        return 1
    if args.json:
        _dump(data)
        return 0
    title = f"{flat(data['subject'])} - {flat(data['subject_name'])}"
    out(f"signal {data['id']} · {flat(data['kind_label'])} · {title}")
    out(f"who       {flat(data['actor'])}" + (f" ({flat(data['actor_role'])})" if data["actor_role"] else ""))
    price = number(data["entry_price"])
    out(
        f"side      {flat(data['direction'])}   size {_size(data) or 'n/a'}"
        + (f"   price {price:g}" if price is not None else "")
    )
    out(f"traded    {flat(data['event_time']) or 'n/a'}   published {flat(data['published_at']) or 'n/a'}")
    out(f"record    {flat(data['official_url'])}")
    out("")
    if data["score"] is None:
        out(f"status    {flat(data['status'])} (not scored yet)")
    else:
        threshold = data.get("threshold")
        verdict = f" (threshold {threshold:g})" if threshold is not None else ""
        why = flat(data["kill_reason_label"]) if data["kill_reason"] else ""
        brief = data.get("alert") or {}
        if (
            data["status"] == "suppressed"
            and brief.get("status") == "withdrawn"
            and "superseded by" in (brief.get("status_reason") or "")
        ):  # not a repeat held back: its own brief was written, then a stronger signal superseded it
            why = f"its own brief was written, then {_undelivered(brief)}"
        out(
            f"score     {data['score']:g}/100{verdict} -> {flat(data['status'])}"
            + (f": {why}" if why else "")
        )
        out(
            table(
                [[f"{float(c['points']):+g}", c["code"], c["reason"]] for c in data["components"]], right=(0,)
            )
        )
    evidence = data.get("evidence") or {}
    if evidence.get("cluster"):
        out("")
        out(f"cluster within {flat(evidence.get('cluster_window_days', '?'))} days")
        out(
            table(
                [
                    [
                        m.get("name"),
                        m.get("role") or "",
                        m.get("first_date") or "",
                        usd(m.get("usd")) if m.get("usd") is not None else "",
                    ]
                    for m in evidence["cluster"]
                ]
            )
        )
    if evidence.get("overlap"):
        out("")
        out("cross-source overlap")
        out(
            table(
                [[m.get("name"), m.get("role") or "", m.get("first_date") or ""] for m in evidence["overlap"]]
            )
        )
    for filing in data.get("filings") or []:
        out("")
        out(f"filing {flat(filing['ext_id'])} ({flat(filing['source'])}) · {flat(filing['url'])}")
        # A congressional report numbers its rows itself, and the signal's key and "row N" use that
        # number; the listing order (seq) can run the other way (the Senate lists rows in reverse).
        mine = _signal_row(data, filing)
        rows = [
            [
                r.get("row") or r["seq"],
                r["tx_code"],
                r["tx_date"] or "",
                r["ticker"] or "",
                _clip(r["asset_name"], 34),
                _figure(r["shares"], ",.0f"),
                _figure(r["price"], "g"),
                _size(
                    {"amount_usd": r["value"], "amount_min": r["amount_min"], "amount_max": r["amount_max"]}
                ),
                r["disposition"],
                _row_why(r, mine),
            ]  # fmt: skip
            for r in filing["rows"]
        ]
        out(
            table(
                rows,
                ["#", "code", "date", "ticker", "asset", "shares", "price", "value", "result", "why"],
                right=(0, 5, 6, 7),
            )
        )
    alert = data.get("alert")
    if alert:
        out("")
        if alert.get("delivered_at"):
            state = f"sent via {flat(alert['channel'])} at {flat(alert['delivered_at'])}"
            state += f"; {flat(alert['status_reason'])}" if alert.get("status_reason") else ""
        else:
            state = _undelivered(alert)
        out(f"brief · {state}")
        for line in alert["lines"]:
            out(f"  {flat(line)}")
    return 0


def cmd_paper(args: argparse.Namespace) -> int:
    from .web.app import paper

    settings = load_settings(args)
    store = _open_store(settings)
    try:
        if args.refresh:
            if _sample_desk(store, settings, "A refresh would look up real prices for made-up positions."):
                return 2
            setup_logging("WARNING")
            asyncio.run(_refresh_ledger(settings))
        data = paper(store, settings)
    finally:
        store.close()
    if args.json:
        _dump(data)
        return 0
    s = data["summary"]
    out(
        f"paper ledger - {usd(data['stake_usd'])} hypothetical stake per delivered brief, stocks held {data['hold_days']} days. No real orders, ever."
    )
    if not s["positions"]:
        out("no delivered briefs yet, so no positions.")
        return 0
    out(
        f"{s['positions']} alerts: {s['open']} open, {s['closed']} closed, {s['pending']} waiting for an entry price, {s['skipped']} not tracked"
    )
    if s["priced"]:
        out(
            f"staked {usd(s['staked_usd'], cents=True)} -> worth {usd(s['value_usd'], cents=True)} "
            f"({s['pnl_usd']:+,.2f}, {s['return_pct']:+.2f}%) · {s['winners']} up, {s['losers']} down"
        )
        b = s["benchmark"]
        if b["positions"]:
            out(
                f"stock positions only: {b['pnl_usd']:+,.2f} vs {b['benchmark_pnl_usd']:+,.2f} for the same dollars in {b['symbol']} "
                f"(difference {b['excess_pnl_usd']:+,.2f})"
            )
    out("")
    rows = []
    for p in data["positions"]:
        rows.append(
            [
                p["id"],
                p["status"],
                _clip(p["label"], 40),
                (p["alerted_at"] or "")[:10],
                "" if p["entry_price"] is None else f"{p['entry_price']:g}",
                "" if p["last_price"] is None else f"{p['last_price']:g}",
                "" if p["pnl_usd"] is None else f"{p['pnl_usd']:+,.2f}",
                "" if p["return_pct"] is None else f"{p['return_pct']:+.1f}%",
                "" if p["benchmark_return_pct"] is None else f"{p['benchmark_return_pct']:+.1f}%",
                _clip(p["note"], 44),
            ]  # fmt: skip
        )
    out(
        table(
            rows,
            ["#", "status", "position", "alerted", "entry", "last", "P&L", "return", "SPY", "note"],
            right=(0, 4, 5, 6, 7, 8),
        )
    )
    return 0


async def _refresh_ledger(settings: Settings) -> None:
    from .http import Http
    from .paper import Ledger
    from .store import Store

    store = Store(settings.db_path)
    http = Http(settings, store)
    try:
        result = await Ledger(settings, store, http).refresh()
        log.info("ledger refreshed: %s", result)
    finally:
        await http.aclose()
        store.close()


def cmd_rubric(args: argparse.Namespace) -> int:
    from .web.app import rubric_view

    settings = load_settings(args)
    data = rubric_view(settings)
    if args.json:
        _dump(data)
        return 0
    import yaml

    out(
        f"scoring rubric version {data['version']} - a signal is briefed at {data['threshold']:g}/100 or more"
    )
    out(
        f"same subject is not briefed again within {data['alert_cooldown_hours']:g} h unless the score gains {data['realert_min_gain']:g} points"
    )
    for section in ("insider_buy", "congress_trade", "whale_cluster"):
        out("")
        out(f"[{section}]")
        out(yaml.safe_dump(data[section], sort_keys=False, default_flow_style=None, width=100).rstrip())
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    if args.example:
        sys.stdout.write(env_example())
        return 0
    from .config import load_env

    settings = load_settings(args)
    env = load_env()
    rows = []
    for name, (default, _description) in ENV_VARS.items():
        raw = env.get(name)
        if name in SENSITIVE:
            shown = "(set)" if raw else "(not set)"
        else:
            shown = raw if raw not in (None, "") else (default or "(empty)")
        rows.append([name, shown, "" if raw in (None, "") else "from your environment/.env"])
    out(table(rows, ["variable", "value in effect", ""]))
    out("")
    out(f"database: {shown_path(settings.db_path)}")
    out(f"`{program()} config --example` prints a commented .env template with every description.")
    return 0


def cmd_test_brief(args: argparse.Namespace) -> int:
    from .samples import TEST_BANNER, sample_briefs

    settings = load_settings(args)
    setup_logging("WARNING")
    briefs = sample_briefs(settings)
    out("Fictional examples of the three brief formats (not real signals):")
    out("")
    for brief in briefs:
        out(plain(brief))
        out("")
    if not args.send:
        out("Add --send to post the first example to your Discord webhook, clearly marked as a test.")
        return 0
    if not settings.discord_webhook_url:
        out("DISCORD_WEBHOOK_URL is not set, so there is nowhere to send a test.")
        return 1
    return asyncio.run(_send_test(settings, f"**{TEST_BANNER}**\n{briefs[0]}"))


async def _send_test(settings: Settings, content: str) -> int:
    from .http import Http
    from .sources import discord

    http = Http(settings)
    try:
        await discord.send(http, settings.discord_webhook_url, content)
    except Exception as exc:
        out(f"Discord did not accept the test message: {type(exc).__name__}: {flat(exc)}")
        return 1
    finally:
        await http.aclose()
    out("test message delivered to Discord.")
    return 0


def cmd_senate_agreement(args: argparse.Namespace) -> int:
    settings = load_settings(args)
    setup_logging("WARNING")
    return asyncio.run(_senate_agreement(settings))


async def _senate_agreement(settings: Settings) -> int:
    """Print the agreement the Senate eFD site shows right now. Reads only; never submits it."""
    from .http import Http
    from .sources.senate import AgreementChanged, SenateEFD
    from .store import Store

    # The check lifts a pause a refusal left in the desk's database. Where there is no database, it makes
    # none: another path than the desk's (a relative --db typed elsewhere) must not pass for the desk's.
    try:
        os.stat(settings.db_path)
        missing = False
    except (FileNotFoundError, NotADirectoryError):
        missing = True
    except OSError:  # there may be one, in a folder closed to you: opening it says what is wrong
        missing = False
    store = Store(":memory:" if missing else settings.db_path)
    http = Http(settings, store)
    try:
        efd = SenateEFD(http, settings, store)
        was_on, was_off_because = efd.enabled()
        agreement = await efd.agreement()
        is_on, off_because = efd.enabled()
    except AgreementChanged as exc:
        out(f"The Senate eFD agreement page has changed: {flat(exc)}")
        if exc.page_text:
            out("")
            out("The agreement card now reads (plain text; the page's numbering is not shown):")
            out(textwrap.fill(flat(exc.page_text), width=100))
        out("")
        out("This version of insiderdesk accepts the agreement only in the layout verified on 2026-12-13,")
        out("so the Senate feed stays off until insiderdesk is updated for the new page.")
        out("Nothing has been submitted.")
        return 1
    except Exception as exc:
        out(f"could not read the agreement page: {type(exc).__name__}: {flat(exc)}")
        return 1
    finally:
        await http.aclose()
        store.close()
    out("The Senate eFD site (efdsearch.senate.gov) requires every visitor to accept this before it")
    out("serves any report. This command only displays it; nothing has been submitted.")
    out("")
    out(agreement.text())
    out("")
    out(f"fingerprint of this text (SHA-256): {agreement.sha256}")
    matches = agreement.sha256 == settings.senate_agreement_sha256
    if matches:
        out("it matches SENATE_EFD_AGREEMENT_SHA256 in your settings.")
    else:
        out("it does NOT match SENATE_EFD_AGREEMENT_SHA256 in your settings: the site's text has changed.")
        out(f"after reading it, set SENATE_EFD_AGREEMENT_SHA256={agreement.sha256} to cover the new text.")
    out("")
    if settings.senate_accept_agreement and matches and not is_on:
        out(f"The Senate feed is OFF for now: {flat(off_because)}")
    elif settings.senate_accept_agreement and matches:
        out(
            "SENATE_EFD_ACCEPT_AGREEMENT=true: the desk accepts this agreement on your behalf when it needs a session."
        )
        if not was_on:
            out(f"Until this check the feed was off: {flat(was_off_because)}")
            out("The site answered normally just now, so the feed is on again.")
    elif settings.senate_accept_agreement:
        out("The Senate feed is OFF although SENATE_EFD_ACCEPT_AGREEMENT=true: your acceptance covered the")
        out("earlier text only. If you accept the text above as well, set the fingerprint shown above.")
    else:
        out(
            "The Senate feed is OFF. To turn it on, set SENATE_EFD_ACCEPT_AGREEMENT=true. That is your statement"
        )
        out(
            "that you have read the text above and that your use fits its limits; insiderdesk cannot judge that for you."
        )
    if missing:
        out("")
        where = os.path.abspath(settings.db_path)
        out(f"There is no database at {where} yet, so no desk's Senate pause was checked or lifted.")
        out("If your desk uses another database, run this again with its --db to check that desk's.")
    return 0


def cmd_version(_args: argparse.Namespace) -> int:
    out(__version__)
    return 0


# --- parser -----------------------------------------------------------------------------------------
class _Parser(argparse.ArgumentParser):
    """Options by their full names only: an abbreviation such as ``--d`` for ``--db`` would slip past
    the words that repeat the --db a desk was started with (:func:`insiderdesk.config.started_with_db`)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", metavar="PATH", help="SQLite database to use (default: INSIDERDESK_DB)")
    as_json = argparse.ArgumentParser(add_help=False)
    as_json.add_argument("--json", action="store_true", help="print machine-readable JSON")

    parser = _Parser(  # its subcommands' parsers are made the same way
        prog="insiderdesk",
        description="Five bots over free official feeds: SEC Form 4 open-market insider buys, House and Senate "
        "periodic transaction reports, Polymarket whale clusters - scored for convergence and briefed. "
        "Reads public data only; it never places a trade.",
    )
    parser.add_argument("--version", action="version", version=f"insiderdesk {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    p = sub.add_parser("run", parents=[common], help="open the desk: all bots plus the terminal web UI")
    p.add_argument("--no-web", action="store_true", help="run the bots without the terminal web UI")
    p.add_argument("--host", help="terminal bind address (default 127.0.0.1)")
    p.add_argument("--port", type=int, help="terminal port (default 8765)")
    p.add_argument("--bots", metavar="LIST", help=f"comma-separated subset of: {','.join(BOTS)}")
    p.add_argument("--log-level", help="DEBUG, INFO, WARNING ...")
    p.add_argument(
        "--stay-awake",
        action="store_true",
        help="macOS: keep the Mac from sleeping while it is on its power adapter (caffeinate -s)",
    )
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("once", parents=[common, as_json], help="one pass of every bot, then exit (cron, CI)")
    p.add_argument("--bots", metavar="LIST", help=f"comma-separated subset of: {','.join(BOTS)}")
    p.add_argument("--strict", action="store_true", help="exit 1 if any enabled bot failed")
    p.add_argument("--log-level", help="DEBUG, INFO, WARNING ...")
    p.set_defaults(func=cmd_once)

    p = sub.add_parser(
        "serve", parents=[common], help="terminal web UI only (read-only view of the database)"
    )
    p.add_argument("--host", help="bind address (default 127.0.0.1)")
    p.add_argument("--port", type=int, help="port (default 8765)")
    p.add_argument("--log-level", help="DEBUG, INFO, WARNING ...")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser(
        "demo", help="open the terminal on fictional sample records (no network, nothing is sent)"
    )
    p.add_argument("--host", help="bind address (default 127.0.0.1)")
    p.add_argument("--port", type=int, help="port (default 8765)")
    p.add_argument("--keep", metavar="PATH", help="write the sample database to a new file and keep it")
    p.add_argument("--log-level", help="DEBUG, INFO, WARNING ...")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser(
        "doctor", parents=[common], help="check settings, credentials and that every feed answers"
    )
    p.add_argument("--offline", action="store_true", help="skip the network checks")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser(
        "stats", parents=[common, as_json], help="the funnel: scanned, killed (and why), kept, briefed"
    )
    p.add_argument("--window", default="all", choices=["session", "24h", "7d", "30d", "all"])
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser(
        "signals", parents=[common, as_json], help="candidates that reached CONVERGENCE, with their fate"
    )
    p.add_argument("--status", help="comma-separated: new,killed,passed,briefed,suppressed")
    p.add_argument("--kind", choices=list(SIGNAL_KINDS))
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--backfill", action="store_true", help="include records loaded as startup context")
    p.set_defaults(func=cmd_signals)

    p = sub.add_parser("alerts", parents=[common, as_json], help="the briefs that were sent")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_alerts)

    p = sub.add_parser("explain", parents=[common, as_json], help="why one signal scored what it did")
    p.add_argument("signal_id", type=int)
    p.set_defaults(func=cmd_explain)

    p = sub.add_parser(
        "paper",
        parents=[common, as_json],
        help="the paper ledger: a hypothetical stake on every delivered brief",
    )
    p.add_argument("--refresh", action="store_true", help="fetch prices and update the ledger first")
    p.set_defaults(func=cmd_paper)

    p = sub.add_parser("rubric", parents=[common, as_json], help="print the scoring rubric in effect")
    p.set_defaults(func=cmd_rubric)

    p = sub.add_parser("config", parents=[common], help="show the settings in effect (secrets hidden)")
    p.add_argument("--example", action="store_true", help="print a commented .env template")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser(
        "test-brief", parents=[common], help="print example briefs; --send posts one to Discord as a test"
    )
    p.add_argument("--send", action="store_true")
    p.set_defaults(func=cmd_test_brief)

    p = sub.add_parser(
        "senate-agreement", parents=[common], help="show the Senate eFD agreement text and its fingerprint"
    )
    p.set_defaults(func=cmd_senate_agreement)

    p = sub.add_parser(
        "service",
        parents=[common],
        help="keep the desk running in the background: launchd on macOS, systemd on Linux",
        description="install: run the desk as a background service that starts again after a failure "
        "(macOS: also at login, and the Mac stays awake while on its power adapter). status: whether "
        "it runs, and the end of its log. uninstall: stop it and remove it; the database is kept.",
    )
    p.add_argument("action", nargs="?", default="status", choices=["install", "status", "uninstall"])
    p.add_argument(
        "--dry-run", action="store_true", help="show what install or uninstall would do; change nothing"
    )
    p.set_defaults(func=cmd_service)

    p = sub.add_parser("version", help="print the version")
    p.set_defaults(func=cmd_version)
    return parser


def unavailable_words(exc: Exception) -> str:
    """Why the database cannot be opened, and what to do, in a sentence. The service command knows what
    a run with sudo leaves behind and how to give it back: the words are the same as its install's."""
    from .service import unusable_database

    return unusable_database(exc.path) or str(exc)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    from .store import DatabaseUnavailable

    try:
        return int(args.func(args) or 0)
    except ValueError as exc:  # bad setting values surface here with a readable message
        out(f"configuration error: {exc}")
        return 2
    except DatabaseUnavailable as exc:  # --db naming a folder, a folder a sudo run left: a sentence
        out(unavailable_words(exc))
        return 2
    except BrokenPipeError:  # `insiderdesk stats | head`
        return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
