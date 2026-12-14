"""The sample desk behind ``insiderdesk demo``: a fictional desk history for the terminal.

``build`` fills an empty database with records that are invented from end to end and obviously
so: issuers called "Example Robotics Inc" with CIKs above any EDGAR has assigned, insiders called
"Sample, Jordan A.", members of Congress from the states ZZ, XX, QQ and YY, wallets whose
addresses are one byte repeated twenty times, prediction markets about events that do not exist.
No real company, ticker, person, wallet, market or accession number appears, and every link
points at an official site's own landing or search page, never at a filing.

What is real is the machinery. Filings, fills, tracked wallets and signals are saved through the
store API a source bot uses; every score is computed by the real CONVERGENCE bot from the stored
rows; every brief is written and delivered (to a muted console) by the real BRIEF bot; every
paper position is opened, priced and closed by the real ledger, fed with fictional price series
and a clock that steps through the story. Nothing here writes a score, a brief or a ledger
number of its own. No network request is made: the HTTP client is given a transport that refuses
to send. The few things that go wrong in the story are recorded the way the bots record them:
one EDGAR poll fails with an HTTP 503 error; the muted console refuses to print for the last
minutes, so BRIEF itself records a failed delivery and schedules its retry; and one whale cluster
carries a figure the scorer cannot read, which CONVERGENCE itself parks as ``score_error``.

Two things are adjusted so that the result is repeatable and reads as one desk:

* **Timestamps are moved after the fact.** The store stamps rows with the wall clock, so each
  step re-stamps what it wrote (``UPDATE`` on ``observed_at``, ``created_at``, ``scored_at``,
  delivery and run times and the like) to the moment of the story it belongs to: a desk first
  opened about four months ago, run on a handful of business days since, and open again for the
  last 30 hours. The moves keep the order of events: a filing is never observed before it was
  published, a signal is never scored before it was emitted, an alert never precedes its signal
  and a paper position never precedes its alert. Records carry the start time of the bot run that
  found them, so the funnel, with the history it leaves out, and the per-bot run totals agree for
  every window.
* **The settings that shape the sample are reset to the packaged defaults on the ``settings``
  object passed in** (thresholds, windows, cadences, rubric, alert age limit, price source, paper
  stake and holding period), and the Discord webhook is cleared. A terminal served from the same
  object then describes the same desk as the records. Identity and consent settings (the SEC
  contact, the Senate agreement) are left alone.

The EDGAR calendar is honoured: no sample Form 4 is published outside 06:00-22:00 Eastern on a
business day, so a sample built on a weekend shows a desk that caught up on Friday's filings when
it opened and has seen none since.
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import errno
import io
import itertools
import logging
import os
import random
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any

import httpx

from .bots.brief import MAX_ATTEMPTS, retry_wait
from .config import Settings
from .engine import PIPELINE_BOTS, Engine
from .http import Http, HTTPError
from .models import (
    BOT_BRIEF,
    BOT_CONGRESS,
    BOT_CONVERGENCE,
    BOT_FORM4,
    BOT_WHALES,
    DIR_BUY,
    DIR_OTHER,
    DIR_SELL,
    ERROR,
    KEPT,
    KILLED,
    KIND_CONGRESS_TRADE,
    KIND_INSIDER_BUY,
    KIND_WHALE_CLUSTER,
    SRC_FORM4,
    SRC_HOUSE,
    SRC_POLYMARKET,
    SRC_SENATE,
    UNPARSED,
    Filing,
    RunStats,
    Signal,
    Transaction,
)
from .paper import REFRESH_SECONDS, Ledger
from .sectors import sector_label
from .sources import prices
from .store import KV_SAMPLE_DESK, Store
from .timeutil import (
    EASTERN,
    UTC,
    business_days_between,
    eastern_to_utc_iso,
    edgar_is_open,
    is_business_day,
    iso,
    nyse_close,
    nyse_close_at,
    parse_iso,
    to_eastern,
    utcnow,
)

BANNER = (
    "SAMPLE DESK: every record on this terminal is fictional sample data. "
    "No real company, person, wallet, market or filing appears, and nothing is sent anywhere."
)

# The only places a sample record links to: each official site's own landing or search page.
EDGAR_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4"
HOUSE_URL = "https://disclosures-clerk.house.gov/FinancialDisclosure"
SENATE_URL = "https://efdsearch.senate.gov/search/home/"
POLYMARKET_URL = "https://polymarket.com/"

SEED = 20261213
SESSION_AGE = timedelta(hours=30, minutes=6)  # how long the desk has been open in the story
EARLIER_SESSION_DAYS = (127, 110, 41, 21, 9)  # calendar days before "now" of the older sessions
SESSION_OPENS = time(10, 0)  # Eastern; the older sessions ran on business days, mid-session
SESSION_HOURS = 4.5
CONSOLE_BREAKS_BEFORE_NOW = timedelta(seconds=400)  # from then on the console refuses to print
TRACKED_WALLETS = 50

# Settings reset to the packaged defaults on the object passed to build() (see the module docstring).
PINNED_SETTINGS = (
    "form4_min_usd",
    "form4_poll_seconds",
    "form4_cluster_days",
    "house_poll_seconds",
    "senate_poll_seconds",
    "congress_min_usd",
    "congress_cluster_days",
    "congress_backfill_days",
    "whale_top_n",
    "whale_leaderboard_period",
    "whale_active_days",
    "whale_min_profit_ratio",
    "whale_poll_seconds",
    "whale_window_seconds",
    "whale_min_wallets",
    "whale_min_trade_usd",
    "whale_leaderboard_refresh_seconds",
    "convergence_threshold",
    "scoring_path",
    "alert_max_age_hours",
    "price_provider",
    "paper_stake_usd",
    "paper_hold_days",
    "discord_webhook_url",
)


# --- the cast (all invented) ------------------------------------------------------------------------
@dataclass(frozen=True)
class Issuer:
    ticker: str | None  # None: the issuer has no trading symbol
    name: str
    cik: str
    sic: str
    sector: str | None
    price: float  # the level its fictional share price starts from
    drift: float = 0.0  # fictional daily drift, a fraction of the price

    @property
    def subject(self) -> str:
        return self.ticker or f"CIK{self.cik}"


LONG_ISSUER_NAME = (
    "The Extraordinarily Long-Named Hypothetical Diversified Industrial Holdings and Sample "
    "Manufacturing Company of North America, Inc. (fictional)"
)
ISSUERS = {
    i.subject: i
    for i in (
        Issuer("EXMPL", "Example Robotics Inc", "0009990001", "3569", "industrials", 24.6, 0.0019),
        Issuer("SMPLB", "Sample Biotherapeutics Inc", "0009990002", "2836", "healthcare", 9.4, -0.004),
        Issuer("PLCH", "Placeholder Energy Partners LP", "0009990003", "1311", "energy", 41.2, -0.0011),
        Issuer("DEMO", "Demo Semiconductor Corp", "0009990004", "3674", "technology", 63.5, 0.0052),
        Issuer("FICTN", "Fictional Aerospace & Defense Holdings Inc", "0009990005", "3728", "defense", 112.0),
        Issuer("MOCKB", "Mock Savings Bancorp Inc", "0009990006", "6022", "financials", 18.9, 0.0004),
        Issuer("NOTRL", "Notreal Pharmaceuticals Inc", "0009990007", "2834", "healthcare", 33.1),
        Issuer("SPECM", "Specimen Software Corp", "0009990008", "7372", "technology", 77.4, 0.0008),
        Issuer("TMPLT", "Template Telecom Inc", "0009990009", "4813", "telecom_media", 12.7),
        Issuer("IMAGN", "Imaginary Foods Co", "0009990010", "2000", "agriculture_food", 54.0),
        Issuer("DUMMY", "Dummy Freight Lines Inc", "0009990011", "4213", "transportation", 29.3),
        Issuer("VOIDC", "Void Sample Acquisition Corp", "0009990012", "6770", "financials", 10.1),
        Issuer("PNYEX", "Pennywise Example Minerals Ltd", "0009990013", "1040", "materials", 0.62),
        Issuer("LONGN", LONG_ISSUER_NAME, "0009990014", "3559", "industrials", 46.8),
        Issuer(None, "Untraded Sample Holdings LLC", "0009990015", "7389", "services", 15.0),
        Issuer("HYPTH", "Hypothetical Hotels & Resorts Inc", "0009990016", "7011", "consumer", 38.2),
        Issuer("MADEM", "Made-Up Motors Inc", "0009990017", "3711", "autos", 21.4),
        Issuer("PRTND", "Pretend Parcel Logistics Corp", "0009990018", "7389", "services", 57.9),
    )
}
NO_TICKER = "CIK0009990015"
NOISE_TICKERS = ("EXMPL", "SMPLB", "PLCH", "DEMO", "FICTN", "MOCKB", "NOTRL", "SPECM", "TMPLT", "IMAGN",
                 "DUMMY", "LONGN", "HYPTH", "MADEM", "PRTND")  # fmt: skip
# No signal of the story is about these three, so their small purchases and older congressional
# trades cannot change the evidence behind a score the story depends on.
QUIET_TICKERS = ("TMPLT", "IMAGN", "DUMMY")
BENCHMARK_PRICE, BENCHMARK_DRIFT = 512.0, 0.0006

SURNAMES = ("Sample", "Placeholder", "Example", "Specimen", "Notreal", "Fictional", "Madeup", "Mockford",
            "Demo", "Template", "Imaginary", "Sampleton", "Nobody", "Standin", "Dummy", "Pretend")  # fmt: skip
GIVEN = ("Jordan A.", "Riley Q.", "Morgan T.", "Avery L.", "Casey J.", "Dana K.", "Quinn R.", "Sam E.",
         "Taylor B.", "Jamie P.", "Robin H.", "Alex V.", "Drew N.", "Kai S.", "Lee M.", "Pat W.")  # fmt: skip
TITLES = {
    "ceo": "Chief Executive Officer",
    "cfo": "Chief Financial Officer",
    "chair": "Executive Chair",
    "president": "President",
    "coo": "Chief Operating Officer",
    "officer": "General Counsel",
    "director": "Director",
    "ten_percent_owner": "10% Owner",
}
ENTITY_BUYER = "Example Capital Partners LP"
# Sample CIKs: issuers 0009990001-0009990018 (above), insiders from 0009990100, filer agents
# 0009999900-0009999908 (the accession prefixes).
OWNER_CIK_BASE = 9_990_100
AGENT_CIK_BASE = 9_999_900


def insider_name(index: int) -> str:
    return f"{SURNAMES[index % len(SURNAMES)]}, {GIVEN[(index * 7 + index // len(SURNAMES)) % len(GIVEN)]}"


def owner_cik(index: int) -> str:
    """An insider's CIK. Every sample CIK lies above 9,990,000, far past the CIKs EDGAR has assigned
    (it numbers filers in sequence and has passed 2,000,000), so none can name a real filer."""
    return f"{OWNER_CIK_BASE + index:010d}"


@dataclass(frozen=True)
class Member:
    key: str
    name: str
    chamber: str  # house | senate
    state: str
    district: str | None
    party: str
    bioguide: str
    committees: tuple[str, ...]
    leadership: str | None = None

    @property
    def role(self) -> str:
        if self.chamber == "house":
            return f"Rep. {self.state}-{self.district} ({self.party})"
        return f"Sen. {self.state} ({self.party})"


COMMITTEES = {
    "HSAS": ("House Armed Services", "defense"),
    "HSIF": ("House Energy and Commerce", "energy"),
    "HSBA": ("House Financial Services", "financials"),
    "HSSY": ("House Science, Space, and Technology", "technology"),
    "HSAP": ("House Appropriations", None),
    "HSAG": ("House Agriculture", "agriculture_food"),
    "HSPW": ("House Transportation and Infrastructure", "transportation"),
    "SSAS": ("Senate Armed Services", "defense"),
    "SSCM": ("Senate Commerce, Science, and Transportation", "technology"),
    "SSFI": ("Senate Finance", None),
    "SSHR": ("Senate Health, Education, Labor, and Pensions", "healthcare"),
}
LONG_MEMBER_NAME = "Hon. Alexandria Josephine Montgomery-Featherstonehaugh Example III"
MEMBERS = {
    m.key: m
    for m in (
        Member("example", "Hon. Casey Example", "house", "ZZ", "1", "I", "X000001", ("HSAS",)),
        Member("placeholder", "Hon. Riley Placeholder", "house", "XX", "3", "D", "X000002", ("HSIF",)),
        Member("specimen", "Hon. Morgan Specimen", "house", "QQ", "12", "R", "X000003", ("HSBA",)),
        Member("notreal", "Hon. Avery Notreal", "house", "YY", "2", "D", "X000004", ("HSAP",)),
        Member("long", LONG_MEMBER_NAME, "house", "ZZ", "7", "R", "X000005",
               ("HSSY", "HSAG", "HSPW", "HSAP")),
        Member("madeup", "Hon. Jordan Madeup", "house", "XX", "1", "R", "X000006", ("HSAP",),
               "House Majority Whip"),
        Member("fictional", "Hon. Dana Fictional", "senate", "ZZ", None, "R", "X000007", ("SSAS",)),
        Member("sampleton", "Hon. Quinn Sampleton", "senate", "XX", None, "D", "X000008", ("SSFI", "SSCM")),
        Member("mockford", "Hon. Taylor Mockford", "senate", "QQ", None, "I", "X000009", ("SSHR",)),
    )
}  # fmt: skip
NOT_A_MEMBER = "Pat Standin (candidate, fictional)"
CHAIRS = {("example", "HSAS"): "Chair", ("mockford", "SSHR"): "Ranking Member"}

AMOUNT_RANGES = (
    (1_001.0, 15_000.0),
    (15_001.0, 50_000.0),
    (50_001.0, 100_000.0),
    (100_001.0, 250_000.0),
    (250_001.0, 500_000.0),
    (500_001.0, 1_000_000.0),
    (1_000_001.0, 5_000_000.0),
)

# The tracked list is not the top of the profit board: the tracker skips dormant wallets and
# market makers, so the board ranks of the tracked wallets have gaps (docs/ARCHITECTURE.md).
BOARD_FIRST_RANK = 3
BOARD_GAPS = (1, 2, 1, 1, 3, 1, 2, 4, 1, 1, 2, 5)


@dataclass(frozen=True)
class Market:
    key: str
    title: str
    slug: str
    liquidity: float
    volume: float
    version: str = "v1"  # the market's position system on Polymarket

    @property
    def number(self) -> int:
        return MARKET_ORDER.index(self.key) + 1

    @property
    def condition_id(self) -> str:
        return "0x" + f"{0xA0 + self.number:02x}" * 32

    def token(self, outcome_index: int) -> str:
        return f"{10 + self.number * 2 + outcome_index}" * 38


LONG_MARKET_TITLE = (
    "Will the entirely fictional Republic of Examplestan hold its made-up placeholder referendum on "
    "the sample harbour bridge before the end of the demo quarter?"
)
MARKET_ORDER = ("cup", "monorail", "referendum", "bowl", "league", "samplecoin", "launch", "census", "parade")
MARKETS = {
    m.key: m
    for m in (
        Market("cup", "Will the fictional Example Cup final go to extra time?",
               "will-the-fictional-example-cup-final-go-to-extra-time", 412_000.0, 6_150_000.0),
        Market("monorail", "Will Sample City approve the imaginary monorail bond this year?",
               "will-sample-city-approve-the-imaginary-monorail-bond", 188_000.0, 2_240_000.0),
        Market("referendum", LONG_MARKET_TITLE,
               "will-examplestan-hold-its-placeholder-referendum-on-the-sample-harbour-bridge",
               97_000.0, 1_380_000.0),
        Market("bowl", "Will the Demo Bowl halftime show feature a made-up band?",
               "will-the-demo-bowl-halftime-show-feature-a-made-up-band", 264_000.0, 3_900_000.0),
        Market("league", "Will Placeholder FC win the Sample League?",
               "will-placeholder-fc-win-the-sample-league", 6_400.0, 91_000.0),
        Market("samplecoin", "Samplecoin up or down: fictional 5-minute window",
               "samplecoin-up-or-down-fictional-5-minute-window", 31_000.0, 420_000.0),
        Market("launch", "Did the pretend Notreal-1 rocket launch on its sample date?",
               "did-the-pretend-notreal-1-rocket-launch-on-its-sample-date", 52_000.0, 760_000.0),
        Market("census", "Will the made-up Examplestan census count more than one million placeholders?",
               "will-the-examplestan-census-count-more-than-one-million-placeholders",
               143_000.0, 1_020_000.0),
        Market("parade", "Will the imaginary Placeholder Parade be postponed for fictional rain?",
               "will-the-imaginary-placeholder-parade-be-postponed-for-fictional-rain", 58_000.0, 640_000.0),
    )
}  # fmt: skip


# --- stand-ins for the outside world ----------------------------------------------------------------
class Clock:
    """The story's clock. The bots and the ledger read it instead of the wall clock."""

    def __init__(self, at: datetime):
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class Console(io.TextIOBase):
    """Stands in for standard output while the pipeline runs, so the sample briefs stay off the
    user's screen. From ``breaks_at`` on it behaves like a closed pipe: BRIEF's own delivery code
    then records the failure and retries, which is how the sample gets its undelivered brief."""

    def __init__(self, clock: Clock, breaks_at: datetime):
        super().__init__()
        self._clock = clock
        self._breaks_at = breaks_at

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if self._clock() >= self._breaks_at:
            raise BrokenPipeError(errno.EPIPE, os.strerror(errno.EPIPE))
        return len(text)


class Offline(httpx.AsyncBaseTransport):
    """The sample desk's only route to the network: it refuses to send anything."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"the sample desk makes no network request ({request.url.host})")


@contextlib.contextmanager
def quiet(console: Console) -> Iterator[None]:
    """Keep the pipeline's console output and log lines to itself for the length of the build."""
    names = (
        "insiderdesk.bots.brief",
        "insiderdesk.bots.convergence",
        "insiderdesk.engine",
        "insiderdesk.paper",
    )
    loggers = [logging.getLogger(name) for name in names]
    before = [logger.disabled for logger in loggers]
    for logger in loggers:
        logger.disabled = True
    try:
        with contextlib.redirect_stdout(console):
            yield
    finally:
        for logger, was in zip(loggers, before, strict=True):
            logger.disabled = was


class PriceBook:
    """Fictional prices for the paper ledger: a daily close for every sample ticker, and a bid,
    an ask and a resolution for every outcome token the story alerts on."""

    def __init__(self, clock: Clock, origin: date):
        self._clock = clock
        self._origin = origin
        self._tops: dict[str, list[tuple[datetime, float | None, float | None]]] = {}
        self._payouts: dict[str, tuple[datetime, dict[str, float]]] = {}

    def close(self, symbol: str, day: date) -> float:
        if symbol == "SPY":
            level, drift = BENCHMARK_PRICE, BENCHMARK_DRIFT
        else:
            issuer = ISSUERS[symbol]
            level, drift = issuer.price, issuer.drift
        days = (day - self._origin).days
        ripple = 0.01 * ((day.toordinal() * 7 + len(symbol) * 3) % 11 - 5) / 5.0
        return round(level * (1.0 + drift * days) * (1.0 + ripple), 4 if level < 1 else 2)

    async def history(
        self, _http: Http, ticker: str, start: date, end: date
    ) -> tuple[prices.Quote, list[prices.Bar]]:
        symbol = ticker.upper()
        if symbol != "SPY" and (symbol not in ISSUERS or ISSUERS[symbol].ticker is None):
            raise prices.PriceError(f"no price series for {symbol}")
        local = to_eastern(self._clock())
        # A session's close is known from the moment the exchange closes: 13:00 in New York on an
        # early-close day, 16:00 otherwise.
        today = local.date()
        last_session = today if local.time() >= nyse_close(today) else today - timedelta(days=1)
        bars = []
        day = start
        while day <= min(end, last_session):
            if is_business_day(day):
                bars.append(prices.Bar(day=day.isoformat(), close=self.close(symbol, day)))
            day += timedelta(days=1)
        latest = bars[-1] if bars else None
        closed_at = iso(nyse_close_at(date.fromisoformat(latest.day))) if latest else None
        quote = prices.Quote(
            symbol=symbol,
            price=latest.close if latest else None,
            at=closed_at,
            currency="USD",
            instrument_type="ETF" if symbol == "SPY" else "EQUITY",
            name="Sample benchmark fund" if symbol == "SPY" else ISSUERS[symbol].name,
        )
        return quote, bars

    def quote_token(self, token: str, since: datetime, bid: float | None, ask: float | None) -> None:
        self._tops.setdefault(token, []).append((since, bid, ask))

    def resolve(self, condition_id: str, at: datetime, payouts: dict[str, float]) -> None:
        self._payouts[condition_id] = (at, payouts)

    async def token_top(self, _http: Http, token: str) -> tuple[float | None, float | None]:
        now = self._clock()
        current: tuple[float | None, float | None] = (None, None)
        for since, bid, ask in self._tops.get(token, []):
            if since <= now:
                current = (bid, ask)
        return current

    async def settlement(self, _http: Http, condition_id: str, token: str) -> float | None:
        resolved = self._payouts.get(condition_id)
        if resolved is None or self._clock() < resolved[0]:
            return None
        return resolved[1].get(token)


# --- calendar helpers -------------------------------------------------------------------------------
def eastern(day: date, at: time) -> datetime:
    """A Washington wall-clock moment as an aware UTC datetime."""
    return datetime.combine(day, at, tzinfo=EASTERN).astimezone(UTC)


def business_day_on_or_before(day: date) -> date:
    while not is_business_day(day):
        day -= timedelta(days=1)
    return day


def business_days_back(day: date, count: int) -> date:
    """The business day ``count`` business days before ``day`` (``day`` itself counts as zero
    when it is a business day)."""
    day = business_day_on_or_before(day)
    for _ in range(count):
        day = business_day_on_or_before(day - timedelta(days=1))
    return day


def trade_day(filed: date, lag: int) -> date:
    """A weekday trade date about ``lag`` calendar days before a filing date. A date that falls
    on a closed day moves forward, so the lag only ever gets shorter than asked for."""
    day = filed - timedelta(days=lag)
    while not is_business_day(day) and day < filed:
        day += timedelta(days=1)
    return day


def edgar_moments(start: datetime, end: datetime, count: int, rng: random.Random) -> list[datetime]:
    """``count`` moments, in order, spread over the hours between ``start`` and ``end`` in which
    EDGAR accepts filings (06:00-22:00 Eastern on business days)."""
    spans: list[tuple[datetime, datetime]] = []
    day = to_eastern(start).date()
    while day <= to_eastern(end).date():
        if is_business_day(day):
            opens, closes = max(start, eastern(day, time(6, 0))), min(end, eastern(day, time(22, 0)))
            if closes > opens:
                spans.append((opens, closes))
        day += timedelta(days=1)
    total = sum((b - a).total_seconds() for a, b in spans)
    moments = []
    for offset in sorted(rng.uniform(0.0, total) for _ in range(count)):
        for opens, closes in spans:
            length = (closes - opens).total_seconds()
            if offset <= length:
                moments.append((opens + timedelta(seconds=int(offset))).replace(microsecond=0))
                break
            offset -= length
    return moments


# --- what a source bot finds ------------------------------------------------------------------------
@dataclass
class Find:
    """Something a source bot comes across in one run: a filing, or a batch of whale fills, with
    the signals it gives rise to."""

    filing: Filing | None = None
    fills: list[dict[str, Any]] = field(default_factory=list)
    signals: list[Signal] = field(default_factory=list)
    pipeline: str = "full"  # how far the pipeline gets afterwards: "full", "score" (no BRIEF) or "none"
    # The chain contradicts a cluster signalled earlier: the fills it was built from and why. The fills
    # become errors and the run counts one error, as WHALE TRACKER does.
    contradicted: tuple[list[str], str] | None = None
    # Feed rows that could not be read at all: (key, the parser's reason). WHALE TRACKER records each
    # once (store.save_unreadable_rows) and its run counts them as scanned and unparsed, as the funnel does.
    unreadable: list[tuple[str, str]] = field(default_factory=list)


# Row recipes for Form 4 noise: (SEC code, table, acquired/disposed, kill reason).
NOISE_ROWS = {
    "f4_grant_award": (("A", "non_derivative", "A", "f4_grant_award"),),
    "f4_sale": (("S", "non_derivative", "D", "f4_sale"),),
    "f4_tax_withholding": (("F", "non_derivative", "D", "f4_tax_withholding"),),
    "f4_option_exercise": (
        ("M", "non_derivative", "A", "f4_option_exercise"),
        ("M", "non_derivative", "A", "f4_option_exercise"),
        ("M", "derivative", "D", "f4_derivative"),
    ),
    "f4_derivative": (("A", "derivative", "A", "f4_derivative"),),
    "f4_gift": (("G", "non_derivative", "D", "f4_gift"),),
    "f4_other_code": (("J", "non_derivative", "A", "f4_other_code"),),
    "f4_below_threshold": (("P", "non_derivative", "A", "f4_below_threshold"),),
    "f4_plan_10b5_1": (("P", "non_derivative", "A", "f4_plan_10b5_1"),),
    "f4_not_open_market": (("P", "non_derivative", "A", "f4_not_open_market"),),
    "f4_no_price": (("P", "non_derivative", "A", "f4_no_price"),),
    "f4_disposition": (("P", "non_derivative", "D", "f4_disposition"),),
    "f4_no_transactions": (),
}
# How often each reason turns up among killed Form 4 filings in the story (weights, not counts).
NOISE_WEIGHTS = {
    "f4_grant_award": 140,
    "f4_sale": 96,
    "f4_tax_withholding": 78,
    "f4_option_exercise": 46,
    "f4_derivative": 30,
    "f4_gift": 20,
    "f4_below_threshold": 18,
    "f4_other_code": 9,
    "f4_not_open_market": 7,
    "f4_plan_10b5_1": 5,
    "f4_no_transactions": 4,
    "f4_no_price": 2,
    "f4_disposition": 1,
}
PURCHASE_REASONS = ("f4_plan_10b5_1", "f4_not_open_market", "f4_no_price", "f4_disposition",
                    "f4_amendment_duplicate", "f4_below_threshold")  # fmt: skip
SECURITY_TITLES = {"non_derivative": "Common Stock", "derivative": "Stock Option (Right to Buy)"}
EDGAR_503 = "Service Unavailable"


def filing_reason(reasons: list[str]) -> str:
    """A killed filing's reason: the purchase-related one when there is one, else the most common."""
    if not reasons:
        return "f4_no_transactions"
    for code in PURCHASE_REASONS:
        if code in reasons:
            return code
    return max(reasons, key=reasons.count)


class Records:
    """Builds the fictional records, shaped like the ones the source bots store."""

    def __init__(self, settings: Settings, rng: random.Random):
        self.settings = settings
        self.rng = rng
        self._serial = 0
        self.wallets = self._wallets()

    def serial(self) -> int:
        self._serial += 1
        return self._serial

    # -- Form 4 ----------------------------------------------------------------------------------
    def accession(self, published: datetime) -> str:
        """An accession number: the filer agent's CIK (one of nine sample agents), the year and a
        serial, as EDGAR writes them."""
        n = self.serial()
        return f"{AGENT_CIK_BASE + n % 9:010d}-{published.year % 100:02d}-{n:06d}"

    def form4(
        self,
        issuer: Issuer,
        person: int,
        role: str,
        rows: list[dict[str, Any]],
        published: datetime,
        *,
        form_type: str = "4",
        flags: tuple[str, ...] = (),
        plan: bool = False,
        entity: bool = False,
        backfill: bool = False,
    ) -> Filing:
        """One Form 4. Each row is ``{code, shares, price, date}`` plus optional ``table``, ``ad``,
        ``reason`` (a kill reason; absent for a kept purchase), ``after`` and ``ownership``."""
        name = ENTITY_BUYER if entity else insider_name(person)
        cik = owner_cik(person)
        title = TITLES.get(role, "Director")
        transactions = []
        for seq, row in enumerate(rows, start=1):
            code, table = row["code"], row.get("table", "non_derivative")
            shares, price = row.get("shares"), row.get("price")
            acquired = row.get("ad", "A")
            direction = DIR_BUY if code == "P" and acquired != "D" else DIR_SELL if code == "S" else DIR_OTHER
            transactions.append(
                Transaction(
                    seq=seq,
                    tx_code=code,
                    direction=direction,
                    disposition=KILLED if row.get("reason") else KEPT,
                    kill_reason=row.get("reason"),
                    actor=name,
                    actor_id=cik,
                    actor_role=title,
                    ticker=issuer.ticker,
                    asset_name=SECURITY_TITLES[table],
                    asset_type=table,
                    tx_date=row["date"],
                    shares=shares,
                    price=price,
                    value=round(shares * price, 2) if shares is not None and price is not None else None,
                    owner=row.get("ownership", "D"),
                    details={
                        "issuer_cik": issuer.cik,
                        "nature": "By family trust" if row.get("ownership") == "I" else None,
                        "shares_after": row.get("after"),
                        "footnote_ids": ["F1"] if flags or plan else [],
                    },
                )
            )
        reasons = [t.kill_reason for t in transactions if t.kill_reason]
        kept = any(t.disposition == KEPT for t in transactions)
        owner = {
            "cik": cik,
            "name": name,
            "is_officer": role in {"ceo", "cfo", "chair", "president", "coo", "officer"},
            "is_director": role in {"director", "chair"},
            "is_ten_percent_owner": role == "ten_percent_owner",
            "officer_title": title if role not in {"director", "ten_percent_owner"} else None,
        }
        return Filing(
            source=SRC_FORM4,
            ext_id=self.accession(published),
            url=EDGAR_URL,
            actor=name,
            disposition=KEPT if kept else KILLED,
            kill_reason=None if kept else filing_reason(reasons),
            actor_id=cik,
            subject=issuer.ticker,
            subject_name=issuer.name,
            form_type=form_type,
            published_at=iso(published),
            is_backfill=backfill,
            transactions=transactions,
            payload={
                "schema": "X0508",
                "period": max((t.tx_date for t in transactions if t.tx_date), default=None),
                "aff10b5_one": plan,
                "owners": [owner],
                "footnote_flags": sorted(flags),
            },
        )

    def form4_noise(self, reason: str, published: datetime, *, backfill: bool = False) -> Filing:
        """A Form 4 that dies in the hard filter for ``reason``."""
        rng = self.rng
        if reason == "f4_below_threshold":
            issuer = ISSUERS[rng.choice(QUIET_TICKERS)]
        else:
            issuer = ISSUERS[NO_TICKER] if rng.random() < 0.02 else ISSUERS[rng.choice(NOISE_TICKERS)]
        person = rng.randrange(40, 420)
        role = rng.choice(
            ("director", "director", "officer", "officer", "cfo", "ceo", "coo", "ten_percent_owner")
        )
        filed = to_eastern(published).date()
        late = reason in {"f4_grant_award", "f4_gift"} and rng.random() < 0.06
        traded = business_days_back(filed, rng.randrange(5, 10) if late else rng.choice((0, 1, 1, 1, 2, 2)))
        rows = []
        for code, table, acquired, why in NOISE_ROWS[reason] * (rng.choice((1, 1, 2, 3)) if reason in {
            "f4_sale", "f4_grant_award", "f4_tax_withholding"} else 1):  # fmt: skip
            shares = float(rng.randrange(2, 400) * 100)
            price: float | None = round(issuer.price * rng.uniform(0.94, 1.06), 4 if issuer.price < 1 else 2)
            if code in {"A", "G", "J"}:
                price = 0.0
            elif code == "M":
                price = round(issuer.price * rng.uniform(0.3, 0.7), 2)
            elif why == "f4_no_price":
                price = None
            elif why == "f4_below_threshold":
                shares = float(max(100, round(rng.uniform(8_000, 210_000) / (price or 1.0) / 100) * 100))
            rows.append(
                {"code": code, "table": table, "ad": acquired, "reason": why, "shares": shares, "price": price,
                 "date": traded.isoformat(), "after": float(rng.randrange(5, 900) * 1000)}
            )  # fmt: skip
        flags = {"f4_not_open_market": ("offering_hint",), "f4_plan_10b5_1": ("plan_hint",)}.get(reason, ())
        return self.form4(issuer, person, role, rows, published, flags=flags,
                          plan=reason == "f4_plan_10b5_1", backfill=backfill)  # fmt: skip

    def form4_unread(self, published: datetime, disposition: str) -> Filing:
        """A Form 4 the desk could not use: unreadable ownership XML, or a fetch that failed."""
        issuer = ISSUERS[self.rng.choice(NOISE_TICKERS)]
        person = self.rng.randrange(40, 420)
        if disposition == UNPARSED:
            payload = {"error": "Form4Error: the complete submission holds no ownership document"}
        else:
            payload = {"error": f"HTTPError: {HTTPError(503, EDGAR_URL, EDGAR_503)}"}
        return Filing(
            source=SRC_FORM4,
            ext_id=self.accession(published),
            url=EDGAR_URL,
            actor=insider_name(person),
            disposition=disposition,
            kill_reason="f4_unreadable" if disposition == UNPARSED else None,
            actor_id=owner_cik(person),
            subject=issuer.ticker,
            subject_name=issuer.name,
            form_type="4",
            published_at=iso(published),
            payload=payload,
        )

    def insider_signal(self, filing: Filing, issuer: Issuer, role: str, **facts: Any) -> Signal:
        """The ``insider_buy`` signal of a kept Form 4, computed from its kept rows."""
        kept = filing.kept_transactions()
        quantity = sum(t.shares or 0.0 for t in kept)
        total = round(sum(t.value or 0.0 for t in kept), 2)
        dates = sorted(t.tx_date for t in kept if t.tx_date)
        filed = to_eastern(parse_iso(filing.published_at) or utcnow()).date()
        to_file = business_days_between(date.fromisoformat(dates[-1]), filed)
        owner = filing.payload["owners"][0]
        details = {
            "issuer_cik": issuer.cik,
            "accession": filing.ext_id,
            "form_type": filing.form_type,
            "owners": [owner],
            "role_class": role,
            "is_entity": owner["name"] == ENTITY_BUYER,
            "rows": len(kept),
            "first_tx_date": dates[0],
            "last_tx_date": dates[-1],
            "shares_after": kept[-1].details.get("shares_after"),
            "holding_increase_pct": None,
            "new_position": False,
            "business_days_to_file": to_file,
            "late": to_file > 2,
            "footnote_flags": filing.payload["footnote_flags"],
            "sic": issuer.sic,
            "sector": issuer.sector,
        }
        details.update(facts)
        return Signal(
            kind=KIND_INSIDER_BUY,
            key=filing.ext_id,
            bot=BOT_FORM4,
            subject=issuer.subject,
            subject_name=issuer.name,
            actor=filing.actor,
            direction=DIR_BUY,
            official_url=EDGAR_URL,
            actor_role=kept[0].actor_role,
            amount_usd=total,
            quantity=quantity,
            entry_price=round(total / quantity, 4),
            event_time=dates[-1],
            published_at=filing.published_at,
            is_backfill=filing.is_backfill,
            details=details,
        )

    # -- periodic transaction reports ------------------------------------------------------------
    def ptr(
        self,
        source: str,
        member: Member | None,
        rows: list[dict[str, Any]],
        filed_at: datetime,
        *,
        date_only: bool = False,
        paper: bool = False,
        amendment: int = 0,
        backfill: bool = False,
    ) -> Filing:
        """One PTR. Each row is ``{tx, ticker, asset, amount, date}`` plus optional ``owner``,
        ``kind`` (stock, option or a killed row's own type), ``raw`` (the report's type code) and
        ``reason`` (a kill reason; absent for a kept row). ``member`` None is a filer who is not a
        sitting member."""
        n = self.serial()
        filed_day = to_eastern(filed_at).date()
        if source == SRC_HOUSE:
            report_id = f"999{n:04d}" if paper else f"2099{n:04d}"
        else:
            report_id = f"00000000-0000-4000-8000-{n:012d}"
        dated = date_only or paper
        published = eastern_to_utc_iso(datetime.combine(filed_day, time.min)) if dated else iso(filed_at)
        actor = member.name if member else NOT_A_MEMBER
        transactions = []
        for seq, row in enumerate(rows, start=1):
            tx = row["tx"]
            low, high = AMOUNT_RANGES[row["amount"]] if row.get("amount") is not None else (None, None)
            issuer = ISSUERS.get(row.get("ticker") or "")
            kind = row.get("kind", "stock")
            traded = row.get("date")
            direction = DIR_BUY if tx == "purchase" else DIR_SELL if tx.startswith("sale") else DIR_OTHER
            transactions.append(
                Transaction(
                    seq=seq,
                    tx_code=tx,
                    direction=direction,
                    disposition=KILLED if row.get("reason") else KEPT,
                    kill_reason=row.get("reason"),
                    actor=actor,
                    actor_id=member.bioguide if member else None,
                    actor_role=member.role if member else None,
                    ticker=row.get("ticker"),
                    asset_name=row["asset"],
                    asset_type=row.get("raw") or {"stock": "ST", "option": "OP"}.get(kind, "OT"),
                    tx_date=traded,
                    amount_min=low,
                    amount_max=high,
                    owner=row.get("owner", "self"),
                    details={
                        "row": str(seq),
                        "bioguide": member.bioguide if member else None,
                        "asset_type": kind,
                        **({"option_kind": row["option_kind"]} if row.get("option_kind") else {}),
                        "committee_match": committee_match(member, issuer),
                        "issuer_cik": issuer.cik if issuer else None,
                        "sic": issuer.sic if issuer else None,
                        "sector": issuer.sector if issuer else None,
                        "lag_days": (filed_day - date.fromisoformat(traded)).days if traded else None,
                    },
                )
            )
        reasons = [t.kill_reason for t in transactions if t.kill_reason]
        if paper:
            disposition, reason = UNPARSED, "ptr_paper_unparsed"
        elif not transactions:
            disposition, reason = KILLED, "ptr_no_transactions"
        elif len(reasons) < len(transactions):
            disposition, reason = KEPT, None
        else:
            disposition, reason = KILLED, max(reasons, key=reasons.count)
        return Filing(
            source=source,
            ext_id=report_id,
            url=HOUSE_URL if source == SRC_HOUSE else SENATE_URL,
            actor=actor,
            disposition=disposition,
            kill_reason=reason,
            actor_id=member.bioguide if member else None,
            form_type="PTR-paper" if paper else "PTR/A" if amendment else "PTR",
            published_at=published,
            is_backfill=backfill,
            transactions=transactions,
            payload={
                "filing_date": filed_day.isoformat(),
                "published_precision": "date" if dated else "minute",
                "visible_at": None,  # set by the run that sees the report appear between two polls
                "first_seen_at": None,  # set by the run that finds it
                "state_district": f"{member.state}{int(member.district):02d}"
                if member and member.district
                else None,
                "match": {
                    "status": "sitting" if member else "unknown",
                    "how": "name, state and district as printed on the report"
                    if member
                    else "no legislator of that name",
                },
                "warnings": [],
                "amendment": amendment,
                "paper": paper,
            },
        )

    def congress_signals(self, filing: Filing, member: Member) -> list[Signal]:
        """One ``congress_trade`` signal per kept row of a PTR."""
        chamber = "house" if filing.source == SRC_HOUSE else "senate"
        signals = []
        for row in filing.kept_transactions():
            issuer = ISSUERS[row.ticker or ""]
            details: dict[str, Any] = {
                "chamber": chamber,
                "bioguide": member.bioguide,
                "member": {"name": member.name, "party": member.party, "state": member.state,
                           "district": member.district, "chamber": chamber},
                "owner": row.owner,
                "asset_type": row.details["asset_type"],
                "asset_type_raw": row.asset_type,
                "tx_type": row.tx_code,
                "report_id": filing.ext_id,
                "row": row.details["row"],
                "filing_date": filing.payload["filing_date"],
                "lag_days": row.details["lag_days"],
                "issuer_cik": issuer.cik,
                "sic": issuer.sic,
                "sector": issuer.sector,
                "committees": list(member.committees),
                "committee_names": {c: COMMITTEES[c][0] for c in member.committees if c in COMMITTEES},
                "committee_match": row.details["committee_match"],
                "leadership": member.leadership,
                "published_precision": filing.payload["published_precision"],
            }  # fmt: skip
            if filing.payload["amendment"]:
                details["amendment"] = filing.payload["amendment"]
            if row.details.get("option_kind"):
                details["option_kind"] = row.details["option_kind"]
            signals.append(
                Signal(
                    kind=KIND_CONGRESS_TRADE,
                    key=f"{filing.source}:{filing.ext_id}:{row.details['row']}",
                    bot=BOT_CONGRESS,
                    subject=issuer.subject,
                    subject_name=issuer.name,
                    actor=member.name,
                    direction=row.direction,
                    official_url=filing.url,
                    actor_role=member.role,
                    amount_min=row.amount_min,
                    amount_max=row.amount_max,
                    event_time=row.tx_date,
                    published_at=filing.published_at,
                    is_backfill=filing.is_backfill,
                    details=details,
                )
            )
        return signals

    # -- whale fills -----------------------------------------------------------------------------
    def _wallets(self) -> list[dict[str, Any]]:
        """The tracked wallets in list order. ``rank`` is the place on the fictional profit board,
        ``details["list_rank"]`` the place on the tracked list; ``volume`` is in shares, as the
        board reports it. ``name`` stays None: WHALE TRACKER never stores a profile name."""
        wallets = []
        rank = BOARD_FIRST_RANK
        for place in range(1, TRACKED_WALLETS + 1):
            if place > 1:
                rank += BOARD_GAPS[place % len(BOARD_GAPS)]
            pnl = round(22_000_000.0 / rank**0.55 + self.rng.uniform(0, 9_000), 2)
            volume = round(pnl * self.rng.uniform(6.0, 31.0), 2)
            wallets.append(
                {
                    "address": "0x" + f"{0x10 + place:02x}" * 20,
                    "rank": rank,
                    "name": None,
                    "pnl": pnl,
                    "volume": volume,
                    "details": {"list_rank": place, "profit_ratio": round(pnl / volume, 4)},
                }
            )
        return wallets

    def fill(
        self,
        place: int,
        market: Market,
        outcome_index: int,
        side: str,
        usd: float | None,
        price: float | None,
        traded_at: datetime,
        *,
        reason: str | None,
        backfill: bool = False,
    ) -> dict[str, Any]:
        """One fill of the tracked wallet in ``place`` (``reason`` None: kept as part of a cluster)."""
        priced = usd is not None and price
        return {
            "ext_id": f"sample-fill-{self.serial():06d}",
            "address": self.wallets[place - 1]["address"],
            "condition_id": market.condition_id,
            "token_id": market.token(outcome_index) if priced else "",
            "outcome": ("Yes", "No")[outcome_index] if priced else None,
            "outcome_index": outcome_index if priced else None,
            "side": side,
            "size": round(usd / price, 2) if priced else usd,
            "price": price,
            "usd": usd,
            "traded_at": iso(traded_at),
            "market_slug": market.slug,
            "event_slug": market.slug,
            "title": market.title,
            "disposition": KEPT if reason is None else KILLED,
            "kill_reason": reason,
            "is_backfill": backfill,
            "details": {},
        }

    def cluster(
        self,
        market: Market,
        outcome_index: int,
        buys: list[tuple[int, float, float, int]],
        first_at: datetime,
        *,
        opposing: tuple[int, float] = (0, 0.0),
    ) -> tuple[list[dict[str, Any]], Signal]:
        """A whale cluster: ``buys`` lists ``(place on the tracked list, dollars, price, seconds
        after the first fill)``. Returns the kept fills and the ``whale_cluster`` signal computed
        from them, shaped as docs/ARCHITECTURE.md describes (profile names are never kept)."""
        fills = [
            self.fill(
                place,
                market,
                outcome_index,
                "BUY",
                usd,
                price,
                first_at + timedelta(seconds=after),
                reason=None,
            )
            for place, usd, price, after in buys
        ]
        by_wallet: dict[int, list[dict[str, Any]]] = {}
        for (place, _usd, _price, _after), row in zip(buys, fills, strict=True):
            by_wallet.setdefault(place, []).append(row)
        wallets = []
        for place, rows in by_wallet.items():
            usd = sum(r["usd"] for r in rows)
            shares = sum(r["size"] for r in rows)
            who = self.wallets[place - 1]
            wallets.append(
                {"address": who["address"], "name": None, "rank": who["rank"], "list_rank": place,
                 "pnl": who["pnl"], "profit_ratio": who["details"]["profit_ratio"], "usd": round(usd, 2),
                 "shares": round(shares, 2), "avg_price": round(usd / shares, 4),
                 "first_trade_at": min(r["traded_at"] for r in rows), "tx_hash": None, "taker": None}
            )  # fmt: skip
        last_at = first_at + timedelta(seconds=max(after for *_rest, after in buys))
        signal = Signal(
            kind=KIND_WHALE_CLUSTER,
            key=f"{market.condition_id}:{outcome_index}:{int(first_at.timestamp())}",
            bot=BOT_WHALES,
            subject=market.slug,
            subject_name=market.title,
            actor="",
            direction=DIR_BUY,
            official_url=POLYMARKET_URL,
            event_time=iso(first_at),
            published_at=iso(last_at),
            details={
                "condition_id": market.condition_id,
                "outcome": ("Yes", "No")[outcome_index],
                "outcome_index": outcome_index,
                "token_id": market.token(outcome_index),
                "market_url": POLYMARKET_URL,
                "window_seconds": int(self.settings.whale_window_seconds),
                "first_trade_at": iso(first_at),
                "last_trade_at": iso(last_at),
                "span_seconds": int((last_at - first_at).total_seconds()),
                "tracked_count": TRACKED_WALLETS,
                "opposing": {"wallets": opposing[0], "usd": opposing[1]},
                "market": {
                    "end_date": iso(first_at + timedelta(days=19)),
                    "liquidity": market.liquidity,
                    "volume": market.volume,
                    "closed": False,
                    "neg_risk": False,
                    "version": market.version,
                },
                "onchain_verified": None,
                "tx_hashes": [],
                "min_wallets": int(self.settings.whale_min_wallets),
                "board": {
                    "period": self.settings.whale_leaderboard_period,
                    "min_profit_ratio": self.settings.whale_min_profit_ratio,
                    "active_days": int(self.settings.whale_active_days),
                },
            },  # fmt: skip
        )
        return fills, with_wallets(signal, wallets, last_at)


def with_wallets(signal: Signal, wallets: list[dict[str, Any]], at: datetime) -> Signal:
    """``signal`` with ``wallets`` as the wallets that count, and every figure derived from them:
    the combined net dollars and tokens, their dollar-weighted price, and the book at ``at``."""
    total = round(sum(w["usd"] for w in wallets), 2)
    shares = round(sum(w["shares"] for w in wallets), 2)
    price = round(total / shares, 4)
    book = {"best_bid": round(price - 0.005, 3), "best_ask": round(price + 0.005, 3), "mid": round(price, 3),
            "at": iso(at)}  # fmt: skip
    details = {**signal.details, "wallets": wallets, "wallet_count": len(wallets), "price_now": book}
    return replace(
        signal, actor=f"{len(wallets)} of {TRACKED_WALLETS} tracked wallets", amount_usd=total, quantity=shares,
        entry_price=price, details=details,
    )  # fmt: skip


def committee_match(member: Member | None, issuer: Issuer | None) -> dict[str, Any]:
    """Whether one of the member's committees has jurisdiction over the issuer's sector."""
    empty = {"level": None, "committee": None, "committee_name": None, "sector": None, "why": None,
             "chair_or_ranking": False, "title": None}  # fmt: skip
    if member is None or issuer is None:
        return empty
    for code in member.committees:
        name, sector = COMMITTEES[code]
        if sector is not None and sector == issuer.sector:
            title = CHAIRS.get((member.key, code))
            return {"level": "specific", "committee": code, "committee_name": name, "sector": sector,
                    "why": f"jurisdiction over {sector_label(sector)}", "chair_or_ranking": title is not None,
                    "title": title}  # fmt: skip
    for code in member.committees:
        name, sector = COMMITTEES[code]
        if sector is None:
            return {**empty, "level": "broad", "committee": code, "committee_name": name,
                    "why": "economy-wide jurisdiction"}  # fmt: skip
    return empty


# --- the size of the sample ---------------------------------------------------------------------------
FORM4_HISTORY = 30  # older Form 4s stored as context when the desk first opened
FORM4_PER_EARLIER_SESSION = 16
FORM4_TODAY = 470  # published between the previous session and the newest FORM 4 WATCH run
FILLS_HISTORY = 24
FILLS_PER_EARLIER_SESSION = 7
FILLS_TODAY = 125
PTR_HISTORY = (
    (14, 7),
    (5, 3),
    (6, 3),
    (4, 2),
    (3, 2),
    (2, 1),
)  # (House, Senate) older reports per earlier session
# PTR rows the hard filter kills: reason -> (type, ticker, amount bracket, further row fields).
PTR_NOISE: dict[str, tuple[str, str | None, int | None, dict[str, Any]]] = {
    "ptr_non_equity_asset": ("purchase", None, 3, {"asset": "Placeholder Municipal Authority 4.0% Bond due 2099 (fictional)",
                                                    "kind": "bond", "raw": "GS"}),
    "ptr_fund_or_etf": ("purchase", None, 2, {"asset": "Sample Total Market Index Fund ETF (fictional)", "kind": "fund",
                                               "raw": "EF"}),
    "ptr_exchange": ("exchange", "TMPLT", 2, {}),
    "ptr_below_min_amount": ("purchase", "IMAGN", 0, {}),
    "ptr_no_ticker": ("sale_full", None, 3, {"asset": "Example Private Holdings LLC (not listed, fictional)", "raw": "PS"}),
    "ptr_unreadable_row": ("purchase", "DUMMY", None, {}),
}  # fmt: skip
PTR_FILING_REASONS = (*PTR_NOISE, "ptr_not_member", "ptr_paper_unparsed", "ptr_no_transactions")
OPEN_MARKETS = ("cup", "monorail", "referendum", "parade", "league", "census")  # "bowl" resolves in the story
WINDOW_MARGIN_SECONDS = 120  # a cluster's window stays open this much longer for late rows


# --- the desk: runs the story through the real pipeline ---------------------------------------------
POLL_SETTING = {
    BOT_FORM4: "form4_poll_seconds",
    BOT_CONGRESS: "house_poll_seconds",
    BOT_WHALES: "whale_poll_seconds",
}
RUN_SECONDS = {BOT_FORM4: 3, BOT_CONGRESS: 2, BOT_WHALES: 1}  # how long a source bot's run takes in the story
LEDGER = "ledger"
PIPELINE_DEPTHS = ("none", "score", "full")
RECORD_WORDS = {SRC_FORM4: ("filing", "kept"), SRC_HOUSE: ("report", "kept"), SRC_SENATE: ("report", "kept"),
                BOT_WHALES: ("fill", "in a cluster")}  # fmt: skip


@dataclass
class Session:
    """One stretch during which the fictional desk was open."""

    start: datetime
    end: datetime
    slots: dict[str, list[datetime]] = field(default_factory=dict)  # bot -> the start of each of its runs
    failed: dict[str, datetime] = field(default_factory=dict)  # bot -> the run that failed

    def at(self, minutes: int) -> datetime:
        return self.start + timedelta(minutes=minutes)


class Desk:
    """The fictional desk: its calendar, what its source bots found, and the pipeline run over it."""

    def __init__(self, settings: Settings, store: Store, now: datetime):
        self.settings = settings
        self.store = store
        self.now = now
        self.opened = now - SESSION_AGE
        self.rng = random.Random(SEED)
        self.records = Records(settings, self.rng)
        self.clock = Clock(now)
        self.console = Console(self.clock, now - CONSOLE_BREAKS_BEFORE_NOW)
        self.book = PriceBook(self.clock, to_eastern(now).date() - timedelta(days=140))
        self.http = Http(settings, store, transport=Offline(), retries=0)
        self.engine = Engine(settings, store=store, http=self.http, bot_names=PIPELINE_BOTS, now=self.clock)
        self.engine.ledger = Ledger(
            settings, store, self.http, now=self.clock, history=self.book.history,
            token_top=self.book.token_top, settlement=self.book.settlement,
        )  # fmt: skip
        self.sessions = self._sessions()
        self._ptr_reasons = itertools.cycle(PTR_FILING_REASONS)
        self.finds: dict[tuple[str, datetime], list[Find]] = {}  # (bot, run start) -> what that run finds
        self._windows: list[tuple[str, str, str]] = []  # (condition id, from, to) around each cluster
        self._cluster_fills: dict[str, list[str]] = {}  # signal key -> ext ids of the cluster's buy fills
        # Rows stamped by the wall clock when they are stored, and the moment of the story they belong to.
        self._filing_stamps: list[tuple[str, int]] = []
        self._fill_stamps: list[tuple[str, int]] = []
        self._unreadable_stamps: list[tuple[str, str, str]] = []  # (moment, source, key) of unreadable rows
        self._signal_stamps: list[tuple[str, str, int]] = []
        self._refresh_stamps: list[tuple[str, int]] = []  # signals emitted again: only updated_at moves
        self._run_stamps: list[tuple[str, str, int]] = []

    # -- the calendar of the story -----------------------------------------------------------------
    def _sessions(self) -> list[Session]:
        """The older sessions (business days, mid-session) and the one that is open now."""
        today = to_eastern(self.now).date()
        days = [business_day_on_or_before(today - timedelta(days=n)) for n in EARLIER_SESSION_DAYS]
        latest = business_day_on_or_before(to_eastern(self.opened).date())
        hours = timedelta(hours=SESSION_HOURS)
        while eastern(latest, SESSION_OPENS) + hours > self.opened - timedelta(hours=2):
            latest = business_day_on_or_before(latest - timedelta(days=1))
        sessions = [
            Session(eastern(d, SESSION_OPENS), eastern(d, SESSION_OPENS) + hours) for d in (*days, latest)
        ]
        for session in sessions:
            for bot, setting in POLL_SETTING.items():
                every = timedelta(seconds=float(getattr(self.settings, setting)))
                first = session.start + timedelta(seconds=RUN_SECONDS[bot])
                session.slots[bot] = [
                    first + every * k for k in range(int((session.end - first) / every) + 1)
                ]
        current = Session(self.opened, self.now)
        # The newest runs end as the snapshot is taken: WHALE TRACKER two seconds before, CONGRESS RADAR on it.
        whales = timedelta(seconds=float(self.settings.whale_poll_seconds))
        congress = timedelta(seconds=float(self.settings.house_poll_seconds))
        current.slots[BOT_WHALES] = self._grid(self.now - timedelta(seconds=3), whales)
        current.slots[BOT_CONGRESS] = self._grid(self.now - timedelta(seconds=2), congress)
        # FORM 4 WATCH runs once when the desk opens and then only while EDGAR accepts filings.
        every = timedelta(seconds=float(self.settings.form4_poll_seconds))
        first = self.opened + timedelta(seconds=2)
        last = self.now - timedelta(seconds=20)
        runs = [
            first,
            *(t for k in range(1, int((last - first) / every) + 1) if edgar_is_open(t := first + every * k)),
        ]
        # The most recent of them failed (EDGAR answered 503). The engine tries again one interval
        # later; that retry is part of the story only when it is already due.
        current.failed[BOT_FORM4] = runs[-1]
        if runs[-1] + every <= last:
            runs.append(runs[-1] + every)
        current.slots[BOT_FORM4] = runs
        return [*sessions, current]

    def _grid(self, last: datetime, every: timedelta) -> list[datetime]:
        count = int((last - self.opened - timedelta(seconds=1)) / every)
        return [last - every * k for k in range(count, -1, -1)]

    def seen(self, session: Session, bot: str, at: datetime, *, senate: bool = False) -> datetime:
        """The start of the first run of ``bot`` in ``session`` that can find a record published
        at ``at``: the next run that worked (the Senate is polled on every other pass)."""
        slots = session.slots[bot]
        for index in range(bisect.bisect_left(slots, at), len(slots)):
            if slots[index] != session.failed.get(bot) and not (senate and index % 2):
                return slots[index]
        raise ValueError(f"the story has no run of {bot} after {iso(at)}")

    def add(self, session: Session, bot: str, at: datetime, find: Find, *, senate: bool = False) -> None:
        self.finds.setdefault((bot, self.seen(session, bot, at, senate=senate)), []).append(find)

    # -- one run of a source bot ---------------------------------------------------------------------
    def _source_run(self, session: Session, bot: str, index: int) -> str:
        """Record run number ``index`` of a source bot the way the engine does, storing what the
        story has it find. Returns how far the pipeline may go afterwards ("" when the run
        emitted no signal)."""
        at = session.slots[bot][index]
        stamp = iso(at)
        self.clock.at = at
        run_id = self.store.start_run(bot)
        self._run_stamps.append((stamp, iso(at + timedelta(seconds=RUN_SECONDS[bot])), run_id))
        if session.failed.get(bot) == at:
            error = HTTPError(503, EDGAR_URL, EDGAR_503)
            self.store.finish_run(
                run_id, RunStats(requests=1), ok=False, error=f"{type(error).__name__}: {error}"
            )
            return ""
        polls = 2 if bot == BOT_CONGRESS and index % 2 == 0 else 1
        stats = RunStats(requests=polls)
        tally: dict[str, list[int]] = {}  # source -> [new, kept, older, not read]
        contradicted = 0  # signals that now record a contradiction by the chain
        unreadable = 0  # feed rows that could not be read, seen for the first time
        depth = ""
        for find in self.finds.pop((bot, at), []):
            filing = find.filing
            if filing is not None:
                if filing.source != SRC_FORM4:
                    filing.payload["first_seen_at"] = stamp
                    if index and not filing.is_backfill:  # seen to appear between two polls
                        filing.payload["visible_at"] = stamp
                        for signal in find.signals:
                            signal.details["visible_at"] = stamp
                filing_id, _ = self.store.save_filing(filing)
                self._filing_stamps.append((stamp, filing_id))
                for signal in find.signals:
                    signal.filing_ids = [filing_id]
                stats.requests += 1
                counts = tally.setdefault(filing.source, [0, 0, 0, 0])
                if filing.is_backfill:
                    counts[2] += 1
                else:
                    stats.count(filing)
                    counts[0 if filing.disposition != ERROR else 3] += 1
                    counts[1] += filing.disposition == KEPT
            for fill_id in self.store.save_whale_trades(find.fills):
                self._fill_stamps.append((stamp, fill_id))
            for row in find.fills:
                counts = tally.setdefault(BOT_WHALES, [0, 0, 0, 0])
                if row["is_backfill"]:
                    counts[2] += 1
                    continue
                stats.scanned += 1
                counts[0] += 1
                if row["disposition"] == KEPT:
                    stats.kept += 1
                    counts[1] += 1
                else:
                    stats.killed += 1
                    stats.kill_reasons[row["kill_reason"]] = stats.kill_reasons.get(row["kill_reason"], 0) + 1
            for signal in find.signals:
                signal_id, created = self.store.upsert_signal(signal)
                if created:
                    self._signal_stamps.append((stamp, stamp, signal_id))
                    stats.signals += 1  # every new signal, history too, as the source bots count them
                else:  # the same cluster again, recomputed: its facts are refreshed and it is re-scored
                    self._refresh_stamps.append((stamp, signal_id))
                self._flag_neighbours(signal, signal_id)
                shallowest = min(PIPELINE_DEPTHS.index(depth or "full"), PIPELINE_DEPTHS.index(find.pipeline))
                depth = PIPELINE_DEPTHS[shallowest]
            if find.contradicted is not None:
                self._record_contradiction(find.signals[0].key, *find.contradicted)
                stats.errors += 1
                contradicted += 1
            if find.unreadable:
                rows = [(key, why, False) for key, why in find.unreadable]
                fresh = sum(
                    self.store.save_unreadable_rows(SRC_POLYMARKET, "pm_unreadable_row", rows).values()
                )
                self._unreadable_stamps += [(stamp, SRC_POLYMARKET, key) for key, _why in find.unreadable]
                stats.scanned += fresh
                stats.unparsed += fresh
                unreadable += fresh
        stats.note = self._note(bot, index, tally, contradicted=contradicted, unreadable=unreadable)
        self.store.finish_run(run_id, stats, ok=True)
        return depth

    def _flag_neighbours(self, signal: Signal, signal_id: int) -> None:
        """What a source bot does after a new signal: earlier signals on the same subject get a
        fresh look, because their cluster evidence has just changed."""
        days = {KIND_INSIDER_BUY: self.settings.form4_cluster_days,
                KIND_CONGRESS_TRADE: self.settings.congress_cluster_days}.get(signal.kind)  # fmt: skip
        if days is None or not signal.event_time:
            return
        since = date.fromisoformat(signal.event_time[:10]) - timedelta(days=int(days))
        self.store.mark_rescore(signal.kind, signal.subject, since=since.isoformat(), exclude_id=signal_id)

    def _record_contradiction(self, key: str, ext_ids: list[str], why: str) -> None:
        """What WHALE TRACKER stores when the chain contradicts a cluster it has already signalled:
        each fill the cluster was built from becomes an error, with a note saying why."""
        marks = ",".join("?" * len(ext_ids))
        found = self.store.query(f"SELECT id FROM whale_trades WHERE ext_id IN ({marks})", tuple(ext_ids))
        ids = [int(row["id"]) for row in found]
        assert len(ids) == len(ext_ids), (key, ext_ids)
        self.store.set_whale_trade_disposition(ids, ERROR, None)
        for fill_id in ids:
            self.store.set_whale_trade_details(fill_id, {"cluster_note": f"cluster {key} not emitted: {why}"})

    def _note(
        self, bot: str, index: int, tally: dict[str, list[int]], *, contradicted: int = 0, unreadable: int = 0
    ) -> str:
        """The run note, worded like the notes the source bots write."""

        def sentence(key: str) -> str:
            new, kept, older, unread = tally.get(key, (0, 0, 0, 0))
            what, kept_as = RECORD_WORDS[key]
            parts = []
            if new:
                parts.append(f"{new} new {what}{'' if new == 1 else 's'}, {kept} {kept_as}")
            if older:
                parts.append(f"{older} older stored as history")
            if unread:
                parts.append(f"{unread} could not be read (asked for again later)")
            return ", ".join(parts) or "nothing new"

        if bot != BOT_CONGRESS:
            note = sentence(SRC_FORM4 if bot == BOT_FORM4 else BOT_WHALES)
            if contradicted:
                note += f"; {contradicted} signal{'' if contradicted == 1 else 's'} marked contradicted by the chain"
            if unreadable:
                note += f"; {unreadable} unreadable row{'' if unreadable == 1 else 's'} counted"
            return note
        wait = float(self.settings.senate_poll_seconds) - float(self.settings.house_poll_seconds)
        senate = sentence(SRC_SENATE) if index % 2 == 0 else f"next poll in {wait:.0f} s"
        return f"House: {sentence(SRC_HOUSE)}; Senate: {senate}"

    # -- the pipeline --------------------------------------------------------------------------------
    async def _pipeline(self, at: datetime, depth: str) -> None:
        """CONVERGENCE, then BRIEF, each only when it has something to do (as the engine's own
        pipeline loop does), then the ledger when there are new alerts."""
        self.clock.at = at
        if depth == "none":
            return
        if self.engine.bots[BOT_CONVERGENCE].pending():
            queued = [row["id"] for row in self.store.signals_to_score()]
            await self.engine.run_bot(BOT_CONVERGENCE)
            # Without BRIEF to follow, the snapshot is taken as this run ends: it took until "now".
            self._stamp_engine_run(at, at if depth == "full" else self.now)
            marks = ",".join("?" * len(queued))
            self.store.execute(
                f"UPDATE signals SET scored_at = ? WHERE id IN ({marks}) AND scored_at IS NOT NULL",
                (iso(at), *queued),
            )
        if depth == "full":
            await self._brief(at)

    async def _brief(self, at: datetime) -> None:
        self.clock.at = at
        if not self.engine.bots[BOT_BRIEF].pending():
            return
        before = {row["id"]: row["attempts"] for row in self.store.query("SELECT id, attempts FROM alerts")}
        await self.engine.run_bot(BOT_BRIEF)
        self._stamp_engine_run(at, at)
        stamp = iso(at)
        created = False
        for row in self.store.query("SELECT id, attempts FROM alerts"):
            if row["id"] not in before:
                created = True
                self.store.execute("UPDATE alerts SET created_at = ? WHERE id = ?", (stamp, row["id"]))
            if row["attempts"] > before.get(row["id"], 0):  # tried in this run: delivered or failed
                self.store.execute(
                    "UPDATE alerts SET last_attempt_at = ?, "
                    "delivered_at = CASE WHEN delivered_at IS NULL THEN NULL ELSE ? END WHERE id = ?",
                    (stamp, stamp, row["id"]),
                )
        if created:
            await self._ledger(at + timedelta(seconds=1))

    def _stamp_engine_run(self, started: datetime, finished: datetime) -> None:
        self.store.execute(
            "UPDATE bot_runs SET started_at = ?, finished_at = ? WHERE id = (SELECT MAX(id) FROM bot_runs)",
            (iso(started), iso(finished)),
        )

    def _delivery_retry_due(self) -> datetime | None:
        """When BRIEF next retries an undelivered brief, by its own back-off rule."""
        due = []
        for alert in self.store.pending_alerts(MAX_ATTEMPTS):
            last = parse_iso(alert["last_attempt_at"])
            if last is not None:
                due.append(last + timedelta(seconds=retry_wait(alert["attempts"])))
        return min(due, default=None)

    async def _ledger(self, at: datetime) -> None:
        self.clock.at = at
        newest = int(self.store.scalar("SELECT COALESCE(MAX(id), 0) FROM paper_positions"))
        await self.engine.run_ledger()
        self.store.execute("UPDATE paper_positions SET created_at = ? WHERE id > ?", (iso(at), newest))

    # -- telling the story: one helper per kind of record ----------------------------------------------
    def insider(
        self, session: Session, at: datetime, ticker: str, person: int, role: str, usd: float, *,
        days_before: int = 1, increase: float | None = 4.0, **form: Any,
    ) -> Filing:  # fmt: skip
        """A kept Form 4 published at ``at``: one open-market purchase of about ``usd`` made
        ``days_before`` business days earlier, and its signal. ``increase`` is how much the
        purchase added to the holding, in percent (None: a new position)."""
        issuer = ISSUERS[ticker]
        traded = business_days_back(to_eastern(at).date(), days_before)
        price = self.book.close(issuer.subject, traded)
        shares = float(max(100, round(usd / price / 100) * 100))
        after = shares if increase is None else float(round(shares * (1.0 + 100.0 / increase)))
        row = {"code": "P", "shares": shares, "price": price, "date": traded.isoformat(), "after": after}
        filing = self.records.form4(issuer, person, role, [row], at, **form)
        if increase is None:
            facts: dict[str, Any] = {"new_position": True}
        else:
            facts = {"holding_increase_pct": round(100.0 * shares / (after - shares), 1)}
        signal = self.records.insider_signal(filing, issuer, role, **facts)
        self.add(session, BOT_FORM4, at, Find(filing=filing, signals=[signal]))
        return filing

    def small_buy(self, session: Session, at: datetime, ticker: str, person: int, usd: float) -> None:
        """A Form 4 killed for being under the dollar threshold. Its buyer still counts as a
        co-buyer when the issuer's other purchases are scored."""
        issuer = ISSUERS[ticker]
        traded = business_days_back(to_eastern(at).date(), 1)
        price = self.book.close(issuer.subject, traded)
        shares = float(round(usd / price / 10) * 10)
        row = {"code": "P", "reason": "f4_below_threshold", "shares": shares, "price": price,
               "date": traded.isoformat(), "after": shares * 6}  # fmt: skip
        self.add(
            session, BOT_FORM4, at, Find(filing=self.records.form4(issuer, person, "director", [row], at))
        )

    def form4_noise(
        self,
        session: Session,
        moments: list[datetime],
        reasons: list[str] | None = None,
        *,
        backfill: bool = False,
    ) -> None:
        """One Form 4 the hard filter kills per moment; the reasons follow their weights unless given."""
        if reasons is None:
            reasons = self.rng.choices(
                list(NOISE_WEIGHTS), weights=list(NOISE_WEIGHTS.values()), k=len(moments)
            )
        for at, reason in zip(moments, reasons, strict=True):
            self.add(
                session, BOT_FORM4, at, Find(filing=self.records.form4_noise(reason, at, backfill=backfill))
            )

    def report(
        self, session: Session, at: datetime, source: str, who: str | None, rows: list[tuple[Any, ...]], *,
        pipeline: str = "full", error: str | None = None, **form: Any,
    ) -> Filing:  # fmt: skip
        """A PTR filed at ``at`` by the member ``who`` (None: a filer who is not a member). Each
        row is ``(type, ticker, amount bracket, days from trade to filing)`` and, optionally, a
        dict of further row fields. ``error``: the report could not be fetched."""
        member = MEMBERS.get(who or "")
        filed = to_eastern(at).date()
        built = []
        for tx, ticker, amount, lag, *more in rows:
            issuer = ISSUERS.get(ticker or "")
            row = {"tx": tx, "ticker": ticker, "amount": amount,
                   "asset": f"{issuer.name} ({ticker})" if issuer else "",
                   "date": None if lag is None else trade_day(filed, lag).isoformat()}  # fmt: skip
            row.update(more[0] if more else {})
            built.append(row)
        filing = self.records.ptr(source, member, built, at.replace(microsecond=0), **form)
        if error:
            filing.disposition, filing.kill_reason = ERROR, None
            filing.payload["error"] = error
        signals = (
            self.records.congress_signals(filing, member) if member and filing.disposition == KEPT else []
        )
        find = Find(filing=filing, signals=signals, pipeline=pipeline)
        self.add(session, BOT_CONGRESS, at, find, senate=source == SRC_SENATE)
        return filing

    def dead_report(
        self, session: Session, at: datetime, source: str, reason: str, *, backfill: bool = False
    ) -> None:
        """A PTR the hard filter kills, or cannot read, for ``reason``."""
        rng = self.rng
        chamber = "house" if source == SRC_HOUSE else "senate"
        who = rng.choice([m.key for m in MEMBERS.values() if m.chamber == chamber])
        lag = int(rng.triangular(5, 45, 33))
        if reason in ("ptr_paper_unparsed", "ptr_no_transactions"):
            self.report(session, at, source, who, [], paper=reason == "ptr_paper_unparsed", backfill=backfill)
        elif reason == "ptr_not_member":
            row = ("purchase", QUIET_TICKERS[0], 2, lag, {"reason": reason})
            self.report(session, at, source, None, [row], backfill=backfill)
        else:
            tx, ticker, amount, more = PTR_NOISE[reason]
            row = (
                tx,
                ticker,
                amount,
                None if reason == "ptr_unreadable_row" else lag,
                {**more, "reason": reason},
            )
            self.report(session, at, source, who, [row] * rng.choice((1, 1, 2)), backfill=backfill)

    def history(self, session: Session, previous: Session | None, house: int, senate: int) -> None:
        """Older reports stored as context when a session opens: filed since the desk last looked
        (45 days back at most) and past the alert age limit, so they are never alerted."""
        rng = self.rng
        newest = session.start - timedelta(hours=float(self.settings.alert_max_age_hours) + 1)
        oldest = session.start - timedelta(days=int(self.settings.congress_backfill_days))
        if previous is not None:
            oldest = max(oldest, previous.end)
        for source, count in ((SRC_HOUSE, house), (SRC_SENATE, senate)):
            chamber = "house" if source == SRC_HOUSE else "senate"
            members = [m.key for m in MEMBERS.values() if m.chamber == chamber]
            for _ in range(count):
                filed = oldest + (newest - oldest) * rng.random()
                if rng.random() < 0.6:
                    lag = rng.randrange(46, 75) if rng.random() < 0.1 else int(rng.triangular(5, 45, 33))
                    row = (rng.choice(("purchase", "purchase", "sale_full", "sale_partial")), rng.choice(QUIET_TICKERS),
                           rng.choice((1, 1, 2, 2, 3, 4)), lag,
                           {"owner": rng.choice(("self", "self", "spouse", "joint", "child"))})  # fmt: skip
                    self.report(session, filed, source, rng.choice(members), [row], backfill=True)
                else:
                    self.dead_report(session, filed, source, rng.choice(PTR_FILING_REASONS), backfill=True)

    def cluster(
        self, session: Session, first_at: datetime, market: str, outcome: int, buys: list[tuple[int, float, float, int]],
        *, pipeline: str = "full", opposing: tuple[tuple[int, float], ...] = (), dust: tuple[tuple[int, float], ...] = (),
    ) -> Signal:  # fmt: skip
        """A cluster of tracked wallets (``buys``: place on the tracked list, dollars, price,
        seconds after the first fill), the fills around it that the tracker kills, and its signal.
        ``opposing``: wallets that went the other way (place, dollars); ``dust``: buyers too small
        to count."""
        where = MARKETS[market]
        fills, signal = self.records.cluster(
            where, outcome, buys, first_at, opposing=(len(opposing), sum(usd for _, usd in opposing))
        )
        price = float(signal.entry_price or 0.0)
        for number, (place, usd) in enumerate(opposing):
            at = first_at + timedelta(seconds=40 + 35 * number)
            if number == 0:  # one sells the outcome, the others buy the other side
                fills.append(self.records.fill(place, where, outcome, "SELL", usd, round(price - 0.004, 3), at,
                                               reason="pm_not_buy"))  # fmt: skip
            else:
                fills.append(self.records.fill(place, where, 1 - outcome, "BUY", usd, round(1.0 - price, 3), at,
                                               reason="pm_no_cluster"))  # fmt: skip
        for place, usd in dust:
            at = first_at + timedelta(seconds=25)
            fills.append(
                self.records.fill(place, where, outcome, "BUY", usd, round(price, 3), at, reason="pm_dust")
            )
        self.book.quote_token(where.token(outcome), first_at, round(price - 0.01, 3), round(price + 0.01, 3))
        last = first_at + timedelta(seconds=max(after for *_rest, after in buys))
        # No stray fill may share the window, nor open an earlier window that would take it in.
        window = timedelta(seconds=float(self.settings.whale_window_seconds) + WINDOW_MARGIN_SECONDS)
        self._windows.append((where.condition_id, iso(first_at - window), iso(first_at + window)))
        self._cluster_fills[signal.key] = [
            row["ext_id"] for row in fills if row["side"] == "BUY" and row["outcome_index"] == outcome
        ]
        self.add(session, BOT_WHALES, last, Find(fills=fills, signals=[signal], pipeline=pipeline))
        return signal

    def dissolve(self, session: Session, signal: Signal, place: int, at: datetime) -> None:
        """Before the window of ``signal``'s cluster closes, the wallet in ``place`` buys the other
        outcome back to a flat position. The tracker stores that fill and recomputes the cluster,
        which now has fewer wallets than it needs: the same signal, refreshed, scored as dissolved."""
        details = signal.details
        where = next(m for m in MARKETS.values() if m.condition_id == details["condition_id"])
        leaving = next(w for w in details["wallets"] if w["list_rank"] == place)
        other = round(1.0 - float(signal.entry_price or 0.0), 3)
        hedge = self.records.fill(place, where, 1 - details["outcome_index"], "BUY", round(leaving["shares"] * other, 2),
                                  other, at, reason="pm_no_cluster")  # fmt: skip
        remaining = [w for w in details["wallets"] if w is not leaving]
        self.add(session, BOT_WHALES, at, Find(fills=[hedge], signals=[with_wallets(signal, remaining, at)]))

    def contradict(self, session: Session, signal: Signal, place: int, at: datetime) -> None:
        """WHALE TRACKER emitted ``signal`` while the node had no receipt yet for the fill of the
        wallet in ``place``. A later round, with the window still open, finds the receipt, and it
        contradicts that fill. A signal cannot be withdrawn: it keeps every fact it was emitted with
        and records ``onchain_verified`` false and why, which flags it for re-scoring (the rubric's
        veto; a brief already sent keeps its alert). The cluster's fills become errors and the run
        counts one error (bots/whales.py, docs/ARCHITECTURE.md)."""
        details = signal.details
        wrong = next(w for w in details["wallets"] if w["list_rank"] == place)
        first = (f"no OrderFilled log of {wrong['address']} in this transaction fits; the closest, log 212, "
                 f"differs in shares (chain {round(wrong['shares'] / 10, 2)}, feed {wrong['shares']})")  # fmt: skip
        fills = self._cluster_fills[signal.key]
        why = f"the chain contradicts 1 of {len(fills)} fill(s); first: {first}"
        doubted = replace(signal, details={**details, "onchain_verified": False, "onchain_reason": why})
        self.add(session, BOT_WHALES, at, Find(signals=[doubted], contradicted=(fills, why)))

    def fill_noise(self, session: Session, moments: list[datetime], *, backfill: bool = False) -> None:
        """One fill per moment that belongs to no cluster."""
        rng = self.rng
        for at in moments:
            place = rng.randrange(1, TRACKED_WALLETS + 1)
            usd = round(
                rng.choice((180, 420, 950, 1_800, 3_600, 7_500, 12_000, 26_000, 61_000))
                * rng.uniform(0.6, 1.4),
                2,
            )
            price: float | None = round(rng.uniform(0.06, 0.94), 3)
            market, side, reason = rng.choice(OPEN_MARKETS), "BUY", "pm_no_cluster"
            kind = rng.random()
            if kind < 0.05:
                market, reason = "samplecoin", "pm_excluded_market"
            elif kind < 0.09:
                market, reason = "launch", "pm_resolved"
            elif kind < 0.25:
                side, reason = "SELL", "pm_not_buy"
            elif kind < 0.29:  # a redemption is activity, not a trade: it has no price
                side, reason, price = "REDEEM", "pm_not_buy", None
            fill = self.records.fill(place, MARKETS[market], rng.randrange(2), side, usd, price, at, reason=reason,
                                     backfill=backfill)  # fmt: skip
            self.add(session, BOT_WHALES, at, Find(fills=[fill]))

    def _clear_windows(self) -> None:
        """Noise is drawn before the story places its clusters, so a stray fill can land on a
        cluster's market around its window, where the tracker would have netted it into that
        cluster. Such a fill moves to the first open market that has no cluster at the time."""
        noise = [
            row for finds in self.finds.values() for find in finds if not find.signals for row in find.fills
        ]
        for row in noise:
            busy = {cid for cid, start, end in self._windows if start <= row["traded_at"] <= end}
            if row["condition_id"] not in busy:
                continue
            market = next(MARKETS[k] for k in OPEN_MARKETS if MARKETS[k].condition_id not in busy)
            row.update(condition_id=market.condition_id, market_slug=market.slug, event_slug=market.slug,
                       title=market.title)  # fmt: skip
            if row["outcome_index"] is not None:
                row["token_id"] = market.token(row["outcome_index"])

    def during(
        self, session: Session, bot: str, count: int, *, until: datetime | None = None
    ) -> list[datetime]:
        """``count`` moments of ``session``, in order, that a run of ``bot`` still comes after."""
        span = int(((until or session.slots[bot][-1]) - session.start).total_seconds())
        return sorted(session.start + timedelta(seconds=self.rng.randrange(60, span)) for _ in range(count))

    # -- the story -----------------------------------------------------------------------------------
    def tell(self) -> None:
        """Everything the source bots find, session by session."""
        *earlier, today = self.sessions
        self._background(earlier)
        chief_traded, officer_traded = self._today_form4(today, earlier[-1])
        self._earlier(earlier, chief_traded, officer_traded)
        self._today_congress(today)
        self._today_whales(today)
        self._clear_windows()

    def _background(self, earlier: list[Session]) -> None:
        """The noise of the older sessions, and the history each of them stored as it opened."""
        rng = self.rng
        previous = None
        for session, (house, senate) in zip(earlier, PTR_HISTORY, strict=True):
            self.history(session, previous, house, senate)
            self.form4_noise(session, self.during(session, BOT_FORM4, FORM4_PER_EARLIER_SESSION))
            for source, minutes in ((SRC_HOUSE, 80), (SRC_HOUSE, 190), (SRC_SENATE, 135)):
                self.dead_report(session, session.at(minutes), source, next(self._ptr_reasons))
            self.fill_noise(session, self.during(session, BOT_WHALES, FILLS_PER_EARLIER_SESSION))
            previous = session
        first = earlier[0]
        older = edgar_moments(
            first.start - timedelta(days=6), first.start - timedelta(hours=49), FORM4_HISTORY, rng
        )
        self.insider(first, older.pop(len(older) // 2), "MOCKB", 19, "director", 420_000, backfill=True)
        self.form4_noise(first, older, backfill=True)
        before = sorted(
            first.start - timedelta(seconds=rng.randrange(3_600, 250_000)) for _ in range(FILLS_HISTORY)
        )
        self.fill_noise(first, before, backfill=True)

    def _earlier(self, earlier: list[Session], chief_traded: date, officer_traded: date) -> None:
        """What the six older sessions found. The scores in the comments are the ones the packaged
        rubric gives; they are computed by CONVERGENCE, not written here."""
        e1, e2, e3, e4, e5, e6 = earlier
        # 1: a chief executive adds half again to a holding (90: briefed; the position has since closed).
        self.insider(e1, e1.at(50), "EXMPL", 1, "ceo", 1_250_000, increase=50.0)
        # 2: a member buys in an industry their committee oversees (85), a lone director buys (55).
        self.report(e2, e2.at(40), SRC_HOUSE, "placeholder", [("purchase", "PLCH", 4, 7)])
        self.insider(e2, e2.at(120), "SPECM", 2, "director", 300_000)
        # 3: a committee chair sells (85: briefed, but the ledger is long-only); a party whip sells (64).
        self.report(e3, e3.at(35), SRC_HOUSE, "example", [("sale_full", "FICTN", 6, 7)])
        self.report(e3, e3.at(140), SRC_HOUSE, "madeup", [("sale_partial", "NOTRL", 5, 12)])
        # 4: three insiders of one issuer buy within hours. The first (70) is re-scored and briefed
        #    when the second arrives (85); the later ones clear the threshold inside the cool-down.
        self.insider(e4, e4.at(30), "DEMO", 3, "cfo", 600_000)
        self.insider(e4, e4.at(95), "DEMO", 4, "director", 300_000)
        self.insider(e4, e4.at(170), "DEMO", 5, "coo", 400_000)
        #    ... and five wallets buy one outcome (94); that market has since resolved.
        bowl = MARKETS["bowl"]
        self.cluster(e4, e4.at(200), "bowl", 0, [(4, 52_000, 0.55, 0), (17, 38_000, 0.55, 60), (23, 41_000, 0.56, 120),
                                                 (31, 27_000, 0.56, 180), (38, 22_000, 0.57, 240)])  # fmt: skip
        self.book.resolve(
            bowl.condition_id, e4.end + timedelta(days=4), {bowl.token(0): 1.0, bowl.token(1): 0.0}
        )
        # 5: a chief executive buys at an issuer without a ticker (85: briefed, nothing to price);
        #    a president opens a position (88); four wallets at modest size (70).
        self.insider(e5, e5.at(45), NO_TICKER, 6, "ceo", 2_000_000)
        self.insider(e5, e5.at(150), "SMPLB", 7, "president", 1_100_000, increase=None)
        self.cluster(e5, e5.at(100), "census", 1, [(12, 11_000, 0.33, 0), (26, 9_500, 0.34, 200), (35, 6_000, 0.34, 420),
                                                   (44, 5_500, 0.35, 610)])  # fmt: skip
        # 6: a member buys options (85: briefed, but a PTR gives no strike or expiry to price);
        #    three wallets buy an outcome already priced as certain (32).
        calls = {
            "kind": "option",
            "option_kind": "call",
            "asset": "Placeholder Energy Partners LP (PLCH) call options",
        }
        self.report(e6, e6.at(60), SRC_HOUSE, "placeholder", [("purchase", "PLCH", 3, 7, calls)])
        self.cluster(
            e6,
            e6.at(180),
            "census",
            0,
            [(8, 40_000, 0.985, 0), (19, 30_000, 0.985, 300), (41, 20_000, 0.986, 700)],
        )
        #    Among the older reports it stored as it opened are the purchases that corroborate
        #    today's signals: two senators in SPECM, one in FICTN, a representative in NOTRL. Each
        #    was traded more than 30 days before the insider purchase it supports, so the support
        #    runs one way only and no score stored earlier is left behind by a later record.
        filed = e5.end + (e6.start - timedelta(hours=49) - e5.end) / 2
        today = to_eastern(self.now).date()

        def on(day: date) -> dict[str, Any]:
            return {"date": business_day_on_or_before(day).isoformat()}

        self.report(e6, filed, SRC_SENATE, "sampleton", [("purchase", "SPECM", 3, None, on(today - timedelta(days=20)))],
                    backfill=True)  # fmt: skip
        self.report(e6, filed + timedelta(hours=3), SRC_SENATE, "fictional",
                    [("purchase", "SPECM", 2, None, on(today - timedelta(days=26))),
                     ("purchase", "FICTN", 3, None, on(chief_traded - timedelta(days=38)))], backfill=True)  # fmt: skip
        self.report(e6, filed - timedelta(hours=5), SRC_HOUSE, "madeup",
                    [("purchase", "NOTRL", 2, None, on(officer_traded - timedelta(days=36)))], backfill=True)  # fmt: skip

    def _today_form4(self, today: Session, previous: Session) -> tuple[date, date]:
        """The Form 4s published since the previous session closed. Returns the trade dates of the
        two purchases that older congressional reports corroborate."""
        rng = self.rng
        newest_run = max(t for t in today.slots[BOT_FORM4] if t != today.failed[BOT_FORM4])
        pool = edgar_moments(previous.end, newest_run - timedelta(seconds=30), FORM4_TODAY, rng)

        def moment(share: float) -> datetime:
            return pool.pop(int(share * (len(pool) - 1)))

        amended_at, director_at, second_at, first_at, chief_at = (
            moment(q) for q in (0.97, 0.95, 0.94, 0.93, 0.9)
        )
        # A chief executive buys where a senator on the committee of jurisdiction bought before (95).
        chief = self.insider(today, chief_at, "FICTN", 8, "ceo", 1_600_000)
        # A director joins a president and two smaller buyers: a cluster of four (85).
        self.small_buy(today, first_at, "SMPLB", 9, 60_000)
        self.small_buy(today, second_at, "SMPLB", 10, 130_000)
        self.insider(today, director_at, "SMPLB", 11, "director", 300_000)
        # The chief executive's purchase again, in an amendment: killed as a repeat.
        bought = chief.transactions[0]
        again = {"code": "P", "reason": "f4_amendment_duplicate", "shares": bought.shares, "price": bought.price,
                 "date": bought.tx_date, "after": bought.details["shares_after"]}  # fmt: skip
        repeat = self.records.form4(ISSUERS["FICTN"], 8, "ceo", [again], amended_at, form_type="4/A")
        self.add(today, BOT_FORM4, amended_at, Find(filing=repeat))
        # One purchase per remaining component: a new position (63), a plain congressional overlap
        # (64), a blank-check issuer (55), a late filing (50), a penny stock (45), a footnote that
        # hints at an offering (44), a fund as the buyer (40).
        self.insider(today, moment(0.72), "EXMPL", 12, "director", 260_000, increase=None)
        officer = self.insider(today, moment(0.6), "NOTRL", 13, "officer", 450_000)
        self.insider(today, moment(0.5), "VOIDC", 14, "ceo", 500_000)
        self.insider(today, moment(0.42), "PRTND", 15, "cfo", 350_000, days_before=6)
        self.insider(today, moment(0.34), "PNYEX", 16, "director", 300_000)
        self.insider(today, moment(0.26), "MADEM", 17, "officer", 800_000, flags=("offering_hint",))
        self.insider(today, moment(0.18), "HYPTH", 18, "ten_percent_owner", 700_000, entity=True)
        for share, disposition in ((0.8, UNPARSED), (0.66, ERROR), (0.3, UNPARSED), (0.1, ERROR)):
            at = moment(share)
            self.add(today, BOT_FORM4, at, Find(filing=self.records.form4_unread(at, disposition)))
        # Everything else is noise: every reason at least once, the rest by weight.
        extra = rng.choices(
            list(NOISE_WEIGHTS), weights=list(NOISE_WEIGHTS.values()), k=len(pool) - len(NOISE_WEIGHTS)
        )
        reasons = [*NOISE_WEIGHTS, *extra]
        rng.shuffle(reasons)
        self.form4_noise(today, pool, reasons)
        return date.fromisoformat(chief.transactions[0].tx_date), date.fromisoformat(
            officer.transactions[0].tx_date
        )

    def _today_congress(self, today: Session) -> None:
        def after(hours: float) -> datetime:
            return today.start + timedelta(seconds=int(hours * 3600))

        # A third member in SPECM, after the two senators: a cluster (83: briefed).
        third = self.report(
            today, after(3.2), SRC_HOUSE, "notreal", [("purchase", "SPECM", 4, 7, {"owner": "spouse"})]
        )
        # A party whip on an economy-wide committee (66); a child's small sale (20); a senator
        # buying where insiders bought three weeks ago (67); a purchase disclosed late (35).
        self.report(today, after(7.5), SRC_HOUSE, "madeup", [("purchase", "LONGN", 3, 12)])
        self.report(
            today, after(11), SRC_HOUSE, "specimen", [("sale_partial", "SMPLB", 1, 22, {"owner": "child"})]
        )
        self.report(
            today, after(14), SRC_SENATE, "sampleton", [("purchase", "DEMO", 1, 16, {"owner": "joint"})]
        )
        self.report(today, after(18), SRC_SENATE, "mockford", [("purchase", "PLCH", 3, 52)])
        # The SPECM purchase again, in an amended report: killed as a repeat.
        repeat = {
            "owner": "spouse",
            "date": third.transactions[0].tx_date,
            "reason": "ptr_amendment_duplicate",
        }
        self.report(
            today, after(21), SRC_HOUSE, "notreal", [("purchase", "SPECM", 4, None, repeat)], amendment=1
        )
        for hours, source in ((1.4, SRC_HOUSE), (5.1, SRC_HOUSE), (8.8, SRC_HOUSE), (12.6, SRC_HOUSE), (16.3, SRC_HOUSE),
                              (19.7, SRC_HOUSE), (24.2, SRC_HOUSE), (27.9, SRC_HOUSE), (6.4, SRC_SENATE),
                              (15.2, SRC_SENATE), (23.3, SRC_SENATE), (26.1, SRC_SENATE)):  # fmt: skip
            self.dead_report(today, after(hours), source, next(self._ptr_reasons))
        refused = HTTPError(502, HOUSE_URL, "Bad Gateway")
        self.report(
            today, after(22.5), SRC_HOUSE, "example", [], error=f"{type(refused).__name__}: {refused}"
        )
        # Twenty minutes ago: a member of the committee of jurisdiction buys (85). The brief went
        # out; the ledger cannot enter before the next close.
        self.report(
            today, self.now - timedelta(seconds=1300), SRC_HOUSE, "specimen", [("purchase", "MOCKB", 4, 7)]
        )
        # In the run that ends as the snapshot is taken: a sale CONVERGENCE has not seen yet.
        self.report(today, self.now - timedelta(seconds=100), SRC_HOUSE, "long", [("sale_full", "LONGN", 6, 9)],
                    pipeline="none")  # fmt: skip

    def _today_whales(self, today: Session) -> None:
        now, cup = self.now, MARKETS["cup"]
        # A long shot in a thin market with two wallets against it (16), and a cluster whose
        # signal the scorer cannot read: one wallet's net dollars arrived as formatted text, so
        # CONVERGENCE parks it as a scoring error.
        self.cluster(today, today.at(300), "league", 1, [(11, 2_400, 0.02, 0), (27, 2_100, 0.02, 90), (40, 1_500, 0.021, 200)],
                     opposing=((5, 3_000), (18, 1_200)), dust=((49, 40),))  # fmt: skip
        unread = self.cluster(today, today.at(540), "census", 0, [(15, 9_000, 0.44, 0), (30, 7_000, 0.44, 200),
                                                                  (42, 5_000, 0.45, 500)])  # fmt: skip
        garbled = unread.details["wallets"][0]
        garbled["usd"] = f"{garbled['usd']:,.2f}"
        # Three small wallets make a cluster (60); six minutes later, with the window still open,
        # one of them buys the other outcome back to a flat position. Two are left: dissolved (0).
        parade = self.cluster(today, today.at(960), "parade", 0, [(19, 2_600, 0.27, 0), (34, 1_900, 0.27, 120),
                                                                  (46, 1_400, 0.28, 230)])  # fmt: skip
        self.dissolve(today, parade, 34, today.at(966))
        # Four wallets load one outcome (briefed). The node had no receipt yet for one of the fills; two
        # rounds later it has, and the receipt contradicts that fill. The alert stands, the signal records
        # the contradiction and is re-scored to 0 by the veto, and the cluster's fills become errors.
        doubted = self.cluster(today, today.at(1110), "census", 1, [(8, 52_000, 0.55, 0), (17, 38_000, 0.55, 45),
                                                                    (26, 24_000, 0.56, 110), (41, 17_000, 0.56, 200)])  # fmt: skip
        doubted.details["onchain_reason"] = (
            "1 of 4 fill(s) could not be checked; first: the node has no receipt for this transaction (yet)"
        )
        self.contradict(today, doubted, 26, today.at(1110) + timedelta(seconds=320))
        # Two hours ago a wallet's poll served a row with a field the verified format does not have. It is
        # counted as unreadable once, never stored or guessed at: a change of the feed shows up this way.
        self.add(today, BOT_WHALES, now - timedelta(hours=2),
                 Find(unreadable=[(f"unreadable:{'5e' * 8}:0", "unknown_field")]))  # fmt: skip
        # Nine hours ago: four wallets, two of them in the top ten (92: briefed; the price has
        # risen since). Five hours later six more buy the same outcome (90): inside the cool-down.
        self.cluster(today, now - timedelta(hours=9), "cup", 0, [(3, 190_000, 0.41, 0), (9, 150_000, 0.41, 150),
                                                                 (21, 110_000, 0.42, 330), (36, 70_000, 0.42, 540)])  # fmt: skip
        self.book.quote_token(cup.token(0), now - timedelta(hours=5), 0.47, 0.49)
        self.cluster(today, now - timedelta(hours=4), "cup", 0, [(7, 14_000, 0.47, 0), (14, 12_000, 0.47, 100),
                                                                 (22, 10_000, 0.48, 250), (29, 9_000, 0.48, 400),
                                                                 (33, 8_000, 0.48, 520), (47, 7_000, 0.49, 700)])  # fmt: skip
        # Seven minutes ago, after the console stopped printing: five wallets in the market with the
        # longest title (94). The brief exists but every delivery attempt has failed so far.
        self.cluster(today, now - timedelta(seconds=420), "referendum", 0, [(2, 45_000, 0.62, 0), (13, 35_000, 0.62, 12),
                                                                            (24, 30_000, 0.62, 25), (37, 22_000, 0.63, 33),
                                                                            (45, 18_000, 0.63, 40)])  # fmt: skip
        # A minute ago: four wallets (91). CONVERGENCE has passed it; BRIEF has not run yet.
        self.cluster(today, now - timedelta(seconds=60), "monorail", 1, [(6, 80_000, 0.3, 0), (10, 60_000, 0.3, 15),
                                                                         (16, 40_000, 0.31, 30), (28, 30_000, 0.31, 48)],
                     pipeline="score")  # fmt: skip
        self.fill_noise(
            today, self.during(today, BOT_WHALES, FILLS_TODAY, until=now - timedelta(seconds=500))
        )

    # -- playing it ----------------------------------------------------------------------------------
    async def run(self) -> None:
        """Play the story in order: every run of every source bot, the pipeline after each run
        that emitted a signal, BRIEF's retries as they fall due and the ledger on its own cadence.
        Then move every wall-clock stamp to its moment of the story."""
        self.tell()
        self.store.replace_tracked_whales(self.records.wallets)
        self.store.kv_set("session_started_at", iso(self.opened))
        events: list[tuple[datetime, int, str, Session, int]] = []
        for session in self.sessions:
            for order, bot in enumerate(RUN_SECONDS):
                events += [(at, order, bot, session, index) for index, at in enumerate(session.slots[bot])]
            refresh = session.start + timedelta(seconds=5)
            while refresh <= session.end:
                events.append((refresh, len(RUN_SECONDS), LEDGER, session, 0))
                refresh += timedelta(seconds=REFRESH_SECONDS)
        events.sort(key=lambda event: event[:2])
        try:
            for at, _, what, session, index in events:
                while (due := self._delivery_retry_due()) is not None and due <= at:
                    await self._brief(due)
                if what == LEDGER:
                    await self._ledger(at)
                elif depth := self._source_run(session, what, index):
                    await self._pipeline(at + timedelta(seconds=RUN_SECONDS[what]), depth)
        finally:
            await self.http.aclose()
        self._restamp()

    def _restamp(self) -> None:
        """Move what the store stamped with the wall clock to the moment of the story it belongs
        to (see the module docstring)."""
        first_run = self.sessions[0].slots[BOT_WHALES][0]
        opened_run = self.sessions[-1].slots[BOT_WHALES][0]
        every = float(self.settings.whale_leaderboard_refresh_seconds)
        refreshed = opened_run + timedelta(
            seconds=every * int((self.now - opened_run).total_seconds() // every)
        )
        with self.store.tx() as conn:
            conn.executemany("UPDATE filings SET observed_at = ? WHERE id = ?", self._filing_stamps)
            conn.executemany("UPDATE whale_trades SET observed_at = ? WHERE id = ?", self._fill_stamps)
            conn.executemany(
                "UPDATE unreadable_rows SET observed_at = ? WHERE source = ? AND key = ?",
                self._unreadable_stamps,
            )
            conn.executemany(
                "UPDATE signals SET created_at = ?, updated_at = ? WHERE id = ?", self._signal_stamps
            )
            conn.executemany("UPDATE signals SET updated_at = ? WHERE id = ?", self._refresh_stamps)
            conn.executemany(
                "UPDATE bot_runs SET started_at = ?, finished_at = ? WHERE id = ?", self._run_stamps
            )
            conn.execute("UPDATE whales SET first_seen = ?, updated_at = ?", (iso(first_run), iso(refreshed)))
            conn.execute("UPDATE kv SET updated_at = ?", (iso(self.opened),))


def build(settings: Settings, store: Store, *, now: datetime | None = None) -> dict[str, int]:
    """Fill an empty database with the sample desk as of ``now`` (default: the present moment; a
    naive datetime is taken as UTC, as everywhere in the project) and return what was stored, in
    the order of a one-line summary.

    Raises ``ValueError`` when the database already holds a filing, a fill or a signal: sample
    records never mix with real ones. Makes no network request. The same ``now`` always gives
    the same database.
    """
    for table in ("filings", "whale_trades", "signals"):
        if store.scalar(f"SELECT COUNT(*) FROM {table}"):
            raise ValueError("the sample desk needs an empty database: this one already holds records")
    defaults = Settings()
    for name in PINNED_SETTINGS:
        setattr(settings, name, getattr(defaults, name))
    moment = now or utcnow()
    moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    store.kv_set(KV_SAMPLE_DESK, {"built_for": iso(moment.replace(microsecond=0))})  # before any record
    desk = Desk(settings, store, moment.replace(microsecond=0))
    with quiet(desk.console):
        asyncio.run(desk.run())
    stored = {"filings": "filings", "whale fills": "whale_trades", "signals": "signals", "briefs": "alerts",
              "paper positions": "paper_positions"}  # fmt: skip
    return {what: int(store.scalar(f"SELECT COUNT(*) FROM {table}")) for what, table in stored.items()}
