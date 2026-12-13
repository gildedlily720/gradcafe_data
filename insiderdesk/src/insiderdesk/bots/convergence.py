"""Bot 4 - CONVERGENCE.

Scores every signal that survived a source bot's hard filter (0-100, rubric in
``data/scoring.yaml``) and decides its fate:

* below the threshold            -> killed (``score_below_threshold``)
* published too long ago, or loaded as startup context -> killed (``stale_at_first_sight``)
* same subject already briefed inside the cool-down and not materially stronger -> suppressed
* otherwise                      -> passed, and BRIEF picks it up

The score, its components and the evidence used are stored with the signal, so the terminal can
always show *why* something lived or died.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ..models import BOT_CONVERGENCE, RunStats, Score
from ..scoring import load_rubric, score_signal
from ..scoring.evidence import Evidence, gather
from ..store import SIG_BRIEFED, SIG_KILLED, SIG_PASSED, SIG_SUPPRESSED
from ..timeutil import iso, parse_iso
from .base import Bot, Context

DATE_PRECISION_SLACK_HOURS = 24.0  # sources that publish a date, not a time, get a day of slack


def evidence_summary(evidence: Evidence) -> dict[str, Any]:
    return {
        "cluster": [m.to_dict() for m in evidence.cluster],
        "cluster_window_days": evidence.cluster_window_days,
        "overlap": [m.to_dict() for m in evidence.overlap],
        "overlap_committee_match": evidence.overlap_committee_match,
    }


class Convergence(Bot):
    name = BOT_CONVERGENCE

    def __init__(self, ctx: Context):
        super().__init__(ctx)
        self.rubric = load_rubric(self.settings)

    def interval(self) -> float:
        return 30.0

    def pending(self) -> int:
        return len(self.store.signals_to_score(limit=1))

    def describe(self) -> dict[str, object]:
        return {
            "threshold": self.rubric.threshold,
            "rubric_version": self.rubric.version,
            "alert_cooldown_hours": self.rubric.alert_cooldown_hours,
            "realert_min_gain": self.rubric.realert_min_gain,
        }

    # -- decisions ---------------------------------------------------------------------------------
    def _is_stale(self, signal: dict[str, Any]) -> bool:
        """Old news is never briefed. Age counts from the moment the record became public.

        Most sources stamp that moment (``published_at``). A list that is refreshed in batches and
        carries no publication time (the House Clerk's) can reveal a report days after it was
        filed; the bot that saw it appear between two polls records ``details.visible_at``, and
        that is the clock used here.
        """
        if signal.get("is_backfill"):
            return True
        limit = self.settings.alert_max_age_hours
        if limit <= 0:
            return False
        details = signal.get("details") or {}
        visible = parse_iso(details.get("visible_at"))
        stamp = visible or parse_iso(signal.get("published_at")) or parse_iso(signal.get("created_at"))
        if stamp is None:
            return False
        if visible is None and details.get("published_precision") == "date":
            limit += DATE_PRECISION_SLACK_HOURS
        return (self.ctx.now() - stamp) > timedelta(hours=limit)

    def decide(self, signal: dict[str, Any], score: Score) -> tuple[str, str | None]:
        """Return ``(status, kill_reason)`` for a freshly scored signal."""
        if signal.get("status") == SIG_BRIEFED:
            return SIG_BRIEFED, None  # already alerted: keep the alert, just refresh the stored score
        if self._is_stale(signal):
            return SIG_KILLED, "stale_at_first_sight"
        if not score.passed:
            return SIG_KILLED, "score_below_threshold"
        since = iso(self.ctx.now() - timedelta(hours=self.rubric.alert_cooldown_hours))
        last = self.store.last_alert_for_subject(signal["kind"], signal["subject"], since=since)
        if last is not None and last["signal_id"] != signal["id"]:
            if score.total < float(last["score"]) + self.rubric.realert_min_gain:
                return SIG_SUPPRESSED, "duplicate_recent_alert"
        return SIG_PASSED, None

    # -- the pass ----------------------------------------------------------------------------------
    async def run_once(self) -> RunStats:
        stats = RunStats()
        cluster_min = float(self.rubric.insider_buy.get("cluster_min_usd", 25_000))
        for signal in self.store.signals_to_score():
            try:
                evidence = gather(signal, self.store, self.settings, cluster_min_usd=cluster_min)
                score = score_signal(signal, evidence, self.rubric)
                score.evidence = evidence_summary(evidence)
                status, reason = self.decide(signal, score)
                self.store.save_score(signal["id"], score, status=status, kill_reason=reason)
            except Exception:
                # One malformed signal must not block the queue: park it and keep going.
                self.log.exception("could not score signal %s (%s)", signal.get("id"), signal.get("kind"))
                stats.errors += 1
                self.store.execute("UPDATE signals SET rescore = 0, status = ?, kill_reason = ? WHERE id = ?",
                                   (SIG_KILLED, "score_error", signal["id"]))  # fmt: skip
                continue
            stats.scanned += 1
            if status == SIG_PASSED:
                stats.kept += 1
                stats.signals += 1
            elif status in (SIG_KILLED, SIG_SUPPRESSED):
                stats.killed += 1
                if reason:
                    stats.kill_reasons[reason] = stats.kill_reasons.get(reason, 0) + 1
        if stats.scanned:
            stats.note = f"scored {stats.scanned}, {stats.kept} at or above {self.rubric.threshold:g}"
        if stats.signals:
            self.ctx.notify()
        return stats
