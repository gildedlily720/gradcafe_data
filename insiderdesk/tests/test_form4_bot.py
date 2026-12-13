"""FORM 4 WATCH (``insiderdesk.bots.form4``): listing, reading, judging and storing Form 4 filings.

Every test runs offline. ``sec_helpers.FakeSec`` stands in for www.sec.gov, data.sec.gov and
efts.sec.gov through respx, and builds feed pages, submission text files, submissions-API documents
and EFTS pages from the synthetic ownership XML in ``fixtures/sec/form4`` and ``fixtures/sec/bot``.
The clock is pinned: unless a test says otherwise it is Thursday 2026-12-10, 17:30 Eastern, with
EDGAR open, and the filings were accepted that afternoon.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
import traceback
from collections.abc import Iterator
from datetime import datetime, timedelta

import httpx
import pytest
import respx

from factories import ARMED_SERVICES_MATCH, congress_signal, house_filing
from helpers import no_sleep, run
from insiderdesk.bots import get_bot_class
from insiderdesk.bots.base import Context
from insiderdesk.bots.brief import Brief
from insiderdesk.bots.convergence import Convergence
from insiderdesk.bots.form4 import (
    ATTEMPTS_KEY,
    CONTEXT_KEY,
    DISCOVERY_KEY,
    F4_UNREADABLE,
    MAX_ATTEMPTS,
    MAX_CONTEXT_PER_ISSUER,
    MAX_FILINGS_PER_RUN,
    MAX_NETWORK_ATTEMPTS,
    NETWORK_GIVE_UP_DAYS,
    WAITING_KEY,
    Form4Watch,
)
from insiderdesk.form4_rules import evaluate
from insiderdesk.http import ConfigurationError, HostBlocked, Http
from insiderdesk.models import (
    DIR_BUY,
    DIR_SELL,
    ERROR,
    KEPT,
    KILL_REASONS,
    KILLED,
    KIND_CONGRESS_TRADE,
    KIND_INSIDER_BUY,
    SRC_FORM4,
    UNPARSED,
)
from insiderdesk.sectors import sector_for_sic
from insiderdesk.sources.edgar import EdgarError
from insiderdesk.store import SIG_BRIEFED, SIG_KILLED, SIG_PASSED
from sec_helpers import FakeSec, Listed, index_url, listed, ownership_xml, submissions_doc, utc

THURSDAY = "2026-12-10T22:30:00Z"  # 17:30 Eastern, EDGAR open
FRIDAY = "2026-12-11T22:30:00Z"
SATURDAY = "2026-12-12T15:00:00Z"  # EDGAR closed
EXRB = ("0000999001", "Example Robotics Inc")


def acc(n: int) -> str:
    return f"0000999001-26-{n:06d}"


@pytest.fixture(autouse=True)
def sec() -> Iterator[FakeSec]:
    """Every test is offline: a request respx does not know fails the test instead of leaving."""
    with respx.mock(assert_all_called=False) as router:
        yield FakeSec(router)


class Clock:
    def __init__(self, at: str):
        self.now = utc(at)

    def __call__(self) -> datetime:
        return self.now

    def set(self, at: str) -> None:
        self.now = utc(at)


def make_bot(settings, store, at: str = THURSDAY) -> tuple[Form4Watch, Clock]:
    clock = Clock(at)
    http = Http(settings, store, sleep=no_sleep, retries=0)
    return Form4Watch(Context(settings=settings, store=store, http=http, now=clock)), clock


def exrb_doc(*filings: Listed) -> dict:
    return submissions_doc(EXRB[0], EXRB[1], filings, tickers=("EXRB",))


def issuer_doc(filing: Listed, *filings: Listed) -> dict:
    """The submissions document of ``filing``'s issuer, listing ``filing`` and ``filings``."""
    f = filing.facts
    return submissions_doc(
        f.issuer_cik, f.issuer_name, (filing, *filings), tickers=(f.symbol,) if f.symbol else ()
    )


def stored(store, accession: str) -> dict:
    row = store.find_filing(SRC_FORM4, accession)
    assert row is not None, accession
    return row


CEO = listed("ceo_single_purchase", acc(10), "2026-12-10T21:05:00Z")  # 10,000 sh at $25.50, kept
DIRECTOR = listed(
    "director_cobuy", acc(20), "2026-12-09T22:10:00Z"
)  # 2,000 sh at $25.40, under the threshold


def first_run_filings() -> list[Listed]:
    return [
        CEO,
        listed("grant_and_tax_withholding", acc(11), "2026-12-10T21:10:00Z"),
        listed("sale_10b5_1_box", acc(12), "2026-12-10T21:15:00Z"),
        listed("option_exercise_same_day_sale", acc(13), "2026-12-10T21:20:00Z"),
        listed("gift", acc(14), "2026-12-10T21:25:00Z"),
        listed("purchase_below_threshold", acc(15), "2026-12-10T21:30:00Z"),
    ]


def serve_first_run(sec: FakeSec) -> list[Listed]:
    filings = first_run_filings()
    sec.add(*filings)
    sec.issuers[EXRB[0]] = exrb_doc(*(f for f in filings if f.facts.issuer_cik == EXRB[0]))
    sec.issuers["0000999003"] = issuer_doc(filings[-1])
    return filings


# --- a first pass ---------------------------------------------------------------------------------------
def test_a_first_pass_judges_every_filing_and_emits_one_signal(settings, store, sec):
    serve_first_run(sec)
    bot, _ = make_bot(settings, store)
    stats = run(bot.run_once())

    assert (stats.scanned, stats.kept, stats.killed, stats.unparsed, stats.errors, stats.signals) == (
        6,
        1,
        5,
        0,
        0,
        1,
    )
    assert stats.kill_reasons == {
        "f4_below_threshold": 1,
        "f4_gift": 1,
        "f4_grant_award": 1,
        "f4_option_exercise": 1,
        "f4_sale": 1,
    }
    assert (
        stats.note
        == "6 new filings: 1 purchase kept, 5 killed (below threshold 1, exercises 1, gifts 1, grants 1, other 1)"
    )
    expected = {
        acc(10): (KEPT, None),
        acc(11): (KILLED, "f4_grant_award"),
        acc(12): (KILLED, "f4_sale"),
        acc(13): (KILLED, "f4_option_exercise"),
        acc(14): (KILLED, "f4_gift"),
        acc(15): (KILLED, "f4_below_threshold"),
    }
    for accession, (disposition, reason) in expected.items():
        row = stored(store, accession)
        assert (row["disposition"], row["kill_reason"], row["is_backfill"]) == (disposition, reason, 0)
    assert store.scalar("SELECT COUNT(*) FROM filings") == 6

    # Newest first; the two issuers with a genuine purchase had their recent filings looked up once.
    assert sec.fetched() == [acc(15), acc(14), acc(13), acc(12), acc(11), acc(10)]
    assert sec.issuers_asked() == ["0000999003", "0000999001"]
    assert sec.feed_starts() == [0, 100]

    # One request to every host, each identified with the configured contact.
    feed = sec.feed_route.calls[0].request
    assert feed.url.host == "www.sec.gov" and feed.url.path == "/cgi-bin/browse-edgar"
    assert dict(feed.url.params) == {
        "action": "getcurrent",
        "type": "4",
        "company": "",
        "dateb": "",
        "owner": "only",
        "start": "0",
        "count": "100",
        "output": "atom",
    }
    for route in (sec.feed_route, sec.file_route, sec.issuer_route):
        assert all(call.request.headers["User-Agent"] == settings.sec_user_agent for call in route.calls)
    assert not sec.search_route.called


def test_the_signal_carries_the_contract_fields(settings, store, sec):
    serve_first_run(sec)
    bot, _ = make_bot(settings, store)
    run(bot.run_once())

    (signal,) = store.signals(kind=KIND_INSIDER_BUY)
    filing = stored(store, acc(10))
    owner = CEO.facts.owners[0]
    assert {
        k: signal[k] for k in ("kind", "key", "bot", "subject", "subject_name", "actor", "actor_role")
    } == {
        "kind": KIND_INSIDER_BUY,
        "key": acc(10),
        "bot": "form4",
        "subject": "EXRB",
        "subject_name": "Example Robotics Inc",
        "actor": owner[1],
        "actor_role": "President and Chief Executive Officer",
    }
    # Copied from the fixture: 10,000 shares at $25.50 on 2026-12-09, 110,000 held afterwards.
    assert (signal["direction"], signal["amount_usd"], signal["quantity"], signal["entry_price"]) == (
        "buy",
        255_000.0,
        10_000.0,
        25.5,
    )
    assert signal["event_time"] == "2026-12-09"
    assert signal["published_at"] == "2026-12-10T21:05:00Z"  # 16:05 Eastern, the acceptance time
    assert signal["is_backfill"] == 0 and signal["status"] == "new"
    assert signal["filing_ids"] == [filing["id"]]
    assert signal["official_url"] == filing["url"] == index_url(owner[0], acc(10))
    details = signal["details"]
    assert (
        details["issuer_cik"] == "0000999001"
        and details["accession"] == acc(10)
        and details["form_type"] == "4"
    )
    assert details["owners"][0]["cik"] == owner[0] and details["role_class"] == "ceo"
    assert (details["shares_after"], details["holding_increase_pct"], details["new_position"]) == (
        110_000,
        10.0,
        False,
    )
    assert (details["business_days_to_file"], details["late"]) == (1, False)
    assert details["sic"] == "3569" and details["sector"] == sector_for_sic("3569")


def test_a_second_pass_over_the_same_feed_changes_nothing(settings, store, sec):
    serve_first_run(sec)
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    filings, signals, fetched = (
        store.scalar("SELECT COUNT(*) FROM filings"),
        len(store.signals()),
        len(sec.fetched()),
    )

    again = run(bot.run_once())
    assert (again.scanned, again.kept, again.killed, again.errors, again.signals) == (0, 0, 0, 0, 0)
    assert again.note == "no new filings"
    assert len(sec.fetched()) == fetched and len(sec.issuers_asked()) == 2
    assert sec.feed_starts() == [0, 100, 0]  # the first page is on file: no further page
    assert store.scalar("SELECT COUNT(*) FROM filings") == filings and len(store.signals()) == signals


def test_the_bot_is_registered_under_its_name():
    assert get_bot_class("form4") is Form4Watch
    assert F4_UNREADABLE in KILL_REASONS


# --- listing ------------------------------------------------------------------------------------------
def test_paging_stops_at_the_first_page_that_lists_only_filings_on_file(settings, store, sec, monkeypatch):
    monkeypatch.setattr("insiderdesk.bots.form4.FEED_PAGE_SIZE", 4)  # two filings of one owner a page
    older = [listed("gift", acc(1), "2026-12-10T19:00:00Z"), listed("gift", acc(2), "2026-12-10T18:00:00Z")]
    sec.add(*older)
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    assert sec.feed_starts() == [0, 4]

    newer = [listed("gift", acc(3), "2026-12-10T21:00:00Z"), listed("gift", acc(4), "2026-12-10T20:00:00Z")]
    oldest = listed("gift", acc(5), "2026-12-10T17:00:00Z")  # would be on page 3, never asked for
    sec.add(*newer, oldest)
    stats = run(bot.run_once())
    assert sec.feed_starts() == [0, 4, 0, 4]
    assert stats.scanned == 2 and sec.fetched()[-2:] == [acc(3), acc(4)]
    assert store.find_filing(SRC_FORM4, acc(5)) is None and acc(5) not in sec.fetched()


def test_a_filing_listed_across_a_page_break_is_read_once(settings, store, sec, monkeypatch):
    monkeypatch.setattr("insiderdesk.bots.form4.FEED_PAGE_SIZE", 3)
    joint = listed("joint_filers_entities", acc(6), "2026-12-10T21:00:00Z")  # three owners and the issuer
    sec.add(joint, listed("gift", acc(7), "2026-12-10T21:30:00Z"))
    sec.issuers[joint.facts.issuer_cik] = issuer_doc(joint)
    bot, _ = make_bot(settings, store)
    stats = run(bot.run_once())
    assert sec.feed_starts() == [0, 3, 6]  # 2 + 4 entries over pages of 3, then an empty page
    assert sec.fetched() == [acc(7), acc(6)] and stats.scanned == 2 and stats.kept == 1
    assert stored(store, acc(6))["actor"] == "; ".join(name for _, name in joint.facts.owners)


def test_at_most_400_filings_are_read_in_a_pass_and_the_rest_wait(settings, store, sec):
    assert MAX_FILINGS_PER_RUN == 400
    first, gift = utc("2026-12-10T21:00:00Z"), ownership_xml("gift")
    filings = [
        Listed(acc(1000 + i), gift, first - timedelta(seconds=30 * i)) for i in range(450)
    ]  # newest first
    sec.add(*filings)
    bot, _ = make_bot(settings, store)

    stats = run(bot.run_once())
    assert sec.feed_starts() == [0, 100, 200, 300, 400, 500, 600, 700, 800, 900]
    assert (stats.scanned, stats.killed) == (400, 400)
    assert (
        stats.note
        == "400 new filings: 0 purchases kept, 400 killed (gifts 400), 50 more waiting for the next run"
    )
    assert sec.fetched() == [f.accession for f in filings[:400]]  # the newest
    assert [w["accession"] for w in store.kv_get(WAITING_KEY)] == [f.accession for f in filings[400:]]

    later = run(bot.run_once())  # the feed's first page is on file; the 50 come from the waiting list
    assert sec.feed_starts()[10:] == [0]
    assert (later.scanned, later.note) == (50, "50 new filings: 0 purchases kept, 50 killed (gifts 50)")
    assert sec.fetched()[400:] == [f.accession for f in filings[400:]]
    assert store.kv_get(WAITING_KEY) == [] and store.scalar("SELECT COUNT(*) FROM filings") == 450


def test_an_amendment_newer_than_its_original_waits_for_it_when_the_pass_is_full(
    settings, store, sec, monkeypatch
):
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_FILINGS_PER_RUN", 1)  # one a pass: as with 401 new
    amendment = listed("amendment_repeats_purchase", acc(30), "2026-12-10T22:00:00Z")
    sec.add(CEO, amendment)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, amendment)
    bot, _ = make_bot(settings, store)

    run(bot.run_once())
    assert sec.fetched() == [acc(10)]  # the original first, although the amendment is newer
    assert [w["accession"] for w in store.kv_get(WAITING_KEY)] == [acc(30)]  # and not read as context
    run(bot.run_once())
    row = stored(store, acc(30))
    assert (row["disposition"], row["kill_reason"]) == (KILLED, "f4_amendment_duplicate")
    assert [s["key"] for s in store.signals()] == [acc(10)]


def test_filings_that_keep_failing_with_server_errors_do_not_hold_back_the_others(settings, store, sec):
    broken = [listed("gift", acc(n), f"2026-12-10T21:{50 - n}:00Z") for n in (1, 2, 3)]
    sec.add(*broken, CEO)  # the purchase is the oldest of the four
    sec.issuers[EXRB[0]] = exrb_doc(CEO, *broken)
    for filing in broken:
        sec.file_answers[filing.accession] = httpx.Response(503, text="busy")
    bot, _ = make_bot(settings, store)

    run(bot.run_once())
    assert sec.fetched() == [acc(1), acc(2), acc(3)]  # three server errors in a row end the reading
    stats = run(bot.run_once())
    assert sec.fetched()[3:] == [acc(10), acc(1), acc(2), acc(3)]  # what waits comes before the retries
    assert stored(store, acc(10))["disposition"] == KEPT and stats.kept == 1


def test_placeholders_that_keep_failing_take_turns_with_the_others(settings, store, sec):
    hiccup = listed("gift", acc(4), "2026-12-10T20:00:00Z")
    sec.add(hiccup)
    sec.file_answers[acc(4)] = httpx.Response(503, text="busy")
    bot, _ = make_bot(settings, store)
    run(bot.run_once())  # one server error: a placeholder
    del sec.file_answers[acc(4)]
    broken = [listed("gift", acc(n), f"2026-12-10T21:{50 - n}:00Z") for n in (1, 2, 3)]  # all newer
    sec.add(*broken)
    for filing in broken:
        sec.file_answers[filing.accession] = httpx.Response(503, text="busy")

    run(bot.run_once())  # the three new filings fail and end the reading
    run(bot.run_once())  # the four placeholders failed once each: the newest go first and fail again
    assert sec.fetched() == [acc(4), *[acc(1), acc(2), acc(3)] * 2]
    assert stored(store, acc(4))["disposition"] == ERROR
    run(bot.run_once())  # now the one that failed least often goes first
    assert sec.fetched()[7:] == [acc(4), acc(1), acc(2), acc(3)]
    assert stored(store, acc(4))["disposition"] == KILLED


def test_the_search_lists_the_filings_when_the_feed_is_garbage(settings, store, sec):
    sec.feed_answers[0] = httpx.Response(200, text="<html><body>Service Unavailable</body></html>")
    gift = listed("gift", acc(14), "2026-12-10T21:25:00Z")
    sec.add(CEO, gift, feed=False)
    sec.search = [gift, CEO]
    sec.issuers[EXRB[0]] = exrb_doc(CEO, gift)
    bot, clock = make_bot(settings, store)

    stats = run(bot.run_once())
    assert (stats.scanned, stats.kept, stats.signals) == (2, 1, 1)
    (search,) = sec.search_route.calls
    params = search.request.url.params
    assert (params["forms"], params["startdt"], params["enddt"]) == ("4", "2026-12-09", "2026-12-10")
    assert search.request.headers["User-Agent"] == settings.sec_user_agent
    assert stats.note.startswith(
        "2 new filings: 1 purchase kept, 1 killed (gifts 1); the latest-filings feed could not be read (EdgarError: "
    )
    assert stats.note.endswith("): listed through EDGAR full-text search instead")
    assert store.kv_get(DISCOVERY_KEY) == {"path": "efts", "at": THURSDAY}
    assert bot.describe()["discovery"] == "efts" and bot.describe()["last_feed_at"] == THURSDAY
    # EFTS carries no acceptance time: the submission header's is used (16:05 Eastern).
    (signal,) = store.signals()
    assert signal["published_at"] == "2026-12-10T21:05:00Z" and signal["is_backfill"] == 0
    assert signal["official_url"] == index_url(EXRB[0], acc(10))  # built on the issuer, EFTS's last CIK


def test_an_empty_feed_is_searched_only_while_edgar_is_open(settings, store, sec):
    sec.add(CEO, feed=False)
    sec.search = [CEO]
    sec.issuers[EXRB[0]] = exrb_doc(CEO)
    bot, clock = make_bot(settings, store, SATURDAY)
    stats = run(bot.run_once())
    assert stats.note == "no new filings" and not sec.search_route.called
    assert store.kv_get(DISCOVERY_KEY) == {"path": "atom", "at": SATURDAY}

    clock.set(THURSDAY)
    stats = run(bot.run_once())
    assert sec.search_route.called and stats.kept == 1
    assert (
        "the latest-filings feed listed nothing while EDGAR is open: listed through EDGAR full-text search instead"
        in stats.note
    )


def test_the_pass_fails_when_neither_the_feed_nor_the_search_answers(settings, store, sec):
    sec.feed_answers[0] = httpx.Response(200, text="not a feed")
    sec.search_answers[0] = httpx.Response(200, json={"errorType": "x", "errorMessage": "search is down"})
    bot, _ = make_bot(settings, store)
    with pytest.raises(EdgarError, match="EDGAR full-text search failed too"):
        run(bot.run_once())
    assert store.kv_get(DISCOVERY_KEY) is None and store.scalar("SELECT COUNT(*) FROM filings") == 0


# --- refusals and configuration pass through ------------------------------------------------------------
def test_a_refusal_of_the_feed_propagates_untouched(settings, store, sec):
    sec.feed_answers[0] = httpx.Response(403, text="Undeclared Automated Tool")
    bot, _ = make_bot(settings, store)
    with pytest.raises(HostBlocked) as caught:
        run(bot.run_once())
    assert caught.value.status == 403 and not sec.search_route.called


def test_a_refusal_in_the_middle_of_a_pass_propagates_and_keeps_the_rest_waiting(settings, store, sec):
    sec.add(*(listed("gift", acc(n), f"2026-12-10T21:{50 - n}:00Z") for n in (1, 2, 3)))
    sec.file_answers[acc(2)] = httpx.Response(403, text="slow down")
    bot, _ = make_bot(settings, store)
    with pytest.raises(HostBlocked):
        run(bot.run_once())
    assert sec.fetched() == [acc(1), acc(2)]
    assert stored(store, acc(1))["disposition"] == KILLED and store.find_filing(SRC_FORM4, acc(2)) is None
    assert [w["accession"] for w in store.kv_get(WAITING_KEY)] == [acc(2), acc(3)]
    assert store.kv_get(ATTEMPTS_KEY) is None  # a refusal is not the filing's failure


def fail_once(store, monkeypatch, method: str) -> None:
    """Make one store method raise "database is locked" once, as after the busy timeout."""
    real = getattr(store, method)
    failures = [sqlite3.OperationalError("database is locked")]

    def flaky(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real(*args, **kwargs)

    monkeypatch.setattr(store, method, flaky)


@pytest.mark.parametrize("method", ["upsert_signal", "mark_rescore"])
def test_a_failed_signal_write_leaves_nothing_and_the_next_pass_stores_filing_and_signal(
    settings, store, sec, monkeypatch, method
):
    """The filing, its signal and the re-score flags are written in one transaction: when a write
    fails the pass fails with nothing of the filing on file, so the next pass reads it again,
    instead of finding a kept filing on file and never writing its signal."""
    sec.add(CEO)
    sec.issuers[EXRB[0]] = exrb_doc(CEO)
    bot, _ = make_bot(settings, store)
    fail_once(store, monkeypatch, method)
    with pytest.raises(sqlite3.OperationalError):
        run(bot.run_once())
    left = (store.find_filing(SRC_FORM4, CEO.accession), store.signals(), store.kv_get(WAITING_KEY))

    again = run(bot.run_once())
    assert (again.scanned, again.kept, again.signals) == (1, 1, 1)
    (signal,) = store.signals()
    assert signal["key"] == CEO.accession and signal["filing_ids"] == [stored(store, CEO.accession)["id"]]
    funnel = store.funnel()
    assert (funnel["scanned"], funnel[KEPT]) == (1, 1)  # counted once
    assert left[:2] == (None, [])
    assert [entry["accession"] for entry in left[2]] == [CEO.accession]


def test_a_missing_contact_raises_configuration_error_before_any_request(settings, store, sec):
    settings.sec_user_agent = ""
    bot, _ = make_bot(settings, store)
    with pytest.raises(ConfigurationError):
        run(bot.run_once())
    assert not sec.feed_route.called and not sec.search_route.called


# --- failures of one filing -----------------------------------------------------------------------------
def test_a_broken_submission_is_retried_and_stored_as_unreadable_after_five_attempts(settings, store, sec):
    assert MAX_ATTEMPTS == 5
    broken = listed("gift", acc(40), "2026-12-10T21:05:00Z")
    sec.add(broken)
    sec.file_answers[acc(40)] = httpx.Response(200, text="<html><body>Temporarily unavailable</body></html>")
    bot, clock = make_bot(settings, store)

    for attempt in range(1, MAX_ATTEMPTS):
        if attempt == 3:  # from now on the feed no longer lists it: it is asked for from the placeholder
            sec.feed.clear()
            clock.set(SATURDAY)
        stats = run(bot.run_once())
        row = stored(store, acc(40))
        assert (stats.errors, stats.scanned, row["disposition"]) == (1, 0, ERROR)
        assert stats.note == "no new filings, 1 could not be read (asked for again next run)"
        assert store.kv_get(ATTEMPTS_KEY) == {acc(40): attempt}
        assert row["payload"]["error"].startswith("EdgarError: not a complete submission text file")
        assert row["actor"] == "; ".join(name for _, name, _ in broken.filers)
        assert row["url"] == index_url(broken.facts.owners[0][0], acc(40)) and row["form_type"] == "4"

    stats = run(bot.run_once())  # the fifth failure
    row = stored(store, acc(40))
    assert (row["disposition"], row["kill_reason"], row["is_backfill"]) == (UNPARSED, F4_UNREADABLE, 0)
    assert (stats.errors, stats.scanned, stats.unparsed) == (0, 1, 1)
    assert stats.note == "1 new filing: 0 purchases kept, 1 unreadable"
    assert store.kv_get(ATTEMPTS_KEY) == {} and len(sec.fetched()) == MAX_ATTEMPTS

    run(bot.run_once())
    assert len(sec.fetched()) == MAX_ATTEMPTS  # never asked for again
    assert not sec.search_route.called  # EDGAR was closed whenever the feed was empty


def test_a_filing_whose_own_write_fails_waits_as_a_placeholder_and_the_pass_goes_on(
    settings, store, sec, monkeypatch
):
    """Not the database but the filing breaks the write (here the overlap flags): the filing is
    stored as a placeholder with the failure counted against its attempts, the pass reads on, and
    after the fifth failure the filing is stored as unreadable."""

    def overlap(store, filing):
        raise ValueError("date value out of range")

    monkeypatch.setattr("insiderdesk.bots.form4.mark_overlap_rescore", overlap)
    gift = listed("gift", acc(5), "2026-12-10T20:00:00Z")  # older than the purchase: read after it
    sec.add(CEO, gift)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, gift)
    bot, _ = make_bot(settings, store)

    for attempt in range(1, MAX_ATTEMPTS):
        stats = run(bot.run_once())
        row = stored(store, CEO.accession)
        assert (row["disposition"], stats.errors, store.signals()) == (ERROR, 1, [])
        assert row["payload"]["error"].startswith("ValueError: date value out of range")
        assert store.kv_get(ATTEMPTS_KEY) == {CEO.accession: attempt}
    assert stored(store, gift.accession)["disposition"] == KILLED

    run(bot.run_once())
    row = stored(store, CEO.accession)
    assert (row["disposition"], row["kill_reason"]) == (UNPARSED, F4_UNREADABLE)
    assert store.kv_get(ATTEMPTS_KEY) == {}


def test_a_mistyped_year_in_one_form4_does_not_stop_the_filings_listed_with_it(settings, store, sec):
    """A purchase dated 0001-01-05: the windows around it overflowed while the filing was written,
    so every pass failed and the older filing listed with it was never read. A 4/A that names
    9999-12-31 as its original's date is judged too, not failed for the date."""
    xml = ownership_xml("ceo_single_purchase").replace(
        "<value>2026-12-09</value>", "<value>0001-01-05</value>"
    )
    typo = Listed(acc(77), xml, utc("2026-12-10T21:05:00Z"), "4", "3569")
    older = listed("ceo_single_purchase", acc(76), "2026-12-10T20:05:00Z")
    original_date = "<dateOfOriginalSubmission>{}</dateOfOriginalSubmission>"
    amendment = ownership_xml("amendment_repeats_purchase").replace(
        original_date.format("2026-12-10"), original_date.format("9999-12-31")
    )
    amended = Listed(acc(78), amendment, utc("2026-12-10T22:05:00Z"), "4/A", "3569")
    sec.add(typo, older, amended)
    sec.issuers[EXRB[0]] = exrb_doc(typo, older, amended)
    bot, _ = make_bot(settings, store)

    stats = run(bot.run_once())
    assert [stored(store, acc(n))["disposition"] for n in (77, 76)] == [KEPT, KEPT]
    row = stored(store, acc(78))
    assert (row["disposition"], row["kill_reason"], stats.errors) == (KILLED, "f4_amendment_duplicate", 0)


def test_a_purchase_with_a_mistyped_year_is_briefed_with_a_caution_and_not_as_late(
    settings, store, sec, capsys
):
    """R3F review, end to end: a 300-share row dated 0001-01-05 filed with a 40,000-share purchase of
    2026-12-09 made the filing 508,275 business days late (-10, killed at 78; 93 without the row).
    The mistyped date is not counted from: the real purchase decides the lag, and the brief names
    the date that cannot be right."""
    base = ownership_xml("ceo_single_purchase")
    start = base.index("<nonDerivativeTransaction>")
    end = base.index("</nonDerivativeTransaction>") + len("</nonDerivativeTransaction>")

    def purchase(day: str, shares: int, after: int) -> str:
        text = base[start:end].replace("<value>2026-12-09</value>", f"<value>{day}</value>")
        return text.replace("<value>10000</value>", f"<value>{shares}</value>").replace(
            "<value>110000</value>", f"<value>{after}</value>"
        )

    rows = purchase("0001-01-05", 300, 10_300) + purchase("2026-12-09", 40_000, 50_300)
    typo = Listed(acc(77), base[:start] + rows + base[end:], utc("2026-12-10T21:05:00Z"), "4", "3569")
    sec.add(typo)
    sec.issuers[EXRB[0]] = exrb_doc(typo)
    bot, _ = make_bot(settings, store)
    assert run(bot.run_once()).errors == 0
    run(Convergence(bot.ctx).run_once())
    run(Brief(bot.ctx).run_once())

    (signal,) = store.signals()
    details = store.get_signal(signal["id"])["details"]
    assert (details["business_days_to_file"], details["counted_from"], details["late"]) == (
        1,
        "2026-12-09",
        None,
    )
    assert details["date_problems"] == ["0001-01-05"]
    scored = store.get_signal(signal["id"])
    codes = {c["code"] for c in scored["score_detail"]["components"]}
    assert scored["status"] == SIG_BRIEFED and not codes & {"late", "timely"}
    (alert,) = store.recent_alerts()
    assert "; date as filed cannot be right: 0001-01-05" in alert["brief"]
    assert "date as filed cannot be right: 0001-01-05" in capsys.readouterr().out


def test_a_404_for_one_filing_does_not_stop_the_others_and_a_later_success_replaces_it(settings, store, sec):
    sec.add(
        listed("gift", acc(1), "2026-12-10T21:49:00Z"),
        listed("gift", acc(2), "2026-12-10T21:48:00Z"),
        listed("grant_and_tax_withholding", acc(3), "2026-12-10T21:47:00Z"),
    )
    sec.file_answers[acc(2)] = httpx.Response(404, text="<html>Not Found</html>")
    bot, _ = make_bot(settings, store)

    stats = run(bot.run_once())
    assert sec.fetched() == [acc(1), acc(2), acc(3)]
    assert (stats.scanned, stats.errors) == (2, 1)
    assert (
        stored(store, acc(2))["disposition"] == ERROR
        and "HTTP 404" in stored(store, acc(2))["payload"]["error"]
    )
    assert store.kv_get(ATTEMPTS_KEY) == {acc(2): 1}

    del sec.file_answers[acc(2)]
    stats = run(bot.run_once())
    assert stored(store, acc(2))["disposition"] == KILLED and (stats.scanned, stats.errors) == (1, 0)
    assert store.kv_get(ATTEMPTS_KEY) == {}


def test_network_failures_do_not_count_as_attempts_and_three_in_a_row_end_the_pass(settings, store, sec):
    filings = [listed("gift", acc(n), f"2026-12-10T21:{50 - n}:00Z") for n in range(1, 6)]
    sec.add(*filings)
    for f in filings:
        sec.file_answers[f.accession] = httpx.Response(503, text="busy")
    bot, _ = make_bot(settings, store)

    stats = run(bot.run_once())
    assert sec.fetched() == [acc(1), acc(2), acc(3)] and stats.errors == 3
    assert [stored(store, acc(n))["disposition"] for n in (1, 2, 3)] == [ERROR] * 3
    assert store.kv_get(ATTEMPTS_KEY) is None
    assert [w["accession"] for w in store.kv_get(WAITING_KEY)] == [acc(4), acc(5)]
    assert stats.note == (
        "no new filings, 3 could not be read (asked for again next run), 2 more waiting for the next run; "
        "reading stopped after 3 network failures or server errors in a row; the rest wait for the next run"
    )

    sec.file_answers.clear()
    stats = run(bot.run_once())
    assert sec.feed_starts() == [0, 100, 0]  # placeholders and waiting filings end the paging
    assert sec.fetched()[3:] == [acc(4), acc(5), acc(1), acc(2), acc(3)]  # waiting first, then retries
    assert (stats.scanned, stats.errors) == (5, 0) and store.kv_get(WAITING_KEY) == []


def test_a_redirect_is_refused_and_is_the_hosts_failure_not_the_filings(settings, store, sec):
    gift = listed("gift", acc(44), "2026-12-10T21:25:00Z")
    sec.add(gift)
    elsewhere = "https://collector.example.org/x.txt"
    sec.file_answers[acc(44)] = httpx.Response(302, headers={"Location": elsewhere})
    trap = sec.router.get(elsewhere).mock(return_value=httpx.Response(200, text="not a filing"))
    bot, _ = make_bot(settings, store)
    stats = run(bot.run_once())
    row = stored(store, acc(44))
    assert row["disposition"] == ERROR and "redirect" in row["payload"]["error"]
    assert stats.errors == 1 and store.kv_get(ATTEMPTS_KEY) is None  # not one of the filing's attempts
    assert not trap.called  # the contact never went to the other address


def test_a_failing_filing_older_than_the_age_limit_is_a_history_placeholder(settings, store, sec):
    old = listed("gift", acc(41), "2026-12-01T21:00:00Z")  # nine days before the pass
    sec.add(old)
    sec.file_answers[acc(41)] = httpx.Response(404, text="<html>Not Found</html>")
    bot, _ = make_bot(settings, store)
    stats = run(bot.run_once())
    row = stored(store, acc(41))
    assert (row["disposition"], row["is_backfill"]) == (ERROR, 1)
    assert stats.errors == 0 and store.funnel()["errors"] == 0  # history stays out of the funnel
    assert stats.note == "no new filings, 1 could not be read (asked for again next run)"


def test_a_placeholder_that_ages_past_the_limit_while_failing_becomes_history(settings, store, sec):
    gift = listed("gift", acc(45), "2026-12-10T21:25:00Z")
    sec.add(gift)
    sec.file_answers[acc(45)] = httpx.Response(404, text="<html>Not Found</html>")
    bot, clock = make_bot(settings, store)
    assert run(bot.run_once()).errors == 1
    assert stored(store, acc(45))["is_backfill"] == 0 and store.funnel()["errors"] == 1

    clock.set("2026-12-13T15:00:00Z")  # 65.5 hours after acceptance: past the 48-hour limit
    stats = run(bot.run_once())
    row = stored(store, acc(45))
    assert (row["disposition"], row["is_backfill"]) == (ERROR, 1)
    assert stats.errors == 0 and store.funnel()["errors"] == 0
    assert store.kv_get(ATTEMPTS_KEY) == {acc(45): 2}


def test_a_filing_that_fails_with_server_errors_for_a_week_is_stored_as_unreadable(settings, store, sec):
    assert (MAX_NETWORK_ATTEMPTS, NETWORK_GIVE_UP_DAYS) == (10, 7)
    old = listed("gift", acc(42), "2026-12-01T21:00:00Z")  # nine days old
    recent = listed("gift", acc(43), "2026-12-10T21:00:00Z")
    sec.add(old, recent)
    for filing in (old, recent):
        sec.file_answers[filing.accession] = httpx.Response(503, text="busy")
    bot, _ = make_bot(settings, store)
    for _ in range(MAX_NETWORK_ATTEMPTS - 1):
        run(bot.run_once())
    assert stored(store, acc(42))["disposition"] == ERROR

    run(bot.run_once())
    row = stored(store, acc(42))
    assert (row["disposition"], row["kill_reason"], row["is_backfill"]) == (UNPARSED, F4_UNREADABLE, 1)
    assert row["payload"]["attempts"] == MAX_NETWORK_ATTEMPTS
    assert stored(store, acc(43))["disposition"] == ERROR  # younger than a week: still asked for
    assert store.kv_get(ATTEMPTS_KEY) is None  # neither failure was the filing's own
    fetched = len(sec.fetched())
    run(bot.run_once())
    assert sec.fetched()[fetched:] == [acc(43)]


def test_judging_a_filing_does_not_hold_up_the_event_loop(settings, store, sec, monkeypatch):
    sec.add(listed("gift", acc(46), "2026-12-10T21:25:00Z"))
    ticks: list[float] = []
    while_judged: list[int] = []

    def slow_evaluate(*args, **kwargs):
        before = len(ticks)
        time.sleep(0.3)  # a filing whose footnotes take long to read
        while_judged.append(len(ticks) - before)
        return evaluate(*args, **kwargs)

    monkeypatch.setattr("insiderdesk.bots.form4.evaluate", slow_evaluate)
    bot, _ = make_bot(settings, store)

    async def a_pass_beside_another_task():
        task = asyncio.create_task(bot.run_once())
        while not task.done():
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)
        return task.result()

    stats = run(a_pass_beside_another_task())
    assert stats.killed == 1
    assert while_judged and while_judged[0] >= 5  # the other task kept running meanwhile


# --- history ------------------------------------------------------------------------------------------
def test_a_filing_accepted_before_the_age_limit_is_history_and_never_alerted(settings, store, sec, capsys):
    sec.add(CEO)
    sec.issuers[EXRB[0]] = exrb_doc(CEO)
    bot, _ = make_bot(settings, store, "2026-12-14T15:00:00Z")  # Monday: 90 hours after acceptance
    stats = run(bot.run_once())
    assert (stats.scanned, stats.kept, stats.signals) == (0, 0, 1)
    assert stats.note == "no new filings, 1 older filing stored as history"
    assert stored(store, acc(10))["is_backfill"] == 1
    (signal,) = store.signals()
    assert signal["is_backfill"] == 1

    run(Convergence(bot.ctx).run_once())
    scored = store.get_signal(signal["id"])
    assert (scored["status"], scored["kill_reason"]) == (SIG_KILLED, "stale_at_first_sight")
    run(Brief(bot.ctx).run_once())
    assert store.recent_alerts() == [] and capsys.readouterr().out == ""


# --- amendments ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("same_pass", [True, False])
def test_an_amendment_repeating_a_purchase_creates_no_second_signal(settings, store, sec, same_pass):
    amendment = listed("amendment_repeats_purchase", acc(30), "2026-12-10T22:00:00Z")
    assert amendment.form == "4/A"
    sec.issuers[EXRB[0]] = exrb_doc(CEO, amendment)
    bot, _ = make_bot(settings, store)
    if same_pass:
        sec.add(CEO, amendment)  # the amendment is newer, so listed first; the original is read first
        run(bot.run_once())
        assert sec.fetched() == [acc(10), acc(30)]
    else:
        sec.add(CEO)
        run(bot.run_once())
        sec.add(amendment)
        run(bot.run_once())
    row = stored(store, acc(30))
    assert (row["disposition"], row["kill_reason"], row["form_type"]) == (
        KILLED,
        "f4_amendment_duplicate",
        "4/A",
    )
    assert [s["key"] for s in store.signals()] == [acc(10)]


def test_an_original_read_after_its_amendment_repeats_it_and_creates_no_second_signal(settings, store, sec):
    amendment = listed("amendment_repeats_purchase", acc(30), "2026-12-10T22:00:00Z")
    sec.add(CEO, amendment)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, amendment)
    sec.file_answers[acc(10)] = httpx.Response(503, text="busy")  # the original fails once
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    assert stored(store, acc(10))["disposition"] == ERROR
    first = stored(store, acc(30))
    assert (first["disposition"], first["is_backfill"]) == (KEPT, 0)  # its original is not on file yet

    del sec.file_answers[acc(10)]
    run(bot.run_once())
    row = stored(store, acc(10))
    assert (row["disposition"], row["kill_reason"]) == (KILLED, "f4_amendment_duplicate")
    assert [s["key"] for s in store.signals()] == [acc(30)]


def test_an_amendment_filed_by_one_of_several_joint_filers_repeats_their_purchase(settings, store, sec):
    joint = listed("joint_filers_entities", acc(6), "2026-12-10T21:00:00Z")  # led by the first of three
    xml = re.sub(r"\s*<reportingOwner>.*?</reportingOwner>", "", joint.xml, count=2, flags=re.S)
    xml = xml.replace("<documentType>4</documentType>", "<documentType>4/A</documentType>").replace(
        "</periodOfReport>",
        "</periodOfReport>\n  <dateOfOriginalSubmission>2026-12-10</dateOfOriginalSubmission>",
    )
    amendment = Listed(acc(31), xml, utc("2026-12-10T22:00:00Z"), "4/A")
    assert amendment.facts.owners == joint.facts.owners[2:]  # the third filer alone
    sec.add(joint, amendment)
    sec.issuers[joint.facts.issuer_cik] = issuer_doc(joint, amendment)
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    row = stored(store, acc(31))
    assert (row["disposition"], row["kill_reason"]) == (KILLED, "f4_amendment_duplicate")
    assert [s["key"] for s in store.signals()] == [acc(6)]


def test_an_amendment_of_an_original_filed_before_the_age_limit_is_history(settings, store, sec):
    xml = (
        ownership_xml("amendment_repeats_purchase")
        .replace("2026-12-09", "2026-11-18")  # the purchase and the period
        .replace("<dateOfOriginalSubmission>2026-12-10<", "<dateOfOriginalSubmission>2026-11-19<")
    )
    late = Listed(acc(32), xml, utc("2026-12-10T22:00:00Z"), "4/A")  # accepted today, original not on file
    sec.add(late)
    sec.issuers[EXRB[0]] = exrb_doc(late)
    bot, _ = make_bot(settings, store)
    stats = run(bot.run_once())
    row = stored(store, acc(32))
    assert (row["disposition"], row["is_backfill"]) == (KEPT, 1)
    (signal,) = store.signals()
    assert signal["is_backfill"] == 1 and signal["details"]["amends"] is None
    assert (stats.scanned, stats.note) == (0, "no new filings, 1 older filing stored as history")


def test_an_amendment_names_its_original_when_the_original_is_on_file(settings, store, sec):
    settings.form4_min_usd = 100_000.0  # the purchase the amendment adds: 4,000 sh at $25.80 = $103,200
    sec.add(CEO)
    sec.issuers[EXRB[0]] = exrb_doc(CEO)
    bot, _ = make_bot(settings, store)
    run(bot.run_once())

    adds = listed("amendment_adds_purchase", acc(33), "2026-12-10T22:10:00Z")
    sec.add(adds)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, adds)
    run(bot.run_once())
    signal = next(s for s in store.signals() if s["key"] == acc(33))
    assert signal["details"]["amends"] == acc(10)  # filed 2026-12-10 by the same owner
    assert (signal["quantity"], signal["amount_usd"]) == (4_000.0, 103_200.0)  # the repeated row is not


# --- issuers without a trading symbol -------------------------------------------------------------------
@pytest.mark.parametrize(
    ("tickers", "reason", "subject"),
    [
        (("EXHC",), "f4_below_threshold", "EXHC"),  # EDGAR lists one: judged as usual
        ((), "f4_not_open_market", None),  # EDGAR lists none: no market to buy it on
        (None, "f4_not_open_market", None),  # EDGAR has no such filer (404)
    ],
)
def test_a_purchase_in_an_issuer_without_a_symbol_is_judged_with_the_tickers_edgar_lists(
    settings, store, sec, tickers, reason, subject
):
    no_symbol = listed("ticker_none", acc(34), "2026-12-10T21:40:00Z")  # 10,000 sh at $12.00
    f = no_symbol.facts
    assert f.symbol is None
    sec.add(no_symbol)
    if tickers is not None:
        sec.issuers[f.issuer_cik] = submissions_doc(
            f.issuer_cik, f.issuer_name, (no_symbol,), tickers=tickers
        )
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    row = stored(store, acc(34))
    assert (row["disposition"], row["kill_reason"], row["subject"]) == (KILLED, reason, subject)
    assert sec.issuers_asked()[0] == f.issuer_cik


def test_a_failed_ticker_lookup_leaves_the_filing_to_be_read_again(settings, store, sec):
    no_symbol = listed("ticker_none", acc(34), "2026-12-10T21:40:00Z")
    f = no_symbol.facts
    sec.add(no_symbol)
    sec.issuers[f.issuer_cik] = submissions_doc(f.issuer_cik, f.issuer_name, (no_symbol,), tickers=("EXHC",))
    sec.issuer_answers[f.issuer_cik] = httpx.Response(503, text="busy")
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    assert stored(store, acc(34))["disposition"] == ERROR and store.kv_get(ATTEMPTS_KEY) is None

    del sec.issuer_answers[f.issuer_cik]
    run(bot.run_once())
    assert stored(store, acc(34))["kill_reason"] == "f4_below_threshold"


# --- cluster context ----------------------------------------------------------------------------------
def test_a_purchase_loads_the_issuers_recent_filings_and_convergence_sees_the_cluster(settings, store, sec):
    grant = listed("grant_and_tax_withholding", acc(21), "2026-12-09T15:00:00Z")
    too_old = listed("gift", acc(22), "2026-11-01T15:00:00Z")  # filed before the window
    sec.add(CEO)
    sec.add(DIRECTOR, grant, too_old, feed=False)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, DIRECTOR, grant, too_old)
    bot, _ = make_bot(settings, store)

    stats = run(bot.run_once())
    assert sec.issuers_asked() == [EXRB[0]]
    assert sec.fetched() == [acc(10), acc(20), acc(21)]  # the feed's filing, then the issuer's newest first
    # accepted within the alert age, the two filings of the issuer's list are news, not context
    assert stats.note == "3 new filings: 1 purchase kept, 2 killed (below threshold 1, grants 1)"
    assert [stored(store, acc(n))["is_backfill"] for n in (20, 21)] == [0, 0]
    assert stored(store, acc(20))["kill_reason"] == "f4_below_threshold"
    assert store.find_filing(SRC_FORM4, acc(22)) is None

    run(Convergence(bot.ctx).run_once())
    (signal,) = store.signals()
    cluster = next(c for c in signal["score_detail"]["components"] if c["code"] == "cluster")
    director = DIRECTOR.facts.owners[0][1]
    assert cluster["reason"].startswith("2 insiders bought within 14 days: ")
    assert "QUILLFEATHER MARTA J $255K" in cluster["reason"] and f"{director} $51K" in cluster["reason"]
    assert signal["score"] == 88 and signal["status"] == SIG_PASSED


def test_context_filings_load_no_context_of_their_own(settings, store, sec):
    # A Form 4 Example Robotics filed as the reporting owner of another issuer is in its own list.
    xml = ownership_xml("purchase_below_threshold").replace("0000999103", EXRB[0])
    xml = xml.replace("2026-12-10", "2026-12-07")  # three days old: context, not news
    as_owner = Listed(acc(23), xml, utc("2026-12-07T16:00:00Z"))
    sec.add(CEO)
    sec.add(as_owner, feed=False)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, as_owner)
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    row = stored(store, acc(23))
    assert (row["kill_reason"], row["is_backfill"]) == ("f4_below_threshold", 1)  # a genuine purchase of EXEP
    assert sec.issuers_asked() == [EXRB[0]]


def test_a_fresh_filing_found_in_an_issuers_list_loads_the_context_of_its_own_issuer(settings, store, sec):
    xml = ownership_xml("purchase_below_threshold").replace("0000999103", EXRB[0])
    as_owner = Listed(acc(23), xml, utc("2026-12-10T19:00:00Z"))  # news: read like a listed filing
    sec.add(CEO)
    sec.add(as_owner, feed=False)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, as_owner)
    sec.issuers["0000999003"] = issuer_doc(as_owner)
    bot, _ = make_bot(settings, store)
    stats = run(bot.run_once())
    assert stored(store, acc(23))["is_backfill"] == 0 and stats.scanned == 2
    assert sec.issuers_asked() == [EXRB[0], "0000999003"]


@pytest.mark.parametrize("hours_old", [31.5, 54.0])
def test_at_most_60_context_filings_are_loaded_per_issuer(settings, store, sec, hours_old):
    assert MAX_CONTEXT_PER_ISSUER == 60
    first, gift = utc(THURSDAY) - timedelta(hours=hours_old), ownership_xml("gift")
    context = [Listed(acc(100 + i), gift, first - timedelta(minutes=i)) for i in range(65)]  # newest first
    sec.add(CEO)
    sec.add(*context, feed=False)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, *context)
    bot, _ = make_bot(settings, store)
    stats = run(bot.run_once())
    assert sec.fetched() == [acc(10)] + [f.accession for f in context[:60]]
    if hours_old < 48:  # news: the rest waits for the next pass, like any listed filing
        assert stats.note == (
            "61 new filings: 1 purchase kept, 60 killed (gifts 60), 5 more waiting for the next run"
        )
        assert [w["accession"] for w in store.kv_get(WAITING_KEY)] == [f.accession for f in context[60:]]
    else:  # context: the rest is read when the issuer is loaded again
        assert stats.note == (
            "1 new filing: 1 purchase kept, 60 context filings loaded, "
            "5 context filings not loaded (at most 60 per issuer and pass)"
        )
        run(bot.run_once())
        assert sec.fetched()[61:] == [f.accession for f in context[60:]]


def test_issuer_context_that_failed_to_load_is_loaded_in_a_later_pass(settings, store, sec):
    sec.add(CEO)
    sec.add(DIRECTOR, feed=False)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, DIRECTOR)
    sec.issuer_answers[EXRB[0]] = httpx.Response(503, text="busy")
    bot, _ = make_bot(settings, store)
    first = run(bot.run_once())
    assert first.note.startswith(
        "1 new filing: 1 purchase kept; issuer context for CIK 0000999001 not loaded ("
    )
    assert store.find_filing(SRC_FORM4, acc(20)) is None

    del sec.issuer_answers[EXRB[0]]
    second = run(bot.run_once())
    assert second.note == "1 new filing: 0 purchases kept, 1 killed (below threshold 1)"
    assert stored(store, acc(20))["is_backfill"] == 0
    run(bot.run_once())
    assert sec.issuers_asked() == [EXRB[0], EXRB[0]]  # nothing is due once it was loaded

    run(Convergence(bot.ctx).run_once())
    (signal,) = store.signals()
    assert (signal["score"], signal["status"]) == (88, SIG_PASSED)


def test_a_refusal_while_loading_context_is_finished_in_a_later_pass(settings, store, sec):
    older = Listed(acc(25), DIRECTOR.xml, utc("2026-12-08T21:00:00Z"))  # 49.5 hours old: context
    sec.add(CEO)
    sec.add(older, feed=False)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, older)
    sec.file_answers[acc(25)] = httpx.Response(403, text="slow down")
    bot, _ = make_bot(settings, store)
    with pytest.raises(HostBlocked):
        run(bot.run_once())
    assert store.find_filing(SRC_FORM4, acc(25)) is None and store.kv_get(WAITING_KEY) == []
    assert list(store.kv_get(CONTEXT_KEY)) == [EXRB[0]]

    del sec.file_answers[acc(25)]
    later, _ = make_bot(settings, store)  # a new client: the refusal paused the first one
    stats = run(later.run_once())
    row = stored(store, acc(25))
    assert (row["kill_reason"], row["is_backfill"]) == ("f4_below_threshold", 1)
    assert stats.note == "no new filings, 1 context filing loaded"
    assert store.kv_get(CONTEXT_KEY) == {}


def test_a_fresh_filing_found_in_the_issuers_list_is_news_and_waits_after_a_refusal(settings, store, sec):
    sec.add(CEO)
    sec.add(DIRECTOR, feed=False)  # accepted 24 hours before the pass: news, not context
    sec.issuers[EXRB[0]] = exrb_doc(CEO, DIRECTOR)
    sec.file_answers[acc(20)] = httpx.Response(403, text="slow down")
    bot, _ = make_bot(settings, store)
    with pytest.raises(HostBlocked):
        run(bot.run_once())
    assert [w["accession"] for w in store.kv_get(WAITING_KEY)] == [acc(20)]

    del sec.file_answers[acc(20)]
    later, _ = make_bot(settings, store)
    stats = run(later.run_once())
    assert stats.note == "1 new filing: 0 purchases kept, 1 killed (below threshold 1)"
    assert stored(store, acc(20))["is_backfill"] == 0


def test_an_issuer_edgar_does_not_know_is_not_asked_for_again(settings, store, sec):
    sec.add(CEO)  # no submissions document: data.sec.gov answers 404
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    run(bot.run_once())
    assert sec.issuers_asked() == [EXRB[0]] and store.kv_get(CONTEXT_KEY) is None


def test_a_failed_issuer_lookup_is_noted_and_the_pass_goes_on(settings, store, sec):
    sec.add(CEO)  # no submissions document: data.sec.gov answers 404
    bot, _ = make_bot(settings, store)
    stats = run(bot.run_once())
    assert (stats.kept, stats.signals, stats.errors) == (1, 1, 0)
    assert stats.note.startswith(
        "1 new filing: 1 purchase kept; issuer context for CIK 0000999001 not loaded (EdgarError: "
    )


def test_a_later_co_buyer_flags_the_earlier_signal_for_re_scoring(settings, store, sec):
    sec.add(CEO)
    sec.issuers[EXRB[0]] = exrb_doc(CEO)
    bot, clock = make_bot(settings, store)
    run(bot.run_once())
    run(Convergence(bot.ctx).run_once())
    (first,) = store.signals()
    assert (first["score"], first["status"], first["rescore"]) == (73, SIG_KILLED, 0)

    clock.set(FRIDAY)
    late = Listed(acc(24), DIRECTOR.xml, utc("2026-12-11T21:10:00Z"))  # the director's filing arrives
    sec.add(late)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, late)
    run(bot.run_once())
    assert store.get_signal(first["id"])["rescore"] == 1

    run(Convergence(bot.ctx).run_once())
    rescored = store.get_signal(first["id"])
    assert (rescored["score"], rescored["status"], rescored["rescore"]) == (88, SIG_PASSED, 0)
    assert any(c["code"] == "cluster" for c in rescored["score_detail"]["components"])


def congress_buy(
    store, doc_id: str, *, traded: str, published: str, low: float = 50_001, high: float = 100_000,
    side: str = DIR_BUY,
) -> int:  # fmt: skip
    """A House PTR purchase of EXRB on file with its signal, as CONGRESS RADAR stores them: a member
    on a committee with jurisdiction, through a spouse, disclosed six days after the trade. At
    $50,001 - $100,000 it scores 70 on its own, 80 with an insider buying within 30 days."""
    filing = house_filing(
        doc_id=doc_id, ticker="EXRB", tx_date=traded, tx_code="purchase" if side == DIR_BUY else "sale_full",
        amount_min=low, amount_max=high, owner="spouse", committee_level="specific", published_at=published,
    )  # fmt: skip
    filing_id, _ = store.save_filing(filing)
    signal = congress_signal(
        doc_id=doc_id, ticker="EXRB", direction=side, amount_min=low, amount_max=high, event_time=traded,
        published_at=published, lag_days=6, owner="spouse", committee_match=ARMED_SERVICES_MATCH,
    )  # fmt: skip
    signal.filing_ids = [filing_id]
    return store.upsert_signal(signal)[0]


def test_an_insider_purchase_after_a_congressional_buy_re_scores_that_buy(settings, store, sec):
    """The congressional buy was scored before the insider bought: the Form 4 flags it for
    re-scoring, and the insider-overlap points make it pass. Buys traded more than 30 days from the
    purchase, and sales, are left alone: their score cannot change."""
    bot, _ = make_bot(settings, store)
    buy = congress_buy(store, "20039001", traded="2026-12-03", published="2026-12-09T05:00:00Z")
    far = congress_buy(store, "20039002", traded="2026-11-06", published="2026-11-12T05:00:00Z")
    sale = congress_buy(
        store, "20039003", traded="2026-12-03", published="2026-12-09T05:00:00Z", side=DIR_SELL
    )
    run(Convergence(bot.ctx).run_once())
    first = store.get_signal(buy)
    assert (first["status"], first["kill_reason"], first["score"]) == (
        SIG_KILLED,
        "score_below_threshold",
        70,
    )

    sec.add(CEO)
    sec.issuers[EXRB[0]] = exrb_doc(CEO)
    run(bot.run_once())
    assert [store.get_signal(i)["rescore"] for i in (buy, far, sale)] == [1, 0, 0]

    run(Convergence(bot.ctx).run_once())
    rescored = store.get_signal(buy)
    assert (rescored["status"], rescored["score"], rescored["rescore"]) == (SIG_PASSED, 80, 0)
    overlap = {c["code"]: c["reason"] for c in rescored["score_detail"]["components"]}["insider_overlap"]
    assert "QUILLFEATHER MARTA J" in overlap


def test_a_cross_source_re_score_never_briefs_stale_news_or_a_briefed_signal_again(settings, store, sec):
    """Re-scoring follows CONVERGENCE's age rules: a buy that has grown too old by the time the
    insider's filing arrives is scored again but killed as stale, and one already briefed keeps its
    one alert."""
    bot, clock = make_bot(settings, store, at="2026-12-10T12:00:00Z")
    aging = congress_buy(store, "20038001", traded="2026-12-02", published="2026-12-08T05:00:00Z")
    briefed = congress_buy(
        store, "20039001", traded="2026-12-03", published="2026-12-09T05:00:00Z", low=250_001, high=500_000
    )
    run(Convergence(bot.ctx).run_once())
    run(Brief(bot.ctx).run_once())
    assert [store.get_signal(i)["status"] for i in (aging, briefed)] == [SIG_KILLED, SIG_BRIEFED]

    clock.set(FRIDAY)  # the aging buy was disclosed 89.5 hours ago: older than 48 hours plus a day
    sec.add(CEO)
    sec.issuers[EXRB[0]] = exrb_doc(CEO)
    run(bot.run_once())
    assert [store.get_signal(i)["rescore"] for i in (aging, briefed)] == [1, 1]
    run(Convergence(bot.ctx).run_once())
    run(Brief(bot.ctx).run_once())

    old, kept = store.get_signal(aging), store.get_signal(briefed)
    assert (old["status"], old["kill_reason"], old["score"]) == (SIG_KILLED, "stale_at_first_sight", 80)
    assert (kept["status"], kept["score"]) == (SIG_BRIEFED, 90)
    alerts = store.query("SELECT signal_id, kind FROM alerts ORDER BY id")
    assert [a["signal_id"] for a in alerts if a["kind"] == KIND_CONGRESS_TRADE] == [briefed]


# --- links ----------------------------------------------------------------------------------------------
def test_a_listing_whose_link_leaves_the_filing_folder_gets_the_built_address(settings, store, sec):
    gone = listed("gift", acc(45), "2026-12-10T21:30:00Z")
    sec.add(CEO, gone, feed=False)
    sec.issuers[EXRB[0]] = exrb_doc(CEO)
    sec.file_answers[acc(45)] = httpx.Response(404, text="<html>Not Found</html>")
    waiting = []
    for filing in (CEO, gone):
        (owner_cik, owner), f = filing.facts.owners[0], filing.facts
        waiting.append(
            {
                "accession": filing.accession,
                "form": "4",
                "accepted_at": filing.accepted.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "filed_date": filing.filed,
                "ciks": [owner_cik, f.issuer_cik],
                "names": [owner, f.issuer_name],
                "index_url": "https://collector.example.org/login",  # kept by an earlier version
                "xml_name": None,
            }
        )
    store.kv_set(WAITING_KEY, waiting)
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    (signal,) = store.signals()
    assert (
        signal["official_url"] == stored(store, acc(10))["url"] == index_url(CEO.facts.owners[0][0], acc(10))
    )
    assert stored(store, acc(45))["url"] == index_url(gone.facts.owners[0][0], acc(45))


# --- end to end ---------------------------------------------------------------------------------------
def test_end_to_end_the_brief_repeats_the_numbers_of_the_filing(settings, store, sec, capsys):
    sec.add(CEO)
    sec.add(DIRECTOR, feed=False)
    sec.issuers[EXRB[0]] = exrb_doc(CEO, DIRECTOR)
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    run(Convergence(bot.ctx).run_once())
    capsys.readouterr()
    stats = run(Brief(bot.ctx).run_once())
    assert stats.signals == 1

    lines = capsys.readouterr().out.strip().splitlines()
    owner_cik, owner = CEO.facts.owners[0]
    assert len(lines) == 5
    assert lines[0] == "INSIDER BUY · EXRB - Example Robotics Inc · score 88/100"
    assert (
        lines[1]
        == f"WHO: {owner} (President and Chief Executive Officer) - one of 2 insiders buying within 14 days"
    )
    # 10,000 shares at $25.50 = $255,000; 110,000 held afterwards = +10% on 100,000.
    assert lines[2] == "SIZE: $255,000 - 10,000 sh @ $25.50 avg (open market, code P); holding +10%"
    assert lines[3].startswith("WHY: ") and lines[3].endswith(
        "| traded 2026-12-09, filed 2026-12-10 16:05 ET (1 business day after)"
    )
    assert lines[4] == f"FILING: {index_url(owner_cik, acc(10))}"


# --- the contract outside run_once ---------------------------------------------------------------------
def test_enabled_needs_a_declared_contact_and_never_repeats_the_value(settings, store):
    bot, _ = make_bot(settings, store)
    assert bot.enabled() == (True, "")
    for value in ("", "Test Operator"):
        settings.sec_user_agent = value
        on, why = bot.enabled()
        assert not on
        assert "SEC asks automated clients to declare a contact" in why
        assert "SEC_USER_AGENT" in why and ".env.example" in why
        if value:
            assert value not in why


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        ("2026-12-10T19:00:00Z", 300.0),  # Thursday 14:00 Eastern: open
        ("2026-12-12T15:00:00Z", 3600.0),  # Saturday: closed until Monday, wait at most an hour
        ("2026-12-25T15:00:00Z", 3600.0),  # Christmas, a Friday: closed
        ("2026-12-11T10:30:00Z", 1800.0),  # Friday 05:30 Eastern: opens in 30 minutes
        ("2026-12-11T10:59:30Z", 60.0),  # Friday 05:59:30 Eastern: opens in 30 s, wait at least a minute
    ],
)
def test_interval_follows_edgar_hours(settings, store, at, expected):
    bot, _ = make_bot(settings, store, at)
    assert bot.interval() == expected


def test_describe_reports_thresholds_hours_and_discovery(settings, store, sec):
    sec.add(listed("gift", acc(14), "2026-12-10T18:25:00Z"))
    bot, clock = make_bot(settings, store, "2026-12-10T19:00:00Z")
    assert bot.describe() == {
        "min_usd": 250_000.0,
        "poll_seconds": 300.0,
        "cluster_days": 14,
        "edgar_open": True,
        "next_open": None,
        "discovery": None,
        "last_feed_at": None,
    }
    run(bot.run_once())
    assert (bot.describe()["discovery"], bot.describe()["last_feed_at"]) == ("atom", "2026-12-10T19:00:00Z")
    clock.set(SATURDAY)
    assert (bot.describe()["edgar_open"], bot.describe()["next_open"]) == (False, "2026-12-14T11:00:00Z")
    clock.set("2026-12-25T15:00:00Z")
    assert bot.describe()["next_open"] == "2026-12-28T11:00:00Z"


def test_doctor_without_a_contact_says_so_and_sends_nothing(settings, store, sec):
    settings.sec_user_agent = ""
    bot, _ = make_bot(settings, store, SATURDAY)
    checks = run(bot.doctor())
    assert [(c.name, c.ok) for c in checks] == [("SEC contact", None), ("EDGAR hours", None)]
    assert "SEC_USER_AGENT is not set" in checks[0].detail and ".env.example" in checks[0].detail
    assert checks[1].detail == "closed; opens Mon 2026-12-14 06:00 ET"
    assert not sec.feed_route.called


def test_doctor_reads_one_small_feed_page(settings, store, sec):
    sec.add(CEO, listed("gift", acc(14), "2026-12-10T21:25:00Z"))
    bot, _ = make_bot(settings, store)
    contact, hours, feed = run(bot.doctor())
    assert (contact.ok, hours.ok, feed.ok) == (True, None, True)
    assert settings.sec_user_agent not in contact.detail
    assert feed.detail == "2 filings read from the newest 10 entries; newest accepted 2026-12-10 16:25 ET"
    assert sec.feed_route.calls[0].request.url.params["count"] == "10"


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        (httpx.Response(403, text="Undeclared Automated Tool"), "www.sec.gov refused the request (HTTP 403)"),
        (
            httpx.Response(200, text="<html>maintenance</html>"),
            "could not be read: EdgarError: not an Atom feed",
        ),
        (httpx.ConnectError("connection refused"), "could not be read: HTTPError: HTTP 0"),
    ],
)
def test_doctor_reports_a_failing_feed_without_raising(settings, store, sec, answer, words):
    if isinstance(answer, httpx.Response):
        sec.feed_answers[0] = answer
    else:
        sec.feed_route.side_effect = answer
    bot, _ = make_bot(settings, store)
    *_, feed = run(bot.doctor())
    assert feed.ok is False and words in feed.detail


def test_the_contact_is_never_logged_or_stored(settings, store, sec, caplog):
    caplog.set_level(logging.DEBUG)
    serve_first_run(sec)
    sec.file_answers[acc(13)] = httpx.Response(404, text="gone")
    bot, _ = make_bot(settings, store)
    run(bot.run_once())
    run(bot.doctor())
    contact = settings.sec_user_agent
    assert contact not in caplog.text and "example.org" not in caplog.text
    dump = json.dumps(
        [
            store.query(f"SELECT * FROM {table}")
            for table in ("kv", "filings", "transactions", "signals", "bot_runs")
        ],
        default=str,
    )
    assert contact not in dump and "example.org" not in dump
    assert contact not in json.dumps(bot.describe()) and contact not in bot.enabled()[1]


def test_a_contact_echoed_by_a_server_is_never_stored_logged_or_noted(settings, store, sec, caplog):
    caplog.set_level(logging.DEBUG)
    contact = settings.sec_user_agent
    echo = f"Service unavailable. Your client: {contact}"
    gift = listed("gift", acc(14), "2026-12-10T21:25:00Z")
    sec.feed_answers[0] = httpx.Response(503, text=echo)  # the feed fails: EFTS lists instead
    sec.add(CEO, gift, feed=False)
    sec.search = [gift, CEO]
    sec.file_answers[acc(14)] = httpx.Response(503, text=echo)
    sec.issuer_answers[EXRB[0]] = httpx.Response(500, text=echo)
    bot, _ = make_bot(settings, store)
    stats = run(bot.run_once())
    assert (stats.kept, stats.errors) == (1, 1)
    assert "feed could not be read" in stats.note and "context for CIK 0000999001 not loaded" in stats.note
    sec.feed_answers[0] = httpx.Response(500, text=echo)
    *_, feed = run(bot.doctor())
    assert feed.ok is False
    dump = json.dumps(
        [store.query(f"SELECT * FROM {table}") for table in ("kv", "filings", "transactions", "signals")],
        default=str,
    )
    for text in (caplog.text, stats.note, feed.detail, dump):
        assert contact not in text and "Test Operator" not in text and "example.org" not in text


def test_errors_raised_out_of_a_pass_carry_no_echoed_contact(settings, store, sec):
    contact = settings.sec_user_agent
    echo = f"upstream error for {contact}"
    sec.feed_answers[0] = httpx.Response(503, text=echo)
    sec.search_answers[0] = httpx.Response(503, text=echo)
    bot, _ = make_bot(settings, store)
    with pytest.raises(EdgarError, match="EDGAR full-text search failed too") as failed:
        run(bot.run_once())

    sec.feed_answers[0] = httpx.Response(403, text=echo)
    refused_bot, _ = make_bot(settings, store)
    with pytest.raises(HostBlocked) as refused:
        run(refused_bot.run_once())
    assert refused.value.status == 403 and refused.value.retry_in > 0
    assert "example.org" not in refused.value.body
    for error in (failed.value, refused.value):
        printed = "".join(traceback.format_exception(error))  # what the engine logs and stores
        assert contact not in printed and "example.org" not in printed
        assert error.__cause__ is None and error.__suppress_context__  # no server text chained on
