"""Bot 4 - CONVERGENCE.

Scores every signal that survived a source bot's hard filter (0-100, rubric in
``data/scoring.yaml``) and decides its fate:

* below the threshold            -> killed (``score_below_threshold``)
* published too long ago, or loaded as startup context -> killed (``stale_at_first_sight``)
* same subject already briefed inside the cool-down and not materially stronger, or a stronger
  signal on the same subject passing too -> suppressed (``duplicate_recent_alert``)
* otherwise                      -> passed, and BRIEF picks it up

A briefed signal keeps its alert when it is re-scored, except when the brief has not gone out yet
and the signal no longer passes (a veto, say): that alert is withdrawn and the signal killed.

The score, its components and the evidence used are stored with the signal, so the terminal can
always show *why* something lived or died.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ..models import BOT_CONVERGENCE, RunStats, Score
from ..scoring import load_rubric, score_signal
from ..scoring.evidence import Evidence, gather
from ..scoring.score import VETO_CODES
from ..store import ALERT_DELIVERED, ALERT_WITHDRAWN, SIG_BRIEFED, SIG_KILLED, SIG_PASSED, SIG_SUPPRESSED
from ..timeutil import iso, parse_iso
from .base import Bot, Context

DATE_PRECISION_SLACK_HOURS = 24.0  # sources that publish a date, not a time, get a day of slack
DUPLICATE = "duplicate_recent_alert"


def evidence_summary(evidence: Evidence) -> dict[str, Any]:
    return {
        "cluster": [m.to_dict() for m in evidence.cluster],
        "cluster_window_days": evidence.cluster_window_days,
        "overlap": [m.to_dict() for m in evidence.overlap],
        "overlap_committee_match": evidence.overlap_committee_match,
    }


def news_deadline(signal: dict[str, Any], max_age_hours: float) -> datetime | None:
    """When a signal stops being news: the moment it became public plus the alert age limit
    (``None`` when there is no limit, or no moment to count from).

    Most sources stamp that moment (``published_at``). A list that is refreshed in batches and
    carries no publication time (the House Clerk's) can reveal a report days after it was
    filed; the bot that saw it appear between two polls records ``details.visible_at``, and
    that is the clock used here.
    """
    if max_age_hours <= 0:
        return None
    details = signal.get("details") or {}
    visible = parse_iso(details.get("visible_at"))
    stamp = visible or parse_iso(signal.get("published_at")) or parse_iso(signal.get("created_at"))
    if stamp is None:
        return None
    if visible is None and details.get("published_precision") == "date":
        max_age_hours += DATE_PRECISION_SLACK_HOURS
    return stamp + timedelta(hours=max_age_hours)


def unbriefable(detail: Any) -> str | None:
    """Why a stored score no longer clears the bar for a brief (a veto, or under the threshold), in
    words; ``None`` while it does."""
    if not isinstance(detail, dict) or "passed" not in detail:
        return "not scored"
    if detail.get("vetoed"):
        parts = [c for c in detail.get("components") or [] if isinstance(c, dict)]
        why = next((str(c.get("reason") or c.get("code")) for c in parts if c.get("code") in VETO_CODES), "")
        return f"vetoed ({why})" if why else "vetoed"
    if not detail.get("passed"):
        total, threshold = float(detail.get("total") or 0.0), float(detail.get("threshold") or 0.0)
        return f"scored {total:g}, under the threshold of {threshold:g}"
    return None


@dataclass
class _Verdict:
    signal: dict[str, Any]
    score: Score
    status: str
    reason: str | None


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
        """Old news is never briefed (see :func:`news_deadline`), nor a record loaded as startup
        context."""
        if signal.get("is_backfill"):
            return True
        deadline = news_deadline(signal, self.settings.alert_max_age_hours)
        return deadline is not None and self.ctx.now() > deadline

    def decide(self, signal: dict[str, Any], score: Score) -> tuple[str, str | None]:
        """Return ``(status, kill_reason)`` for a freshly scored signal, judged on its own; the pass
        then lets one passing signal per subject through (:meth:`_one_per_subject`)."""
        if signal.get("status") == SIG_BRIEFED:
            alert = self.store.alert_for_signal(signal["id"])
            if alert is not None and alert["status"] != ALERT_WITHDRAWN:
                if score.passed or alert["status"] == ALERT_DELIVERED:
                    return SIG_BRIEFED, None  # keep the alert, just refresh the stored score
                return SIG_KILLED, "score_below_threshold"  # not sent yet: the pass withdraws it
        if self._is_stale(signal):
            return SIG_KILLED, "stale_at_first_sight"
        if not score.passed:
            return SIG_KILLED, "score_below_threshold"
        return SIG_PASSED, None

    def _settle_alert(self, verdict: _Verdict) -> None:
        """A briefed signal was re-scored. A brief not sent yet is withdrawn once the signal fails,
        and the duplicates it held back are scored again; a sent brief cannot be recalled, so its
        alert only records what became of the signal."""
        signal = verdict.signal
        alert = self.store.alert_for_signal(signal["id"])
        if alert is None:
            return
        why = unbriefable(verdict.score.to_dict())
        if verdict.status == SIG_KILLED:
            if self.store.withdraw_alert(alert["id"], f"withdrawn before it was sent: re-scored and {why}"):
                self.store.reopen_suppressed(signal["kind"], signal["subject"], exclude_id=signal["id"])
        elif alert["status"] == ALERT_DELIVERED:
            note = (
                f"re-scored after the brief was sent and {why}; a sent brief cannot be recalled"
                if why
                else None
            )
            if note != alert.get("status_reason"):
                self.store.note_alert(alert["id"], note)

    def _one_per_subject(self, verdicts: list[_Verdict], stats: RunStats) -> None:
        """One brief per subject inside the cool-down: the strongest signal's.

        Of the signals on one subject that pass in this pass, together with any that passed earlier
        and still wait for BRIEF, only the highest score (the earliest signal on a tie) may go out,
        and only when the subject has no alert inside the cool-down or it beats that alert by
        ``realert_min_gain``. Every other one is suppressed as a duplicate.
        """
        since = iso(self.ctx.now() - timedelta(hours=self.rubric.alert_cooldown_hours))
        in_pass = {int(v.signal["id"]) for v in verdicts}
        subjects: dict[tuple[str, str], list[_Verdict]] = {}
        for v in verdicts:
            if v.status == SIG_PASSED:
                subjects.setdefault((v.signal["kind"], v.signal["subject"]), []).append(v)
        for (kind, subject), passing in subjects.items():
            waiting = [  # passed earlier, no alert yet; one that is old news by now cannot win
                s
                for s in self.store.signals(
                    status=SIG_PASSED, kind=kind, subject=subject, include_backfill=False
                )
                if int(s["id"]) not in in_pass and not self._is_stale(s)
            ]
            contenders = [(float(v.score.total), int(v.signal["id"])) for v in passing]
            contenders += [(float(s["score"] or 0.0), int(s["id"])) for s in waiting]
            best_total, best_id = min(contenders, key=lambda c: (-c[0], c[1]))
            last = self.store.last_alert_for_subject(kind, subject, since=since)
            keep = best_id
            if last is not None and int(last["signal_id"]) != best_id:
                if best_total < float(last["score"]) + self.rubric.realert_min_gain:
                    keep = None
            for v in passing:
                if int(v.signal["id"]) != keep:
                    v.status, v.reason = SIG_SUPPRESSED, DUPLICATE
            for s in waiting:
                if int(s["id"]) != keep:
                    self.store.set_signal_status(int(s["id"]), SIG_SUPPRESSED, DUPLICATE)
                    stats.killed += 1
                    stats.kill_reasons[DUPLICATE] = stats.kill_reasons.get(DUPLICATE, 0) + 1

    # -- the pass ----------------------------------------------------------------------------------
    async def run_once(self) -> RunStats:
        stats = RunStats()
        cluster_min = float(self.rubric.insider_buy.get("cluster_min_usd", 25_000))
        verdicts: list[_Verdict] = []
        for signal in self.store.signals_to_score():
            try:
                evidence = gather(signal, self.store, self.settings, cluster_min_usd=cluster_min)
                score = score_signal(signal, evidence, self.rubric)
                score.evidence = evidence_summary(evidence)
                status, reason = self.decide(signal, score)
            except Exception:
                # One malformed signal must not block the queue: park it and keep going.
                self.log.exception("could not score signal %s (%s)", signal.get("id"), signal.get("kind"))
                stats.errors += 1
                self.store.execute("UPDATE signals SET rescore = 0, status = ?, kill_reason = ? WHERE id = ?",
                                   (SIG_KILLED, "score_error", signal["id"]))  # fmt: skip
                continue
            verdicts.append(_Verdict(signal, score, status, reason))
        # Alerts first, so that a withdrawn one no longer holds back its subject in this same pass.
        for verdict in verdicts:
            if verdict.signal.get("status") == SIG_BRIEFED:
                self._settle_alert(verdict)
        self._one_per_subject(verdicts, stats)
        for verdict in verdicts:
            status, reason = verdict.status, verdict.reason
            self.store.save_score(verdict.signal["id"], verdict.score, status=status, kill_reason=reason)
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
