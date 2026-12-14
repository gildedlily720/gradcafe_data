"""The desk: schedules the five bots, isolates their failures, and records every run.

Source bots (FORM 4 WATCH, CONGRESS RADAR, WHALE TRACKER) each loop on their own cadence. Whenever
one emits signals it wakes the pipeline, which runs CONVERGENCE and then BRIEF; the pipeline also
ticks on a timer so delivery retries and re-scores are never stranded.

``run_cycle`` does one ordered pass of everything and returns - that is what ``insiderdesk once``
(cron, GitHub Actions) uses, and what the tests drive.

No error ends a loop: a pass that fails, or whose record the database refuses (a write lock held
past the busy timeout, a full disk), is logged with its reason and tried again after a back-off.
Should a loop end all the same, ``run_forever`` raises, so the process exits non-zero and its
supervisor (systemd's ``Restart=on-failure``, Docker's restart policy) starts a fresh desk.

One desk per database: ``insiderdesk run`` and ``once`` hold a :class:`DeskLock` while they work, so
a second desk on the same file refuses to start instead of polling every source again and posting
briefs twice.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows: no flock, so no one-desk check
    fcntl = None  # type: ignore[assignment]

from .bots import Bot, Context, get_bot_class
from .config import Settings
from .http import ConfigurationError, HostBlocked, Http, count_requests
from .models import (
    BOT_BRIEF,
    BOT_CONGRESS,
    BOT_CONVERGENCE,
    BOT_FORM4,
    BOT_TITLES,
    BOT_WHALES,
    BOTS,
    RunStats,
)
from .paper import REFRESH_SECONDS as LEDGER_SECONDS
from .paper import Ledger
from .store import Store
from .timeutil import iso, utcnow

log = logging.getLogger("insiderdesk.engine")

SOURCE_BOTS = (BOT_FORM4, BOT_CONGRESS, BOT_WHALES)
PIPELINE_BOTS = (BOT_CONVERGENCE, BOT_BRIEF)
PIPELINE_TICK_SECONDS = 30.0
PIPELINE_MAX_BACKOFF_SECONDS = 300.0  # a failing pipeline still retries deliveries every 5 minutes
DISABLED_RECHECK_SECONDS = 300.0
MAX_BACKOFF_SECONDS = 900.0
LOOP_ERROR_SECONDS = 60.0  # the pause after an error outside a bot's own pass
LOOP_BUSY_TIMEOUT_SECONDS = 1.0  # how long a store call on the event loop waits for a lock held elsewhere


def _why(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


class DeskBusy(RuntimeError):
    """Another desk already holds this database."""

    def __init__(self, db: Path, pid: int | None):
        self.db, self.pid = db, pid
        super().__init__(f"another desk is already running on {db}" + (f" (process {pid})" if pid else ""))


class DeskLock:
    """One desk per database: an exclusive ``flock`` on ``<database>.lock``, held while a desk runs.

    The kernel drops the lock when the process ends, however it ends, so a desk that crashed or was
    killed never keeps the next one out; the file it leaves behind is harmless. The holder writes its
    process id into the file for the refusal message. Read-only views (``serve``, ``stats``) never
    take the lock.
    """

    def __init__(self, db_path: str | Path):
        self.db = Path(db_path)
        # Beside the file itself: SQLite follows a symbolic link, and so must the lock. A hard link
        # is another path to the same file and gets its own lock: that case is not detected.
        self.path = Path(f"{os.path.realpath(self.db)}.lock")
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        """Take the lock or raise :class:`DeskBusy`. Returns False, holding nothing, while the
        database's folder does not exist: no desk can have that database open yet, and creating the
        folder is the store's job. Calling it again once the lock is held does nothing."""
        if self._fd is not None or fcntl is None or str(self.db) == ":memory:":
            return True
        if not self.path.parent.is_dir():
            return False
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)  # never truncated before it is held
        except OSError as exc:
            return self._unchecked(exc)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pid = _read_pid(fd)
            os.close(fd)
            raise DeskBusy(self.db, pid) from None
        except OSError as exc:  # a file system without flock
            os.close(fd)
            return self._unchecked(exc)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return True

    def _unchecked(self, exc: OSError) -> bool:
        log.warning("cannot lock %s (%s): nothing stops a second desk on this database", self.path, exc)
        return True

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            os.ftruncate(fd, 0)  # still held here, so no other desk is reading the old process id
        except OSError:
            pass
        os.close(fd)  # closing the file drops the lock


def _read_pid(fd: int) -> int | None:
    try:
        return int(os.pread(fd, 32, 0).decode().strip())
    except (OSError, ValueError):
        return None  # the holder has not written it yet


class Engine:
    def __init__(
        self,
        settings: Settings,
        *,
        store: Store | None = None,
        http: Http | None = None,
        bot_names: Iterable[str] | None = None,
        bots: dict[str, Bot] | None = None,
        now: Callable[[], datetime] = utcnow,
    ):
        self.settings = settings
        self.store = store or Store(settings.db_path)
        self.http = http or Http(settings, self.store)
        self._owns_http = http is None
        self._owns_store = store is None
        self.ctx = Context(settings=settings, store=self.store, http=self.http, now=now)
        self.load_errors: dict[str, str] = {}
        self.state: dict[str, dict[str, Any]] = {}
        self._stop = asyncio.Event()
        self._pipeline_failures = 0  # consecutive pipeline passes in which CONVERGENCE or BRIEF failed
        self.started_at: str | None = None
        self.ledger = Ledger(settings, self.store, self.http, now=now)
        self.ledger_state: dict[str, Any] = {"last_run_at": None, "last": None, "error": None}
        self._ledger_wake = asyncio.Event()

        if bots is not None:
            self.bots = dict(bots)
        else:
            wanted = [b.lower() for b in (bot_names or settings.bots or BOTS)]
            unknown = [b for b in wanted if b not in BOTS]
            if unknown:
                raise ValueError(f"unknown bot(s): {', '.join(unknown)}; choose from {', '.join(BOTS)}")
            self.bots = {}
            for name in BOTS:  # keep the canonical order
                if name not in wanted:
                    continue
                try:
                    self.bots[name] = get_bot_class(name)(self.ctx)
                except Exception as exc:  # a broken bot must not take the desk down
                    log.exception("could not load bot %s", name)
                    self.load_errors[name] = f"{type(exc).__name__}: {exc}"
        for name in self.bots:
            self.state[name] = {
                "enabled": True,
                "reason": "",
                "running": False,
                "failures": 0,
                "next_run_at": None,
            }
        for name, err in self.load_errors.items():
            self.state[name] = {
                "enabled": False,
                "reason": err,
                "running": False,
                "failures": 0,
                "next_run_at": None,
            }

    # -- one guarded run ---------------------------------------------------------------------------
    async def run_bot(self, name: str) -> RunStats | None:
        """Run one bot once. Never raises: failures are recorded and returned as None.

        The run's record in ``bot_runs`` is bookkeeping. When the database refuses it (a write lock
        held past the busy timeout, a full disk), the error is logged and the loop goes on: without
        a start record the pass is skipped, as nothing it read could be stored either.
        """
        bot = self.bots[name]
        state = self.state[name]
        try:
            enabled, why = bot.enabled()
        except Exception as exc:
            enabled, why = False, _why(exc)
        state["enabled"], state["reason"] = enabled, why
        if not enabled:
            return None

        try:
            run_id = self.store.start_run(name)
        except Exception as exc:
            state["failures"] += 1
            log.error(
                "%s: pass skipped, the database refused its record (%s)",
                BOT_TITLES.get(name, name),
                _why(exc),
            )
            return None
        state["running"] = True
        started = time.monotonic()
        with count_requests() as sent:  # this run's own requests: other bots run at the same time
            try:
                stats = await bot.run_once()
            except asyncio.CancelledError:
                self._finish(name, run_id, RunStats(note="cancelled"), ok=False, error="cancelled")
                raise
            except HostBlocked as exc:
                state["failures"] += 1
                note = f"host cooling down for {exc.retry_in:.0f}s after a refusal"
                stats = RunStats(note=note, requests=sent.requests)
                self._finish(name, run_id, stats, ok=False, error=str(exc))
                log.warning("%s: %s", BOT_TITLES.get(name, name), note)
                return None
            except ConfigurationError as exc:
                state["failures"] += 1
                state["enabled"], state["reason"] = False, str(exc)
                self._finish(name, run_id, RunStats(note="not configured"), ok=False, error=str(exc))
                log.warning("%s: %s", BOT_TITLES.get(name, name), exc)
                return None
            except Exception as exc:
                state["failures"] += 1
                stats = RunStats(requests=sent.requests)
                self._finish(name, run_id, stats, ok=False, error=_why(exc))
                log.exception("%s failed: %s", BOT_TITLES.get(name, name), _why(exc))
                return None
            finally:
                state["running"] = False
                state["last_duration"] = round(time.monotonic() - started, 2)
        stats.requests = sent.requests
        if not self._finish(name, run_id, stats, ok=True):
            state["failures"] += 1  # its records may be stored, but the database is refusing writes
            return None
        state["failures"] = 0
        if stats.signals and name in SOURCE_BOTS:
            self.ctx.notify()
        if name == BOT_BRIEF and stats.signals:
            self._ledger_wake.set()  # briefs delivered: let the paper ledger book them straight away
        return stats

    def _finish(self, name: str, run_id: int, stats: RunStats, *, ok: bool, error: str | None = None) -> bool:
        """Record the end of a run. A database that refuses the write is logged, never raised."""
        try:
            self.store.finish_run(run_id, stats, ok=ok, error=error)
        except Exception as exc:
            log.error(
                "%s: the database refused the record of a run (%s)", BOT_TITLES.get(name, name), _why(exc)
            )
            return False
        return True

    async def run_ledger(self) -> dict[str, int] | None:
        """Refresh the paper ledger. Never raises: it is bookkeeping, not part of the pipeline."""
        self._ledger_wake.clear()
        try:
            enabled, why = self.ledger.enabled()
            if not enabled:
                self.ledger_state.update(error=why, last=None)
                return None
            result = await self.ledger.refresh()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("paper ledger refresh failed: %s", _why(exc))
            self.ledger_state.update(last_run_at=iso(self.ctx.now()), error=_why(exc))
            return None
        self.ledger_state.update(last_run_at=iso(self.ctx.now()), last=result, error=None)
        return result

    async def run_cycle(self, names: Iterable[str] | None = None) -> dict[str, RunStats | None]:
        """One ordered pass: source bots concurrently, then CONVERGENCE, then BRIEF."""
        selected = set(names) if names else set(self.bots)
        self._mark_session()
        results: dict[str, RunStats | None] = {}
        sources = [n for n in SOURCE_BOTS if n in self.bots and n in selected]
        for name, stats in zip(
            sources, await asyncio.gather(*(self.run_bot(n) for n in sources)), strict=True
        ):
            results[name] = stats
        for name in PIPELINE_BOTS:
            if name in self.bots and name in selected:
                results[name] = await self.run_bot(name)
        self.ctx.wake.clear()
        await self.run_ledger()
        return results

    # -- long-running mode -------------------------------------------------------------------------
    def _mark_session(self) -> None:
        if self.started_at is None:
            self.started_at = iso(self.ctx.now())
            self.store.kv_set("session_started_at", self.started_at)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=max(0.0, seconds))
        except asyncio.TimeoutError:
            pass

    def next_delay(self, name: str, stats: RunStats | None) -> float:
        """Seconds until a source bot's next pass, given what its last one returned.

        The bot's own interval, doubled per consecutive failed pass (up to
        :data:`MAX_BACKOFF_SECONDS`). After a failed pass, or one that finished with item errors,
        the next is never scheduled before the bot's main host leaves its cool-down. An interval the
        bot cannot give, or one that is not a finite number, counts as 300 seconds.
        """
        state = self.state[name]
        if not state["enabled"]:
            return DISABLED_RECHECK_SECONDS
        try:
            delay = float(self.bots[name].interval())
        except Exception:
            delay = 300.0
        if not math.isfinite(delay):  # NaN would run the next pass at once, infinity never
            delay = 300.0
        failed = stats is None and state["failures"]
        if failed:
            delay = min(MAX_BACKOFF_SECONDS, max(delay, 30.0) * 2 ** min(state["failures"] - 1, 5))
        if failed or (stats is not None and stats.errors):
            blocked = self.http.blocked_for(_primary_host(name))
            if blocked:
                delay = max(delay, blocked + 5.0)
        return delay

    def pipeline_delay(self) -> float:
        """Seconds until the next timed pipeline pass: the tick, doubled per consecutive pass in
        which CONVERGENCE or BRIEF failed (up to :data:`PIPELINE_MAX_BACKOFF_SECONDS`). A locked
        database costs every write a busy wait on the event loop, so a failing pipeline must not
        retry at full speed. A pass in which each bot worked or had nothing to do ends the back-off,
        and new signals still wake it at once."""
        failures = self._pipeline_failures
        if not failures:
            return PIPELINE_TICK_SECONDS
        return min(PIPELINE_MAX_BACKOFF_SECONDS, PIPELINE_TICK_SECONDS * 2 ** min(failures, 5))

    async def _source_loop(self, name: str) -> None:
        state = self.state[name]
        while not self._stop.is_set():
            try:
                stats = await self.run_bot(name)
                delay = self.next_delay(name, stats)
            except Exception as exc:  # run_bot never raises; this keeps the loop alive whatever happens
                state["failures"] += 1
                delay = LOOP_ERROR_SECONDS
                log.exception(
                    "%s: loop error (%s); next pass in %.0f s", BOT_TITLES.get(name, name), _why(exc), delay
                )
            try:  # a time past the calendar is shown as unknown; the loop goes on all the same
                due = iso(datetime.fromtimestamp(time.time() + delay, tz=utcnow().tzinfo))
            except (OverflowError, ValueError, OSError):
                due = None
            state["next_run_at"] = due
            await self._sleep(delay)

    async def _pipeline_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self.ctx.wake.wait(), timeout=self.pipeline_delay())
            except asyncio.TimeoutError:
                pass
            if self._stop.is_set():
                break
            self.ctx.wake.clear()
            try:
                await self._pipeline_pass()
            except Exception as exc:  # run_bot never raises; this keeps the loop alive whatever happens
                log.exception("pipeline: loop error (%s); next pass in %.0f s", _why(exc), LOOP_ERROR_SECONDS)
                await self._sleep(LOOP_ERROR_SECONDS)

    async def _pipeline_pass(self) -> None:
        failed = False
        for name in PIPELINE_BOTS:
            bot = self.bots.get(name)
            if bot is None:
                continue
            pending = getattr(bot, "pending", None)
            try:
                if callable(pending) and not pending():
                    continue  # nothing to do: do not record an empty run
            except Exception:
                pass
            before = self.state[name]["failures"]
            await self.run_bot(name)
            failed = failed or self.state[name]["failures"] > before
        self._pipeline_failures = self._pipeline_failures + 1 if failed else 0

    async def _ledger_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.run_ledger()
            except Exception as exc:  # run_ledger never raises; this keeps the loop alive whatever happens
                log.exception("paper ledger: loop error (%s)", _why(exc))
            try:
                await asyncio.wait_for(self._ledger_wake.wait(), timeout=LEDGER_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def run_forever(self) -> None:
        """Run until :meth:`stop` is called (or the task is cancelled).

        Raises :class:`RuntimeError` when a loop ends while the desk is open. The loops catch every
        error, so only a bug can do that; the desk then closes rather than stay up without the loop,
        and the process exits non-zero for its supervisor to start a fresh one.

        The bots, and under ``insiderdesk run`` the terminal, share the event loop: a store call
        that waits there for another connection's write lock freezes them all. So the loop's own
        connection waits :data:`LOOP_BUSY_TIMEOUT_SECONDS` at most; the pass then fails, and its
        back-off tries it again.
        """
        self._mark_session()
        self.store.set_busy_timeout(LOOP_BUSY_TIMEOUT_SECONDS)
        tasks = [
            asyncio.create_task(self._source_loop(n), name=f"bot:{n}") for n in SOURCE_BOTS if n in self.bots
        ]
        if any(n in self.bots for n in PIPELINE_BOTS):
            tasks.append(asyncio.create_task(self._pipeline_loop(), name="pipeline"))
        if not tasks:
            log.warning("no bots to run")
            return
        if self.ledger.enabled()[0]:
            tasks.append(asyncio.create_task(self._ledger_loop(), name="ledger"))
        log.info("desk open: %s", ", ".join(BOT_TITLES.get(n, n) for n in self.bots))
        stopped = asyncio.create_task(self._stop.wait(), name="stop")
        try:
            done, _ = await asyncio.wait([*tasks, stopped], return_when=asyncio.FIRST_COMPLETED)
            ended = next((t for t in tasks if t in done), None)
            if ended is not None and not self._stop.is_set():
                exc = None if ended.cancelled() else ended.exception()
                why = (
                    _why(exc)
                    if exc is not None
                    else ("it was cancelled" if ended.cancelled() else "it returned")
                )
                log.critical("%s stopped while the desk was open (%s); closing the desk", ended.get_name(), why,
                             exc_info=exc)  # fmt: skip
                raise RuntimeError(f"{ended.get_name()} stopped while the desk was open ({why})") from exc
        finally:
            stopped.cancel()
            for t in tasks:
                t.cancel()
            await asyncio.gather(stopped, *tasks, return_exceptions=True)

    def stop(self) -> None:
        self._stop.set()
        self.ctx.wake.set()
        self._ledger_wake.set()

    async def aclose(self) -> None:
        if self._owns_http:
            await self.http.aclose()
        if self._owns_store:
            self.store.close()

    # -- status for the terminal -------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """Live per-bot state merged with what each bot says about itself."""
        out: dict[str, Any] = {}
        for name in BOTS:
            state = dict(self.state.get(name, {"enabled": False, "reason": "not selected", "running": False}))
            bot = self.bots.get(name)
            state["title"] = BOT_TITLES.get(name, name)
            if bot is not None:
                try:
                    state["about"] = bot.describe()
                except Exception as exc:
                    state["about"] = {"error": str(exc)}
            out[name] = state
        return out


def _primary_host(bot_name: str) -> str:
    return {
        BOT_FORM4: "www.sec.gov",
        BOT_CONGRESS: "disclosures-clerk.house.gov",
        BOT_WHALES: "data-api.polymarket.com",
    }.get(bot_name, "")
