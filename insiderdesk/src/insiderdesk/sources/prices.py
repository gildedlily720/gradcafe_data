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

    @property
    def is_fund(self) -> bool:
        return (self.instrument_type or "").upper() in FUND_TYPES


def yahoo_symbol(ticker: str) -> str:
    """Yahoo writes share classes with a dash: ``BRK.B`` and ``BRK/B`` become ``BRK-B``."""
    return ticker.strip().upper().replace(".", "-").replace("/", "-")


def parse_chart(payload: Any) -> tuple[Quote, list[Bar]]:
    """Read one chart response. Raises :class:`PriceError` when it carries no usable data, fields of
    another shape than the API's included: the paper ledger notes a PriceError and gives a pending
    position up after GIVE_UP_DAYS, where any other error is only counted, round after round."""
    try:
        return _read_chart(payload)
    except PriceError:
        raise
    except (AttributeError, IndexError, KeyError, OSError, OverflowError, TypeError, ValueError) as exc:
        raise PriceError(f"price response is malformed ({type(exc).__name__})") from exc


def _finite(value: Any) -> float | None:
    """``value`` as a float, or None when it is missing or not a finite number (JSON text may hold NaN)."""
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _read_chart(payload: Any) -> tuple[Quote, list[Bar]]:
    chart = (payload or {}).get("chart") if isinstance(payload, dict) else None
    if not isinstance(chart, dict):
        raise PriceError("unexpected price response")
    if chart.get("error"):
        err = chart["error"]
        raise PriceError(
            str(err.get("description") or err.get("code") or err) if isinstance(err, dict) else str(err)
        )
    results = chart.get("result") or []
    if not results or not isinstance(results[0], dict):
        raise PriceError("price response has no result")
    result = results[0]
    meta = result.get("meta") or {}
    offset = int(meta.get("gmtoffset") or 0)
    market_time = meta.get("regularMarketTime")
    quote = Quote(
        symbol=str(meta.get("symbol") or ""),
        price=_finite(meta.get("regularMarketPrice")),
        at=iso(datetime.fromtimestamp(int(market_time), tz=timezone.utc)) if market_time else None,
        currency=meta.get("currency"),
        instrument_type=meta.get("instrumentType"),
        name=meta.get("longName") or meta.get("shortName"),
    )
    stamps = result.get("timestamp") or []
    quotes = (result.get("indicators") or {}).get("quote") or [{}]
    closes = (quotes[0] or {}).get("close") or []
    bars: list[Bar] = []
    for stamp, close in zip(stamps, closes, strict=False):
        value = _finite(close)
        if stamp is None or value is None:
            continue  # a halted or not-yet-settled session, or a close that is no number
        local = datetime.fromtimestamp(int(stamp) + offset, tz=timezone.utc)
        bars.append(Bar(day=local.date().isoformat(), close=round(value, 4)))
    return quote, bars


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
    except (ValueError, HTTPError) as exc:  # Response.json raises HTTPError for a body that is not JSON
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
