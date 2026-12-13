"""CONVERGENCE: score, then decide. Anything under the threshold dies; stale or backfilled records
are never alerted; one subject is not alerted twice inside the cool-down."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import respx

from factories import ARMED_SERVICES_MATCH, congress_signal, form4_filing, insider_signal, whale_signal
from helpers import no_sleep, run
from insiderdesk import store as store_module
from insiderdesk.bots import brief as brief_module
from insiderdesk.bots.base import Context
from insiderdesk.bots.brief import Brief
from insiderdesk.bots.convergence import Convergence
from insiderdesk.bots.form4 import Form4Watch
from insiderdesk.http import Http
from insiderdesk.models import KIND_CONGRESS_TRADE, KIND_INSIDER_BUY, Signal
from insiderdesk.paper import Ledger
from insiderdesk.store import SIG_BRIEFED, SIG_KILLED, SIG_NEW, SIG_PASSED, SIG_SUPPRESSED
from insiderdesk.timeutil import iso, utcnow
from sec_helpers import FakeSec, Listed, ownership_xml, submissions_doc, utc

NOW = datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc)  # an hour after the default insider filing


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
