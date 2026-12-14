"""Reference prices for congressional briefs and the paper ledger, and the instrument type CONGRESS
RADAR uses as fund evidence (a row the price data lists as a fund or ETF is killed,
``ptr_fund_or_etf``). Optional, ``PRICE_PROVIDER=yahoo``.

This is the one place the desk uses an *unofficial* source: Yahoo Finance's keyless chart endpoint.
It never feeds the score. Besides that instrument type it answers two questions for a human
reader: "what did the stock close at on the day of the trade?" and "where is it now?". Set
``PRICE_PROVIDER=none`` to switch it off; everything else keeps working.

Response shape verified live on 2026-12-13 (``chart.result[0].meta`` + ``timestamp`` +
``indicators.quote[0].close``; an unknown symbol answers 404 with ``chart.error``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..http import Http, HTTPError
from ..timeutil import iso

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
EQUITY_TYPES = {"EQUITY"}
FUND_TYPES = {"ETF", "MUTUALFUND", "INDEX", "MONEYMARKET"}


class PriceError(RuntimeError):
    pass


@dataclass(frozen=True)
class Bar:
    day: str  # YYYY-MM-DD in the exchange's time zone
    close: float


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: float | None
    at: str | None  # ISO-8601 UTC time of the last regular-session trade
    currency: str | None
    instrument_type: str | None  # 'EQUITY', 'ETF', 'MUTUALFUND', ...
    name: str | None
    unread_bars: int = 0  # bars of the chart left out because their close or time could not be read

    @property
    def is_fund(self) -> bool:
        return (self.instrument_type or "").upper() in FUND_TYPES


def yahoo_symbol(ticker: str) -> str:
    """Yahoo writes share classes with a dash: ``BRK.B`` and ``BRK/B`` become ``BRK-B``."""
    return ticker.strip().upper().replace(".", "-").replace("/", "-")


def parse_chart(payload: Any) -> tuple[Quote, list[Bar]]:
    """Read one chart response. Raises :class:`PriceError` when it carries no usable data: an error,
    no result, a part of the chart (result, meta, indicators, the lists of times and closes, the
    exchange's offset from UTC) of another shape than the API's, or bars none of which can be read.

    A value is left out, never converted from another type: a price or a close that is not a JSON
    number above zero (a string, true or false, NaN or infinity, zero or less) and a time that no
    date can hold. A bar whose close or time is left out is skipped and counted in
    ``Quote.unread_bars``; one with no close or no time at all (null) is a session without a settled
    close, and is skipped without counting. Only the conversions of served values are guarded here,
    so a defect in this code raises its own error instead of reading as a malformed answer: the paper
    ledger gives a position up after GIVE_UP_DAYS of PriceError, but only counts any other error."""
    chart = payload.get("chart") if isinstance(payload, dict) else None
    if not isinstance(chart, dict):
        raise PriceError("unexpected price response")
    if chart.get("error"):
        err = chart["error"]
        raise PriceError(
            str(err.get("description") or err.get("code") or err) if isinstance(err, dict) else str(err)
        )
    results = chart.get("result")
    if not results:
        raise PriceError("price response has no result")
    if not isinstance(results, list) or not isinstance(results[0], dict):
        raise _malformed("its result is not a list of objects")
    result = results[0]
    meta = result.get("meta") or {}
    if not isinstance(meta, dict):
        raise _malformed("its meta is not an object")
    offset = meta.get("gmtoffset") or 0
    if not _is_number(offset) or not abs(offset) < 86400:  # a time zone is less than a day off UTC
        raise _malformed("its offset from UTC is not a number of seconds")
    indicators = result.get("indicators") or {}
    if not isinstance(indicators, dict):
        raise _malformed("its indicators are not an object")
    quotes = indicators.get("quote") or [{}]
    if not isinstance(quotes, list) or not isinstance(quotes[0] or {}, dict):
        raise _malformed("its quotes are not a list of objects")
    stamps = result.get("timestamp") or []
    closes = (quotes[0] or {}).get("close") or []
    if not isinstance(stamps, list) or not isinstance(closes, list):
        raise _malformed("its times or closes are not a list")
    bars: list[Bar] = []
    unread, seconds = 0, int(offset)
    for stamp, close in zip(stamps, closes, strict=False):
        if stamp is None or close is None:
            continue  # a halted or not-yet-settled session
        moment, value = _moment(stamp, seconds), _price(close)
        if moment is None or value is None:
            unread += 1
            continue
        bars.append(Bar(day=moment.date().isoformat(), close=round(value, 4)))
    at = _moment(meta.get("regularMarketTime"))
    quote = Quote(
        symbol=_text(meta.get("symbol")) or "",
        price=_price(meta.get("regularMarketPrice")),
        at=iso(at) if at is not None else None,
        currency=_text(meta.get("currency")),
        instrument_type=_text(meta.get("instrumentType")),
        name=_text(meta.get("longName")) or _text(meta.get("shortName")),
        unread_bars=unread,
    )
    if unread and not bars:
        raise UnreadableSeries("price response is malformed (none of its bars can be read)", quote)
    return quote, bars


class UnreadableSeries(PriceError):
    """No bar of the chart can be read. ``quote`` keeps what the chart's meta says, such as the
    instrument type, which CONGRESS RADAR still uses to recognise a fund."""

    def __init__(self, message: str, quote: Quote):
        super().__init__(message)
        self.quote = quote


def _malformed(what: str) -> PriceError:
    return PriceError(f"price response is malformed ({what})")


def _is_number(value: Any) -> bool:
    """A JSON number: an int or a float, never true or false (``bool`` is an int in Python)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _price(value: Any) -> float | None:
    """``value`` as a price: a JSON number above zero and finite, else None (JSON text may hold NaN)."""
    if not _is_number(value):
        return None
    try:
        number = float(value)
    except OverflowError:  # an integer too large for a float
        return None
    return number if math.isfinite(number) and number > 0 else None


def _moment(value: Any, offset: int = 0) -> datetime | None:
    """A served time (seconds since 1970, UTC) moved by ``offset`` seconds, or None when it is not a
    number above zero or no date can hold it."""
    if not _is_number(value) or not value > 0:
        return None
    try:
        return datetime.fromtimestamp(int(value) + offset, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):  # infinity, or a moment past the year 9999
        return None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


async def history(http: Http, ticker: str, start: date, end: date | None = None) -> tuple[Quote, list[Bar]]:
    """Daily closes from ``start`` to ``end`` (inclusive, default today) plus the latest quote."""
    end = end or datetime.now(timezone.utc).date()
    if end < start:
        raise PriceError("end date is before start date")
    period1 = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp())
    last = end + timedelta(days=1)
    period2 = int(datetime(last.year, last.month, last.day, 23, 59, tzinfo=timezone.utc).timestamp())
    try:
        resp = await http.get(
            CHART_URL.format(symbol=yahoo_symbol(ticker)),
            params={"period1": str(period1), "period2": str(period2), "interval": "1d"},
            ok_statuses=(404,),
            retries=1,
        )
    except HTTPError as exc:
        raise PriceError(f"price lookup failed for {ticker}: HTTP {exc.status}") from exc
    try:
        payload = resp.json()
    except (ValueError, HTTPError, RecursionError) as exc:  # HTTPError: a body that is not JSON
        raise PriceError(f"price lookup for {ticker} did not return JSON (HTTP {resp.status})") from exc
    quote, bars = parse_chart(payload)
    return quote, [b for b in bars if start.isoformat() <= b.day <= end.isoformat()]


async def quote(http: Http, ticker: str) -> Quote:
    """The latest regular-session price."""
    today = datetime.now(timezone.utc).date()
    found, _ = await history(http, ticker, today - timedelta(days=7), today)
    return found


def close_on_or_before(bars: list[Bar], day: str) -> Bar | None:
    """The close of ``day``, or of the last session before it (weekends, holidays)."""
    candidates = [b for b in bars if b.day <= day]
    return candidates[-1] if candidates else None


def close_on_or_after(bars: list[Bar], day: str) -> Bar | None:
    """The close of ``day``, or of the first session after it."""
    candidates = [b for b in bars if b.day >= day]
    return candidates[0] if candidates else None
