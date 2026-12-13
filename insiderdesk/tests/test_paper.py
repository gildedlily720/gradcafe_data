"""The paper ledger: entry at a price a reader could actually get, honest marks, no flattering."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from factories import congress_signal, insider_signal, whale_signal
from helpers import no_sleep, run
from insiderdesk import paper
from insiderdesk.http import Http
from insiderdesk.models import DIR_SELL
from insiderdesk.paper import CLOSED, OPEN, PENDING, SKIPPED, Ledger
from insiderdesk.sources.prices import Bar, PriceError, Quote
from insiderdesk.timeutil import iso

UTC = timezone.utc


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class Clock:
    def __init__(self, start: str):
        self.now = at(start)

    def __call__(self) -> datetime:
        return self.now


def alert_for(store, signal, created_at: str) -> int:
    signal_id, _ = store.upsert_signal(signal)
    alert_id, _ = store.create_alert(
        signal_id, kind=signal.kind, subject=signal.subject, score=90.0, brief="x"
    )
    store.execute("UPDATE alerts SET created_at = ? WHERE id = ?", (created_at, alert_id))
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
    clock.now = at("2026-12-12T15:00:00")  # eleven days later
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


def test_benchmark_failure_does_not_stop_the_positions(settings, store):
    clock = Clock("2026-12-09T15:00:00")
    alert_for(store, insider_signal(), iso(clock.now))
    book = ledger(settings, store, clock, history=fake_history({"ACME": [("2026-12-09", 110.0)]}))  # no SPY
    clock.now = at("2026-12-09T21:30:00")
    assert run(book.refresh())["entered"] == 1
    view = paper.position_view(store.paper_positions()[0])
    assert view["entry_price"] == 110.0 and view["benchmark_return_pct"] is None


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


def test_ledger_is_off_when_the_stake_is_zero(settings, store):
    settings.paper_stake_usd = 0
    assert ledger(settings, store, Clock("2026-12-09T15:00:00")).enabled() == (False, "PAPER_STAKE_USD is 0")
