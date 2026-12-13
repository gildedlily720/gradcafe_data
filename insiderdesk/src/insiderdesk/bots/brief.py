"""Bot 5 - BRIEF.

Writes the five-line brief for every signal CONVERGENCE passed and delivers it: to Discord when a
webhook is configured, otherwise to the console. An alert is created exactly once per signal and
delivery is retried with backoff, so a Discord outage delays a brief but never drops or repeats it.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ..briefing import build_brief, plain
from ..models import BOT_BRIEF, RunStats
from ..sources import discord
from ..store import SIG_PASSED
from ..timeutil import parse_iso
from .base import Bot, Check

MAX_ATTEMPTS = 8
RETRY_BASE_SECONDS = 30.0
RETRY_CAP_SECONDS = 900.0

CHANNEL_DISCORD = "discord"
CHANNEL_CONSOLE = "console"


def retry_wait(attempts: int) -> float:
    """Seconds to wait after ``attempts`` failed deliveries before trying again."""
    return min(RETRY_CAP_SECONDS, RETRY_BASE_SECONDS * 2 ** max(0, attempts - 1))


class Brief(Bot):
    name = BOT_BRIEF

    def interval(self) -> float:
        return 30.0

    @property
    def channel(self) -> str:
        return CHANNEL_DISCORD if self.settings.discord_webhook_url else CHANNEL_CONSOLE

    def describe(self) -> dict[str, object]:
        return {"channel": self.channel, "max_attempts": MAX_ATTEMPTS}

    def _to_brief(self) -> list[dict[str, Any]]:
        rows = self.store.signals(status=SIG_PASSED, include_backfill=False, limit=200)
        return sorted(rows, key=lambda s: s["id"])

    def _due(self) -> list[dict[str, Any]]:
        now = self.ctx.now()
        due = []
        for alert in self.store.pending_alerts(MAX_ATTEMPTS):
            last = parse_iso(alert.get("last_attempt_at"))
            if (
                alert["attempts"]
                and last is not None
                and now - last < timedelta(seconds=retry_wait(alert["attempts"]))
            ):
                continue
            due.append(alert)
        return due

    def pending(self) -> int:
        return len(self._to_brief()) + len(self._due())

    async def doctor(self) -> list[Check]:
        """Check the webhook without posting: Discord serves a webhook's own name and channel."""
        url = self.settings.discord_webhook_url
        if not url:
            return [
                Check("Discord webhook", None, "not set - briefs print to the console (DISCORD_WEBHOOK_URL)")
            ]
        if not discord.is_webhook_url(url):
            return [Check("Discord webhook", False, "DISCORD_WEBHOOK_URL is not a Discord webhook URL")]
        try:
            meta = await discord.check(self.http, url)
        except Exception as exc:  # the HTTP layer redacts the webhook token from its messages
            return [Check("Discord webhook", False, f"not reachable: {type(exc).__name__}: {exc}")]
        return [
            Check(
                "Discord webhook",
                True,
                f"reachable: webhook '{meta.get('name')}' in channel {meta.get('channel_id')}",
            )
        ]

    async def deliver(self, brief: str) -> str:
        if self.settings.discord_webhook_url:
            await discord.send(self.http, self.settings.discord_webhook_url, brief)
            return CHANNEL_DISCORD
        self.log.info("BRIEF\n%s", plain(brief))
        print(plain(brief) + "\n", flush=True)
        return CHANNEL_CONSOLE

    async def run_once(self) -> RunStats:
        stats = RunStats()
        for signal in self._to_brief():
            try:
                text = build_brief(signal)
            except Exception:
                self.log.exception("could not format a brief for signal %s", signal.get("id"))
                stats.errors += 1
                continue
            _, created = self.store.create_alert(
                signal["id"],
                kind=signal["kind"],
                subject=signal["subject"],
                score=float(signal["score"] or 0.0),
                brief=text,
            )
            if created:
                stats.scanned += 1
        for alert in self._due():
            try:
                channel = await self.deliver(alert["brief"])
            except Exception as exc:
                stats.errors += 1
                self.store.mark_alert_failed(alert["id"], f"{type(exc).__name__}: {exc}")
                self.log.warning(
                    "brief %s not delivered (attempt %s): %s", alert["id"], alert["attempts"] + 1, exc
                )
                continue
            self.store.mark_alert_delivered(alert["id"], channel)
            stats.signals += 1
            stats.kept += 1
        if stats.signals or stats.errors:
            stats.note = f"delivered {stats.signals} via {self.channel}" + (
                f", {stats.errors} failed" if stats.errors else ""
            )
        return stats
