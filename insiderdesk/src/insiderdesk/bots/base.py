"""Bot contract.

A bot is constructed once with a shared :class:`Context` and then asked to ``run_once`` on a
schedule. It must be safe to call repeatedly: everything it has already processed is recorded in
the store, so a restart never re-alerts and never double-counts the funnel.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar

from ..config import Settings
from ..http import Http
from ..models import BOT_TITLES, RunStats
from ..store import Store
from ..timeutil import utcnow


@dataclass
class Context:
    """Everything a bot may touch. ``now`` is injectable so tests can pin the clock."""

    settings: Settings
    store: Store
    http: Http
    now: Callable[[], datetime] = utcnow
    # Set by source bots when they emit signals, so CONVERGENCE and BRIEF run without waiting.
    wake: asyncio.Event = field(default_factory=asyncio.Event)

    def notify(self) -> None:
        self.wake.set()


@dataclass
class Check:
    """One line of `insiderdesk doctor`: ``ok`` is True / False, or None for information only."""

    name: str
    ok: bool | None
    detail: str


class Bot(ABC):
    name: ClassVar[str]

    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.settings = ctx.settings
        self.store = ctx.store
        self.http = ctx.http
        self.log = logging.getLogger(f"insiderdesk.bots.{self.name}")

    @property
    def title(self) -> str:
        return BOT_TITLES.get(self.name, self.name.upper())

    def enabled(self) -> tuple[bool, str]:
        """``(True, "")`` when the bot can run, else ``(False, why)``, shown in the terminal as-is."""
        return True, ""

    def interval(self) -> float:
        """Seconds to wait before the next run. May depend on the clock (EDGAR closes overnight)."""
        return 60.0

    @abstractmethod
    async def run_once(self) -> RunStats:
        """Do one pass. Raise only for failures of the whole pass; per-item failures go into
        ``RunStats.errors`` (and an ERROR filing, so the item is retried)."""

    def describe(self) -> dict[str, object]:
        """Static facts for the terminal: what this bot watches and with which thresholds."""
        return {}

    def local_checks(self) -> list[Check]:
        """Checks that need no network, from the settings and from what the desk recorded: what
        `insiderdesk doctor --offline` shows, and a failing one marks a bot that is off as an error
        in the run banner. Must not send a request."""
        return []

    async def doctor(self) -> list[Check]:
        """Cheap live checks for `insiderdesk doctor` (reachability, credentials). Must not alert,
        must not write signals, and must never submit a form on the user's behalf."""
        return []
