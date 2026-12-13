"""Bot 5 - BRIEF.

Writes the five-line brief for every signal CONVERGENCE passed and delivers it: to Discord when a
webhook is configured, otherwise to the console. An alert is created exactly once per signal.

Before every delivery attempt the signal is read again. A brief whose signal no longer passes (a
veto, a re-score under the threshold) is withdrawn and never sent; one whose signal has new evidence
waiting for CONVERGENCE waits for that score. What is sent is rebuilt from the signal as it stands.

A failed delivery is retried with capped backoff for as long as the brief is news (the alert age
limit, ``ALERT_MAX_AGE_HOURS``); a failure that will not pass by itself (a deleted webhook, a bad
URL) gets :data:`MAX_ATTEMPTS` tries. Then the alert is given up with the reason on record, so a
brief is never dropped silently. A brief that never went out holds nothing back: whichever way it
stops (withdrawn, or given up on either path), the signals it held back as duplicates within the
cool-down are scored again, in the same transaction. Delivery is at-least-once: a POST that timed out
may still have been posted, and it is tried again (see ``sources/discord.py``).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any

from ..briefing import build_brief, plain
from ..http import HTTPError
from ..models import BOT_BRIEF, RunStats, kill_label
from ..scoring import load_rubric
from ..sources import discord
from ..store import ALERT_GIVEN_UP, ALERT_PENDING, ALERT_WITHDRAWN, SIG_BRIEFED, SIG_KILLED, SIG_PASSED
from ..timeutil import iso, parse_iso
from .base import Bot, Check
from .convergence import news_deadline, unbriefable

MAX_ATTEMPTS = 8  # tries for a brief whose failure will not pass by itself (a deleted webhook, a bad URL)
RETRY_BASE_SECONDS = 30.0
RETRY_CAP_SECONDS = 900.0
NO_AGE_LIMIT_RETRY_HOURS = 48.0  # how long a failing brief is retried when ALERT_MAX_AGE_HOURS is 0
DOCTOR_LOOKBACK_DAYS = 7

CHANNEL_DISCORD = "discord"
CHANNEL_CONSOLE = "console"


def retry_wait(attempts: int) -> float:
    """Seconds to wait after ``attempts`` failed deliveries before trying again."""
    return min(RETRY_CAP_SECONDS, RETRY_BASE_SECONDS * 2 ** max(0, attempts - 1))


def transient(exc: BaseException) -> bool:
    """A failure that can pass by itself: an outage, a timeout, a rate limit, a broken pipe."""
    if isinstance(exc, HTTPError):
        return exc.status == 0 or exc.status in (408, 429) or exc.status >= 500
    return isinstance(exc, (OSError, asyncio.TimeoutError))


class Brief(Bot):
    name = BOT_BRIEF

    def enabled(self) -> tuple[bool, str]:
        """Off while ``DISCORD_WEBHOOK_URL`` is set to something that is not a webhook address: no
        brief is written or tried until it is corrected, so none is used up on an address that
        cannot work. Not set at all is fine: briefs then print to the console."""
        problem = self.settings.discord_webhook_problem
        if problem:
            return False, (
                f"DISCORD_WEBHOOK_URL is not a Discord webhook URL: {problem}. No brief is sent until it "
                "is corrected, or emptied to print briefs to the console"
            )
        return True, ""

    def interval(self) -> float:
        return 30.0

    @property
    def channel(self) -> str:
        return CHANNEL_DISCORD if self.settings.discord_webhook_url else CHANNEL_CONSOLE

    def describe(self) -> dict[str, object]:
        limit = self.settings.alert_max_age_hours
        counts = self.store.alert_counts()
        return {
            "channel": self.channel,
            "retried_for": f"as long as a brief is news ({limit:g} h after publication)"
            if limit > 0
            else f"for {NO_AGE_LIMIT_RETRY_HOURS:g} h after it was written",
            "tries_when_refused": MAX_ATTEMPTS,
            "not_sent": {
                "waiting": counts[ALERT_PENDING],
                "withdrawn": counts[ALERT_WITHDRAWN],
                "given_up": counts[ALERT_GIVEN_UP],
            },
        }

    @cached_property
    def cooldown_hours(self) -> float | None:
        """The rubric's cool-down between briefs on one subject: a brief that will not go out
        re-opens the duplicates decided within it. Read only when a brief will not go out; when the
        rubric cannot be loaded, whatever the error, it is None and every duplicate on the subject is
        re-opened, so a broken override never stops a delivery."""
        try:
            return load_rubric(self.settings).alert_cooldown_hours
        except Exception as exc:
            self.log.warning(
                "scoring rubric not loaded (%s): a brief that will not go out re-opens every duplicate", exc
            )
            return None

    def _to_brief(self) -> list[dict[str, Any]]:
        rows = self.store.signals(status=SIG_PASSED, include_backfill=False, limit=200)
        return sorted(rows, key=lambda s: s["id"])

    def _deadline(self, alert: dict[str, Any], signal: dict[str, Any] | None) -> datetime:
        """Until when a brief is worth sending: while its signal is news by CONVERGENCE's own age rule,
        or for :data:`NO_AGE_LIMIT_RETRY_HOURS` after it was written when there is no age limit."""
        deadline = news_deadline(signal, self.settings.alert_max_age_hours) if signal else None
        if deadline is None:
            written = parse_iso(alert.get("created_at")) or self.ctx.now()
            deadline = written + timedelta(hours=NO_AGE_LIMIT_RETRY_HOURS)
        return deadline

    def _due(self) -> list[dict[str, Any]]:
        """Alerts to act on now: those past their backoff, unless new evidence on the signal waits
        for CONVERGENCE (it may veto the brief), and those whose time is up, to be closed."""
        now = self.ctx.now()
        due = []
        for alert in self.store.pending_alerts():
            signal = self.store.get_signal(alert["signal_id"])
            if signal is not None and now < self._deadline(alert, signal):
                if signal["rescore"]:
                    continue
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

    def local_checks(self) -> list[Check]:
        """The webhook setting as written (nothing is sent) and the briefs given up lately."""
        setting = self._webhook_setting() or Check(
            "Discord webhook", None, "set to a webhook address; not asked without the network"
        )
        return [setting, *self._given_up_check()]

    async def doctor(self) -> list[Check]:
        """Check the webhook without posting (Discord serves a webhook's own name and channel), and
        name the briefs that were given up lately."""
        return [await self._webhook_check(), *self._given_up_check()]

    def _given_up_check(self) -> list[Check]:
        since = iso(self.ctx.now() - timedelta(days=DOCTOR_LOOKBACK_DAYS))
        given_up = self.store.alert_counts(since=since)[ALERT_GIVEN_UP]
        if not given_up:
            return []
        latest = self.store.query_one(
            "SELECT status_reason FROM alerts WHERE status = ? ORDER BY id DESC LIMIT 1",
            (ALERT_GIVEN_UP,),
        )
        return [
            Check(
                "Undelivered briefs",
                False,
                f"{given_up} given up in the last {DOCTOR_LOOKBACK_DAYS} days; latest: "
                f"{(latest or {}).get('status_reason') or 'no reason recorded'}",
            )
        ]

    def _webhook_setting(self) -> Check | None:
        """The webhook setting judged as written: a Check when that settles it (not set, or not a
        webhook address), None when the address has to be asked. Never shows the address."""
        if not self.settings.discord_webhook_url:
            return Check(
                "Discord webhook", None, "not set - briefs print to the console (DISCORD_WEBHOOK_URL)"
            )
        problem = self.settings.discord_webhook_problem
        if problem:
            return Check(
                "Discord webhook",
                False,
                f"DISCORD_WEBHOOK_URL is not a Discord webhook URL: {problem}; BRIEF stays off until it is "
                "corrected (or emptied: briefs then print to the console)",
            )
        return None

    async def _webhook_check(self) -> Check:
        settled = self._webhook_setting()
        if settled is not None:
            return settled
        url = self.settings.discord_webhook_url
        try:
            meta = await discord.check(self.http, url)
        except Exception as exc:  # the HTTP layer redacts the webhook token from its messages
            return Check("Discord webhook", False, f"not reachable: {type(exc).__name__}: {exc}")
        return Check(
            "Discord webhook",
            True,
            f"reachable: webhook '{meta.get('name')}' in channel {meta.get('channel_id')}",
        )

    async def deliver(self, brief: str) -> str:
        if self.settings.discord_webhook_url:
            await discord.send(self.http, self.settings.discord_webhook_url, brief)
            return CHANNEL_DISCORD
        self.log.info("BRIEF\n%s", plain(brief))
        print(plain(brief) + "\n", flush=True)
        return CHANNEL_CONSOLE

    # -- what may still go out ---------------------------------------------------------------------
    @staticmethod
    def _unbriefable(signal: dict[str, Any] | None) -> str | None:
        """Why a brief may not go out any more (its signal stopped passing), or None."""
        if signal is None:
            return "its signal is gone"
        if signal["status"] != SIG_BRIEFED:
            why = f" ({kill_label(signal.get('kill_reason'))})" if signal.get("kill_reason") else ""
            return f"its signal is now {signal['status']}{why}"
        return unbriefable(signal.get("score_detail"))

    def _too_late(self, alert: dict[str, Any]) -> str:
        limit = self.settings.alert_max_age_hours
        window = (
            f"past the alert age limit of {limit:g} h"
            if limit > 0
            else f"{NO_AGE_LIMIT_RETRY_HOURS:g} h after it was written"
        )
        if not alert["attempts"]:
            return f"no longer news ({window}) before it could be sent"
        return f"no longer news ({window}) after {alert['attempts']} attempt(s); last error {alert['delivery_error']}"

    def _current_text(self, alert: dict[str, Any], signal: dict[str, Any]) -> str:
        """The brief rebuilt from the signal as it stands, stored before it is sent, so the alert
        always holds what went out (a re-score since it was written changes the score line)."""
        text = build_brief(signal)
        score = float(signal["score"] or 0.0)
        if text != alert["brief"] or score != float(alert["score"]):
            self.store.refresh_alert(alert["id"], score=score, brief=text)
        return text

    # -- the pass ----------------------------------------------------------------------------------
    async def run_once(self) -> RunStats:
        stats = RunStats()
        for signal in self._to_brief():
            try:
                text = build_brief(signal)
            except Exception:
                self.log.exception("could not format a brief for signal %s", signal.get("id"))
                stats.errors += 1
                # Parked like a signal that cannot be scored; the duplicates it held back are
                # scored again, so the strongest of them can still go out.
                first, hours = parse_iso(signal.get("created_at")), self.cooldown_hours
                since = iso(first - timedelta(hours=hours)) if first and hours is not None else None
                with self.store.atomic():
                    self.store.set_signal_status(signal["id"], SIG_KILLED, "score_error")
                    self.store.reopen_suppressed(
                        signal["kind"], signal["subject"], exclude_id=signal["id"], since=since
                    )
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
        withdrawn = given_up = 0
        for alert in self._due():
            # Read again right before the attempt: a source bot may have changed it meanwhile.
            signal = self.store.get_signal(alert["signal_id"])
            why = self._unbriefable(signal)
            # A brief that stops here never went out: the store re-opens what it held back.
            if why:
                withdrawn += self.store.withdraw_alert(
                    alert["id"], f"withdrawn before it was sent: {why}", cooldown_hours=self.cooldown_hours
                )
                continue
            if signal is None or self.ctx.now() >= self._deadline(alert, signal):
                given_up += self.store.give_up_alert(
                    alert["id"], self._too_late(alert), cooldown_hours=self.cooldown_hours
                )
                continue
            if signal["rescore"]:
                continue  # new evidence arrived during this pass: CONVERGENCE scores it first
            try:
                channel = await self.deliver(self._current_text(alert, signal))
            except Exception as exc:
                stats.errors += 1
                error = f"{type(exc).__name__}: {exc}"
                self.store.mark_alert_failed(alert["id"], error)
                attempts = alert["attempts"] + 1
                if not transient(exc) and attempts >= MAX_ATTEMPTS:
                    given_up += self.store.give_up_alert(
                        alert["id"],
                        f"{attempts} attempts failed for a reason retrying will not fix; last error {error}",
                        cooldown_hours=self.cooldown_hours,
                    )
                self.log.warning("brief %s not delivered (attempt %s): %s", alert["id"], attempts, exc)
                continue
            self.store.mark_alert_delivered(alert["id"], channel)
            stats.signals += 1
            stats.kept += 1
        notes = [f"delivered {stats.signals} via {self.channel}"] if stats.signals or stats.errors else []
        if stats.errors:
            notes.append(f"{stats.errors} failed")
        if withdrawn:
            notes.append(f"{withdrawn} withdrawn (signal no longer passes)")
        if given_up:
            notes.append(f"{given_up} given up")
        stats.note = ", ".join(notes)
        return stats
