from __future__ import annotations

import json
import re
from datetime import date

import httpx
import pytest
import respx

from helpers import FIXTURES, no_sleep, run
from insiderdesk.http import Http
from insiderdesk.sources import prices

AAPL = json.loads((FIXTURES / "prices" / "yahoo_chart_AAPL.json").read_text())
UNKNOWN = json.loads((FIXTURES / "prices" / "yahoo_chart_unknown.json").read_text())


def test_parse_chart_reads_quote_and_bars_in_exchange_time():
    quote, bars = prices.parse_chart(AAPL)
    assert (quote.symbol, quote.price, quote.currency, quote.instrument_type) == (
        "AAPL",
        338.65,
        "USD",
        "EQUITY",
    )
    assert quote.at == "2026-12-11T21:00:01Z" and quote.name == "Apple Inc." and not quote.is_fund
    assert [b.day for b in bars] == [
        "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09",
        "2026-12-10", "2026-12-11",
    ]  # fmt: skip
    assert bars[0].close == 351.19 and bars[-1].close == 338.65


def test_parse_chart_errors_are_explicit():
    with pytest.raises(prices.PriceError, match="No data found"):
        prices.parse_chart(UNKNOWN)
    with pytest.raises(prices.PriceError):
        prices.parse_chart({"chart": {"result": [], "error": None}})
    with pytest.raises(prices.PriceError):
        prices.parse_chart("<html>")


def _result(payload):
    return payload["chart"]["result"][0]


def _quote(payload):
    return _result(payload)["indicators"]["quote"][0]


def _malformed(why: str) -> str:
    return "^" + re.escape(f"price response is malformed ({why})") + "$"


@pytest.mark.parametrize(
    "change, why",
    [
        (lambda p: p["chart"].update(result={"0": _result(p)}), "its result is not a list of objects"),
        (lambda p: p["chart"].update(result=["AAPL"]), "its result is not a list of objects"),
        (lambda p: _result(p).update(meta=["AAPL"]), "its meta is not an object"),
        (lambda p: _result(p)["meta"].update(gmtoffset="minus five"), "its offset from UTC is not a number of seconds"),
        (lambda p: _result(p)["meta"].update(gmtoffset=True), "its offset from UTC is not a number of seconds"),
        (lambda p: _result(p)["meta"].update(gmtoffset=10**20), "its offset from UTC is not a number of seconds"),
        (lambda p: _result(p).update(indicators=["quote"]), "its indicators are not an object"),
        (lambda p: _result(p)["indicators"].update(quote="close"), "its quotes are not a list of objects"),
        (lambda p: _result(p)["indicators"].update(quote=["close"]), "its quotes are not a list of objects"),
        (lambda p: _result(p).update(timestamp="abc"), "its times or closes are not a list"),
        (lambda p: _quote(p).update(close={"0": 351.19}), "its times or closes are not a list"),
        (lambda p: _quote(p).update(close=["abc"] * 9), "none of its bars can be read"),
        (lambda p: _result(p).update(timestamp=[10**20] * 9), "none of its bars can be read"),  # OverflowError
        (lambda p: _result(p).update(timestamp=[10**18] * 9), "none of its bars can be read"),  # OSError
        (lambda p: _result(p).update(timestamp=[10**12] * 9), "none of its bars can be read"),  # ValueError
    ],
    ids=[
        "result", "result item", "meta", "gmtoffset", "gmtoffset true", "gmtoffset huge", "indicators", "quote",
        "quote item", "timestamps", "closes", "every close", "every stamp huge", "every stamp out of range",
        "every stamp past 9999",
    ],
)  # fmt: skip
def test_a_chart_with_parts_of_another_shape_is_a_price_error(change, why):
    """ValueError, TypeError and AttributeError escaped parse_chart, so the paper ledger counted a ticker
    whose chart came back malformed as an error at every round and never gave its position up. The
    reason is told in fixed words: nothing the server sent is copied into it."""
    payload = json.loads(json.dumps(AAPL))
    change(payload)
    with pytest.raises(prices.PriceError, match=_malformed(why)):
        prices.parse_chart(payload)


ALL_DAYS = [
    "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09",
    "2026-12-10", "2026-12-11",
]  # fmt: skip


@pytest.mark.parametrize(
    "series, value",
    [
        ("close", "abc"), ("close", {}), ("close", [345.87]), ("close", "345.87"), ("close", True), ("close", 0),
        ("close", -5.0), ("close", float("nan")), ("close", 10**400), ("stamp", "x"), ("stamp", "1796394600"),
        ("stamp", True), ("stamp", -1), ("stamp", 10**12), ("stamp", 10**18), ("stamp", 10**20),
        ("stamp", float("inf")),
    ],
)  # fmt: skip
def test_one_bar_that_cannot_be_read_is_left_out_and_counted(series, value):
    """OVM-06/OVM-07: one such bar failed the whole chart (a close of "abc", say), so the paper ledger gave
    up positions whose own closes were fine; or it was taken as a price (0, true, "345.87")."""
    payload = json.loads(json.dumps(AAPL))
    (_result(payload)["timestamp"] if series == "stamp" else _quote(payload)["close"])[3] = value
    quote, bars = prices.parse_chart(payload)
    assert [b.day for b in bars] == [day for day in ALL_DAYS if day != "2026-12-04"]
    assert quote.unread_bars == 1 and quote.price == 338.65


@pytest.mark.parametrize(
    "price", ["338.65", "n/a", True, 0, -5, float("-inf"), [338.65], {"raw": 338.65}, 10**400]
)
def test_a_price_that_is_not_a_number_above_zero_is_left_out(price):
    """OVM-07: 0 and -5 were kept as the price, and true as 1.0; the paper ledger marked a position at
    them (-100% at 0)."""
    payload = json.loads(json.dumps(AAPL))
    _result(payload)["meta"]["regularMarketPrice"] = price
    quote, bars = prices.parse_chart(payload)
    assert quote.price is None and quote.at == "2026-12-11T21:00:01Z" and len(bars) == 9


@pytest.mark.parametrize("stamp", [{"at": 1}, "1797022801", True, 0, -1, 10**18, float("nan")])
def test_a_market_time_that_no_date_can_hold_is_left_out(stamp):
    payload = json.loads(json.dumps(AAPL))
    _result(payload)["meta"]["regularMarketTime"] = stamp
    quote, bars = prices.parse_chart(payload)
    assert quote.at is None and quote.price == 338.65 and len(bars) == 9


def test_names_and_types_that_are_not_text_are_left_out():
    """An instrument type of another shape is no fund evidence (is_fund raised on a list)."""
    payload = json.loads(json.dumps(AAPL))
    _result(payload)["meta"].update(
        instrumentType=["ETF"], currency=840, longName={"en": "x"}, symbol=["AAPL"]
    )
    quote, _ = prices.parse_chart(payload)
    assert (quote.instrument_type, quote.is_fund, quote.currency) == (None, False, None)
    assert (quote.name, quote.symbol) == ("Apple Inc.", "")  # the short name stands in


def test_a_defect_in_this_code_is_not_taken_for_a_malformed_answer(monkeypatch):
    """OVM-04: the whole reading sat inside one broad try, so a bad call (a TypeError of the code itself)
    read as "price response is malformed", and the paper ledger gave every pending position up
    without a word in the log."""

    def broken(*_args, **_kwargs):
        raise TypeError("iso() got an unexpected keyword argument 'utc'")

    monkeypatch.setattr(prices, "iso", broken)
    with pytest.raises(TypeError, match="unexpected keyword"):
        prices.parse_chart(AAPL)


def test_a_close_or_a_price_that_is_no_finite_number_is_left_out():
    """JSON text may hold NaN and Infinity, which json.loads reads as floats."""
    payload = json.loads(json.dumps(AAPL))
    closes = _result(payload)["indicators"]["quote"][0]["close"]
    closes[3], closes[4] = float("nan"), float("inf")
    _result(payload)["meta"]["regularMarketPrice"] = float("nan")
    quote, bars = prices.parse_chart(json.loads(json.dumps(payload)))
    assert quote.price is None and quote.unread_bars == 2
    assert len(bars) == 7 and {"2026-12-04", "2026-12-07"}.isdisjoint(b.day for b in bars)


def test_unsettled_sessions_are_skipped():
    payload = json.loads(json.dumps(AAPL))
    payload["chart"]["result"][0]["indicators"]["quote"][0]["close"][3] = None
    quote, bars = prices.parse_chart(payload)
    assert "2026-12-04" not in [b.day for b in bars] and len(bars) == 8
    assert quote.unread_bars == 0  # no close yet is no unreadable one
    _quote(payload)["close"] = [None] * 9  # not one settled session: no bar, and no error
    assert prices.parse_chart(payload)[1] == []


def test_close_lookups_skip_weekends():
    _, bars = prices.parse_chart(AAPL)
    assert prices.close_on_or_before(bars, "2026-12-06").day == "2026-12-04"  # Sunday -> Friday
    assert prices.close_on_or_after(bars, "2026-12-05").day == "2026-12-07"  # Saturday -> Monday
    assert prices.close_on_or_before(bars, "2026-11-01") is None
    assert prices.close_on_or_after(bars, "2027-01-01") is None


@pytest.mark.parametrize("ticker, symbol", [("brk.b", "BRK-B"), ("BF/B", "BF-B"), (" msft ", "MSFT")])
def test_yahoo_symbol(ticker, symbol):
    assert prices.yahoo_symbol(ticker) == symbol


@respx.mock
def test_history_requests_the_window_and_filters_bars(settings, store):
    route = respx.get("https://query1.finance.yahoo.com/v8/finance/chart/BRK-B").mock(
        return_value=httpx.Response(200, json=AAPL)
    )

    async def go():
        async with Http(settings, store, sleep=no_sleep) as http:
            return await prices.history(http, "BRK.B", date(2026, 12, 3), date(2026, 12, 8))

    quote, bars = run(go())
    assert [b.day for b in bars] == ["2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08"]
    params = route.calls.last.request.url.params
    assert params["interval"] == "1d" and int(params["period1"]) < int(params["period2"])
    assert route.calls.last.request.headers["user-agent"] == settings.user_agent


@respx.mock
def test_unknown_symbol_and_server_errors_raise_price_error(settings, store):
    respx.get("https://query1.finance.yahoo.com/v8/finance/chart/NOPE").mock(
        return_value=httpx.Response(404, json=UNKNOWN)
    )
    respx.get("https://query1.finance.yahoo.com/v8/finance/chart/DOWN").mock(return_value=httpx.Response(500))

    async def go(ticker):
        async with Http(settings, store, sleep=no_sleep) as http:
            return await prices.history(http, ticker, date(2026, 12, 1), date(2026, 12, 8))

    with pytest.raises(prices.PriceError, match="No data found"):
        run(go("NOPE"))
    with pytest.raises(prices.PriceError, match="HTTP 500"):
        run(go("DOWN"))
    with pytest.raises(prices.PriceError, match="before start"):
        run(prices.history(None, "X", date(2026, 12, 8), date(2026, 12, 1)))  # type: ignore[arg-type]


@respx.mock
def test_an_answer_that_is_not_json_is_a_price_error(settings, store):
    """R5H-04: Response.json raises HTTPError, not ValueError, so a 404 page in HTML (or a JSON one cut
    short because it came too slowly) escaped history as HTTPError: the paper ledger counted it as an
    error at every round instead of starting the clock that gives a position up after ten days."""
    html = {"Content-Type": "text/html"}
    respx.get("https://query1.finance.yahoo.com/v8/finance/chart/GONE").mock(
        return_value=httpx.Response(404, headers=html, content=b"<html><body>Not Found</body></html>")
    )
    respx.get("https://query1.finance.yahoo.com/v8/finance/chart/ODD").mock(
        return_value=httpx.Response(200, headers=html, content=b"<html><body>Be right back</body></html>")
    )

    async def go(ticker):
        async with Http(settings, store, sleep=no_sleep) as http:
            return await prices.history(http, ticker, date(2026, 12, 1), date(2026, 12, 8))

    with pytest.raises(prices.PriceError, match=r"GONE did not return JSON \(HTTP 404\)"):
        run(go("GONE"))
    with pytest.raises(prices.PriceError, match=r"ODD did not return JSON \(HTTP 200\)"):
        run(go("ODD"))


@respx.mock
def test_an_answer_nested_too_deeply_to_read_is_a_price_error(settings, store):
    """json.loads raises RecursionError, not ValueError, for an array nested a hundred thousand deep."""
    respx.get("https://query1.finance.yahoo.com/v8/finance/chart/DEEP").mock(
        return_value=httpx.Response(200, headers={"Content-Type": "application/json"}, content=b"[" * 100_000)
    )

    async def go():
        async with Http(settings, store, sleep=no_sleep) as http:
            return await prices.history(http, "DEEP", date(2026, 12, 1), date(2026, 12, 8))

    with pytest.raises(prices.PriceError, match=r"DEEP did not return JSON \(HTTP 200\)"):
        run(go())


def test_a_chart_with_no_readable_bar_keeps_what_its_meta_says():
    """No close can be read, but the meta still names the instrument: the error carries the quote, so
    CONGRESS RADAR can still recognise a fund."""
    payload = json.loads((FIXTURES / "prices" / "yahoo_chart_AAPL.json").read_text())
    _result(payload)["meta"]["instrumentType"] = "ETF"
    _quote(payload).update(close=[0] * len(_quote(payload)["close"]))
    with pytest.raises(prices.UnreadableSeries, match=r"none of its bars can be read") as caught:
        prices.parse_chart(payload)
    assert isinstance(caught.value, prices.PriceError)
    assert (caught.value.quote.instrument_type, caught.value.quote.is_fund) == ("ETF", True)
