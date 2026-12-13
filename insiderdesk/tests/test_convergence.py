"""CONVERGENCE: score, then decide. Anything under the threshold dies; stale or backfilled records
are never alerted; one subject is not alerted twice inside the cool-down."""

from __future__ import annotations

from datetime import datetime, timezone

from factories import ARMED_SERVICES_MATCH, congress_signal, form4_filing, insider_signal, whale_signal
from helpers import no_sleep, run
from insiderdesk.bots.base import Context
from insiderdesk.bots.convergence import Convergence
from insiderdesk.http import Http
from insiderdesk.models import Signal
from insiderdesk.store import SIG_BRIEFED, SIG_KILLED, SIG_NEW, SIG_PASSED, SIG_SUPPRESSED
from insiderdesk.timeutil import utcnow

NOW = datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc)  # an hour after the default insider filing


def make(settings, store, now=NOW):
    http = Http(settings, store, sleep=no_sleep)
    return Convergence(Context(settings=settings, store=store, http=http, now=lambda: now))


def score_all(bot):
    return run(bot.run_once())


def test_passing_signal_is_passed_with_score_and_evidence_stored(settings, store):
    store.save_filing(form4_filing())
    sid, _ = store.upsert_signal(insider_signal())
    bot = make(settings, store)
    assert bot.pending() == 1
    stats = score_all(bot)
    row = store.get_signal(sid)
    assert row["status"] == SIG_PASSED and row["score"] == 85 and row["kill_reason"] is None
    assert row["score_detail"]["threshold"] == 80
    assert row["score_detail"]["evidence"]["cluster"][0]["name"] == "Vance Eleanor R."
    assert (stats.scanned, stats.kept, stats.killed, stats.signals) == (1, 1, 0, 1)
    assert bot.ctx.wake.is_set()  # BRIEF is woken immediately
    assert bot.pending() == 0


def test_below_threshold_dies_with_a_reason(settings, store):
    sid, _ = store.upsert_signal(insider_signal(amount=300_000, role_class="director", role="Director"))
    bot = make(settings, store)
    stats = score_all(bot)
    row = store.get_signal(sid)
    assert (
        row["status"] == SIG_KILLED and row["kill_reason"] == "score_below_threshold" and row["score"] == 55
    )
    assert stats.kill_reasons == {"score_below_threshold": 1} and stats.signals == 0
    assert not bot.ctx.wake.is_set()


def test_backfill_and_stale_signals_are_scored_but_never_alerted(settings, store):
    backfill, _ = store.upsert_signal(insider_signal(is_backfill=True))
    old, _ = store.upsert_signal(
        insider_signal(accession="0000999001-26-000002", published_at="2026-12-05T21:00:00Z")
    )
    score_all(make(settings, store))
    for sid in (backfill, old):
        row = store.get_signal(sid)
        assert row["status"] == SIG_KILLED and row["kill_reason"] == "stale_at_first_sight"
        assert row["score"] == 85  # the score is kept for the record


def test_date_precision_sources_get_a_day_of_slack(settings, store):
    # A House PTR carries a filing *date*. Filed 2026-12-08 (midnight UTC), seen 62 hours later:
    # past the 48 h limit but inside the extra day a date-only timestamp is allowed.
    sid, _ = store.upsert_signal(congress_signal(committee_match=ARMED_SERVICES_MATCH))
    score_all(make(settings, store, now=datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)))
    assert store.get_signal(sid)["status"] == SIG_PASSED

    late, _ = store.upsert_signal(congress_signal(doc_id="20039099", committee_match=ARMED_SERVICES_MATCH))
    score_all(make(settings, store, now=datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc)))
    assert store.get_signal(late)["kill_reason"] == "stale_at_first_sight"


def test_a_report_that_surfaced_late_is_judged_by_when_it_became_visible(settings, store):
    # The House Clerk refreshes its lists in batches: a report filed on Friday 2026-12-04 can first
    # appear on Monday. Seen appearing between two polls an hour ago, it is news; without that
    # observation the same report is stale.
    now = datetime(2026, 12, 7, 16, 0, tzinfo=timezone.utc)
    filed = dict(published_at="2026-12-04T15:00:00Z", committee_match=ARMED_SERVICES_MATCH)
    seen, _ = store.upsert_signal(congress_signal(visible_at="2026-12-07T14:00:00Z", **filed))
    unseen, _ = store.upsert_signal(congress_signal(doc_id="20039098", **filed))
    old, _ = store.upsert_signal(
        congress_signal(doc_id="20039097", visible_at="2026-12-04T16:00:00Z", **filed)
    )
    score_all(make(settings, store, now=now))
    assert store.get_signal(seen)["status"] == SIG_PASSED
    assert store.get_signal(unseen)["kill_reason"] == "stale_at_first_sight"
    assert store.get_signal(old)["kill_reason"] == "stale_at_first_sight"  # visible for 72 hours


def test_staleness_check_can_be_disabled(settings, store):
    settings.alert_max_age_hours = 0
    sid, _ = store.upsert_signal(insider_signal(published_at="2026-01-05T21:00:00Z"))
    score_all(make(settings, store))
    assert store.get_signal(sid)["status"] == SIG_PASSED


def test_second_signal_on_the_same_subject_is_suppressed_inside_the_cooldown(settings, store):
    now = utcnow()
    fresh = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    first, _ = store.upsert_signal(insider_signal(published_at=fresh))
    bot = make(settings, store, now=now)
    score_all(bot)
    store.create_alert(first, kind="insider_buy", subject="ACME", score=85.0, brief="x")

    same, _ = store.upsert_signal(
        insider_signal(
            accession="0000999001-26-000030",
            owner="Okafor James",
            owner_cik="0001700002",
            role_class="cfo",
            role="CFO",
            amount=5_000_000,
            published_at=fresh,
        )
    )  # 35+25+20+5 = 85
    stats = score_all(bot)
    row = store.get_signal(same)
    assert row["status"] == SIG_SUPPRESSED and row["kill_reason"] == "duplicate_recent_alert"
    assert stats.kill_reasons == {"duplicate_recent_alert": 1}

    # A materially stronger signal (at least +10 on the alert already sent) does get through.
    stronger, _ = store.upsert_signal(
        insider_signal(
            accession="0000999001-26-000031", amount=6_000_000, new_position=True, published_at=fresh
        )
    )  # 35+25+25+8+5 = 98
    score_all(bot)
    assert store.get_signal(stronger)["status"] == SIG_PASSED

    # A different subject is unaffected by ACME's cool-down.
    other, _ = store.upsert_signal(
        insider_signal(accession="0000888001-26-000001", ticker="OTHR", published_at=fresh)
    )
    score_all(bot)
    assert store.get_signal(other)["status"] == SIG_PASSED


def test_briefed_signal_stays_briefed_when_its_facts_are_refreshed(settings, store):
    now = utcnow()
    fresh = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    signal = whale_signal(published_at=fresh)
    sid, _ = store.upsert_signal(signal)
    bot = make(settings, store, now=now)
    score_all(bot)
    assert store.get_signal(sid)["status"] == SIG_PASSED
    store.create_alert(sid, kind=signal.kind, subject=signal.subject, score=86.0, brief="x")

    grown = whale_signal(published_at=fresh, span_seconds=700)  # same key: the cluster was refreshed
    assert store.upsert_signal(grown) == (sid, False)
    assert bot.pending() == 1
    score_all(bot)
    row = store.get_signal(sid)
    assert row["status"] == SIG_BRIEFED and row["score"] == 81  # re-scored, never re-alerted
    assert len(store.recent_alerts()) == 1


def test_killed_signal_can_be_revived_when_its_own_facts_grow(settings, store):
    from factories import wallet

    now = utcnow()
    fresh = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    small = whale_signal(
        wallets=[wallet(12, 12_000), wallet(18, 10_000), wallet(33, 8_000)], published_at=fresh
    )
    sid, _ = store.upsert_signal(small)
    bot = make(settings, store, now=now)
    score_all(bot)
    assert store.get_signal(sid)["status"] == SIG_KILLED
    store.upsert_signal(whale_signal(published_at=fresh))  # a fourth wallet and real size arrive
    score_all(bot)
    assert store.get_signal(sid)["status"] == SIG_PASSED


def test_malformed_signal_is_parked_and_does_not_block_the_queue(settings, store):
    bad, _ = store.upsert_signal(
        Signal(
            kind="ufo_sighting",
            key="k1",
            bot="form4",
            subject="X",
            subject_name="X",
            actor="?",
            direction="buy",
            official_url="https://example.org/",
        )  # fmt: skip
    )
    good, _ = store.upsert_signal(insider_signal())
    stats = score_all(make(settings, store))
    assert stats.errors == 1 and stats.scanned == 1
    parked = store.get_signal(bad)
    assert (
        parked["status"] == SIG_KILLED and parked["kill_reason"] == "score_error" and parked["rescore"] == 0
    )
    assert store.get_signal(good)["status"] == SIG_PASSED
    assert store.signals_to_score() == []


def test_new_status_is_only_ever_left_by_convergence(settings, store):
    sid, _ = store.upsert_signal(insider_signal())
    assert store.get_signal(sid)["status"] == SIG_NEW
    bot = make(settings, store)
    assert bot.describe() == {"threshold": 80.0, "rubric_version": bot.rubric.version, "alert_cooldown_hours": 24.0,
                              "realert_min_gain": 10.0}  # fmt: skip
