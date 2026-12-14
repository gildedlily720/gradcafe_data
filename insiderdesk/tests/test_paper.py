"""The paper ledger: entry at a price a reader could actually get, honest marks, no flattering."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

import httpx
import pytest
import respx

from factories import congress_signal, insider_signal, whale_signal
from helpers import FIXTURES, no_sleep, run
from insiderdesk import paper
from insiderdesk.http import Http
from insiderdesk.models import DIR_SELL, KIND_CONGRESS_TRADE, KIND_INSIDER_BUY
from insiderdesk.paper import CLOSED, OPEN, PENDING, SKIPPED, Ledger
from insiderdesk.sources import prices
from insiderdesk.sources.prices import Bar, PriceError, Quote
from insiderdesk.timeutil import iso
from insiderdesk.web.app import state_token

UTC = timezone.utc


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class Clock:
    def __init__(self, start: str):
        self.now = at(start)

    def __call__(self) -> datetime:
        return self.now


def alert_for(store, signal, created_at: str, *, delivered_at: str | None = None, sent: bool = True) -> int:
    """A brief written at ``created_at`` and delivered then, or at ``delivered_at``; ``sent=False``
    leaves it waiting for delivery."""
    signal_id, _ = store.upsert_signal(signal)
    alert_id, _ = store.create_alert(
        signal_id, kind=signal.kind, subject=signal.subject, score=90.0, brief="x"
    )
    store.execute("UPDATE alerts SET created_at = ? WHERE id = ?", (created_at, alert_id))
    if sent:
        store.mark_alert_delivered(alert_id, "console")
        stamp = delivered_at or created_at
        store.execute(
            "UPDATE alerts SET delivered_at = ?, last_attempt_at = ? WHERE id = ?", (stamp, stamp, alert_id)
        )
    return alert_id


def fake_history(
    series: dict[str, list[tuple[str, float]]],
    last: dict[str, float] | None = None,
    calls: list | None = None,
):
    async def history(http, ticker, start: date, end: date):
        if calls is not None:
            calls.append(ticker)
        if ticker not in series:
            raise PriceError(f"No data found for {ticker}")
        bars = [
            Bar(day, close) for day, close in series[ticker] if start.isoformat() <= day <= end.isoformat()
        ]
        price = (last or {}).get(ticker, bars[-1].close if bars else None)
        return Quote(ticker, price, iso(at("2026-12-10T20:59:00")), "USD", "EQUITY", ticker), bars

    return history


def failing(history, *tickers: str):
    """``history`` with the lookups for ``tickers`` failing, as a 503 from the price source would."""

    async def wrapped(http, ticker, start: date, end: date):
        if ticker in tickers:
            raise PriceError(f"price lookup failed for {ticker}: HTTP 503")
        return await history(http, ticker, start, end)

    return wrapped


def ledger(settings, store, clock, **kw) -> Ledger:
    settings.price_provider = "yahoo"
    return Ledger(settings, store, Http(settings, store, sleep=no_sleep), now=clock, **kw)


# --- calendar rules ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "alerted, expected",
    [
        ("2026-12-09T15:00:00", "2026-12-09"),  # 10:00 ET: that day's close is still ahead
        ("2026-12-09T20:45:00", "2026-12-09"),  # 15:45 ET exactly: the last moment that still counts
        ("2026-12-09T20:46:00", "2026-12-10"),  # 15:46 ET: too late, next session
        ("2026-12-10T02:30:00", "2026-12-10"),  # 21:30 ET on the 9th: the close has passed
        ("2026-07-01T19:50:00", "2026-07-02"),  # summer time: 15:50 EDT is after the cut-off
        # NYSE early-close days end at 13:00 ET, so the cut-off is 12:45 ET.
        ("2026-12-24T17:30:00", "2026-12-24"),  # Christmas Eve 12:30 ET: the 13:00 close is still ahead
        ("2026-12-24T17:45:00", "2026-12-24"),  # 12:45 ET exactly: the last moment that still counts
        ("2026-12-24T17:46:00", "2026-12-25"),  # 12:46 ET: next session (the series then gives Dec 28)
        ("2026-12-24T19:00:00", "2026-12-25"),  # 14:00 ET: that day's close was an hour earlier
        ("2026-11-27T19:00:00", "2026-11-28"),  # the day after Thanksgiving, 14:00 ET
        ("2025-07-03T18:00:00", "2025-07-04"),  # July 3, 14:00 EDT
    ],
)
def test_entry_session(alerted, expected):
    assert paper.entry_session(at(alerted)).isoformat() == expected


def test_a_daily_bar_is_final_only_after_its_session_has_settled():
    assert not paper.is_final("2026-12-09", at("2026-12-09T20:59:00"))  # 15:59 ET
    assert not paper.is_final("2026-12-09", at("2026-12-09T21:10:00"))  # 16:10 ET: still settling
    assert paper.is_final("2026-12-09", at("2026-12-09T21:15:00"))
    assert paper.is_final("2026-12-08", at("2026-12-09T14:00:00"))
    assert paper.close_stamp("2026-12-09") == "2026-12-09T21:00:00Z"
    assert paper.close_stamp("2026-07-01") == "2026-07-01T20:00:00Z"  # daylight time


def test_early_close_days_are_stamped_at_their_real_13_00_close():
    assert paper.close_stamp("2026-12-24") == "2026-12-24T18:00:00Z"  # 13:00 EST
    assert paper.close_stamp("2026-11-27") == "2026-11-27T18:00:00Z"
    assert paper.close_stamp("2025-07-03") == "2025-07-03T17:00:00Z"  # 13:00 EDT
    # The bar is taken as final from 16:15 as on any day: later than the close, never earlier.
    assert not paper.is_final("2026-12-24", at("2026-12-24T17:59:00"))  # 12:59 ET: still trading
    assert not paper.is_final("2026-12-24", at("2026-12-24T18:15:00"))
    assert paper.is_final("2026-12-24", at("2026-12-24T21:15:00"))


def test_a_brief_after_an_early_close_enters_at_the_next_sessions_close(settings, store):
    # Thursday 2026-12-24: the NYSE closes at 13:00 ET; the brief arrives at 14:00 ET.
    alert_for(store, insider_signal(price=100.0), "2026-12-24T19:00:00Z")
    # The same day at 12:30 ET: that day's 13:00 close could still be traded.
    alert_for(store, insider_signal(accession="0000999001-26-000012", ticker="EXMPL"), "2026-12-24T17:30:00Z")
    series = {"ACME": [("2026-12-23", 100.0), ("2026-12-24", 101.0), ("2026-12-28", 120.0)],
              "EXMPL": [("2026-12-23", 50.0), ("2026-12-24", 51.0), ("2026-12-28", 55.0)],
              "SPY": [("2026-12-23", 600.0), ("2026-12-24", 601.0), ("2026-12-28", 610.0)]}  # fmt: skip
    clock = Clock("2026-12-28T22:00:00")
    run(ledger(settings, store, clock, history=fake_history(series)).refresh())
    entry = {p["instrument"]: (p["entry_price"], p["entry_at"]) for p in store.paper_positions()}
    assert entry["ACME"] == (120.0, "2026-12-28T21:00:00Z")  # not the 13:00 close before the brief
    assert entry["EXMPL"] == (51.0, "2026-12-24T18:00:00Z")  # stamped at the real 13:00 close
    spy = {p["instrument"]: p["benchmark_entry"] for p in store.paper_positions()}
    assert spy == {"ACME": 610.0, "EXMPL": 601.0}


# --- stocks -----------------------------------------------------------------------------------------
def test_stock_position_enters_at_the_first_close_after_the_alert_never_at_the_insiders_price(
    settings, store
):
    clock = Clock("2026-12-09T15:00:00")  # alert at 10:00 ET on the 9th
    alert_for(store, insider_signal(price=100.0), iso(clock.now))
    series = {"ACME": [("2026-12-08", 104.0), ("2026-12-09", 110.0), ("2026-12-10", 121.0)],
              "SPY": [("2026-12-08", 600.0), ("2026-12-09", 606.0), ("2026-12-10", 612.06)]}  # fmt: skip
    book = ledger(settings, store, clock, history=fake_history(series))

    result = run(book.refresh())  # the 9th has not closed yet
    assert result["opened"] == 1 and result["entered"] == 0
    (p,) = store.paper_positions()
    assert (p["status"], p["venue"], p["instrument"], p["entry_price"]) == (PENDING, "equity", "ACME", None)

    clock.now = at("2026-12-09T21:20:00")  # 16:20 ET: the 9th is final
    assert run(book.refresh())["entered"] == 1
    (p,) = store.paper_positions()
    assert p["status"] == OPEN and p["entry_price"] == 110.0 and p["entry_at"] == "2026-12-09T21:00:00Z"
    assert p["quantity"] == pytest.approx(100.0 / 110.0)
    assert p["benchmark_entry"] == 606.0

    clock.now = at("2026-12-10T21:30:00")
    run(book.refresh())
    view = paper.position_view(store.paper_positions()[0])
    assert view["last_price"] == 121.0
    assert view["value_usd"] == 110.0 and view["pnl_usd"] == 10.0 and view["return_pct"] == 10.0
    assert view["benchmark_return_pct"] == 1.0 and view["excess_return_pct"] == 9.0


def test_a_stock_enters_by_when_the_brief_was_delivered_not_when_it_was_written(settings, store):
    # Written at 15:40 ET, in time for the close; the channel was down until 15:50 ET, too late for it.
    alert_for(store, insider_signal(), "2026-12-09T20:40:00Z", delivered_at="2026-12-09T20:50:00Z")
    series = {"ACME": [("2026-12-09", 100.0), ("2026-12-10", 110.0)],
              "SPY": [("2026-12-09", 600.0), ("2026-12-10", 606.0)]}  # fmt: skip
    clock = Clock("2026-12-10T22:00:00")
    run(ledger(settings, store, clock, history=fake_history(series)).refresh())
    (p,) = store.paper_positions()
    assert (p["entry_price"], p["entry_at"]) == (110.0, "2026-12-10T21:00:00Z")
    assert p["alerted_at"] == "2026-12-09T20:50:00Z"


def test_a_brief_is_booked_once_delivered_and_one_never_delivered_is_skipped(settings, store):
    clock = Clock("2026-12-09T15:00:00")
    book = ledger(settings, store, clock)
    retried = alert_for(store, insider_signal(), "2026-12-09T15:00:00Z", sent=False)
    store.mark_alert_failed(retried, "HTTP 503")
    assert book.open_new() == 0 and store.paper_positions() == []  # nobody has read it yet
    store.mark_alert_delivered(retried, "console")
    assert book.open_new() == 1 and store.paper_positions()[0]["status"] == PENDING

    lost = alert_for(store, insider_signal(accession="0000999001-26-000012", ticker="EXMPL"),
                     "2026-12-09T15:00:00Z", sent=False)  # fmt: skip
    store.give_up_alert(lost, "no longer news (published 2026-12-07); last error HTTP 503")
    assert book.open_new() == 1
    p = next(p for p in store.paper_positions() if p["alert_id"] == lost)
    assert p["status"] == SKIPPED and p["entry_price"] is None
    assert p["note"] == "never delivered: no longer news (published 2026-12-07); last error HTTP 503"


def test_rows_booked_before_delivery_by_an_earlier_version_are_booked_again(settings, store):
    clock = Clock("2026-12-10T22:00:00")
    retried = alert_for(store, insider_signal(), "2026-12-09T15:00:00Z", sent=False)
    lost = alert_for(store, insider_signal(accession="0000999001-26-000012", ticker="EXMPL"),
                     "2026-12-09T15:00:00Z", sent=False)  # fmt: skip
    store.give_up_alert(lost, "no longer news")
    for alert_id, instrument in ((retried, "ACME"), (lost, "EXMPL")):  # as an earlier version booked them
        pid, _ = store.create_paper_position(alert_id, venue="equity", instrument=instrument, label=instrument,
                                             stake_usd=100.0)  # fmt: skip
        store.update_paper_position(
            pid, status=OPEN, entry_price=100.0, quantity=1.0, entry_at="2026-12-09T21:00:00Z"
        )
    book = ledger(settings, store, clock)
    assert book.open_new() == 1
    (p,) = store.paper_positions()
    assert (p["alert_id"], p["status"], p["entry_price"], p["note"]) == (
        lost,
        SKIPPED,
        None,
        "never delivered: no longer news",
    )


def test_an_alert_after_the_close_enters_at_the_next_sessions_close(settings, store):
    clock = Clock("2026-12-09T23:00:00")  # 18:00 ET: the filing came out after the bell
    alert_for(store, insider_signal(), iso(clock.now))
    series = {
        "ACME": [("2026-12-09", 110.0), ("2026-12-10", 130.0)],
        "SPY": [("2026-12-09", 600.0), ("2026-12-10", 600.0)],
    }
    book = ledger(settings, store, clock, history=fake_history(series))
    assert run(book.refresh())["entered"] == 0  # the 9th's close was before the alert: not available
    clock.now = at("2026-12-10T21:30:00")
    run(book.refresh())
    (p,) = store.paper_positions()
    assert p["entry_price"] == 130.0 and p["entry_at"] == "2026-12-10T21:00:00Z"


def test_position_closes_at_the_hold_horizon_and_freezes(settings, store):
    settings.paper_hold_days = 2
    clock = Clock("2026-12-07T15:00:00")
    alert_for(store, insider_signal(), iso(clock.now))
    series = {"ACME": [("2026-12-07", 100.0), ("2026-12-08", 90.0), ("2026-12-09", 80.0), ("2026-12-10", 200.0)],
              "SPY": [("2026-12-07", 500.0), ("2026-12-08", 505.0), ("2026-12-09", 510.0), ("2026-12-10", 400.0)]}  # fmt: skip
    book = ledger(settings, store, clock, history=fake_history(series))
    clock.now = at("2026-12-11T15:00:00")
    result = run(book.refresh())
    assert result["entered"] == 1 and result["closed"] == 1
    (p,) = store.paper_positions()
    assert (p["status"], p["entry_price"], p["exit_price"], p["exit_at"]) == (
        CLOSED,
        100.0,
        80.0,
        "2026-12-09T21:00:00Z",
    )
    view = paper.position_view(p)
    assert (
        view["pnl_usd"] == -20.0 and view["benchmark_return_pct"] == 2.0
    )  # the later rebound is not counted
    calls: list[str] = []
    book2 = ledger(settings, store, clock, history=fake_history(series, calls=calls))
    run(book2.refresh())
    assert calls == []  # a closed position is never touched again


def test_a_stock_split_cannot_distort_an_open_position(settings, store):
    clock = Clock("2026-12-07T15:00:00")
    alert_for(store, insider_signal(), iso(clock.now))
    before = {
        "ACME": [("2026-12-07", 100.0), ("2026-12-08", 104.0)],
        "SPY": [("2026-12-07", 500.0), ("2026-12-08", 500.0)],
    }
    book = ledger(settings, store, clock, history=fake_history(before))
    clock.now = at("2026-12-08T21:30:00")
    run(book.refresh())
    # A 2-for-1 split on the 9th: the feed restates every earlier close, entry day included.
    after = {"ACME": [("2026-12-07", 50.0), ("2026-12-08", 52.0), ("2026-12-09", 53.0)],
             "SPY": [("2026-12-07", 500.0), ("2026-12-08", 500.0), ("2026-12-09", 500.0)]}  # fmt: skip
    clock.now = at("2026-12-09T21:30:00")
    run(ledger(settings, store, clock, history=fake_history(after)).refresh())
    view = paper.position_view(store.paper_positions()[0])
    assert view["entry_price"] == 50.0 and view["quantity"] == pytest.approx(2.0)
    assert view["return_pct"] == 6.0  # 53/50, not the fake -47% an unadjusted entry would show


def test_sales_options_and_tickerless_issuers_are_recorded_but_not_traded(settings, store):
    clock = Clock("2026-12-09T15:00:00")
    alert_for(store, congress_signal(direction=DIR_SELL), iso(clock.now))
    alert_for(store, congress_signal(doc_id="20039002", asset_type="option"), iso(clock.now))
    alert_for(store, insider_signal(accession="0000999001-26-000011", ticker="CIK0000999001"), iso(clock.now))
    calls: list[str] = []
    book = ledger(settings, store, clock, history=fake_history({}, calls=calls))
    assert run(book.refresh())["opened"] == 3
    notes = sorted(p["note"] for p in store.paper_positions())
    assert [p["status"] for p in store.paper_positions()] == [SKIPPED] * 3
    assert notes == [
        "option trade: a PTR does not disclose strike or expiry",
        "sale disclosure: the ledger is long-only",
        "the issuer has no exchange ticker",
    ]
    assert calls == []  # nothing to price
    assert run(book.refresh())["opened"] == 0  # idempotent


def test_unknown_symbol_stays_pending_then_is_given_up(settings, store):
    clock = Clock("2026-12-01T15:00:00")
    alert_for(store, insider_signal(ticker="ZZZZ"), iso(clock.now))
    book = ledger(settings, store, clock, history=fake_history({"SPY": [("2026-12-01", 500.0)]}))
    run(book.refresh())
    (p,) = store.paper_positions()
    assert p["status"] == PENDING and "No data found" in p["note"]
    clock.now = at("2026-12-06T15:00:00")
    assert run(book.refresh())["skipped"] == 0
    clock.now = at("2026-12-12T15:00:00")  # eleven days of failed lookups
    assert run(book.refresh())["skipped"] == 1
    (p,) = store.paper_positions()
    assert p["status"] == SKIPPED and p["note"].startswith("never priced:")


def test_no_price_provider_means_no_requests_and_no_invented_prices(settings, store):
    clock = Clock("2026-12-09T15:00:00")
    alert_for(store, insider_signal(), iso(clock.now))
    calls: list[str] = []
    book = ledger(settings, store, clock, history=fake_history({}, calls=calls))
    settings.price_provider = "none"
    run(book.refresh())
    (p,) = store.paper_positions()
    assert p["status"] == PENDING and p["entry_price"] is None and "PRICE_PROVIDER=none" in p["note"]
    assert calls == []


def test_without_a_price_source_a_stock_position_waits_and_is_priced_once_prices_are_on(settings, store):
    clock = Clock("2026-12-01T15:00:00")  # 10:00 ET
    alert_for(store, insider_signal(), iso(clock.now))
    series = {"ACME": [("2026-12-01", 100.0), ("2026-12-11", 104.0)],
              "SPY": [("2026-12-01", 600.0), ("2026-12-11", 606.0)]}  # fmt: skip
    calls: list[str] = []
    book = ledger(settings, store, clock, history=fake_history(series, calls=calls))
    settings.price_provider = "none"
    clock.now = at("2026-12-02T22:00:00")
    run(book.refresh())
    clock.now = at("2026-12-12T22:00:00")  # eleven days after the alert, still no price source
    assert run(book.refresh())["skipped"] == 0
    (p,) = store.paper_positions()
    assert (p["status"], p["note"]) == (PENDING, "no price source (PRICE_PROVIDER=none)")
    assert calls == []
    settings.price_provider = "yahoo"  # prices are switched on: the whole series is there
    assert run(book.refresh())["entered"] == 1
    (p,) = store.paper_positions()
    assert (p["status"], p["note"]) == (OPEN, "")
    # The close of the alert's own session, never today's price.
    assert (p["entry_price"], p["entry_at"]) == (100.0, "2026-12-01T21:00:00Z")
    assert paper.position_view(p)["benchmark_return_pct"] == 1.0


def test_an_open_position_keeps_its_last_mark_while_prices_are_off(settings, store):
    clock = Clock("2026-12-07T15:00:00")
    alert_for(store, insider_signal(), iso(clock.now))
    series = {"ACME": [("2026-12-07", 100.0), ("2026-12-08", 110.0), ("2026-12-09", 120.0)],
              "SPY": [("2026-12-07", 500.0), ("2026-12-08", 505.0), ("2026-12-09", 550.0)]}  # fmt: skip
    clock.now = at("2026-12-08T21:30:00")
    book = ledger(settings, store, clock, history=fake_history(series))
    run(book.refresh())
    settings.price_provider = "none"
    clock.now = at("2026-12-20T21:30:00")
    run(book.refresh())
    (p,) = store.paper_positions()
    assert (p["status"], p["last_price"], p["note"]) == (OPEN, 110.0, "no price source (PRICE_PROVIDER=none)")
    settings.price_provider = "yahoo"
    run(book.refresh())
    (p,) = store.paper_positions()
    assert (p["status"], p["last_price"], p["note"]) == (OPEN, 120.0, "")  # the reason went with the outage


def test_switching_prices_on_clears_the_no_price_source_reason_before_the_entry_close(settings, store):
    clock = Clock("2026-12-09T15:00:00")  # 10:00 ET
    alert_for(store, insider_signal(), iso(clock.now))
    series = {"ACME": [("2026-12-08", 104.0), ("2026-12-09", 110.0)],
              "SPY": [("2026-12-08", 600.0), ("2026-12-09", 606.0)]}  # fmt: skip
    book = ledger(settings, store, clock, history=fake_history(series))
    settings.price_provider = "none"
    run(book.refresh())
    assert store.paper_positions()[0]["note"] == "no price source (PRICE_PROVIDER=none)"
    settings.price_provider = "yahoo"
    clock.now = at("2026-12-09T16:00:00")  # 11:00 ET: waiting for the day's close, no longer for prices
    assert run(book.refresh())["entered"] == 0
    (p,) = store.paper_positions()
    assert (p["status"], p["note"]) == (PENDING, "")


def test_the_give_up_clock_runs_only_while_prices_are_on(settings, store):
    clock = Clock("2026-12-01T15:00:00")
    alert_for(store, insider_signal(ticker="ZZZZ"), iso(clock.now))
    book = ledger(settings, store, clock, history=fake_history({"SPY": [("2026-12-01", 500.0)]}))
    settings.price_provider = "none"
    run(book.refresh())
    clock.now = at("2026-12-20T15:00:00")  # nineteen days later prices are switched on
    settings.price_provider = "yahoo"
    assert run(book.refresh())["skipped"] == 0  # one failed lookup is not ten days of them
    (p,) = store.paper_positions()
    assert p["status"] == PENDING and "No data found" in p["note"]
    clock.now = at("2026-12-26T15:00:00")
    assert run(book.refresh())["skipped"] == 0
    clock.now = at("2026-12-31T15:00:00")  # eleven days with prices on
    assert run(book.refresh())["skipped"] == 1
    (p,) = store.paper_positions()
    assert p["status"] == SKIPPED and p["note"] == "never priced: No data found for ZZZZ"


def test_one_failed_lookup_after_the_desk_was_off_does_not_give_a_position_up(settings, store):
    alert_for(store, insider_signal(), "2026-11-30T15:00:00Z")  # Monday 10:00 ET
    series = {"ACME": [("2026-11-30", 100.0), ("2026-12-14", 104.0)],
              "SPY": [("2026-11-30", 600.0), ("2026-12-14", 606.0)]}  # fmt: skip
    clock = Clock("2026-11-30T16:00:00")  # 11:00 ET: waiting for the day's close
    run(ledger(settings, store, clock, history=fake_history(series)).refresh())
    assert store.paper_positions()[0]["status"] == PENDING
    clock.now = at("2026-12-14T22:00:00")  # the desk was off for two weeks; its first lookup fails
    assert run(ledger(settings, store, clock, history=failing(fake_history(series), "ACME")).refresh()) == {
        "opened": 0, "entered": 0, "marked": 0, "closed": 0, "benchmarked": 0, "skipped": 0, "errors": 0}  # fmt: skip
    (p,) = store.paper_positions()
    assert (p["status"], p["note"]) == (PENDING, "price lookup failed for ACME: HTTP 503")
    clock.now = at("2026-12-15T22:00:00")  # the next round reads the series
    assert run(ledger(settings, store, clock, history=fake_history(series)).refresh())["entered"] == 1
    (p,) = store.paper_positions()
    assert (p["status"], p["entry_price"], p["entry_at"]) == (OPEN, 100.0, "2026-11-30T21:00:00Z")


def test_failed_lookups_with_the_desk_off_between_them_are_not_ten_days_of_failures(settings, store):
    alert_for(store, insider_signal(), "2026-11-30T15:00:00Z")
    clock = Clock("2026-11-30T15:30:00")
    book = ledger(settings, store, clock, history=failing(fake_history({}), "ACME"))
    run(book.refresh())  # a first failure, then the desk is off for two weeks
    for day, skipped in (("2026-12-14", 0), ("2026-12-20", 0), ("2026-12-25", 1)):
        clock.now = at(f"{day}T22:00:00")
        assert run(book.refresh())["skipped"] == skipped, day
    (p,) = store.paper_positions()  # eleven days of failures from 14 December, the desk running
    assert (p["status"], p["note"]) == (SKIPPED, "never priced: price lookup failed for ACME: HTTP 503")


def test_a_lookup_that_works_starts_the_give_up_count_again(settings, store):
    alert_for(store, insider_signal(), "2026-12-01T15:00:00Z")  # Tuesday 10:00 ET
    series = {"ACME": [("2026-12-01", 100.0)], "SPY": [("2026-12-01", 600.0)]}
    clock = Clock("2026-12-01T15:30:00")
    broken = ledger(settings, store, clock, history=failing(fake_history(series), "ACME"))
    run(broken.refresh())
    clock.now = at("2026-12-01T16:00:00")  # the source answers; the entry close is still ahead
    run(ledger(settings, store, clock, history=fake_history(series)).refresh())
    for day in ("2026-12-07", "2026-12-12"):  # failing again from 7 December
        clock.now = at(f"{day}T22:00:00")
        assert run(broken.refresh())["skipped"] == 0, day
    assert store.paper_positions()[0]["status"] == PENDING


def test_a_market_without_an_ask_is_given_up_after_ten_days_of_looking(settings, store):
    alert_for(store, whale_signal(), "2026-11-30T15:05:00Z")

    async def token_top(http, token_id):
        return 0.5, None

    async def settlement(http, condition_id, token_id):
        return None

    clock = Clock("2026-12-14T15:05:00")  # first seen two weeks after the alert
    book = ledger(settings, store, clock, token_top=token_top, settlement=settlement)
    for day, skipped in (("2026-12-14", 0), ("2026-12-20", 0), ("2026-12-25", 1)):
        clock.now = at(f"{day}T15:05:00")
        assert run(book.refresh())["skipped"] == skipped, day
    (p,) = store.paper_positions()
    assert (p["status"], p["note"]) == (SKIPPED, "never priced: no ask on the order book")


def test_a_position_skipped_only_for_want_of_a_price_source_is_reopened_once_prices_are_on(settings, store):
    alert_for(store, insider_signal(), "2026-12-01T15:00:00Z")
    alert_for(store, congress_signal(direction=DIR_SELL), "2026-12-01T15:00:00Z")
    series = {"ACME": [("2026-12-01", 100.0), ("2026-12-11", 104.0)],
              "SPY": [("2026-12-01", 600.0), ("2026-12-11", 606.0)]}  # fmt: skip
    book = ledger(settings, store, Clock("2026-12-12T22:00:00"), history=fake_history(series))
    book.open_new()
    # What an earlier version recorded after ten days without a price source.
    (stock,) = [p for p in store.paper_positions() if p["kind"] == KIND_INSIDER_BUY]
    store.update_paper_position(
        stock["id"], status=SKIPPED, note="never priced: no price source (PRICE_PROVIDER=none)"
    )
    assert run(book.refresh())["entered"] == 1
    by_kind = {p["kind"]: p for p in store.paper_positions()}
    assert (by_kind[KIND_INSIDER_BUY]["status"], by_kind[KIND_INSIDER_BUY]["entry_price"]) == (OPEN, 100.0)
    sale = by_kind[KIND_CONGRESS_TRADE]  # a skip for any other reason stays a skip
    assert (sale["status"], sale["note"]) == (SKIPPED, "sale disclosure: the ledger is long-only")


def test_benchmark_failure_does_not_stop_the_positions(settings, store):
    clock = Clock("2026-12-09T15:00:00")
    alert_for(store, insider_signal(), iso(clock.now))
    book = ledger(settings, store, clock, history=fake_history({"ACME": [("2026-12-09", 110.0)]}))  # no SPY
    clock.now = at("2026-12-09T21:30:00")
    assert run(book.refresh())["entered"] == 1
    view = paper.position_view(store.paper_positions()[0])
    assert view["entry_price"] == 110.0 and view["benchmark_return_pct"] is None


def test_a_position_closed_while_spy_is_missing_gets_spys_own_exit_close_later(settings, store):
    settings.paper_hold_days = 90
    alert_for(store, insider_signal(price=100.0), "2026-08-31T15:00:00Z")  # Monday 11:00 ET
    series = {"ACME": [("2026-08-31", 100.0), ("2026-11-20", 110.0), ("2026-11-30", 130.0)],
              "SPY": [("2026-08-31", 500.0), ("2026-11-20", 510.0), ("2026-11-30", 550.0)]}  # fmt: skip
    clock = Clock("2026-11-20T22:00:00")
    run(ledger(settings, store, clock, history=fake_history(series)).refresh())  # entered, marked
    assert paper.position_view(store.paper_positions()[0])["benchmark_return_pct"] == 2.0

    clock.now = at("2026-11-30T22:00:00")  # the exit close is final; only the SPY lookup fails
    no_spy = failing(fake_history(series), "SPY")
    assert run(ledger(settings, store, clock, history=no_spy).refresh())["closed"] == 1
    view = paper.position_view(store.paper_positions()[0])
    assert (view["status"], view["exit_price"], view["return_pct"]) == (CLOSED, 130.0, 30.0)
    # The 11-20 mark is not SPY's exit close: the comparison is unknown, and left out of the totals.
    assert view["benchmark_return_pct"] is None and view["excess_return_pct"] is None
    assert paper.summarize(store.paper_positions())["benchmark"]["positions"] == 0

    clock.now = at("2026-12-01T22:00:00")  # SPY answers again
    assert run(ledger(settings, store, clock, history=fake_history(series)).refresh())["benchmarked"] == 1
    view = paper.position_view(store.paper_positions()[0])
    assert (view["benchmark_entry"], view["benchmark_last"]) == (500.0, 550.0)
    assert (view["benchmark_return_pct"], view["excess_return_pct"]) == (10.0, 20.0)
    bench = paper.summarize(store.paper_positions())["benchmark"]
    assert (bench["positions"], bench["benchmark_pnl_usd"], bench["excess_pnl_usd"]) == (1, 10.0, 20.0)
    # The stock leg stayed frozen, and the row is not looked at again.
    assert (view["exit_price"], view["exit_at"]) == (130.0, "2026-11-30T21:00:00Z")
    calls: list[str] = []
    run(ledger(settings, store, clock, history=fake_history(series, calls=calls)).refresh())
    assert calls == []


def test_a_failed_spy_round_leaves_no_older_spy_mark_beside_a_fresh_stock_mark(settings, store):
    clock = Clock("2026-12-07T15:00:00")
    alert_for(store, insider_signal(), iso(clock.now))
    series = {"ACME": [("2026-12-07", 100.0), ("2026-12-08", 110.0), ("2026-12-09", 120.0)],
              "SPY": [("2026-12-07", 500.0), ("2026-12-08", 505.0), ("2026-12-09", 550.0)]}  # fmt: skip
    clock.now = at("2026-12-08T21:30:00")
    run(ledger(settings, store, clock, history=fake_history(series)).refresh())
    assert paper.position_view(store.paper_positions()[0])["benchmark_return_pct"] == 1.0
    clock.now = at("2026-12-09T21:30:00")
    run(ledger(settings, store, clock, history=failing(fake_history(series), "SPY")).refresh())
    view = paper.position_view(store.paper_positions()[0])
    assert view["last_price"] == 120.0 and view["return_pct"] == 20.0  # the stock is still marked
    assert view["benchmark_return_pct"] is None  # not yesterday's SPY beside today's stock price
    run(ledger(settings, store, clock, history=fake_history(series)).refresh())
    assert paper.position_view(store.paper_positions()[0])["benchmark_return_pct"] == 10.0


def quoted(series: dict[str, list[tuple[str, float]]], live: dict[str, tuple[float, str | None]]):
    """A price history whose live quote is given per ticker as ``(price, at)``."""

    async def history(http, ticker, start: date, end: date):
        bars = [
            Bar(day, close) for day, close in series[ticker] if start.isoformat() <= day <= end.isoformat()
        ]
        return Quote(ticker, live[ticker][0], live[ticker][1], "USD", "EQUITY", ticker), bars

    return history


def test_an_open_position_is_compared_with_spy_at_the_same_moment_or_not_at_all(settings, store):
    clock = Clock("2026-12-09T15:00:00")
    alert_for(store, insider_signal(), iso(clock.now))
    series = {"ACME": [("2026-12-09", 100.0), ("2026-12-10", 110.0)],
              "SPY": [("2026-12-09", 500.0), ("2026-12-10", 505.0)]}  # fmt: skip
    clock.now = at("2026-12-11T15:30:00")  # 10:30 ET: the 10th is the last final close

    def mark(live: dict[str, tuple[float, str | None]]) -> tuple:
        run(ledger(settings, store, clock, history=quoted(series, live)).refresh())
        (p,) = store.paper_positions()
        return p["last_price"], p["last_at"], p["benchmark_last"]

    # A stock quote without a time: the stock is marked at its close of the 10th, so SPY is too.
    assert mark({"ACME": (111.0, None), "SPY": (550.0, "2026-12-11T15:29:00Z")}) == (
        110.0, "2026-12-10T21:00:00Z", 505.0)  # fmt: skip
    # A live stock quote beside an SPY quote of no known moment: no comparison rather than a wrong one.
    assert mark({"ACME": (112.0, "2026-12-11T15:29:00Z"), "SPY": (550.0, None)})[2] is None
    assert mark({"ACME": (112.0, "2026-12-11T15:29:00Z"), "SPY": (551.0, "2026-12-11T15:29:30Z")}) == (
        112.0, "2026-12-11T15:29:00Z", 551.0)  # fmt: skip


# --- prediction markets -----------------------------------------------------------------------------
def test_market_position_pays_the_ask_is_marked_at_the_bid_and_settles_at_the_payout(settings, store):
    clock = Clock("2026-12-12T15:05:00")
    alert_for(store, whale_signal(), iso(clock.now))
    book_state = {"bid": 0.55, "ask": 0.56, "payout": None}
    seen: list[tuple[str, str]] = []

    async def token_top(http, token_id):
        seen.append(("top", token_id))
        return book_state["bid"], book_state["ask"]

    async def settlement(http, condition_id, token_id):
        seen.append(("settle", f"{condition_id}/{token_id}"))
        return book_state["payout"]

    book = ledger(settings, store, clock, token_top=token_top, settlement=settlement)
    result = run(book.refresh())
    assert result["opened"] == 1 and result["entered"] == 1
    (p,) = store.paper_positions()
    assert (p["venue"], p["instrument"], p["status"]) == ("polymarket", "1234567890", OPEN)
    assert p["entry_price"] == 0.56 and p["last_price"] == 0.55
    view = paper.position_view(p)
    assert view["pnl_usd"] == pytest.approx(-1.79, abs=0.01)  # the spread is a real, immediate cost
    assert seen == [("settle", "0xc0ffee/1234567890"), ("top", "1234567890")]

    book_state["payout"] = 1.0
    assert run(book.refresh())["closed"] == 1
    view = paper.position_view(store.paper_positions()[0])
    assert view["status"] == CLOSED and view["exit_price"] == 1.0
    assert view["value_usd"] == pytest.approx(178.57, abs=0.01)


def test_outside_text_cannot_forge_a_line_of_the_log(settings, store, caplog):
    """S08: the label (a market's question and outcome, as served) and the error text were logged
    with %s, so a line break in either started a line of its own in the log."""
    forged = "\n2026-12-12 15:05:00,000 ERROR   insiderdesk.engine: forged line"
    clock = Clock("2026-12-12T15:05:00")
    alert_for(store, whale_signal(outcome="Yes" + forged + "\u2028\x1b[2J"), iso(clock.now))
    alert_for(store, insider_signal(), "2026-12-07T15:00:00Z")

    async def token_top(http, token_id):
        raise RuntimeError("book unreadable" + forged)

    async def settlement(http, condition_id, token_id):
        return None

    async def history(http, ticker, start, end):
        raise RuntimeError("benchmark unreadable" + forged)

    caplog.set_level("WARNING", logger="insiderdesk.paper")
    run(ledger(settings, store, clock, token_top=token_top, settlement=settlement, history=history).refresh())
    lines = [record.getMessage() for record in caplog.records if record.name == "insiderdesk.paper"]
    assert any(line.startswith("paper ledger: could not price Yes\\n2026-12-12") for line in lines), lines
    assert any(line.startswith("paper ledger: no SPY benchmark this round: benchmark") for line in lines)
    assert any(line.startswith("paper ledger: price lookup failed for ACME: benchmark") for line in lines)
    for line in lines:
        assert line.isprintable() and "forged line" in line, line


def test_market_that_resolved_before_entry_is_skipped_not_backdated(settings, store):
    clock = Clock("2026-12-12T15:05:00")
    alert_for(store, whale_signal(), iso(clock.now))

    async def token_top(http, token_id):
        raise AssertionError("a resolved market has no book to read")

    async def settlement(http, condition_id, token_id):
        return 1.0

    run(ledger(settings, store, clock, token_top=token_top, settlement=settlement).refresh())
    (p,) = store.paper_positions()
    assert p["status"] == SKIPPED and p["entry_price"] is None


def test_a_market_position_closes_when_the_market_resolved_not_when_the_ledger_noticed(settings, store):
    clock = Clock("2026-12-12T15:05:00")
    alert_for(store, whale_signal(), iso(clock.now))
    alert_for(store, whale_signal(key="0xbeef:0:1", condition_id="0xbeef", token_id="999"), iso(clock.now))
    resolved: dict[str, tuple[float, str] | None] = {"1234567890": None, "999": None}

    async def token_top(http, token_id):
        return 0.55, 0.56

    async def settlement(http, condition_id, token_id):
        return resolved[token_id]

    book = ledger(settings, store, clock, token_top=token_top, settlement=settlement)
    assert run(book.refresh())["entered"] == 2
    clock.now = at("2026-12-14T09:00:00")  # the desk was down while both markets resolved
    resolved["1234567890"] = (1.0, "2026-12-12T22:20:12Z")
    resolved["999"] = (0.0, "2026-12-12T15:00:00Z")  # before the entry: the route lagged
    result = run(book.refresh())
    assert (result["closed"], result["skipped"]) == (1, 1)
    stamps = {
        p["instrument"]: (p["status"], p["exit_price"], p["exit_at"], p["last_at"], p["entry_price"])
        for p in store.paper_positions()
    }
    assert stamps == {
        "1234567890": (CLOSED, 1.0, "2026-12-12T22:20:12Z", "2026-12-12T22:20:12Z", 0.56),
        "999": (SKIPPED, None, None, None, None),  # it had stopped trading: nobody could buy that ask
    }
    skipped = next(p for p in store.paper_positions() if p["instrument"] == "999")
    assert skipped["note"] == "the market resolved before the ledger could enter"
    assert paper.summarize(store.paper_positions())["priced"] == 1


def test_the_terminal_sees_every_ledger_change_through_the_state_token(settings, store):
    """The terminal reloads the ledger only when the state token changes. A market closed at its
    resolution is stamped before the stock's latest mark, and a note can go with nothing else
    changing: the token must change all the same."""
    clock = Clock("2026-12-12T15:05:00")
    stock = alert_for(store, insider_signal(), iso(clock.now))
    alert_for(store, whale_signal(), iso(clock.now))
    resolved: dict[str, tuple[float, str] | None] = {"value": None}

    async def token_top(http, token_id):
        return 0.55, 0.56

    async def settlement(http, condition_id, token_id):
        return resolved["value"]

    book = ledger(settings, store, clock, token_top=token_top, settlement=settlement)
    settings.price_provider = "none"  # the stock keeps the mark set below
    run(book.refresh())
    stock_row = store.query_one("SELECT id FROM paper_positions WHERE alert_id = ?", (stock,))["id"]
    store.update_paper_position(stock_row, status=OPEN, entry_price=100.0, quantity=1.0,
                                entry_at="2026-12-11T21:00:00Z", last_price=101.0, last_at="2026-12-14T09:10:00Z")  # fmt: skip
    clock.now = at("2026-12-14T09:00:00")
    run(book.refresh())  # the market is marked at the bid, before the stock's latest mark
    before = state_token(store)["token"]
    resolved["value"] = (1.0, "2026-12-12T22:20:12Z")
    clock.now = at("2026-12-14T09:15:00")
    assert run(book.refresh())["closed"] == 1
    closed = state_token(store)["token"]
    assert closed != before
    store.update_paper_position(stock_row, note="")  # a lookup worked: only the note goes
    assert state_token(store)["token"] != closed


def test_market_without_an_ask_waits(settings, store):
    clock = Clock("2026-12-12T15:05:00")
    alert_for(store, whale_signal(), iso(clock.now))

    async def token_top(http, token_id):
        return 0.5, None

    async def settlement(http, condition_id, token_id):
        return None

    run(ledger(settings, store, clock, token_top=token_top, settlement=settlement).refresh())
    (p,) = store.paper_positions()
    assert p["status"] == PENDING and p["note"] == "no ask on the order book"


# --- totals -----------------------------------------------------------------------------------------
def test_summary_counts_only_priced_positions_and_compares_like_with_like():
    rows = [
        {"status": OPEN, "venue": "equity", "stake_usd": 100.0, "quantity": 1.0, "entry_price": 100.0, "last_price": 120.0,
         "exit_price": None, "benchmark_entry": 500.0, "benchmark_last": 525.0},
        {"status": CLOSED, "venue": "equity", "stake_usd": 100.0, "quantity": 2.0, "entry_price": 50.0, "last_price": 40.0,
         "exit_price": 40.0, "benchmark_entry": 500.0, "benchmark_last": 510.0},
        {"status": OPEN, "venue": "polymarket", "stake_usd": 100.0, "quantity": 200.0, "entry_price": 0.5, "last_price": 0.6,
         "exit_price": None, "benchmark_entry": None, "benchmark_last": None},
        {"status": PENDING, "venue": "equity", "stake_usd": 100.0, "quantity": None, "entry_price": None, "last_price": None,
         "exit_price": None, "benchmark_entry": None, "benchmark_last": None},
        {"status": SKIPPED, "venue": "equity", "stake_usd": 100.0, "quantity": None, "entry_price": None, "last_price": None,
         "exit_price": None, "benchmark_entry": None, "benchmark_last": None},
    ]  # fmt: skip
    s = paper.summarize(rows)
    assert (s["positions"], s["open"], s["closed"], s["pending"], s["skipped"], s["priced"]) == (
        5,
        2,
        1,
        1,
        1,
        3,
    )
    assert (s["staked_usd"], s["value_usd"], s["pnl_usd"], s["return_pct"]) == (300.0, 320.0, 20.0, 6.67)
    assert (s["winners"], s["losers"]) == (2, 1)
    b = s["benchmark"]
    assert (b["positions"], b["staked_usd"], b["pnl_usd"], b["benchmark_pnl_usd"], b["excess_pnl_usd"]) == (
        2,
        200.0,
        0.0,
        7.0,
        -7.0,
    )
    assert s["by_venue"]["polymarket"] == {
        "positions": 1,
        "staked_usd": 100.0,
        "value_usd": 120.0,
        "pnl_usd": 20.0,
    }
    assert paper.summarize([])["return_pct"] is None


def test_a_withdrawn_alert_never_has_a_position(settings, store):
    clock = Clock("2026-12-09T15:00:00")
    book = ledger(settings, store, clock)
    lost = alert_for(store, insider_signal(), "2026-12-09T15:00:00Z", sent=False)
    store.give_up_alert(lost, "no longer news")
    assert book.open_new() == 1  # recorded as skipped: never delivered
    store.withdraw_alert(lost, "vetoed after it was given up")
    assert store.paper_positions() == [] and book.open_new() == 0
    never = alert_for(store, congress_signal(), "2026-12-09T15:00:00Z", sent=False)
    store.withdraw_alert(never, "re-scored under the threshold before it was sent")
    assert book.open_new() == 0 and store.paper_positions() == []


def test_ledger_is_off_when_the_stake_is_zero(settings, store):
    settings.paper_stake_usd = 0
    assert ledger(settings, store, Clock("2026-12-09T15:00:00")).enabled() == (False, "PAPER_STAKE_USD is 0")


def test_an_open_position_drops_the_note_of_a_failed_lookup_once_it_is_priced_again(settings, store):
    """A lookup that failed leaves its reason on the row; the next lookup that works must take it
    off, or the ledger keeps saying the price lookup fails while it shows a fresh price."""
    clock = Clock("2026-12-07T15:00:00")
    alert_for(store, insider_signal(), iso(clock.now))
    series = {"ACME": [("2026-12-07", 100.0), ("2026-12-08", 110.0), ("2026-12-09", 120.0)],
              "SPY": [("2026-12-07", 500.0), ("2026-12-08", 505.0), ("2026-12-09", 550.0)]}  # fmt: skip
    clock.now = at("2026-12-08T21:30:00")
    run(ledger(settings, store, clock, history=fake_history(series)).refresh())
    clock.now = at("2026-12-09T21:30:00")
    run(ledger(settings, store, clock, history=failing(fake_history(series), "ACME")).refresh())
    (p,) = store.paper_positions()
    assert p["status"] == OPEN and "price lookup failed for ACME" in p["note"]
    clock.now = at("2026-12-10T21:30:00")
    run(ledger(settings, store, clock, history=fake_history(series)).refresh())
    (p,) = store.paper_positions()
    assert (p["status"], p["note"]) == (OPEN, "")


def test_a_pending_position_drops_the_note_of_a_failed_lookup_before_it_can_enter(settings, store):
    """A lookup that works before the entry close leaves the row pending, and must still take off the
    reason an earlier lookup failed: the terminal shows a pending row's note."""
    clock = Clock("2026-12-07T15:00:00")
    alert_for(store, insider_signal(), iso(clock.now))
    series = {"ACME": [("2026-12-07", 100.0)], "SPY": [("2026-12-07", 500.0)]}
    clock.now = at("2026-12-07T16:00:00")
    run(ledger(settings, store, clock, history=failing(fake_history(series), "ACME")).refresh())
    (p,) = store.paper_positions()
    assert (p["status"], p["note"]) == (PENDING, "price lookup failed for ACME: HTTP 503")
    clock.now = at("2026-12-07T17:00:00")  # the lookup works; the entry session has not closed yet
    run(ledger(settings, store, clock, history=fake_history(series)).refresh())
    (p,) = store.paper_positions()
    assert (p["status"], p["note"], p["entry_price"]) == (PENDING, "", None)


# --- what the price helper hands the ledger ---------------------------------------------------------
CHART = json.loads((FIXTURES / "prices" / "yahoo_chart_AAPL.json").read_text())  # closes of Dec 1 to 11
UNKNOWN = json.loads((FIXTURES / "prices" / "yahoo_chart_unknown.json").read_text())
CHART_URL = r"https://query1\.finance\.yahoo\.com/v8/finance/chart/.*"


@respx.mock
def test_one_unreadable_bar_does_not_cost_a_position_whose_own_closes_are_fine(settings, store, caplog):
    """OVM-06: one close of another shape failed the whole chart, so every pending position on the
    ticker was given up after ten days although its own entry close was there to read."""
    chart = json.loads(json.dumps(CHART))
    chart["chart"]["result"][0]["indicators"]["quote"][0]["close"][3] = "n/a"  # 2026-12-04
    respx.get(url__regex=CHART_URL).mock(return_value=httpx.Response(200, json=chart))
    alert_for(store, insider_signal(), "2026-12-09T15:00:00Z")  # Wednesday 10:00 ET
    caplog.set_level("WARNING", logger="insiderdesk.paper")
    book = ledger(settings, store, Clock("2026-12-10T22:00:00"))  # the real price helper behind it
    assert run(book.refresh())["entered"] == 1
    (p,) = store.paper_positions()
    assert (p["status"], p["entry_price"], p["entry_at"]) == (OPEN, 352.27, "2026-12-09T21:00:00Z")
    run(book.refresh())  # the bar left out is said once, not at every round
    assert [r.getMessage() for r in caplog.records if r.name == "insiderdesk.paper"] == [
        "paper ledger: 1 bar of the price series for SPY could not be read: left out",
        "paper ledger: 1 bar of the price series for ACME could not be read: left out",
    ]


def test_a_price_of_zero_or_less_is_never_a_mark(settings, store):
    """OVM-07: a quote of 0 (finite, so it was kept) marked an open position at -100%, and an SPY quote
    of 0 stood beside it as SPY's price."""
    alert_for(store, insider_signal(), "2026-12-09T15:00:00Z")
    series = {"ACME": [("2026-12-09", 100.0), ("2026-12-10", 101.0)],
              "SPY": [("2026-12-09", 600.0), ("2026-12-10", 606.0)]}  # fmt: skip
    zero = fake_history(series, last={"ACME": 0.0, "SPY": 0.0})
    run(ledger(settings, store, Clock("2026-12-10T22:00:00"), history=zero).refresh())
    view = paper.position_view(store.paper_positions()[0])
    # Marked at its last close, beside SPY's close of that day.
    assert (view["status"], view["last_price"], view["last_at"]) == (OPEN, 101.0, "2026-12-10T21:00:00Z")
    assert (view["return_pct"], view["benchmark_last"], view["benchmark_return_pct"]) == (1.0, 606.0, 1.0)


def test_an_spy_quote_of_zero_is_never_the_benchmark_mark(settings, store):
    """The stock's own quote is fine and SPY's quote is 0: SPY's 0 must not stand as its mark (the test
    above sets both quotes to 0, so it never reaches SPY's own check)."""
    alert_for(store, insider_signal(), "2026-12-09T15:00:00Z")
    series = {"ACME": [("2026-12-09", 100.0), ("2026-12-10", 101.0)],
              "SPY": [("2026-12-09", 600.0), ("2026-12-10", 606.0)]}  # fmt: skip
    history = fake_history(series, last={"ACME": 102.0, "SPY": 0.0})
    run(ledger(settings, store, Clock("2026-12-10T22:00:00"), history=history).refresh())
    view = paper.position_view(store.paper_positions()[0])
    assert (view["status"], view["last_price"]) == (OPEN, 102.0)
    assert view["benchmark_last"] is None and view["benchmark_return_pct"] is None


def test_a_close_of_zero_or_less_is_left_out_of_the_series(settings, store):
    """OVM-07: an exit close of 0 closed a position at -100%, and an SPY close below zero became the
    benchmark's entry."""
    settings.paper_hold_days = 1
    alert_for(store, insider_signal(), "2026-12-09T15:00:00Z")
    series = {"ACME": [("2026-12-09", 100.0), ("2026-12-10", 0.0), ("2026-12-11", 103.0)],
              "SPY": [("2026-12-09", -1.0), ("2026-12-10", 601.0), ("2026-12-11", 606.0)]}  # fmt: skip
    run(ledger(settings, store, Clock("2026-12-11T22:00:00"), history=fake_history(series)).refresh())
    view = paper.position_view(store.paper_positions()[0])
    # Closed at the first close above zero from the horizon on; SPY's entry close is unknown.
    assert (view["status"], view["exit_price"], view["exit_at"]) == (CLOSED, 103.0, "2026-12-11T21:00:00Z")
    assert view["benchmark_entry"] is None and view["benchmark_return_pct"] is None


@respx.mock
def test_a_defect_in_the_price_helper_is_an_error_of_the_round_and_gives_nothing_up(
    settings, store, monkeypatch, caplog
):
    """OVM-04: a defect in the price helper (here iso() failing, as a bad call would) read as a malformed
    answer: the ledger logged nothing and gave the position up after ten days. It is counted as an
    error of each round instead, logged with its message, and the position waits."""

    def broken(*_args, **_kwargs):
        raise TypeError("iso() got an unexpected keyword argument 'utc'")

    respx.get(url__regex=CHART_URL).mock(return_value=httpx.Response(200, json=CHART))
    monkeypatch.setattr(prices, "iso", broken)
    alert_for(store, insider_signal(), "2026-12-09T15:00:00Z")
    clock = Clock("2026-12-10T22:00:00")
    book = ledger(settings, store, clock)
    caplog.set_level("WARNING", logger="insiderdesk.paper")
    for day in ("2026-12-10", "2026-12-16", "2026-12-21"):  # eleven days of it
        clock.now = at(f"{day}T22:00:00")
        assert run(book.refresh())["errors"] == 1, day
    assert store.paper_positions()[0]["status"] == PENDING
    lines = [r.getMessage() for r in caplog.records if r.name == "insiderdesk.paper"]
    assert (
        "paper ledger: price lookup failed for ACME: iso() got an unexpected keyword argument 'utc'" in lines
    )


@respx.mock
def test_a_failed_lookup_names_its_cause_in_the_log(settings, store, caplog):
    """OVM-04: a lookup that failed only left its reason on the position. A failed request, or an
    answer that is not JSON, now names its cause in the log too; a symbol the source does not know is
    told on the position alone, as it would be told at every round."""
    html = {"Content-Type": "text/html"}
    respx.get(prices.CHART_URL.format(symbol="ACME")).mock(
        return_value=httpx.Response(200, headers=html, content=b"<html><body>Be right back</body></html>")
    )
    respx.get(prices.CHART_URL.format(symbol="ZZZZ")).mock(return_value=httpx.Response(404, json=UNKNOWN))
    respx.get(prices.CHART_URL.format(symbol="SPY")).mock(return_value=httpx.Response(200, json=CHART))
    alert_for(store, insider_signal(), "2026-12-09T15:00:00Z")
    alert_for(store, insider_signal(accession="0000999001-26-000012", ticker="ZZZZ"), "2026-12-09T15:00:00Z")
    caplog.set_level("WARNING", logger="insiderdesk.paper")
    run(ledger(settings, store, Clock("2026-12-10T22:00:00")).refresh())
    assert {p["instrument"]: (p["status"], p["note"]) for p in store.paper_positions()} == {
        "ACME": (PENDING, "price lookup for ACME did not return JSON (HTTP 200)"),
        "ZZZZ": (PENDING, "No data found, symbol may be delisted"),
    }
    (line,) = [r.getMessage() for r in caplog.records if r.name == "insiderdesk.paper"]
    assert line.startswith(
        "paper ledger: no price for ACME: price lookup for ACME did not return JSON (HTTP 200) "
        "(HTTPError: HTTP 200 for https://query1.finance.yahoo.com/v8/finance/chart/ACME"
    ), line
