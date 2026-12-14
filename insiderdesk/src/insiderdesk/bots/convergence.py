"""Bot 4 - CONVERGENCE.

Scores every signal that survived a source bot's hard filter (0-100, rubric in
``data/scoring.yaml``) and decides its fate:

* cannot be scored (gathering its evidence or scoring it raises) -> killed (``score_error``),
  counted as an error and never briefed; scored again when its bot refreshes it or new evidence
  flags it
* below the threshold            -> killed (``score_below_threshold``)
* published too long ago, or loaded as startup context -> killed (``stale_at_first_sight``); a
  duplicate held back while it was news stays suppressed when it is re-scored as old news
* same subject already briefed inside the cool-down (counted from when the signal was first
  recorded) and not materially stronger than each of those briefs, or a stronger signal on the same
  subject passing too -> suppressed (``duplicate_recent_alert``). A brief not sent yet is measured at
  the score it will go out with: its signal's current one.
* otherwise                      -> passed, and BRIEF picks it up

A briefed signal keeps its alert when it is re-scored, except when the brief has not gone out yet
and the signal no longer passes (a veto, say): that alert is withdrawn and the signal killed; or
when a brief written before it inside its cool-down holds the signal back now (it was scored lower,
or the rubric changed), as that brief would hold back a newcomer: that alert is withdrawn and the
signal suppressed as a duplicate. The duplicates it held back are then scored in the same pass,
against any newcomer on the subject. A brief not sent yet is withdrawn too when a newcomer beats it
and every other brief inside the newcomer's cool-down (superseded by a stronger signal), and its
signal is suppressed as a duplicate: of two briefs that have not gone out, only the strongest does.
A passed signal still waiting for BRIEF holds back its duplicates the same way, and re-opens them
when it stops passing (or cannot be scored) before its brief is written, or loses its subject to a
stronger signal or to a brief that holds it back. When a brief not sent yet, or a waiting signal, is
scored lower, the duplicates it held back are scored again in that pass, so one that now beats it
takes its place, whichever arrived first.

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
from ..store import (
    ALERT_DELIVERED,
    ALERT_GIVEN_UP,
    ALERT_PENDING,
    ALERT_WITHDRAWN,
    SIG_BRIEFED,
    SIG_KILLED,
    SIG_PASSED,
    SIG_SUPPRESSED,
)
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
            if signal.get("status") == SIG_SUPPRESSED:  # held back while it was news: it stays so
                return SIG_SUPPRESSED, signal.get("kill_reason") or DUPLICATE
            return SIG_KILLED, "stale_at_first_sight"
        if not score.passed:
            return SIG_KILLED, "score_below_threshold"
        return SIG_PASSED, None

    def _park(self, signal: dict[str, Any]) -> bool:
        """Take a signal that could not be scored out of the queue. It is killed as a score error,
        and a brief of it that has not gone out is then withdrawn by BRIEF; a signal whose brief went
        out (or was given up) stays briefed, as its alert records, and keeps its last score. A signal
        that was waiting for BRIEF re-opens the duplicates it held back (True is returned)."""
        alert = self.store.alert_for_signal(signal["id"]) if signal.get("status") == SIG_BRIEFED else None
        if alert is not None and alert["status"] in (ALERT_DELIVERED, ALERT_GIVEN_UP):
            self.store.execute("UPDATE signals SET rescore = 0 WHERE id = ?", (signal["id"],))
            return False
        waiting = signal.get("status") == SIG_PASSED
        with self.store.atomic():
            self.store.execute("UPDATE signals SET rescore = 0, status = ?, kill_reason = ? WHERE id = ?",
                               (SIG_KILLED, "score_error", signal["id"]))  # fmt: skip
            if waiting:
                self.store.reopen_held_back(signal["id"], self.rubric.alert_cooldown_hours)
        return waiting

    def _settle(self, verdict: _Verdict, current: dict[int, float]) -> bool:
        """A signal re-scored in this pass that holds its subject: briefed (:meth:`_settle_alert`), or
        passed and waiting for BRIEF. A waiting one that stops passing will never be briefed, and one
        scored lower will go out at its new score: the duplicates it held back are re-opened, to be
        scored in this pass against it (True is returned)."""
        signal = verdict.signal
        if signal.get("status") == SIG_BRIEFED:
            return self._settle_alert(verdict, current)
        if signal.get("status") != SIG_PASSED:
            return False
        if verdict.status == SIG_PASSED and verdict.score.total >= float(signal.get("score") or 0.0):
            return False
        self.store.reopen_held_back(signal["id"], self.rubric.alert_cooldown_hours)
        return True

    def _settle_alert(self, verdict: _Verdict, current: dict[int, float]) -> bool:
        """A briefed signal was re-scored. A brief not sent yet is withdrawn once the signal fails, or
        once a brief written before it holds the signal back as its duplicate (:meth:`_outranked`);
        one that will go out at a lower score stays. In each case the duplicates it held back are
        re-opened (True is returned), so that one which now beats it supersedes it. A sent brief
        cannot be recalled, so its alert only records what became of the signal."""
        signal = verdict.signal
        alert = self.store.alert_for_signal(signal["id"])
        if alert is None:
            return False
        why = unbriefable(verdict.score.to_dict())
        if verdict.status == SIG_KILLED:
            return self.store.withdraw_alert(
                alert["id"],
                f"withdrawn before it was sent: re-scored and {why}",
                cooldown_hours=self.rubric.alert_cooldown_hours,
            )
        if alert["status"] == ALERT_PENDING and self._outranked(verdict, alert, current):
            return True
        if alert["status"] == ALERT_PENDING and verdict.score.total < float(signal.get("score") or 0.0):
            self.store.reopen_held_back(signal["id"], self.rubric.alert_cooldown_hours)
            return True
        if alert["status"] == ALERT_DELIVERED:
            note = (
                f"re-scored after the brief was sent and {why}; a sent brief cannot be recalled"
                if why
                else None
            )
            if note != alert.get("status_reason"):
                self.store.note_alert(alert["id"], note)
        return False

    def _outranked(self, verdict: _Verdict, alert: dict[str, Any], current: dict[int, float]) -> bool:
        """Measure again a signal whose brief has not gone out, at its new score, against the briefs
        it had to beat when it passed, as a newcomer is measured: those inside its cool-down
        (:meth:`_briefs_in_bound`) written before its own. One written since holds nothing back here:
        its signal either had this brief inside its own cool-down and had to beat it, or arrived after
        this brief's cool-down had run out. When one of them holds the
        signal back now (:meth:`_holds_back`: it was scored lower, or the rubric changed), its brief is
        withdrawn and it is suppressed as a duplicate (True is returned); the withdrawal re-opens the
        duplicates the brief held back."""
        signal = verdict.signal
        sid, total = int(signal["id"]), float(verdict.score.total)
        written = (str(alert["created_at"]), int(alert["id"]))
        for brief in self._briefs_in_bound(signal["kind"], signal["subject"], signal.get("created_at")):
            if int(brief["signal_id"]) == sid or (str(brief["created_at"]), int(brief["id"])) >= written:
                continue
            if not self._holds_back(brief, total, current):
                continue
            gain = self.rubric.realert_min_gain
            margin = f"{gain:g} points above" if gain > 0 else "above"
            why = (
                f"withdrawn before it was sent: re-scored {total:g}, no longer {margin} the earlier brief on "
                f"{signal['subject']} (signal {brief['signal_id']}, score {self._held_at(brief, current):g})"
            )
            if not self.store.withdraw_alert(
                alert["id"], why, cooldown_hours=self.rubric.alert_cooldown_hours
            ):
                return False
            verdict.status, verdict.reason = SIG_SUPPRESSED, DUPLICATE
            return True
        return False

    def _briefs_in_bound(self, kind: str, subject: str, first_seen: Any) -> list[dict[str, Any]]:
        """The subject's briefs (not withdrawn or given up) that can hold back a signal first recorded
        at ``first_seen``: every one written less than ``alert_cooldown_hours`` before, or since."""
        now = self.ctx.now()
        start = min(parse_iso(first_seen) or now, now) - timedelta(hours=self.rubric.alert_cooldown_hours)
        return self.store.live_alerts_for_subject(kind, subject, since=iso(start))

    def _held_at(self, brief: dict[str, Any], current: dict[int, float]) -> float:
        """The score a brief is measured at. A sent brief: the score it went out with. One not sent
        yet goes out at its signal's score as it stands (BRIEF rebuilds it before each attempt), so
        that score counts: ``current`` (this pass's scores, by signal id), else the stored one."""
        held = float(brief["score"])
        if brief["status"] == ALERT_PENDING:
            briefed = int(brief["signal_id"])
            if briefed in current:
                held = current[briefed]
            else:
                stored = self.store.get_signal(briefed)
                if stored is not None and stored.get("score") is not None:
                    held = float(stored["score"])
        return held

    def _holds_back(self, brief: dict[str, Any], total: float, current: dict[int, float]) -> bool:
        """Whether one brief holds back a signal scoring ``total`` as its duplicate: the signal does
        not beat it (at :meth:`_held_at`) by ``realert_min_gain``. One not sent yet also holds back a
        signal that does not score higher (the earlier one on a tie), as the signal would supersede it
        (:meth:`_supersede`)."""
        held = self._held_at(brief, current)
        if brief["status"] == ALERT_PENDING and total <= held:
            return True
        return total < held + self.rubric.realert_min_gain

    def _held_back(
        self,
        kind: str,
        subject: str,
        signal_id: int,
        total: float,
        first_seen: Any,
        current: dict[int, float],
    ) -> bool:
        """Whether a brief on the subject holds a signal back as its duplicate (:meth:`_holds_back`):
        any brief inside the signal's cool-down (:meth:`_briefs_in_bound`), sent or not, not only the
        latest, so the signal has to beat each of them by ``realert_min_gain``. The cool-down is
        counted from the signal's first record, not from this scoring, so a duplicate is still one
        when a later filing sends it back to be scored after the cool-down has run out."""
        return any(
            self._holds_back(brief, total, current)
            for brief in self._briefs_in_bound(kind, subject, first_seen)
            if int(brief["signal_id"]) != signal_id
        )

    def _supersede(
        self,
        kind: str,
        subject: str,
        winner: tuple[float, int, Any],
        in_pass: dict[int, _Verdict],
        current: dict[int, float],
        stats: RunStats,
    ) -> None:
        """The subject's winner beats every brief inside its cool-down by ``realert_min_gain``: those
        not sent yet are withdrawn, and their signals join the duplicates, so that only the strongest
        brief goes out. A winner that one of those briefs, sent or not, still holds back withdraws
        nothing."""
        total, sid, first = winner
        briefs = [b for b in self._briefs_in_bound(kind, subject, first) if int(b["signal_id"]) != sid]
        if any(self._holds_back(brief, total, current) for brief in briefs):
            return
        why = (
            f"withdrawn before it was sent: superseded by a stronger signal on {subject} "
            f"(signal {sid}, score {total:g})"
        )
        beaten: list[int] = []
        with self.store.atomic():
            for brief in briefs:
                if brief["status"] != ALERT_PENDING:
                    continue
                stored = self.store.get_signal(int(brief["signal_id"]))
                if stored is None or stored["status"] != SIG_BRIEFED:
                    continue  # it stopped passing (parked, say): BRIEF withdraws the brief and says why
                if self.store.withdraw_alert(
                    brief["id"], why, cooldown_hours=self.rubric.alert_cooldown_hours
                ):
                    beaten.append(int(brief["signal_id"]))
            for signal_id in beaten:  # after every withdrawal, whose re-opening then leaves them alone
                self.store.suppress_signal(signal_id, DUPLICATE)
        for signal_id in beaten:
            verdict = in_pass.get(signal_id)
            if verdict is not None:  # re-scored in this pass: saved with its new score, and counted, below
                verdict.status, verdict.reason = SIG_SUPPRESSED, DUPLICATE
            else:
                stats.killed += 1
                stats.kill_reasons[DUPLICATE] = stats.kill_reasons.get(DUPLICATE, 0) + 1

    def _one_per_subject(self, verdicts: list[_Verdict], stats: RunStats, scored: set[int]) -> None:
        """One brief per subject inside the cool-down: the strongest signal's.

        Of the signals on one subject that pass in this pass, together with any that passed earlier
        and still wait for BRIEF, those a brief holds back (:meth:`_held_back`) are suppressed, and of
        the rest only the highest score (the earliest signal on a tie) may go out. Every other one is
        suppressed as a duplicate, the waiting ones with the time of this decision. A waiting one that
        loses will never be briefed, so the duplicates it held back are re-opened first and scored in
        this pass, to compete as well. Briefs not sent yet that the winner beats are withdrawn
        (:meth:`_supersede`).
        """
        subjects = dict.fromkeys(
            (v.signal["kind"], v.signal["subject"]) for v in verdicts if v.status == SIG_PASSED
        )
        for kind, subject in subjects:
            waiting = [  # passed earlier, no alert yet; one that is old news by now cannot win
                s
                for s in self.store.signals(
                    status=SIG_PASSED, kind=kind, subject=subject, include_backfill=False
                )
                if int(s["id"]) not in scored and not self._is_stale(s)
            ]
            released: set[int] = set()
            while True:
                in_pass = {int(v.signal["id"]): v for v in verdicts}
                current = {sid: float(v.score.total) for sid, v in in_pass.items()}
                passing = [
                    v
                    for v in verdicts
                    if v.status == SIG_PASSED and (v.signal["kind"], v.signal["subject"]) == (kind, subject)
                ]
                contenders = [
                    (float(v.score.total), int(v.signal["id"]), v.signal.get("created_at")) for v in passing
                ]
                contenders += [(float(s["score"] or 0.0), int(s["id"]), s.get("created_at")) for s in waiting]
                free = [
                    (total, sid, first)
                    for total, sid, first in contenders
                    if not self._held_back(kind, subject, sid, total, first, current)
                ]
                winner = min(free, key=lambda c: (-c[0], c[1])) if free else None
                keep = winner[1] if winner else None
                # A signal that waited for BRIEF and loses here (to a stronger one, or to a brief that
                # holds it back now) re-opens what it held back: those are scored now and compete too.
                losers = {int(s["id"]) for s in waiting}
                losers |= {int(v.signal["id"]) for v in passing if v.signal.get("status") == SIG_PASSED}
                losers -= released | {keep}
                for sid in sorted(losers):
                    self.store.reopen_held_back(sid, self.rubric.alert_cooldown_hours)
                released |= losers
                if not losers or not self._score_reopened({(kind, subject)}, verdicts, scored, stats):
                    break
            if winner:
                self._supersede(kind, subject, winner, in_pass, current, stats)
            for v in passing:
                if int(v.signal["id"]) != keep:
                    v.status, v.reason = SIG_SUPPRESSED, DUPLICATE
            for s in waiting:
                if int(s["id"]) != keep:
                    self.store.suppress_signal(int(s["id"]), DUPLICATE)
                    stats.killed += 1
                    stats.kill_reasons[DUPLICATE] = stats.kill_reasons.get(DUPLICATE, 0) + 1

    # -- the pass ----------------------------------------------------------------------------------
    def _score(
        self, signal: dict[str, Any], stats: RunStats, reopened: set[tuple[str, str]]
    ) -> _Verdict | None:
        try:
            cluster_min = float(self.rubric.insider_buy.get("cluster_min_usd", 25_000))
            evidence = gather(signal, self.store, self.settings, cluster_min_usd=cluster_min)
            score = score_signal(signal, evidence, self.rubric)
            score.evidence = evidence_summary(evidence)
            status, reason = self.decide(signal, score)
        except Exception:
            # One malformed signal must not block the queue: park it and keep going.
            self.log.exception("could not score signal %s (%s)", signal.get("id"), signal.get("kind"))
            stats.errors += 1
            if self._park(signal):
                reopened.add((signal["kind"], signal["subject"]))
            return None
        return _Verdict(signal, score, status, reason)

    def _score_reopened(
        self,
        subjects: set[tuple[str, str]],
        verdicts: list[_Verdict],
        scored: set[int],
        stats: RunStats,
    ) -> bool:
        """Score the duplicates re-opened on these subjects that this pass has not scored yet; True
        when one of them was."""
        added = False
        for kind, subject in sorted(subjects):
            for signal in self.store.signals(
                status=SIG_SUPPRESSED, kind=kind, subject=subject, include_backfill=False
            ):
                if signal["rescore"] and int(signal["id"]) not in scored:
                    scored.add(int(signal["id"]))
                    verdict = self._score(signal, stats, subjects)
                    if verdict is not None:
                        verdicts.append(verdict)
                        added = True
        return added

    async def run_once(self) -> RunStats:
        stats = RunStats()
        verdicts: list[_Verdict] = []
        reopened: set[tuple[str, str]] = set()
        scored: set[int] = set()
        for signal in self.store.signals_to_score():
            scored.add(int(signal["id"]))
            verdict = self._score(signal, stats, reopened)
            if verdict is not None:
                verdicts.append(verdict)
        # The signals that held a subject first: a brief withdrawn (its signal stopped passing, or an
        # earlier brief holds it back now), a waiting signal that stopped passing, or either one scored
        # lower re-opens the duplicates it held back, and they are scored now, against it and any
        # newcomer on the subject.
        current = {int(v.signal["id"]): float(v.score.total) for v in verdicts}
        for verdict in verdicts:
            if self._settle(verdict, current):
                reopened.add((verdict.signal["kind"], verdict.signal["subject"]))
        self._score_reopened(reopened, verdicts, scored, stats)
        self._one_per_subject(verdicts, stats, scored)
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
