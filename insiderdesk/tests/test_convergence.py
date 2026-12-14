"""CONVERGENCE: score, then decide. Anything under the threshold dies; stale or backfilled records
are never alerted; one subject is not alerted twice inside the cool-down."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from factories import ARMED_SERVICES_MATCH, congress_signal, form4_filing, insider_signal, whale_signal
from helpers import no_sleep, run
from insiderdesk import store as store_module
from insiderdesk.bots import brief as brief_module
from insiderdesk.bots import convergence as convergence_module
from insiderdesk.bots.base import Context
from insiderdesk.bots.brief import Brief
from insiderdesk.bots.convergence import Convergence
from insiderdesk.bots.form4 import Form4Watch
from insiderdesk.http import Http
from insiderdesk.models import KIND_CONGRESS_TRADE, KIND_INSIDER_BUY, Signal
from insiderdesk.paper import Ledger
from insiderdesk.scoring.rubric import DEFAULT_RUBRIC_PATH
from insiderdesk.store import SIG_BRIEFED, SIG_KILLED, SIG_NEW, SIG_PASSED, SIG_SUPPRESSED
from insiderdesk.timeutil import iso, utcnow
from sec_helpers import FakeSec, Listed, ownership_xml, submissions_doc, utc

NOW = datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc)  # an hour after the default insider filing
WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno"


def make(settings, store, now=NOW):
    http = Http(settings, store, sleep=no_sleep)
    return Convergence(Context(settings=settings, store=store, http=http, now=lambda: now))


def score_all(bot):
    return run(bot.run_once())


def brief_and_book(bot) -> int:
    """BRIEF writes (and prints) the briefs on the same context, then the ledger books them."""
    run(Brief(bot.ctx).run_once())
    return Ledger(bot.settings, bot.store, bot.http).open_new()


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


def test_the_cooldown_runs_from_when_a_signal_was_first_recorded_not_from_its_latest_scoring(
    settings, store, monkeypatch
):
    """A duplicate held back by a brief stays held back when an unrelated filing re-flags it after
    the cool-down has run out: nothing about it changed, so it is still a duplicate. A fresh signal
    on the subject is judged on its own time."""
    t0 = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
    clock = {"now": t0}
    monkeypatch.setattr(store_module, "_now", lambda: iso(clock["now"]))  # the store stamps on this clock
    ctx = Context(
        settings=settings, store=store, http=Http(settings, store, sleep=no_sleep), now=lambda: clock["now"]
    )

    def at(hours: float) -> str:
        clock["now"] = t0 + timedelta(hours=hours)
        return iso(clock["now"])

    def cycle() -> None:
        run(Convergence(ctx).run_once())
        run(Brief(ctx).run_once())

    def buyer(n: int, role_class: str, role: str, published_at: str, **kw) -> Signal:
        return insider_signal(accession=f"0000999001-26-00001{n}", owner=f"Buyer {n}", owner_cik=f"000170000{n}",
                              role_class=role_class, role=role, published_at=published_at, **kw)  # fmt: skip

    ceo, _ = store.upsert_signal(insider_signal(published_at=at(0)))  # 85
    cycle()
    cfo, _ = store.upsert_signal(buyer(1, "cfo", "CFO", at(1)))  # 80, an hour after the CEO's brief
    cycle()
    assert store.get_signal(cfo)["status"] == SIG_SUPPRESSED

    # A day later a director's purchase (55, killed) re-flags the issuer's signals, as FORM 4 WATCH does.
    director, _ = store.upsert_signal(
        buyer(2, "director", "Director", at(25), amount=300_000.0, shares=3_000)
    )
    store.mark_rescore(KIND_INSIDER_BUY, "ACME", since=iso(t0 - timedelta(days=1)), exclude_id=director)
    cycle()
    assert store.get_signal(director)["status"] == SIG_KILLED
    assert store.get_signal(cfo)["status"] == SIG_SUPPRESSED  # re-scored, still the CEO brief's duplicate
    assert [a["signal_id"] for a in store.recent_alerts()] == [ceo]

    # A CFO filing now, past the CEO brief's cool-down, is briefed; the old duplicate beside it is not.
    fresh, _ = store.upsert_signal(buyer(3, "cfo", "CFO", at(26)))  # 80
    store.mark_rescore(KIND_INSIDER_BUY, "ACME", since=iso(t0 - timedelta(days=1)), exclude_id=fresh)
    cycle()
    assert store.get_signal(fresh)["status"] == SIG_BRIEFED
    assert store.get_signal(cfo)["status"] == SIG_SUPPRESSED
    assert [a["signal_id"] for a in store.recent_alerts()] == [fresh, ceo]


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


def test_a_sent_brief_keeps_its_signal_briefed_when_a_rescore_fails(settings, store):
    """Parking the signal as a score error would let its next good score pass it again with its
    brief already sent: BRIEF would then find it waiting for ever."""
    now = utcnow()
    fresh = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    sid, _ = store.upsert_signal(whale_signal(published_at=fresh))
    bot = make(settings, store, now=now)
    score_all(bot)
    brief = Brief(bot.ctx)
    run(brief.run_once())  # printed to the console: sent
    assert store.get_signal(sid)["status"] == SIG_BRIEFED

    store.upsert_signal(whale_signal(published_at=fresh, liquidity="n/a"))  # a refresh the scorer cannot read
    assert score_all(bot).errors == 1
    row = store.get_signal(sid)
    assert (row["status"], row["kill_reason"], row["rescore"]) == (SIG_BRIEFED, None, 0)

    store.upsert_signal(whale_signal(published_at=fresh))  # readable again
    score_all(bot)
    assert store.get_signal(sid)["status"] == SIG_BRIEFED
    assert brief.pending() == 0 and len(store.recent_alerts()) == 1


def test_new_status_is_only_ever_left_by_convergence(settings, store):
    sid, _ = store.upsert_signal(insider_signal())
    assert store.get_signal(sid)["status"] == SIG_NEW
    bot = make(settings, store)
    assert bot.describe() == {"threshold": 80.0, "rubric_version": bot.rubric.version, "alert_cooldown_hours": 24.0,
                              "realert_min_gain": 10.0}  # fmt: skip


# --- one alert per subject inside the cool-down, however the signals arrive ----------------------------
# Two insiders of one issuer buy the same evening: the CEO's $255K purchase (fixture) and a CFO's copy
# of it for $260K. Alone the CEO scores 73; together the CEO scores 88 and the CFO 83.
EXRB = ("0000999001", "Example Robotics Inc")
CEO_XML = ownership_xml("ceo_single_purchase")
CFO_XML = (
    CEO_XML.replace("0000999101", "0000999177")
    .replace("QUILLFEATHER MARTA J", "BRAMBLEWOOD OTIS K")
    .replace("<isDirector>1</isDirector>", "<isDirector>0</isDirector>")
    .replace("President and Chief Executive Officer", "Chief Financial Officer")
    .replace("/s/ Marta J. Quillfeather", "/s/ Otis K. Bramblewood")
    .replace("<value>10000</value>", "<value>10200</value>")
    .replace("<value>110000</value>", "<value>60200</value>")
)
CEO_FILING = Listed("0000999001-26-000010", CEO_XML, utc("2026-12-10T21:05:00Z"))
CFO_FILING = Listed("0000999001-26-000011", CFO_XML, utc("2026-12-10T21:40:00Z"))


class EdgarDesk:
    """The real FORM 4 WATCH over the fake EDGAR, then CONVERGENCE, BRIEF and the ledger in the
    order the engine's cycle runs them."""

    def __init__(self, settings, store, router, at: str):
        self.sec = FakeSec(router)
        self.now = utc(at)
        self.published: list[Listed] = []
        http = Http(settings, store, sleep=no_sleep, retries=0)
        self.ctx = Context(settings=settings, store=store, http=http, now=lambda: self.now)
        self.form4 = Form4Watch(self.ctx)
        self.store = store

    def publish(self, *filings: Listed) -> None:
        self.sec.add(*filings)
        self.published.extend(filings)
        self.sec.issuers[EXRB[0]] = submissions_doc(*EXRB, self.published, tickers=("EXRB",))

    def cycle(self, at: str | None = None) -> int:
        if at:
            self.now = utc(at)
        run(self.form4.run_once())
        run(Convergence(self.ctx).run_once())
        run(Brief(self.ctx).run_once())
        return Ledger(self.ctx.settings, self.store, self.ctx.http).open_new()

    def signal(self, filing: Listed) -> dict:
        return self.store.find_signal(KIND_INSIDER_BUY, filing.accession)


def only_alert(store) -> dict:
    (alert,) = store.query("SELECT * FROM alerts")
    return alert


def test_two_insiders_filing_in_one_poll_give_one_alert_for_the_stronger(settings, store):
    with respx.mock(assert_all_called=False) as router:
        desk = EdgarDesk(settings, store, router, "2026-12-10T22:30:00Z")
        desk.publish(CEO_FILING, CFO_FILING)
        opened = desk.cycle()
    ceo, cfo = desk.signal(CEO_FILING), desk.signal(CFO_FILING)
    assert (ceo["score"], cfo["score"]) == (88, 83)
    assert cfo["id"] < ceo["id"]  # scored first, yet the stronger CEO is the one briefed
    assert only_alert(store)["signal_id"] == ceo["id"] and ceo["status"] == SIG_BRIEFED
    assert (cfo["status"], cfo["kill_reason"]) == (SIG_SUPPRESSED, "duplicate_recent_alert")
    assert opened == 1 and len(store.paper_positions()) == 1


def test_a_rescored_signal_and_a_new_one_passing_together_give_one_alert(settings, store):
    with respx.mock(assert_all_called=False) as router:
        desk = EdgarDesk(settings, store, router, "2026-12-10T21:30:00Z")
        desk.publish(CEO_FILING)
        assert desk.cycle() == 0
        assert (desk.signal(CEO_FILING)["status"], desk.signal(CEO_FILING)["score"]) == (SIG_KILLED, 73)
        desk.publish(CFO_FILING)  # the CFO files an hour later: the CEO is re-scored in the same pass
        opened = desk.cycle("2026-12-10T22:30:00Z")
    ceo, cfo = desk.signal(CEO_FILING), desk.signal(CFO_FILING)
    assert (ceo["score"], cfo["score"]) == (88, 83)
    assert only_alert(store)["signal_id"] == ceo["id"]
    assert (cfo["status"], cfo["kill_reason"]) == (SIG_SUPPRESSED, "duplicate_recent_alert")
    assert opened == 1 and len(store.paper_positions()) == 1


def test_one_report_with_two_purchases_of_one_ticker_gives_one_alert(settings, store):
    # CONGRESS RADAR emits one signal per kept row: two rows of one PTR, two signals on ACME.
    rows = [congress_signal(row=n, committee_match=ARMED_SERVICES_MATCH) for n in (1, 2)]
    first, second = (store.upsert_signal(s)[0] for s in rows)
    bot = make(settings, store)
    stats = score_all(bot)
    assert (stats.scanned, stats.kept, stats.kill_reasons) == (2, 1, {"duplicate_recent_alert": 1})
    assert store.get_signal(first)["score"] == store.get_signal(second)["score"] == 80
    assert brief_and_book(bot) == 1
    assert only_alert(store)["signal_id"] == first  # equal scores: the earlier row
    assert store.get_signal(second)["status"] == SIG_SUPPRESSED
    assert len(store.paper_positions()) == 1


def test_a_passed_signal_not_yet_briefed_gives_way_to_a_stronger_one(settings, store):
    now = utcnow()
    fresh = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    weaker, _ = store.upsert_signal(insider_signal(published_at=fresh))  # 85
    bot = make(settings, store, now=now)
    score_all(bot)
    assert store.get_signal(weaker)["status"] == SIG_PASSED  # BRIEF has not run yet
    stronger, _ = store.upsert_signal(
        insider_signal(
            accession="0000999001-26-000031", amount=6_000_000, new_position=True, published_at=fresh
        )
    )  # 98
    stats = score_all(bot)
    assert store.get_signal(stronger)["status"] == SIG_PASSED
    assert (store.get_signal(weaker)["status"], store.get_signal(weaker)["kill_reason"]) == (
        SIG_SUPPRESSED,
        "duplicate_recent_alert",
    )
    assert stats.kill_reasons == {"duplicate_recent_alert": 1}
    assert brief_and_book(bot) == 1 and only_alert(store)["signal_id"] == stronger


def test_kinds_are_independent_and_a_repeated_pass_changes_nothing(settings, store):
    now = utcnow()
    fresh = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    insider, _ = store.upsert_signal(insider_signal(published_at=fresh))
    member, _ = store.upsert_signal(congress_signal(committee_match=ARMED_SERVICES_MATCH, published_at=fresh))
    also, _ = store.upsert_signal(
        congress_signal(row=2, committee_match=ARMED_SERVICES_MATCH, published_at=fresh)
    )
    bot = make(settings, store, now=now)
    score_all(bot)
    assert brief_and_book(bot) == 2
    assert {a["kind"] for a in store.query("SELECT kind FROM alerts")} == {
        KIND_INSIDER_BUY,
        KIND_CONGRESS_TRADE,
    }
    before = store.query("SELECT id, status, kill_reason FROM signals ORDER BY id")
    for kind in (KIND_INSIDER_BUY, KIND_CONGRESS_TRADE):
        store.mark_rescore(kind, "ACME")
    score_all(bot)
    assert brief_and_book(bot) == 0
    assert store.query("SELECT id, status, kill_reason FROM signals ORDER BY id") == before
    assert (
        store.get_signal(also)["status"] == SIG_SUPPRESSED
        and store.scalar("SELECT COUNT(*) FROM alerts") == 2
    )
    assert {insider, member} == {a["signal_id"] for a in store.query("SELECT signal_id FROM alerts")}


def test_a_chosen_signal_that_cannot_be_briefed_hands_over_to_the_next(settings, store, monkeypatch):
    now = utcnow()
    fresh = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    weaker, _ = store.upsert_signal(insider_signal(published_at=fresh))  # 85
    stronger, _ = store.upsert_signal(
        insider_signal(
            accession="0000999001-26-000031", amount=6_000_000, new_position=True, published_at=fresh
        )
    )  # 98
    bot = make(settings, store, now=now)
    score_all(bot)
    assert store.get_signal(weaker)["status"] == SIG_SUPPRESSED

    real = brief_module.build_brief

    def broken(signal):
        if signal["id"] == stronger:
            raise ValueError("cannot format this one")
        return real(signal)

    monkeypatch.setattr(brief_module, "build_brief", broken)
    stats = run(Brief(bot.ctx).run_once())
    assert stats.errors == 1 and store.query("SELECT * FROM alerts") == []
    assert (store.get_signal(stronger)["status"], store.get_signal(stronger)["kill_reason"]) == (
        SIG_KILLED,
        "score_error",
    )
    score_all(bot)  # the sibling held back for it is decided again, now without it
    assert store.get_signal(weaker)["status"] == SIG_PASSED
    assert brief_and_book(bot) == 1 and only_alert(store)["signal_id"] == weaker


def resized(xml: str, shares: int, after: int) -> str:
    """The CEO or CFO filing above for a purchase of ``shares`` shares, ``after`` held once it settled."""
    for old, new in (("10000", shares), ("10200", shares), ("110000", after), ("60200", after)):
        xml = xml.replace(f"<value>{old}</value>", f"<value>{new}</value>")
    return xml


def test_a_cluster_completed_while_the_first_brief_waits_for_discord_gives_one_brief(
    settings, store, monkeypatch
):
    """Discord is down when the CEO's larger purchase passes alone (90): its brief waits. The CFO then
    files, and in one pass the CEO is re-scored to 100 on the cluster and the CFO scores 100. The CFO
    is measured against the score the waiting brief will go out with (100), not the 90 it was
    written with, so the reader gets one brief at 100, not two."""
    settings.discord_webhook_url = WEBHOOK
    ceo = Listed("0000999001-26-000010", resized(CEO_XML, 40_000, 140_000), utc("2026-12-10T21:05:00Z"))
    cfo = Listed("0000999001-26-000011", resized(CFO_XML, 80_000, 130_000), utc("2026-12-10T22:10:00Z"))
    with respx.mock(assert_all_called=False) as router:
        route = router.post(WEBHOOK).mock(return_value=httpx.Response(503, text="down"))
        desk = EdgarDesk(settings, store, router, "2026-12-10T21:30:00Z")
        monkeypatch.setattr(store_module, "_now", lambda: iso(desk.now))
        desk.publish(ceo)
        desk.cycle()
        assert (desk.signal(ceo)["score"], only_alert(store)["status"]) == (90, "pending")
        desk.publish(cfo)
        desk.cycle("2026-12-10T22:30:00Z")
        route.mock(return_value=httpx.Response(204))
        desk.cycle("2026-12-10T23:30:00Z")
    assert (desk.signal(ceo)["score"], desk.signal(cfo)["score"]) == (100, 100)
    assert (desk.signal(cfo)["status"], desk.signal(cfo)["kill_reason"]) == (
        SIG_SUPPRESSED,
        "duplicate_recent_alert",
    )
    sent = [json.loads(c.request.content)["content"] for c in route.calls if c.response.status_code == 204]
    assert len(sent) == 1 and "score **100**/100" in sent[0]
    assert only_alert(store)["status"] == "delivered" and len(store.paper_positions()) == 1


def test_a_withdrawn_brief_lets_the_duplicate_it_held_back_compete_in_the_same_pass(settings, store):
    """A brief not sent yet is withdrawn (a correction vetoes its signal) in the pass in which a weaker
    filing on the subject arrives. The stronger duplicate the brief held back is scored in that same
    pass, so it is the one that goes out, not the newcomer."""
    now = utcnow()
    fresh = iso(now)
    first, _ = store.upsert_signal(insider_signal(amount=6_000_000, new_position=True, published_at=fresh))
    bot = make(settings, store, now=now)
    score_all(bot)  # 98
    store.create_alert(first, kind=KIND_INSIDER_BUY, subject="ACME", score=98.0, brief="x")  # not sent yet
    held, _ = store.upsert_signal(
        insider_signal(accession="0000999001-26-000031", amount=6_000_000, published_at=fresh)
    )
    score_all(bot)
    assert (store.get_signal(held)["status"], store.get_signal(held)["score"]) == (SIG_SUPPRESSED, 90)
    store.upsert_signal(  # the first purchase was a director's, for far less: 63, under the threshold
        insider_signal(
            amount=300_000, role_class="director", role="Director", new_position=True, published_at=fresh
        )
    )
    newcomer, _ = store.upsert_signal(insider_signal(accession="0000999001-26-000032", published_at=fresh))
    score_all(bot)
    assert store.alert_for_signal(first)["status"] == "withdrawn"
    assert store.get_signal(held)["status"] == SIG_PASSED
    assert (store.get_signal(newcomer)["status"], store.get_signal(newcomer)["score"]) == (SIG_SUPPRESSED, 85)
    assert brief_and_book(bot) == 1
    assert store.alert_for_signal(held)["status"] == "delivered" and store.alert_for_signal(newcomer) is None


def test_a_duplicate_released_once_it_is_old_news_keeps_its_reason(settings, store):
    """A duplicate held back while it was news, released when the brief that held it back is given up
    at that brief's deadline, is old news by then: it stays suppressed as a duplicate, not relabelled
    as stale at first sight."""
    now = utcnow()
    early, _ = store.upsert_signal(
        insider_signal(accession="0000999001-26-000031", published_at=iso(now - timedelta(hours=1)))
    )  # 85, an hour before the stronger one
    first, _ = store.upsert_signal(insider_signal(amount=6_000_000, new_position=True, published_at=iso(now)))
    score_all(make(settings, store, now=now))
    assert store.get_signal(early)["status"] == SIG_SUPPRESSED
    aid, _ = store.create_alert(first, kind=KIND_INSIDER_BUY, subject="ACME", score=98.0, brief="x")
    assert store.give_up_alert(aid, "no longer news before it could be sent", cooldown_hours=24)
    assert store.get_signal(early)["rescore"] == 1
    score_all(make(settings, store, now=now + timedelta(hours=settings.alert_max_age_hours)))
    row = store.get_signal(early)
    assert (row["status"], row["kill_reason"], row["rescore"]) == (
        SIG_SUPPRESSED,
        "duplicate_recent_alert",
        0,
    )


@pytest.mark.parametrize("ending", ["withdrawn", "given_up", "not_formatted"])
def test_a_duplicate_suppressed_while_it_waited_for_brief_is_briefed_when_the_winner_never_goes_out(
    settings, store, monkeypatch, ending
):
    """D passes while BRIEF writes nothing (it is not running) for longer than the cool-down. A
    stronger filing then wins the subject, and D, still waiting, is suppressed in that pass: the
    decision time is recorded with the status. BRIEF comes back more than ``alert_cooldown_hours``
    after D passed, and the winner's brief never goes out: a correction vetoes it before it is sent
    (withdrawn), Discord refuses it until it is given up, or it cannot be formatted. D was decided in
    the pass that chose the winner, so it is re-opened, and briefed while it is still news."""
    settings.discord_webhook_url = WEBHOOK
    clock = {"now": NOW}
    monkeypatch.setattr(store_module, "_now", lambda: iso(clock["now"]))  # the store stamps on this clock
    http = Http(settings, store, sleep=no_sleep, retries=0)
    ctx = Context(settings=settings, store=store, http=http, now=lambda: clock["now"])
    convergence, brief = Convergence(ctx), Brief(ctx)

    def at(hours: float) -> str:
        clock["now"] = NOW + timedelta(hours=hours)
        return iso(clock["now"])

    with respx.mock(assert_all_called=False) as router:
        route = router.post(WEBHOOK).mock(return_value=httpx.Response(204))
        d, _ = store.upsert_signal(insider_signal(accession="0000999001-26-000031", published_at=at(0)))  # 85
        run(convergence.run_once())
        assert store.get_signal(d)["status"] == SIG_PASSED
        stamp = at(25)  # D is news for 48 hours
        winner, _ = store.upsert_signal(
            insider_signal(amount=6_000_000, new_position=True, published_at=stamp)
        )
        run(convergence.run_once())  # 98
        row = store.get_signal(d)
        assert (row["status"], row["kill_reason"], row["scored_at"]) == (
            SIG_SUPPRESSED,
            "duplicate_recent_alert",
            stamp,
        )
        if ending == "withdrawn":
            route.mock(return_value=httpx.Response(503, text="down"))
            run(brief.run_once())
            at(26)  # the purchase was a director's, for far less: 63, under the threshold
            store.upsert_signal(
                insider_signal(
                    amount=300_000,
                    role_class="director",
                    role="Director",
                    new_position=True,
                    published_at=stamp,
                )
            )
        elif ending == "given_up":
            route.mock(return_value=httpx.Response(404, json={"message": "Unknown Webhook"}))
            for _ in range(brief_module.MAX_ATTEMPTS + 2):
                run(brief.run_once())
                clock["now"] += timedelta(seconds=brief_module.RETRY_CAP_SECONDS + 100)
        else:
            real = brief_module.build_brief

            def garbled(signal):
                if signal["id"] == winner:
                    raise ValueError("cannot format this one")
                return real(signal)

            monkeypatch.setattr(brief_module, "build_brief", garbled)
            assert run(brief.run_once()).errors == 1
        route.mock(return_value=httpx.Response(204))
        run(convergence.run_once())
        run(brief.run_once())
    sent = [json.loads(c.request.content)["content"] for c in route.calls if c.response.status_code == 204]
    assert len(sent) == 1 and "0000999001-26-000031" in sent[0]
    assert store.get_signal(d)["status"] == SIG_BRIEFED and store.alert_for_signal(d)["status"] == "delivered"
    assert clock["now"] < NOW + timedelta(hours=settings.alert_max_age_hours)
    expected = None if ending == "not_formatted" else ending
    assert (store.alert_for_signal(winner) or {}).get("status") == expected


@pytest.mark.parametrize("order", ["rescored-with-the-newcomer", "rescored-earlier", "newcomer-first"])
def test_a_brief_not_sent_yet_that_a_newcomer_beats_is_withdrawn_so_one_brief_goes_out(
    settings, store, order
):
    """A CEO's $6M first purchase is briefed at 98, and the brief has not gone out yet. The filing is
    amended to $1M with no new position (85, still passing), and a second CEO filing of $6M (98)
    arrives. It beats the brief as it will go out by ``realert_min_gain``, so it passes, and the
    brief not sent yet is withdrawn as superseded: one brief on the subject goes out, the strongest,
    and the withdrawn one has no paper position. When the newcomer arrives first, the brief still
    stands at 98 and holds it back; the amendment re-opens it, so it is scored again in that pass and
    supersedes the brief all the same."""
    now = utcnow()
    fresh = iso(now)
    first, _ = store.upsert_signal(insider_signal(amount=6_000_000, new_position=True, published_at=fresh))
    bot = make(settings, store, now=now)
    score_all(bot)  # 98
    store.create_alert(first, kind=KIND_INSIDER_BUY, subject="ACME", score=98.0, brief="x")  # not sent yet

    def newcomer_files() -> int:
        return store.upsert_signal(
            insider_signal(
                accession="0000999001-26-000032", amount=6_000_000, new_position=True, published_at=fresh
            )
        )[0]

    if order == "newcomer-first":
        newcomer = newcomer_files()
        score_all(bot)
        assert (store.get_signal(newcomer)["status"], store.get_signal(newcomer)["score"]) == (
            SIG_SUPPRESSED,
            98,
        )
        assert store.alert_for_signal(first)["status"] == "pending"
    store.upsert_signal(insider_signal(amount=1_000_000, published_at=fresh))  # the amended filing: 85
    if order == "rescored-earlier":
        score_all(bot)
        assert (store.get_signal(first)["status"], store.get_signal(first)["score"]) == (SIG_BRIEFED, 85)
    if order != "newcomer-first":
        newcomer = newcomer_files()
    stats = score_all(bot)
    assert (store.get_signal(newcomer)["status"], store.get_signal(newcomer)["score"]) == (SIG_PASSED, 98)
    row = store.get_signal(first)
    assert (row["status"], row["kill_reason"], row["score"]) == (SIG_SUPPRESSED, "duplicate_recent_alert", 85)
    assert stats.kill_reasons == {"duplicate_recent_alert": 1}
    alert = store.alert_for_signal(first)
    assert (alert["status"], alert["status_reason"]) == (
        "withdrawn",
        f"withdrawn before it was sent: superseded by a stronger signal on ACME (signal {newcomer}, score 98)",
    )
    assert brief_and_book(bot) == 1
    assert store.query("SELECT signal_id, status FROM alerts ORDER BY id") == [
        {"signal_id": first, "status": "withdrawn"},
        {"signal_id": newcomer, "status": "delivered"},
    ]
    assert [p["alert_id"] for p in store.paper_positions()] == [store.alert_for_signal(newcomer)["id"]]


def test_a_brief_whose_signal_cannot_be_scored_again_is_withdrawn_for_that_not_superseded(
    settings, store, monkeypatch
):
    """The amended filing cannot be scored in the pass a stronger newcomer arrives: the signal is
    parked as a score error and keeps that reason, and BRIEF withdraws its brief for it."""
    now = utcnow()
    fresh = iso(now)
    first, _ = store.upsert_signal(insider_signal(published_at=fresh))  # 85
    bot = make(settings, store, now=now)
    score_all(bot)
    store.create_alert(first, kind=KIND_INSIDER_BUY, subject="ACME", score=85.0, brief="x")  # not sent yet
    store.upsert_signal(insider_signal(amount=1_200_000, published_at=fresh))  # an amendment to score
    newcomer, _ = store.upsert_signal(
        insider_signal(
            accession="0000999001-26-000032", amount=6_000_000, new_position=True, published_at=fresh
        )
    )
    real = convergence_module.score_signal

    def garbled(signal, evidence, rubric):
        if int(signal["id"]) == first:
            raise ValueError("a garbled amendment")
        return real(signal, evidence, rubric)

    monkeypatch.setattr(convergence_module, "score_signal", garbled)
    assert score_all(bot).errors == 1
    assert store.get_signal(newcomer)["status"] == SIG_PASSED
    row = store.get_signal(first)
    assert (row["status"], row["kill_reason"]) == (SIG_KILLED, "score_error")
    assert store.alert_for_signal(first)["status"] == "pending"
    assert brief_and_book(bot) == 1
    alert = store.alert_for_signal(first)
    assert alert["status"] == "withdrawn"
    assert alert["status_reason"].startswith("withdrawn before it was sent: its signal is now killed")
    assert store.alert_for_signal(newcomer)["status"] == "delivered"


def test_with_no_gain_required_a_brief_not_sent_yet_still_wins_a_tie(settings, store, tmp_path):
    """With ``realert_min_gain`` at 0, a newcomer that only equals a brief not sent yet does not
    supersede it (the earlier one on a tie); one that scores higher does."""
    override = tmp_path / "scoring.yaml"
    override.write_text(
        DEFAULT_RUBRIC_PATH.read_text(encoding="utf-8").replace("realert_min_gain: 10", "realert_min_gain: 0")
    )
    settings.scoring_path = override
    now = utcnow()
    fresh = iso(now)
    first, _ = store.upsert_signal(insider_signal(published_at=fresh))  # 85
    bot = make(settings, store, now=now)
    score_all(bot)
    store.create_alert(first, kind=KIND_INSIDER_BUY, subject="ACME", score=85.0, brief="x")  # not sent yet
    equal, _ = store.upsert_signal(insider_signal(accession="0000999001-26-000032", published_at=fresh))  # 85
    score_all(bot)
    assert store.get_signal(equal)["status"] == SIG_SUPPRESSED
    assert store.alert_for_signal(first)["status"] == "pending"
    higher, _ = store.upsert_signal(
        insider_signal(accession="0000999001-26-000033", amount=5_000_000, published_at=fresh)
    )  # 90
    score_all(bot)
    assert store.get_signal(higher)["status"] == SIG_PASSED
    assert store.alert_for_signal(first)["status"] == "withdrawn"


# --- a signal waiting for BRIEF holds its subject until its brief is written -------------------------
def director_instead(accession: str | None = None, *, published_at: str) -> Signal:
    """A correction: the purchase was a director's, for far less (63, under the threshold)."""
    extra = {"accession": accession} if accession else {}
    return insider_signal(
        amount=300_000,
        role_class="director",
        role="Director",
        new_position=True,
        published_at=published_at,
        **extra,
    )


@pytest.mark.parametrize("old_news", [False, True], ids=["still-news", "old-news-by-then"])
def test_a_winner_waiting_for_brief_that_stops_passing_hands_its_subject_back_in_the_same_pass(
    settings, store, old_news
):
    """BRIEF writes nothing between CONVERGENCE's passes (it is not running). D passes; a stronger
    filing then wins the subject, and D, still waiting, is suppressed. A correction brings the winner
    under the threshold before its brief is written: D was held back by the winner alone, so it is
    scored again in that pass and its brief goes out, the only one on the subject. When D is old
    news by then, it stays suppressed and nothing goes out."""
    now = utcnow()
    d, _ = store.upsert_signal(
        insider_signal(accession="0000999001-26-000031", published_at=iso(now - timedelta(hours=30)))
    )  # 85, news for 18 more hours
    score_all(make(settings, store, now=now))
    assert store.get_signal(d)["status"] == SIG_PASSED
    winner, _ = store.upsert_signal(
        insider_signal(amount=6_000_000, new_position=True, published_at=iso(now))
    )
    score_all(make(settings, store, now=now))  # 98
    assert store.get_signal(d)["status"] == SIG_SUPPRESSED
    store.upsert_signal(director_instead(published_at=iso(now)))
    bot = make(settings, store, now=now + timedelta(hours=20 if old_news else 1))
    stats = score_all(bot)
    row = store.get_signal(winner)
    assert (row["status"], row["kill_reason"]) == (SIG_KILLED, "score_below_threshold")
    row = store.get_signal(d)
    if old_news:
        assert (row["status"], row["kill_reason"], row["rescore"]) == (
            SIG_SUPPRESSED,
            "duplicate_recent_alert",
            0,
        )
        assert brief_and_book(bot) == 0 and store.recent_alerts() == []
    else:
        assert (row["status"], stats.kept) == (SIG_PASSED, 1)
        assert brief_and_book(bot) == 1 and only_alert(store)["signal_id"] == d


def test_a_winner_waiting_for_brief_that_cannot_be_scored_again_hands_its_subject_back(
    settings, store, monkeypatch
):
    """The winner waiting for BRIEF cannot be scored again (a garbled amendment): it is parked as a
    score error, and the duplicate it held back is scored in that same pass and goes out."""
    now = utcnow()
    fresh = iso(now)
    d, _ = store.upsert_signal(insider_signal(accession="0000999001-26-000031", published_at=fresh))  # 85
    bot = make(settings, store, now=now)
    score_all(bot)
    winner, _ = store.upsert_signal(insider_signal(amount=6_000_000, new_position=True, published_at=fresh))
    score_all(bot)  # 98
    assert store.get_signal(d)["status"] == SIG_SUPPRESSED
    store.upsert_signal(insider_signal(amount=6_500_000, new_position=True, published_at=fresh))  # to score
    real = convergence_module.score_signal

    def garbled(signal, evidence, rubric):
        if int(signal["id"]) == winner:
            raise ValueError("a garbled amendment")
        return real(signal, evidence, rubric)

    monkeypatch.setattr(convergence_module, "score_signal", garbled)
    assert score_all(bot).errors == 1
    row = store.get_signal(winner)
    assert (row["status"], row["kill_reason"]) == (SIG_KILLED, "score_error")
    assert store.get_signal(d)["status"] == SIG_PASSED
    assert brief_and_book(bot) == 1 and only_alert(store)["signal_id"] == d


def test_a_winner_waiting_for_brief_scored_lower_gives_way_to_the_duplicate_it_held_back(settings, store):
    """The winner (98) waits for BRIEF, and a weaker filing (90) is suppressed as its duplicate. The
    winner's filing is amended to 85: the duplicate is scored again in that pass and, now the stronger,
    takes the subject. One brief goes out, at 90."""
    now = utcnow()
    fresh = iso(now)
    winner, _ = store.upsert_signal(insider_signal(amount=6_000_000, new_position=True, published_at=fresh))
    bot = make(settings, store, now=now)
    score_all(bot)  # 98
    d, _ = store.upsert_signal(
        insider_signal(accession="0000999001-26-000031", amount=6_000_000, published_at=fresh)
    )
    score_all(bot)
    assert (store.get_signal(d)["status"], store.get_signal(d)["score"]) == (SIG_SUPPRESSED, 90)
    store.upsert_signal(insider_signal(amount=1_000_000, published_at=fresh))  # the amended filing: 85
    score_all(bot)
    assert (store.get_signal(d)["status"], store.get_signal(d)["score"]) == (SIG_PASSED, 90)
    row = store.get_signal(winner)
    assert (row["status"], row["kill_reason"], row["score"]) == (SIG_SUPPRESSED, "duplicate_recent_alert", 85)
    assert (
        brief_and_book(bot) == 1 and only_alert(store)["signal_id"] == d and only_alert(store)["score"] == 90
    )


def test_a_superseded_brief_goes_out_after_all_when_the_newcomer_fails_before_its_brief(settings, store):
    """A brief not sent yet (85) is superseded by a newcomer (98), and a correction brings the
    newcomer under the threshold before BRIEF writes its brief. The superseded signal was held back by
    the newcomer alone: it is scored again in that pass, and BRIEF writes its brief again and sends it."""
    now = utcnow()
    fresh = iso(now)
    first, _ = store.upsert_signal(insider_signal(published_at=fresh))  # 85
    bot = make(settings, store, now=now)
    score_all(bot)
    store.create_alert(first, kind=KIND_INSIDER_BUY, subject="ACME", score=85.0, brief="x")  # not sent yet
    accession = "0000999001-26-000032"
    newcomer, _ = store.upsert_signal(
        insider_signal(accession=accession, amount=6_000_000, new_position=True, published_at=fresh)
    )
    score_all(bot)  # 98
    assert store.get_signal(first)["status"] == SIG_SUPPRESSED
    assert store.alert_for_signal(first)["status"] == "withdrawn"
    store.upsert_signal(director_instead(accession, published_at=fresh))
    score_all(bot)
    assert store.get_signal(newcomer)["status"] == SIG_KILLED
    assert store.get_signal(first)["status"] == SIG_PASSED
    assert brief_and_book(bot) == 1
    alert = store.alert_for_signal(first)
    assert alert["status"] == "delivered"
    assert alert["status_reason"].startswith(
        "written again after a withdrawal: withdrawn before it was sent: superseded by a stronger signal"
    )
    assert store.alert_for_signal(newcomer) is None


def test_explain_tells_a_superseded_signal_by_its_own_withdrawn_brief(settings, store, monkeypatch, capsys):
    """``insiderdesk explain`` on a signal whose brief a stronger one superseded before it was sent
    says that its own brief was written and withdrawn, with the brief's reason, not that the subject
    had been briefed already."""
    from insiderdesk import cli, config

    now = utcnow()
    fresh = iso(now)
    first, _ = store.upsert_signal(insider_signal(published_at=fresh))  # 85
    bot = make(settings, store, now=now)
    score_all(bot)
    store.create_alert(first, kind=KIND_INSIDER_BUY, subject="ACME", score=85.0, brief="x")  # not sent yet
    newcomer, _ = store.upsert_signal(
        insider_signal(
            accession="0000999001-26-000032", amount=6_000_000, new_position=True, published_at=fresh
        )
    )
    score_all(bot)  # 98
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [])  # no developer .env, no inherited settings
    for name in config.ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INSIDERDESK_DB", str(settings.db_path))
    assert cli.main(["explain", str(first)]) == 0
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("score ")]
    assert line.endswith(
        "-> suppressed: its own brief was written, then withdrawn before it was sent: superseded by a "
        f"stronger signal on ACME (signal {newcomer}, score 98)"
    ), line


# --- every brief inside the cool-down holds a signal back, not only the latest -----------------------
S0_FILED, D_FILED, S1_FILED = "0000999001-26-000030", "0000999001-26-000031", "0000999001-26-000032"


class ClockedDesk:
    """CONVERGENCE and BRIEF on one context and one clock, which the store stamps by too, with Discord
    faked. CONVERGENCE is built afresh for every pass, so it reads the rubric in effect then."""

    def __init__(self, settings, store, monkeypatch, router):
        settings.discord_webhook_url = WEBHOOK
        self.now = NOW
        monkeypatch.setattr(store_module, "_now", lambda: iso(self.now))
        http = Http(settings, store, sleep=no_sleep, retries=0)
        self.ctx = Context(settings=settings, store=store, http=http, now=lambda: self.now)
        self.route = router.post(WEBHOOK).mock(return_value=httpx.Response(204))

    def at(self, hours: float) -> str:
        self.now = NOW + timedelta(hours=hours)
        return iso(self.now)

    def converge(self) -> None:
        run(Convergence(self.ctx).run_once())

    def brief(self, status: int = 204) -> None:
        self.route.mock(return_value=httpx.Response(status, text="" if status == 204 else "down"))
        run(Brief(self.ctx).run_once())

    def sent(self) -> list[str]:
        """The accession of each brief Discord accepted, in order."""
        texts = [
            json.loads(c.request.content)["content"]
            for c in self.route.calls
            if c.response.status_code == 204
        ]
        return [next(a for a in (S0_FILED, D_FILED, S1_FILED) if a in t) for t in texts]


@pytest.mark.parametrize(
    ("s1_role", "steps"),
    [
        ("ceo", [(26, "S1 amended")]),
        ("ceo", [(26, "S1 amended"), (26.5, "D refreshed")]),
        ("cfo", [(26, "D refreshed"), (26.5, "D refreshed")]),
    ],
    ids=["s1-lowered", "s1-lowered-then-d-refreshed", "d-refreshed-twice"],
)
def test_a_duplicate_of_a_sent_brief_stays_held_back_beside_a_later_brief_not_sent_yet(
    settings, store, monkeypatch, s1_role, steps
):
    """S0's brief (85) goes out. D (90), first recorded 20 hours later, is its duplicate: it does not
    beat S0 by ``realert_min_gain``. S1, recorded 25 hours after S0 and so outside its cool-down,
    passes (a CEO's purchase, 85, or a CFO's, 80); its brief is written, but Discord answers 503.
    Before Discord is back, S1's filing is amended to a CFO's (80), and D is scored again, or D's own
    filing is refreshed twice. D is measured against every brief inside its cool-down, S0's included,
    not only against S1's, the latest one: it stays held back and never supersedes S1's brief, which
    goes out as it was written."""
    with respx.mock(assert_all_called=False) as router:
        desk = ClockedDesk(settings, store, monkeypatch, router)
        store.upsert_signal(insider_signal(accession=S0_FILED, published_at=desk.at(0)))
        desk.converge()
        desk.brief()
        d_stamp = desk.at(20)
        d, _ = store.upsert_signal(insider_signal(accession=D_FILED, amount=6_000_000, published_at=d_stamp))
        desk.converge()
        assert (store.get_signal(d)["status"], store.get_signal(d)["score"]) == (SIG_SUPPRESSED, 90)
        s1_stamp = desk.at(25)
        role = {"role_class": "cfo", "role": "CFO"} if s1_role == "cfo" else {}
        s1, _ = store.upsert_signal(insider_signal(accession=S1_FILED, published_at=s1_stamp, **role))
        desk.converge()
        assert store.get_signal(s1)["status"] == SIG_PASSED
        desk.brief(503)
        assert store.alert_for_signal(s1)["status"] == "pending"
        for hours, step in steps:
            desk.at(hours)
            if step == "S1 amended":
                store.upsert_signal(
                    insider_signal(accession=S1_FILED, role_class="cfo", role="CFO", published_at=s1_stamp)
                )
            else:
                store.upsert_signal(insider_signal(accession=D_FILED, amount=6_000_000, published_at=d_stamp))
            desk.converge()
            row = store.get_signal(d)
            assert (row["status"], row["kill_reason"]) == (SIG_SUPPRESSED, "duplicate_recent_alert"), step
            assert store.alert_for_signal(s1)["status"] == "pending", step
        desk.at(27)  # Discord is back
        desk.brief()
        desk.converge()
        desk.brief()
    assert desk.sent() == [S0_FILED, S1_FILED]
    alert = store.alert_for_signal(s1)
    assert (alert["status"], alert["score"], alert["status_reason"]) == ("delivered", 80, None)
    assert store.alert_for_signal(d) is None and store.get_signal(d)["status"] == SIG_SUPPRESSED


@pytest.mark.parametrize("brief_written", [False, True], ids=["d-waiting", "d-briefed-503"])
def test_a_winner_that_a_sent_brief_holds_back_later_hands_back_the_brief_it_superseded(
    settings, store, monkeypatch, tmp_path, brief_written
):
    """S0's brief (85) goes out; D (90), first recorded 20 hours later, is its duplicate. S1 (85),
    outside S0's cool-down, passes; its brief is written, but Discord answers 503. D's filing is then
    amended (98): D beats both briefs by ``realert_min_gain``, supersedes S1's and waits for BRIEF.
    The desk then restarts with ``realert_min_gain`` raised to 15, and D's filing is refreshed: S0's
    brief holds D back now. D will never be briefed, so the duplicate it held back is scored again in
    that pass: S1's brief is written again and goes out. So also when BRIEF wrote D's brief before the
    restart (Discord answered 503): D scores what it did, but its brief not sent yet is measured again
    under the rubric in effect, and withdrawn."""
    stricter = tmp_path / "scoring.yaml"
    stricter.write_text(
        DEFAULT_RUBRIC_PATH.read_text(encoding="utf-8").replace(
            "realert_min_gain: 10", "realert_min_gain: 15"
        )
    )
    with respx.mock(assert_all_called=False) as router:
        desk = ClockedDesk(settings, store, monkeypatch, router)
        store.upsert_signal(insider_signal(accession=S0_FILED, published_at=desk.at(0)))
        desk.converge()
        desk.brief()
        d_stamp = desk.at(20)
        d, _ = store.upsert_signal(insider_signal(accession=D_FILED, amount=6_000_000, published_at=d_stamp))
        desk.converge()
        s1, _ = store.upsert_signal(insider_signal(accession=S1_FILED, published_at=desk.at(25)))
        desk.converge()
        desk.brief(503)
        desk.at(26)
        amended = insider_signal(accession=D_FILED, amount=6_000_000, new_position=True, published_at=d_stamp)
        store.upsert_signal(amended)
        desk.converge()
        assert (store.get_signal(d)["status"], store.get_signal(d)["score"]) == (SIG_PASSED, 98)
        assert store.alert_for_signal(s1)["status"] == "withdrawn"
        if brief_written:
            desk.at(26.2)
            desk.brief(503)
            assert store.alert_for_signal(d)["status"] == "pending"
        settings.scoring_path = stricter
        desk.at(26.5)
        store.upsert_signal(amended)  # refreshed
        desk.converge()
        row = store.get_signal(d)
        assert (row["status"], row["kill_reason"], row["score"]) == (
            SIG_SUPPRESSED,
            "duplicate_recent_alert",
            98,
        )
        assert store.get_signal(s1)["status"] == SIG_PASSED
        desk.at(27)
        desk.brief()
        desk.converge()
        desk.brief()
    assert desk.sent() == [S0_FILED, S1_FILED]
    alert = store.alert_for_signal(s1)
    assert alert["status"] == "delivered"
    assert alert["status_reason"] == (
        "written again after a withdrawal: withdrawn before it was sent: superseded by a stronger signal on "
        f"ACME (signal {d}, score 98)"
    )
    if brief_written:
        s0 = store.find_signal(KIND_INSIDER_BUY, S0_FILED)["id"]
        assert store.alert_for_signal(d)["status_reason"] == (
            "withdrawn before it was sent: re-scored 98, no longer 15 points above the earlier brief on ACME "
            f"(signal {s0}, score 85)"
        )
    else:
        assert store.alert_for_signal(d) is None


def test_a_winner_supersedes_every_brief_not_sent_yet_inside_its_cooldown(settings, store, monkeypatch):
    """Discord answers 503 for more than a day. P1's brief (85) is written; D (90), first recorded 20
    hours later, is its duplicate. P2 (85), 25 hours after P1 and so outside its cool-down, passes and
    its brief is written too. D's filing is then amended (98): it beats both briefs by
    ``realert_min_gain``, and both are inside its cool-down, so both are withdrawn. One brief goes
    out, D's."""
    p1_filed, p2_filed = S0_FILED, S1_FILED
    with respx.mock(assert_all_called=False) as router:
        desk = ClockedDesk(settings, store, monkeypatch, router)
        p1, _ = store.upsert_signal(insider_signal(accession=p1_filed, published_at=desk.at(0)))
        desk.converge()
        desk.brief(503)
        d_stamp = desk.at(20)
        d, _ = store.upsert_signal(insider_signal(accession=D_FILED, amount=6_000_000, published_at=d_stamp))
        desk.converge()
        assert store.get_signal(d)["status"] == SIG_SUPPRESSED
        p2, _ = store.upsert_signal(insider_signal(accession=p2_filed, published_at=desk.at(25)))
        desk.converge()
        desk.brief(503)
        assert [store.alert_for_signal(p)["status"] for p in (p1, p2)] == ["pending", "pending"]
        desk.at(26)
        store.upsert_signal(
            insider_signal(accession=D_FILED, amount=6_000_000, new_position=True, published_at=d_stamp)
        )
        desk.converge()
        # neither withdrawal re-opens the other brief's signal, suppressed with it
        assert [store.get_signal(p)["rescore"] for p in (p1, p2)] == [0, 0]
        desk.at(27)
        desk.brief()
        desk.converge()
        desk.brief()
    assert desk.sent() == [D_FILED]
    why = f"withdrawn before it was sent: superseded by a stronger signal on ACME (signal {d}, score 98)"
    for p in (p1, p2):
        alert, row = store.alert_for_signal(p), store.get_signal(p)
        assert (alert["status"], alert["status_reason"]) == ("withdrawn", why)
        assert (row["status"], row["kill_reason"]) == (SIG_SUPPRESSED, "duplicate_recent_alert")


# --- a brief not sent yet is measured again when its signal is re-scored ---------------------------
@pytest.mark.parametrize("brief_written", [False, True], ids=["d-waiting", "d-briefed-503"])
def test_a_winner_amended_back_under_the_margin_over_a_sent_brief_is_its_duplicate_again(
    settings, store, monkeypatch, brief_written
):
    """S0's brief (85) goes out. D (90), first recorded 20 hours later, is its duplicate. D's filing is
    amended (98): D beats S0's brief by ``realert_min_gain`` and passes. An hour later it is amended
    back (90), before any brief of D goes out: D is S0's duplicate again and only S0's brief goes out.
    So also when BRIEF wrote D's brief in between (Discord answered 503): the brief not sent yet is
    measured again at D's new score against the brief written before it, and withdrawn."""
    with respx.mock(assert_all_called=False) as router:
        desk = ClockedDesk(settings, store, monkeypatch, router)
        s0, _ = store.upsert_signal(insider_signal(accession=S0_FILED, published_at=desk.at(0)))
        desk.converge()
        desk.brief()
        d_stamp = desk.at(20)
        d, _ = store.upsert_signal(insider_signal(accession=D_FILED, amount=6_000_000, published_at=d_stamp))
        desk.converge()
        desk.at(21)
        store.upsert_signal(
            insider_signal(accession=D_FILED, amount=6_000_000, new_position=True, published_at=d_stamp)
        )
        desk.converge()
        assert (store.get_signal(d)["status"], store.get_signal(d)["score"]) == (SIG_PASSED, 98)
        if brief_written:
            desk.at(21.5)
            desk.brief(503)
            assert store.alert_for_signal(d)["status"] == "pending"
        desk.at(22)
        store.upsert_signal(insider_signal(accession=D_FILED, amount=6_000_000, published_at=d_stamp))
        desk.converge()
        row = store.get_signal(d)
        assert (row["status"], row["kill_reason"], row["score"]) == (
            SIG_SUPPRESSED,
            "duplicate_recent_alert",
            90,
        )
        desk.at(23)  # Discord is back
        desk.brief()
        desk.converge()
        desk.brief()
    assert desk.sent() == [S0_FILED]
    if brief_written:
        alert = store.alert_for_signal(d)
        assert (alert["status"], alert["status_reason"]) == (
            "withdrawn",
            "withdrawn before it was sent: re-scored 90, no longer 10 points above the earlier brief on ACME "
            f"(signal {s0}, score 85)",
        )
    else:
        assert store.alert_for_signal(d) is None


@pytest.mark.parametrize("brief_written", [False, True], ids=["d-waiting", "d-briefed-503"])
def test_a_winner_amended_back_under_the_margin_hands_back_the_brief_it_superseded(
    settings, store, monkeypatch, brief_written
):
    """S0's brief (85) goes out; D (90), first recorded 20 hours later, is its duplicate. S1 (a CFO's
    purchase, 80), outside S0's cool-down, passes; its brief is written, but Discord answers 503. D's
    filing is amended (98): D beats both briefs, supersedes S1's and passes. Before any brief of D goes
    out, the filing is amended back (90): S0's brief holds D back again, whether or not BRIEF wrote
    D's brief meanwhile, and S1, which D's brief alone held back, is scored again in that pass. S1's
    brief is written again and goes out."""
    with respx.mock(assert_all_called=False) as router:
        desk = ClockedDesk(settings, store, monkeypatch, router)
        store.upsert_signal(insider_signal(accession=S0_FILED, published_at=desk.at(0)))
        desk.converge()
        desk.brief()
        d_stamp = desk.at(20)
        d, _ = store.upsert_signal(insider_signal(accession=D_FILED, amount=6_000_000, published_at=d_stamp))
        desk.converge()
        s1, _ = store.upsert_signal(
            insider_signal(accession=S1_FILED, role_class="cfo", role="CFO", published_at=desk.at(25))
        )
        desk.converge()
        desk.brief(503)
        desk.at(26)
        store.upsert_signal(
            insider_signal(accession=D_FILED, amount=6_000_000, new_position=True, published_at=d_stamp)
        )
        desk.converge()
        assert store.get_signal(d)["status"] == SIG_PASSED
        assert store.alert_for_signal(s1)["status"] == "withdrawn"
        if brief_written:
            desk.at(26.2)
            desk.brief(503)
            assert store.alert_for_signal(d)["status"] == "pending"
        desk.at(26.5)
        store.upsert_signal(insider_signal(accession=D_FILED, amount=6_000_000, published_at=d_stamp))
        desk.converge()
        row = store.get_signal(d)
        assert (row["status"], row["kill_reason"]) == (SIG_SUPPRESSED, "duplicate_recent_alert")
        assert store.get_signal(s1)["status"] == SIG_PASSED
        desk.at(27)  # Discord is back
        desk.brief()
        desk.converge()
        desk.brief()
    assert desk.sent() == [S0_FILED, S1_FILED]
    alert = store.alert_for_signal(s1)
    assert (alert["status"], alert["score"]) == ("delivered", 80)
    assert (store.alert_for_signal(d) or {}).get("status") == ("withdrawn" if brief_written else None)


def test_a_brief_written_later_does_not_hold_back_one_written_before_it(settings, store, monkeypatch):
    """Discord answers 503 for more than a day. P1's brief (85) is written; P2 (85), recorded 25 hours
    later and so outside P1's cool-down, passes and its brief is written too. P1's filing is then
    amended to a CFO's (80): P1 is measured again against the briefs written before its own, not
    against P2's, whose signal arrived after P1's cool-down had run out. Both briefs go out."""
    p1_filed, p2_filed = S0_FILED, S1_FILED
    with respx.mock(assert_all_called=False) as router:
        desk = ClockedDesk(settings, store, monkeypatch, router)
        p1_stamp = desk.at(0)
        p1, _ = store.upsert_signal(insider_signal(accession=p1_filed, published_at=p1_stamp))
        desk.converge()
        desk.brief(503)
        p2, _ = store.upsert_signal(insider_signal(accession=p2_filed, published_at=desk.at(25)))
        desk.converge()
        desk.brief(503)
        assert [store.alert_for_signal(p)["status"] for p in (p1, p2)] == ["pending", "pending"]
        desk.at(26)
        store.upsert_signal(
            insider_signal(accession=p1_filed, role_class="cfo", role="CFO", published_at=p1_stamp)
        )
        desk.converge()
        assert (store.get_signal(p1)["status"], store.get_signal(p1)["score"]) == (SIG_BRIEFED, 80)
        desk.at(27)  # Discord is back
        desk.brief()
    assert desk.sent() == [p1_filed, p2_filed]


def test_a_waiting_signal_that_a_stronger_one_beats_hands_back_what_it_held_back_in_that_pass(
    settings, store, monkeypatch
):
    """BRIEF writes nothing for two days (it is not running). W (90) passes and waits; R (85), recorded
    20 hours later, is suppressed as its duplicate. N (98) arrives 47 hours after W: W loses the
    subject and will never be briefed, so R, which W alone held back, is scored again in that pass and
    held back by N, decided then. N's brief is written, Discord answers 503, and a correction brings N
    under the threshold: the brief is withdrawn and re-opens the duplicates decided within the
    cool-down before N was first recorded. R is one of them only because it was decided again in N's
    pass (its first decision, 27 hours before N, is outside that window). W is old news by then; R's
    brief goes out."""
    w_filed, r_filed, n_filed = D_FILED, S0_FILED, S1_FILED
    with respx.mock(assert_all_called=False) as router:
        desk = ClockedDesk(settings, store, monkeypatch, router)
        w, _ = store.upsert_signal(
            insider_signal(accession=w_filed, amount=6_000_000, published_at=desk.at(0))
        )
        desk.converge()
        assert store.get_signal(w)["status"] == SIG_PASSED
        r_stamp = desk.at(20)
        r, _ = store.upsert_signal(insider_signal(accession=r_filed, published_at=r_stamp))
        desk.converge()
        assert (store.get_signal(r)["status"], store.get_signal(r)["scored_at"]) == (SIG_SUPPRESSED, r_stamp)
        n_stamp = desk.at(47)
        n, _ = store.upsert_signal(
            insider_signal(accession=n_filed, amount=6_000_000, new_position=True, published_at=n_stamp)
        )
        desk.converge()
        assert store.get_signal(n)["status"] == SIG_PASSED
        for sid in (w, r):
            row = store.get_signal(sid)
            assert (row["status"], row["kill_reason"], row["scored_at"], row["rescore"]) == (
                SIG_SUPPRESSED,
                "duplicate_recent_alert",
                n_stamp,
                0,
            ), sid
        desk.at(47.5)
        desk.brief(503)
        desk.at(49)
        store.upsert_signal(director_instead(n_filed, published_at=n_stamp))
        desk.converge()
        assert store.alert_for_signal(n)["status"] == "withdrawn"
        assert store.get_signal(w)["status"] == SIG_SUPPRESSED
        assert store.get_signal(r)["status"] == SIG_PASSED
        desk.at(49.5)
        desk.brief()
    assert desk.sent() == [r_filed]
    assert store.alert_for_signal(w) is None


def test_an_earlier_brief_not_sent_yet_holds_back_a_rescored_one_once_the_cooldown_takes_it_in(
    settings, store, monkeypatch, tmp_path
):
    """Discord answers 503 for more than a day. Q's brief (85) is written at 0 h. P (90) is first
    recorded at 30 h, outside Q's 24-hour cool-down; it passes and its brief is written too. The
    rubric's cool-down is then raised to 48 hours and P is refreshed: Q's brief, not sent either, is
    inside P's cool-down now, and P does not beat it by 10, so P's brief is withdrawn before it is sent
    and P is suppressed as a duplicate. Only Q's brief goes out."""
    rubric = DEFAULT_RUBRIC_PATH.read_text(encoding="utf-8")
    assert rubric.count("alert_cooldown_hours: 24\n") == 1
    wider = tmp_path / "scoring.yaml"
    wider.write_text(rubric.replace("alert_cooldown_hours: 24\n", "alert_cooldown_hours: 48\n"))
    q_filed, p_filed = S0_FILED, S1_FILED
    with respx.mock(assert_all_called=False) as router:
        desk = ClockedDesk(settings, store, monkeypatch, router)
        q, _ = store.upsert_signal(insider_signal(accession=q_filed, published_at=desk.at(0)))
        desk.converge()
        desk.brief(503)
        p_stamp = desk.at(30)
        p, _ = store.upsert_signal(insider_signal(accession=p_filed, amount=6_000_000, published_at=p_stamp))
        desk.converge()
        assert store.get_signal(p)["status"] == SIG_PASSED
        desk.at(30.5)
        desk.brief(503)
        assert [store.alert_for_signal(i)["status"] for i in (q, p)] == ["pending", "pending"]
        settings.scoring_path = wider
        desk.at(31)
        store.upsert_signal(insider_signal(accession=p_filed, amount=6_000_000, published_at=p_stamp))
        desk.converge()
        signal = store.get_signal(p)
        assert (signal["status"], signal["kill_reason"]) == (SIG_SUPPRESSED, "duplicate_recent_alert")
        assert "no longer 10 points above the earlier brief" in store.alert_for_signal(p)["status_reason"]
        desk.at(32)
        desk.brief()
        desk.converge()
        desk.brief()
    assert desk.sent() == [q_filed]
