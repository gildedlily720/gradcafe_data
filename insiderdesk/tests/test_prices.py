from __future__ import annotations

import json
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


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p["chart"].update(result={"0": _result(p)}),
        lambda p: _result(p).update(meta=["AAPL"]),
        lambda p: _result(p)["meta"].update(gmtoffset="minus five"),
        lambda p: _result(p)["meta"].update(regularMarketTime={"at": 1}),
        lambda p: _result(p)["meta"].update(regularMarketPrice="n/a"),
        lambda p: _result(p).update(timestamp="abc"),
        lambda p: _result(p).update(timestamp=[10**20] * 9),
        lambda p: _result(p)["indicators"].update(quote="close"),
        lambda p: _result(p)["indicators"]["quote"][0].update(close=["abc"] * 9),
    ],
    ids=["result", "meta", "gmtoffset", "time", "price", "timestamps", "huge stamp", "quote", "close"],
)
def test_a_chart_with_fields_of_another_shape_is_a_price_error(change):
    """ValueError, TypeError and AttributeError escaped parse_chart, so the paper ledger counted a ticker
    whose chart came back malformed as an error at every round and never gave its position up."""
    payload = json.loads(json.dumps(AAPL))
    change(payload)
    with pytest.raises(prices.PriceError, match=r"price response is malformed \("):
        prices.parse_chart(payload)


def test_a_close_or_a_price_that_is_no_finite_number_is_left_out():
    """JSON text may hold NaN and Infinity, which json.loads reads as floats."""
    payload = json.loads(json.dumps(AAPL))
    closes = _result(payload)["indicators"]["quote"][0]["close"]
    closes[3], closes[4] = float("nan"), float("inf")
    _result(payload)["meta"]["regularMarketPrice"] = float("nan")
    quote, bars = prices.parse_chart(json.loads(json.dumps(payload)))
    assert quote.price is None
    assert len(bars) == 7 and {"2026-12-04", "2026-12-07"}.isdisjoint(b.day for b in bars)


def test_unsettled_sessions_are_skipped():
    payload = json.loads(json.dumps(AAPL))
    payload["chart"]["result"][0]["indicators"]["quote"][0]["close"][3] = None
    _, bars = prices.parse_chart(payload)
    assert "2026-12-04" not in [b.day for b in bars] and len(bars) == 8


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
