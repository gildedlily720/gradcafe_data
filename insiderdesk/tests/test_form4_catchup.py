"""FORM 4 WATCH after a gap: the filing days that the feed, or the search used when the feed is down,
did not cover since the last listing that worked are listed again through EDGAR full-text search.

Offline, like ``tests/test_form4_bot.py``. The fake EFTS here answers by filing date, as the real one
does (``docs/sources/sec.md``, section 2.1): only the filings of the date range asked for, the newest
filing date first, ``EFTS_PAGE_SIZE`` a page, nothing on a weekend day.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
import respx

from helpers import no_sleep, run
from insiderdesk.bots.base import Context
from insiderdesk.bots.form4 import CATCHUP_KEY, DISCOVERY_KEY, WAITING_KEY, Form4Watch
from insiderdesk.http import HostBlocked, Http
from insiderdesk.models import SRC_FORM4
from insiderdesk.sources import edgar
from insiderdesk.sources.edgar import EdgarError
from sec_helpers import FakeSec, Listed, efts_page, listed, utc

TUESDAY = "2026-12-08T22:30:00Z"  # 17:30 Eastern, EDGAR open
THURSDAY = "2026-12-10T22:30:00Z"
FRIDAY_CLOSE = "2026-12-11T21:00:00Z"  # 16:00 Eastern
MONDAY = "2026-12-14T15:00:00Z"  # 10:00 Eastern


def acc(n: int) -> str:
    return f"0000999001-26-{n:06d}"


def gift(n: int, accepted: str) -> Listed:
    """A gift: killed at once, loads no issuer context, so it costs exactly one file request."""
    return listed("gift", acc(n), accepted)


class Clock:
    def __init__(self, at: str):
        self.now = utc(at)

    def __call__(self):
        return self.now

    def set(self, at: str) -> None:
        self.now = utc(at)


class DatedSearch:
    """EFTS answering by filing date. ``fail`` holds the ``(startdt, from)`` pairs that answer an error."""

    def __init__(self, sec: FakeSec):
        self.sec = sec
        self.fail: set[tuple[str, int]] = set()
        sec.search_route.mock(side_effect=self.answer)

    def answer(self, request: httpx.Request) -> httpx.Response:
        start, end = request.url.params["startdt"], request.url.params["enddt"]
        offset = int(request.url.params.get("from", "0"))
        if (start, offset) in self.fail:
            return httpx.Response(200, json={"errorType": "x", "errorMessage": "search is down"})
        hits = sorted(
            (f for f in self.sec.search if start <= f.filed <= end),
            key=lambda f: (f.filed, f.accession),
            reverse=True,
        )
        page = hits[offset : offset + edgar.EFTS_PAGE_SIZE]
        return httpx.Response(200, json=efts_page(page, len(hits)))

    def asked(self) -> list[tuple[str, str, int]]:
        return [
            (
                c.request.url.params["startdt"],
                c.request.url.params["enddt"],
                int(c.request.url.params.get("from", "0")),
            )
            for c in self.sec.search_route.calls
        ]


@pytest.fixture(autouse=True)
def sec() -> Iterator[FakeSec]:
    with respx.mock(assert_all_called=False) as router:
        yield FakeSec(router)


@pytest.fixture
def search(sec: FakeSec) -> DatedSearch:
    return DatedSearch(sec)


def make_bot(settings, store, at: str) -> tuple[Form4Watch, Clock]:
    clock = Clock(at)
    http = Http(settings, store, sleep=no_sleep, retries=0)
    return Form4Watch(Context(settings=settings, store=store, http=http, now=clock)), clock


def on_file(store, *filings: Listed) -> list[bool]:
    return [store.find_filing(SRC_FORM4, f.accession) is not None for f in filings]


def serve(sec: FakeSec, *filings: Listed, feed: bool = True) -> None:
    sec.add(*filings, feed=feed)
    sec.search.extend(filings)


def test_a_monday_search_reaches_back_to_fridays_filings(settings, store, sec, search):
    """The feed worked until Friday 16:00 Eastern, then failed. On Monday the search lists from the
    business day before (Friday), not from the calendar day before (Sunday, when EDGAR files nothing):
    Friday's evening filings are read, as history."""
    early = gift(1, "2026-12-11T20:30:00Z")
    serve(sec, early)
    bot, clock = make_bot(settings, store, FRIDAY_CLOSE)
    run(bot.run_once())
    assert store.kv_get(DISCOVERY_KEY) == {"path": "atom", "at": FRIDAY_CLOSE}

    evening = [gift(2, "2026-12-11T22:00:00Z"), gift(3, "2026-12-11T23:30:00Z")]  # 17:00, 18:30 Eastern
    monday = gift(4, "2026-12-14T14:00:00Z")
    serve(sec, *evening, monday)
    sec.feed_answers[0] = httpx.Response(200, text="<html><body>Service Unavailable</body></html>")
    clock.set(MONDAY)
    stats = run(bot.run_once())

    assert search.asked() == [("2026-12-11", "2026-12-14", 0)]
    assert on_file(store, *evening, monday) == [True, True, True]
    assert [store.find_filing(SRC_FORM4, f.accession)["is_backfill"] for f in (*evening, monday)] == [1, 1, 0]
    assert stats.scanned == 1 and stats.note.endswith("): listed through EDGAR full-text search instead")
    assert store.kv_get(CATCHUP_KEY) is None


def outage(sec: FakeSec) -> tuple[Listed, list[Listed], list[Listed]]:
    """A desk that last listed on Tuesday, then two days of filings: Wednesday's two, Thursday's five."""
    tuesday = gift(1, "2026-12-08T21:00:00Z")
    wednesday = [gift(2, "2026-12-09T15:00:00Z"), gift(3, "2026-12-09T16:00:00Z")]
    thursday = [gift(10 + n, f"2026-12-10T{14 + n}:00:00Z") for n in range(5)]
    serve(sec, tuesday)
    return tuesday, wednesday, thursday


def test_filings_the_feed_did_not_reach_back_to_are_listed_through_the_search(
    settings, store, sec, search, monkeypatch
):
    """Two feed pages of two filings each stand for MAX_FEED_PAGES pages: the feed shows Thursday's
    newest four filings and stops. The days from the last listing that worked (Tuesday) to the oldest
    filing it showed (Thursday) are listed day by day, newest first, and every filing is read."""
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_FEED_PAGES", 2)
    monkeypatch.setattr("insiderdesk.bots.form4.FEED_PAGE_SIZE", 4)  # one owner and the issuer: 2 filings
    tuesday, wednesday, thursday = outage(sec)
    bot, clock = make_bot(settings, store, TUESDAY)
    run(bot.run_once())
    serve(sec, *wednesday, *thursday)
    clock.set(THURSDAY)
    stats = run(bot.run_once())

    assert on_file(store, *wednesday, *thursday) == [True] * 7
    assert search.asked() == [("2026-12-10", "2026-12-10", 0), ("2026-12-09", "2026-12-09", 0),
                              ("2026-12-08", "2026-12-08", 0)]  # fmt: skip
    assert stats.scanned == 7
    assert (
        "the feed was followed for 2 pages without reaching filings on file; filings of 2026-12-08 to "
        "2026-12-10 are listed through EDGAR full-text search instead" in stats.note
    )
    assert "caught up filings of 2026-12-08 to 2026-12-10 through EDGAR full-text search" in stats.note
    assert store.kv_get(CATCHUP_KEY) is None
    assert [c.name for c in run(bot.doctor())] == ["SEC contact", "EDGAR hours", "latest-filings feed"]


def test_a_feed_that_ends_before_reaching_filings_on_file_is_caught_up_as_well(settings, store, sec, search):
    """The feed's last page is empty before it reached anything on file, and the oldest filing it showed
    was accepted after the last listing that worked: what came between is listed through the search."""
    tuesday, wednesday, thursday = outage(sec)
    bot, clock = make_bot(settings, store, TUESDAY)
    run(bot.run_once())
    sec.feed.clear()  # the feed now reaches back only to Thursday
    serve(sec, *thursday)
    serve(sec, *wednesday, feed=False)
    clock.set(THURSDAY)
    stats = run(bot.run_once())

    assert on_file(store, *wednesday) == [True, True]
    assert "the feed ended before reaching filings on file; filings of 2026-12-08 to 2026-12-10" in stats.note


def test_the_catch_up_waits_while_listed_filings_wait_and_the_doctor_shows_it(
    settings, store, sec, search, monkeypatch
):
    """The catch-up lists more only while fewer filings than one pass reads are waiting, so that the
    waiting list is never overrun; until it is done, the run note and the doctor say what is left."""
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_FEED_PAGES", 1)
    monkeypatch.setattr("insiderdesk.bots.form4.FEED_PAGE_SIZE", 4)
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_FILINGS_PER_RUN", 2)
    tuesday, wednesday, thursday = outage(sec)
    bot, clock = make_bot(settings, store, TUESDAY)
    run(bot.run_once())
    serve(sec, *wednesday, *thursday)
    clock.set(THURSDAY)

    stats = run(bot.run_once())  # the feed's two filings fill the backlog: nothing is searched
    assert search.asked() == [] and on_file(store, *thursday[3:]) == [True, True]
    assert store.kv_get(CATCHUP_KEY) == {"since": "2026-12-08", "until": "2026-12-10", "offset": 0}
    assert (
        "filings of 2026-12-08 to 2026-12-10 still to be listed through EDGAR full-text search" in stats.note
    )
    contact, hours, catch_up, feed = run(bot.doctor())
    assert (catch_up.name, catch_up.ok) == ("Form 4 catch-up", None)
    assert "2026-12-08 to 2026-12-10" in catch_up.detail

    for _ in range(6):
        clock.now += clock.now.resolution * 300_000_000  # five minutes
        run(bot.run_once())
    assert on_file(store, *wednesday, *thursday) == [True] * 7
    assert store.kv_get(CATCHUP_KEY) is None and store.kv_get(WAITING_KEY) == []
    assert len(run(bot.doctor())) == 3


class Killed(BaseException):
    """The process dies: nothing after it runs, not even the write-back of the pass."""


def test_a_pass_that_dies_before_its_end_leaves_the_days_to_the_next(
    settings, store, sec, search, monkeypatch
):
    """The days the feed left out are written down before they are listed, and the last listing that
    worked moves on once they were: a pass killed before its write-back loses none of them."""
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_FEED_PAGES", 2)
    monkeypatch.setattr("insiderdesk.bots.form4.FEED_PAGE_SIZE", 4)
    tuesday, wednesday, thursday = outage(sec)
    bot, clock = make_bot(settings, store, TUESDAY)
    run(bot.run_once())
    serve(sec, *wednesday, *thursday)
    clock.set(THURSDAY)
    with monkeypatch.context() as m:
        m.setattr(Form4Watch, "_remember", lambda self, *args: None)

        def die(self, run, listed):
            raise Killed

        m.setattr(Form4Watch, "_select", die)
        with pytest.raises(Killed):
            run(bot.run_once())
    assert store.kv_get(DISCOVERY_KEY)["at"] == THURSDAY and on_file(store, *wednesday) == [False, False]
    assert store.kv_get(CATCHUP_KEY) == {"since": "2026-12-08", "until": "2026-12-10", "offset": 0}

    clock.set("2026-12-10T22:35:00Z")
    run(bot.run_once())
    assert on_file(store, *wednesday, *thursday) == [True] * 7
    assert store.kv_get(CATCHUP_KEY) is None


def test_a_refused_catch_up_leaves_the_last_listing_that_worked_as_it_was(
    settings, store, sec, search, monkeypatch
):
    """EFTS refuses the catch-up (429) after the feed was read: the pass ends before its listing is
    drawn up, so that listing is lost and must not count as the last one that worked. Had it, the
    next feed, cut short again, would seem to reach back far enough, and a filing it no longer
    shows (Thursday 06:05 Eastern) would never be read."""
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_FEED_PAGES", 1)
    monkeypatch.setattr("insiderdesk.bots.form4.FEED_PAGE_SIZE", 6)  # three filings a page
    serve(sec, gift(1, "2026-12-08T21:00:00Z"))
    bot, clock = make_bot(settings, store, TUESDAY)
    run(bot.run_once())

    wednesday = gift(2, "2026-12-10T02:55:00Z")  # 21:55 Eastern
    thursday = [gift(3, "2026-12-10T11:05:00Z"), gift(4, "2026-12-10T11:10:00Z")]  # 06:05, 06:10
    serve(sec, wednesday, *thursday)
    sec.search_route.mock(return_value=httpx.Response(429, text="Too Many Requests"))
    clock.set("2026-12-10T11:30:00Z")
    with pytest.raises(HostBlocked):
        run(bot.run_once())
    assert store.kv_get(DISCOVERY_KEY) == {"path": "atom", "at": TUESDAY}
    assert on_file(store, wednesday, *thursday) == [False] * 3

    sec.search_route.mock(side_effect=search.answer)
    later = [gift(5, "2026-12-10T11:35:00Z"), gift(6, "2026-12-10T11:40:00Z")]  # the feed now starts here
    serve(sec, *later)
    bot, _ = make_bot(settings, store, "2026-12-10T11:45:00Z")  # past the pause
    run(bot.run_once())
    assert on_file(store, wednesday, *thursday, *later) == [True] * 5
    assert store.kv_get(CATCHUP_KEY) is None


def test_days_older_than_the_cluster_window_are_not_listed_and_the_note_says_so(
    settings, store, sec, search, monkeypatch
):
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_FEED_PAGES", 1)
    monkeypatch.setattr("insiderdesk.bots.form4.FEED_PAGE_SIZE", 4)
    store.kv_set(DISCOVERY_KEY, {"path": "atom", "at": "2026-10-30T21:00:00Z"})  # six weeks ago
    serve(sec, *(gift(10 + n, f"2026-12-10T{14 + n}:00:00Z") for n in range(3)))
    bot, _ = make_bot(settings, store, THURSDAY)
    stats = run(bot.run_once())

    oldest = min(start for start, _, _ in search.asked())
    assert oldest == "2026-11-23"  # 14 + 5 days back from Thursday 2026-12-10 is a Saturday, 2026-11-21
    assert (
        "filings of 2026-10-30 to 2026-11-20 were not listed: older than the 19 days kept for clusters"
        in stats.note
    )
    assert store.kv_get(CATCHUP_KEY) is None


def test_weekends_and_holidays_cost_no_request(settings, store, sec, search, monkeypatch):
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_FEED_PAGES", 1)
    monkeypatch.setattr("insiderdesk.bots.form4.FEED_PAGE_SIZE", 4)
    store.kv_set(DISCOVERY_KEY, {"path": "atom", "at": "2026-11-25T21:00:00Z"})  # the day before Thanksgiving
    serve(sec, *(gift(10 + n, f"2026-11-30T{14 + n}:00:00Z") for n in range(3)))
    bot, _ = make_bot(settings, store, "2026-11-30T22:30:00Z")
    run(bot.run_once())
    assert [start for start, _, _ in search.asked()] == ["2026-11-30", "2026-11-27", "2026-11-25"]


def test_a_failed_search_keeps_the_days_for_the_next_pass(settings, store, sec, search, monkeypatch):
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_FEED_PAGES", 2)
    monkeypatch.setattr("insiderdesk.bots.form4.FEED_PAGE_SIZE", 4)
    tuesday, wednesday, thursday = outage(sec)
    bot, clock = make_bot(settings, store, TUESDAY)
    run(bot.run_once())
    serve(sec, *wednesday, *thursday)
    search.fail.add(("2026-12-09", 0))
    clock.set(THURSDAY)
    stats = run(bot.run_once())

    assert on_file(store, *wednesday) == [False, False] and on_file(store, *thursday) == [True] * 5
    assert store.kv_get(CATCHUP_KEY) == {"since": "2026-12-08", "until": "2026-12-09", "offset": 0}
    assert "EDGAR full-text search could not list 2026-12-09 (EdgarError: " in stats.note

    search.fail.clear()
    clock.set("2026-12-10T22:35:00Z")
    run(bot.run_once())
    assert on_file(store, *wednesday) == [True, True] and store.kv_get(CATCHUP_KEY) is None


def test_a_search_cut_short_and_the_days_before_it_are_caught_up(settings, store, sec, search, monkeypatch):
    """The feed is down on Monday and the last listing that worked was on Wednesday. The search lists
    Friday and Monday, and two pages of two filings, standing for MAX_SEARCH_PAGES pages, do not reach
    the end: the day it did not finish (Friday) and the days before it (Wednesday, Thursday) are listed
    day by day, and every filing is read in the same pass."""
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_SEARCH_PAGES", 2)
    monkeypatch.setattr("insiderdesk.sources.edgar.EFTS_PAGE_SIZE", 2)
    store.kv_set(DISCOVERY_KEY, {"path": "atom", "at": "2026-12-09T21:00:00Z"})  # Wednesday 16:00 Eastern
    wednesday, thursday = gift(1, "2026-12-09T22:00:00Z"), gift(2, "2026-12-10T15:00:00Z")
    friday = [gift(n, f"2026-12-11T{12 + n}:00:00Z") for n in (3, 4, 6, 7)]
    monday = gift(5, "2026-12-14T14:00:00Z")
    serve(sec, wednesday, thursday, *friday, monday, feed=False)
    sec.feed_answers[0] = httpx.Response(503, text="busy")
    bot, _ = make_bot(settings, store, MONDAY)
    stats = run(bot.run_once())

    assert search.asked() == [
        ("2026-12-11", "2026-12-14", 0), ("2026-12-11", "2026-12-14", 2),  # the search, cut short
        ("2026-12-11", "2026-12-11", 0), ("2026-12-11", "2026-12-11", 2),  # the catch-up
        ("2026-12-10", "2026-12-10", 0), ("2026-12-09", "2026-12-09", 0),
    ]  # fmt: skip
    assert "EDGAR full-text search lists 5 filings; only the first 4 were read" in stats.note
    assert "caught up filings of 2026-12-09 to 2026-12-11 through EDGAR full-text search" in stats.note
    assert on_file(store, wednesday, thursday, *friday, monday) == [True] * 7
    assert store.kv_get(CATCHUP_KEY) is None


def test_the_first_pass_ever_has_nothing_to_catch_up(settings, store, sec, search, monkeypatch):
    monkeypatch.setattr("insiderdesk.bots.form4.MAX_FEED_PAGES", 1)
    monkeypatch.setattr("insiderdesk.bots.form4.FEED_PAGE_SIZE", 4)
    serve(sec, *(gift(10 + n, f"2026-12-10T{14 + n}:00:00Z") for n in range(3)))
    bot, _ = make_bot(settings, store, THURSDAY)
    stats = run(bot.run_once())
    assert search.asked() == [] and store.kv_get(CATCHUP_KEY) is None
    assert stats.note.endswith(
        "the feed was followed for 1 pages without reaching filings on file; older filings may be missed"
    )


def test_the_pass_still_fails_when_neither_the_feed_nor_the_search_answers(settings, store, sec, search):
    store.kv_set(DISCOVERY_KEY, {"path": "atom", "at": TUESDAY})
    sec.feed_answers[0] = httpx.Response(200, text="not a feed")
    search.fail.add(("2026-12-09", 0))
    bot, _ = make_bot(settings, store, THURSDAY)
    with pytest.raises(EdgarError, match="EDGAR full-text search failed too"):
        run(bot.run_once())
    assert store.kv_get(CATCHUP_KEY) is None and store.kv_get(DISCOVERY_KEY) == {
        "path": "atom",
        "at": TUESDAY,
    }
