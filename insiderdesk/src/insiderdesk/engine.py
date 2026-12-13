"""The desk: schedules the five bots, isolates their failures, and records every run.

Source bots (FORM 4 WATCH, CONGRESS RADAR, WHALE TRACKER) each loop on their own cadence. Whenever
one emits signals it wakes the pipeline, which runs CONVERGENCE and then BRIEF; the pipeline also
ticks on a timer so delivery retries and re-scores are never stranded.

``run_cycle`` does one ordered pass of everything and returns - that is what ``insiderdesk once``
(cron, GitHub Actions) uses, and what the tests drive.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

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
DISABLED_RECHECK_SECONDS = 300.0
MAX_BACKOFF_SECONDS = 900.0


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
        """Run one bot once. Never raises: failures are recorded and returned as None."""
        bot = self.bots[name]
        state = self.state[name]
        try:
            enabled, why = bot.enabled()
        except Exception as exc:
            enabled, why = False, f"{type(exc).__name__}: {exc}"
        state["enabled"], state["reason"] = enabled, why
        if not enabled:
            return None

        run_id = self.store.start_run(name)
        state["running"] = True
        started = time.monotonic()
        with count_requests() as sent:  # this run's own requests: other bots run at the same time
            try:
                stats = await bot.run_once()
            except asyncio.CancelledError:
                self.store.finish_run(run_id, RunStats(note="cancelled"), ok=False, error="cancelled")
                raise
            except HostBlocked as exc:
                state["failures"] += 1
                note = f"host cooling down for {exc.retry_in:.0f}s after a refusal"
                stats = RunStats(note=note, requests=sent.requests)
                self.store.finish_run(run_id, stats, ok=False, error=str(exc))
                log.warning("%s: %s", BOT_TITLES.get(name, name), note)
                return None
            except ConfigurationError as exc:
                state["failures"] += 1
                state["enabled"], state["reason"] = False, str(exc)
                self.store.finish_run(run_id, RunStats(note="not configured"), ok=False, error=str(exc))
                log.warning("%s: %s", BOT_TITLES.get(name, name), exc)
                return None
            except Exception as exc:
                state["failures"] += 1
                stats = RunStats(requests=sent.requests)
                self.store.finish_run(run_id, stats, ok=False, error=f"{type(exc).__name__}: {exc}")
                log.exception("%s failed", BOT_TITLES.get(name, name))
                return None
            finally:
                state["running"] = False
                state["last_duration"] = round(time.monotonic() - started, 2)
        state["failures"] = 0
        stats.requests = sent.requests
        self.store.finish_run(run_id, stats, ok=True)
        if stats.signals and name in SOURCE_BOTS:
            self.ctx.notify()
        if name == BOT_BRIEF and stats.scanned:
            self._ledger_wake.set()  # new alerts: let the paper ledger pick them up straight away
        return stats

    async def run_ledger(self) -> dict[str, int] | None:
        """Refresh the paper ledger. Never raises: it is bookkeeping, not part of the pipeline."""
        self._ledger_wake.clear()
        enabled, why = self.ledger.enabled()
        if not enabled:
            self.ledger_state.update(error=why, last=None)
            return None
        try:
            result = await self.ledger.refresh()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("paper ledger refresh failed")
            self.ledger_state.update(last_run_at=iso(self.ctx.now()), error=f"{type(exc).__name__}: {exc}")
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
        the next is never scheduled before the bot's main host leaves its cool-down.
        """
        state = self.state[name]
        if not state["enabled"]:
            return DISABLED_RECHECK_SECONDS
        try:
            delay = float(self.bots[name].interval())
        except Exception:
            delay = 300.0
        failed = stats is None and state["failures"]
        if failed:
            delay = min(MAX_BACKOFF_SECONDS, max(delay, 30.0) * 2 ** min(state["failures"] - 1, 5))
        if failed or (stats is not None and stats.errors):
            blocked = self.http.blocked_for(_primary_host(name))
            if blocked:
                delay = max(delay, blocked + 5.0)
        return delay

    async def _source_loop(self, name: str) -> None:
        state = self.state[name]
        while not self._stop.is_set():
            stats = await self.run_bot(name)
            delay = self.next_delay(name, stats)
            state["next_run_at"] = iso(datetime.fromtimestamp(time.time() + delay, tz=utcnow().tzinfo))
            await self._sleep(delay)

    async def _pipeline_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self.ctx.wake.wait(), timeout=PIPELINE_TICK_SECONDS)
            except asyncio.TimeoutError:
                pass
            if self._stop.is_set():
                break
            self.ctx.wake.clear()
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
                await self.run_bot(name)

    async def _ledger_loop(self) -> None:
        while not self._stop.is_set():
            await self.run_ledger()
            try:
                await asyncio.wait_for(self._ledger_wake.wait(), timeout=LEDGER_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def run_forever(self) -> None:
        """Run until :meth:`stop` is called (or the task is cancelled)."""
        self._mark_session()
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
        try:
            await self._stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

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
