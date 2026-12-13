"""Bot 1 - FORM 4 WATCH.

Follows the Form 4 and 4/A filings that EDGAR publishes, reads each one, judges every row with the
hard filter of :mod:`insiderdesk.form4_rules`, stores the filing with a disposition for every row,
and hands each filing whose open-market purchases survive to CONVERGENCE as one ``insider_buy``
signal. It reads public data only and never trades.

One pass
--------
1. **List.** The "latest filings" Atom feed is read page by page, newest first, until a page lists
   nothing that is not on file (or already waiting), or :data:`MAX_FEED_PAGES` pages were read.
   When its first page cannot be fetched or read, or is empty while EDGAR is open, EDGAR full-text
   search (EFTS) lists today's filings and those of the business day before (Eastern dates) instead,
   for this pass only. The way that worked, and when, is kept under :data:`DISCOVERY_KEY` once the
   catching up below has run too: a pass the host stops before then leaves the record as it was.
   **Catching up.** The filing days that a listing left out since the last one that worked are kept
   under :data:`CATCHUP_KEY`: when the feed ends before a page of filings on file (at the page limit,
   at a page it cannot read, or at its own end) and its oldest filing came after that listing, the
   days from that listing to that filing; when the search starts after it, the days in between; when
   the search cannot finish, the days it did not reach. EFTS lists them one day at a time, newest
   first, at most :data:`MAX_CATCHUP_PAGES` pages a pass and only while fewer than
   :data:`MAX_FILINGS_PER_RUN` listed filings wait to be read, so that the waiting list keeps up.
   Days without EDGAR business cost no request. Days older than ``FORM4_CLUSTER_DAYS`` plus
   :data:`CONTEXT_EXTRA_DAYS` are not listed: they can be part of no new cluster. The run note says
   what was listed, what was not and what is left, and ``insiderdesk doctor`` names the days left.
2. **Read.** At most :data:`MAX_FILINGS_PER_RUN` filings that are not on file: first those never
   tried (listed now, or waiting from an earlier pass), then the ERROR placeholders to read again,
   those the host failed least often first; each group newest first, with its originals before its
   amendments. The order is fixed before the limit cuts, so an amendment never takes its original's
   place, and filings that keep failing do not hold back the others. Each filing is fetched (the
   complete submission text file), parsed, judged and stored; a kept purchase becomes a signal.
   Parsing and judging run in a worker thread, so a filing that takes long to read does not hold up
   the other bots. Filings over the limit are remembered under :data:`WAITING_KEY` and read in later
   passes: the feed is followed only until it repeats itself, so it would not show them again.
3. **Amendments.** A purchase and the amendment that repeats it make one signal, whichever of the two
   is read first: a 4/A is checked against the issuer's stored purchases, an original against the
   purchases of the issuer's stored 4/As (rule g of :mod:`insiderdesk.form4_rules`), each under every
   reporting owner's CIK, since one joint filer may amend alone. A 4/A names its original's accession
   when exactly one Form 4 of the issuer, filed on the date the 4/A gives for the original by one of
   its owners, is on file. A 4/A whose original was filed before the alert age limit is history.
4. **Context.** A filing with a genuine open-market purchase (kept, or killed only for being under
   the dollar threshold) changes the cluster evidence of its issuer. The issuer's other Form 4s of
   the cluster window (plus :data:`CONTEXT_EXTRA_DAYS`) are listed once per pass and issuer. Those
   accepted within ``ALERT_MAX_AGE_HOURS`` are news and are read like listed filings: counted in the
   funnel, able to alert, and left waiting when the pass ends first. Older ones are context
   (``is_backfill``: outside the funnel, never alerted) and load no context of their own; at most
   :data:`MAX_CONTEXT_PER_ISSUER` filings of one list are read per pass, news first. An issuer whose
   filings could not all be read (its list failed, the pass ended, the limit was reached) stays due
   under :data:`CONTEXT_KEY` and is loaded again in later passes for ``FORM4_CLUSTER_DAYS``. Earlier
   signals on the issuer are flagged for re-scoring.
5. **Failures** of one filing never stop the pass, whether it could not be fetched, read, judged or
   written (a failure of the database itself does stop it). The filing is stored as an ERROR
   placeholder and read again in later passes. After :data:`MAX_ATTEMPTS` failures that are the
   filing's own, or :data:`MAX_NETWORK_ATTEMPTS` failures of the host once it was accepted more than
   :data:`NETWORK_GIVE_UP_DAYS` ago, it is stored as UNPARSED (``f4_unreadable``) and not asked for
   again. A failure of a filing that is history is stored as history and stays out of the funnel.

What is verified, and what is written from the published format
----------------------------------------------------------------
* **Not verified live.** The Atom feed and the submission text files are served by
  ``www.sec.gov``, which refuses automated clients that do not declare a contact. None was
  configured while this bot was written, so no request was sent there. The bot reads both through
  :mod:`insiderdesk.sources.edgar` (``docs/sources/sec.md``, section 3); its tests run against
  synthetic feed pages and submission files built from the synthetic ownership-XML fixtures.
* **Verified live by the client module** (``docs/sources/sec.md``, section 2): the EFTS list used as
  the fallback, and the submissions API used for an issuer's recent filings, whose acceptance times
  are real UTC, and for the tickers of an issuer whose filing gives no trading symbol. The bot's
  tests replay those formats with synthetic content.
* **Copied** from the filings: everything a stored filing or signal says about the trade, the
  people and the issuer (in :mod:`insiderdesk.form4_rules`), the acceptance time, and the issuer's
  SIC code from the submission header (no extra request).
* **Computed** here from those and from stored records: whether a filing is history (accepted more
  than ``ALERT_MAX_AGE_HOURS`` before now, or a 4/A whose original was filed that long ago; such
  filings are stored, never alerted and not counted in the funnel), which stored purchases a filing
  may repeat, which stored Form 4 a 4/A amends, and the counts of a pass.
* **Judged here**, each explained where it is coded: the limits of one pass (the ``MAX_*``
  constants); that a network failure, a server error or a redirect is the host's fault and not the
  filing's, so it does not use up one of the filing's attempts, that :data:`NETWORK_FAILURES_TO_STOP`
  of them in a row end the reading for the pass, and that a filing accepted more than
  :data:`NETWORK_GIVE_UP_DAYS` ago is given up after :data:`MAX_NETWORK_ATTEMPTS` of them
  (:meth:`Form4Watch._failed`); that the listing's acceptance time is preferred to the header's
  (:func:`_published`); that a filing whose acceptance time and filing date are both unknown is
  history, never an alert; that a filing found through an issuer's list is news while it is younger
  than the alert age limit; that a purchase in an issuer whose filing gives no trading symbol is
  judged with the tickers EDGAR lists for the issuer (:meth:`Form4Watch._issuer_tickers`), so that a
  failed lookup leaves the filing to be read again rather than judged without them.

The SEC contact (``SEC_USER_AGENT``) is sent by :class:`insiderdesk.http.Http` to sec.gov hosts only.
This module never logs, stores or shows it. It reads it for one purpose: to take it out of error text
a server may have echoed back (:func:`insiderdesk.sources.edgar.redact_contact`) before that text is
stored, logged, put in a note or raised; errors raised out of a pass carry no chained server text.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any

from ..form4_rules import (
    F4_BELOW_THRESHOLD,
    Evaluation,
    Form4Context,
    PurchaseSignature,
    evaluate,
    purchase_signature,
)
from ..http import ConfigurationError, HostBlocked, HTTPError, redact_url, scrub
from ..models import BOT_FORM4, DIR_BUY, ERROR, KEPT, KIND_INSIDER_BUY, SRC_FORM4, UNPARSED, Filing, RunStats
from ..scoring.evidence import mark_overlap_rescore
from ..sectors import sector_for_sic
from ..sources import edgar
from ..sources.edgar import EdgarError, FeedEntry, Submission
from ..sources.form4_xml import Form4Doc, parse_form4
from ..timeutil import (
    EASTERN,
    add_days,
    edgar_is_open,
    is_business_day,
    iso,
    next_edgar_open,
    parse_date,
    parse_iso,
    to_eastern,
)
from .base import Bot, Check
from .convergence import DATE_PRECISION_SLACK_HOURS

FEED_PAGE_SIZE = 100  # entries asked for per feed page; the feed lists a filing once per filer
MAX_FEED_PAGES = 20  # feed pages read in one pass at most
MAX_SEARCH_PAGES = 20  # EFTS pages (100 filings each) read in one pass at most, when the feed is down
MAX_CATCHUP_PAGES = 20  # EFTS pages read in one pass at most to list the days kept under CATCHUP_KEY
MAX_FILINGS_PER_RUN = 400  # filings read in one pass; the rest wait for the next pass
MAX_CONTEXT_PER_ISSUER = 60  # filings of one issuer's list read in one pass, news first
CONTEXT_EXTRA_DAYS = 5  # context reaches this many days further back than the cluster window
RESCORE_EXTRA_DAYS = 10  # signals published within 2 x the cluster window + this are re-scored
MAX_ATTEMPTS = 5  # failures of one filing (its own, see Form4Watch._failed) before it is unreadable
NETWORK_FAILURES_TO_STOP = 3  # network failures or server errors in a row that end the reading
MAX_NETWORK_ATTEMPTS = 10  # host failures of one filing before it may be given up, and only once it
NETWORK_GIVE_UP_DAYS = 7  # was accepted longer ago than this: by then it is history, kept for context
MAX_WAITING = 5_000  # filings remembered for later passes at most (the newest are kept)
DOCTOR_FEED_COUNT = 10  # feed entries `insiderdesk doctor` asks for
MIN_CLOSED_INTERVAL = 60.0  # while EDGAR is closed the bot waits for the opening, within these
MAX_CLOSED_INTERVAL = 3600.0  # bounds, so that it also makes a pass soon after closing time
NOTE_REASONS = 4  # kill reasons named in the run note; the others are summed as "other"
NOTE_ERROR_CHARS = 120  # an error quoted in the run note is cut to this length
ERROR_CHARS = 300  # an error stored with a placeholder is cut to this length
ERROR_BODY_CHARS = 200  # of which a server's error body takes at most this much

DISCOVERY_KEY = "form4:discovery"  # {"path": "atom" | "efts", "at": UTC ISO of the last success}
ATTEMPTS_KEY = "form4:attempts"  # {accession: failures that counted}, for ERROR placeholders only
NETWORK_ATTEMPTS_KEY = "form4:network_attempts"  # {accession: host failures}, for ERROR placeholders only
WAITING_KEY = "form4:waiting"  # [FeedEntry as a dict, ...]: listed, not read yet, newest first
CONTEXT_KEY = "form4:context"  # {issuer CIK: UTC ISO}: issuers whose filings are due until that time
CATCHUP_KEY = "form4:catchup"  # {"since", "until": Eastern dates, "offset"}: filing days still to list
PATH_ATOM = "atom"
PATH_EFTS = "efts"

F4_UNREADABLE = "f4_unreadable"  # a key of models.KILL_REASONS
DATE_ONLY = "date"  # ``published_precision`` of a stamp that is only a date (CONVERGENCE reads it)
LATEST_FILINGS_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4"

# How the run note names the kill reasons (the full labels are in models.KILL_REASONS).
NOTE_LABELS: dict[str, str] = {
    "f4_grant_award": "grants",
    "f4_sale": "sales",
    "f4_option_exercise": "exercises",
    "f4_tax_withholding": "tax withholding",
    "f4_gift": "gifts",
    "f4_other_code": "other codes",
    "f4_derivative": "derivatives",
    "f4_disposition": "dispositions",
    "f4_plan_10b5_1": "10b5-1 plans",
    "f4_not_open_market": "not open market",
    "f4_no_price": "no price",
    "f4_below_threshold": "below threshold",
    "f4_no_transactions": "holdings only",
    "f4_amendment_duplicate": "amendment repeats",
}


def _short(text: str) -> str:
    """``text`` on one line, cut to :data:`NOTE_ERROR_CHARS`."""
    text = " ".join(text.split())
    return text if len(text) <= NOTE_ERROR_CHARS else text[: NOTE_ERROR_CHARS - 3] + "..."


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _days(first: date, last: date) -> str:
    """``2026-12-08``, or ``2026-12-08 to 2026-12-10``."""
    return first.isoformat() if first == last else f"{first.isoformat()} to {last.isoformat()}"


def _business_day_before(day: date) -> date:
    """The last day before ``day`` on which EDGAR accepts filings: a weekday that is no federal holiday."""
    day -= timedelta(days=1)
    while not is_business_day(day):
        day -= timedelta(days=1)
    return day


def _host_failure(exc: BaseException) -> bool:
    """A failure of the network or of the server rather than of the filing: no answer at all
    (status 0), a 5xx that outlasted the HTTP layer's retries, or a redirect, which the EDGAR client
    refuses to follow. Refusals are handled before."""
    if isinstance(exc, HTTPError):
        return exc.status == 0 or exc.status >= 500
    return isinstance(exc, EdgarError) and exc.status is not None and 300 <= exc.status < 400


def _older_than(stamp: str | None, days: float, now: datetime) -> bool:
    """Accepted more than ``days`` before ``now``; an unknown time counts as old."""
    moment = parse_iso(stamp)
    return moment is None or now - moment > timedelta(days=days)


def _recency(entry: FeedEntry) -> str:
    """Sort key, newest first with ``reverse=True``: the acceptance time; for a listing without one
    (EFTS) the last second of its filing day in Eastern time; else the empty string (oldest)."""
    if entry.accepted_at:
        return entry.accepted_at
    day = parse_date(entry.filed_date)
    return iso(datetime.combine(day, time(23, 59, 59), tzinfo=EASTERN)) if day else ""


def _merge(first: FeedEntry | None, other: FeedEntry) -> FeedEntry:
    """One listing of a filing that two feed pages both name (its filers can straddle a page break)."""
    if first is None:
        return other
    if len(first.ciks) == len(first.names) and len(other.ciks) == len(other.names):
        filers = dict(zip(first.ciks, first.names, strict=True))
        for cik, name in zip(other.ciks, other.names, strict=True):
            filers.setdefault(cik, name)
        ciks, names = tuple(filers), tuple(filers.values())
    else:
        ciks = tuple(dict.fromkeys(first.ciks + other.ciks))
        names = tuple(dict.fromkeys(first.names + other.names))
    return replace(
        first,
        ciks=ciks,
        names=names,
        accepted_at=first.accepted_at or other.accepted_at,
        filed_date=first.filed_date or other.filed_date,
        index_url=first.index_url or other.index_url,
    )


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _entry_from(item: object) -> FeedEntry | None:
    """A listing written back by this bot (waiting list, placeholder payload); None when unusable."""
    if not isinstance(item, dict) or not _text_or_none(item.get("accession")):
        return None
    ciks, names = item.get("ciks"), item.get("names")
    return FeedEntry(
        accession=item["accession"],
        form=_text_or_none(item.get("form")) or "4",
        accepted_at=_text_or_none(item.get("accepted_at")),
        filed_date=_text_or_none(item.get("filed_date")),
        ciks=tuple(str(c) for c in ciks) if isinstance(ciks, list) else (),
        names=tuple(str(n) for n in names) if isinstance(names, list) else (),
        index_url=_text_or_none(item.get("index_url")),
        xml_name=_text_or_none(item.get("xml_name")),
    )


def _published(entry: FeedEntry, submission: Submission | None) -> tuple[str | None, str | None]:
    """``(UTC stamp, precision)`` of the moment the filing became public.

    The listing's acceptance time comes first: the feed's carries its own UTC offset and the
    submissions API's is verified UTC, while the header's has no zone and is read as Eastern time
    (``docs/sources/sec.md``, section 4). EFTS gives none, so its filings take the header's. Without
    any, the filing date stands for the day, written as midnight UTC (the store's convention for
    "only the date is known") with precision ``"date"``. ``(None, None)`` when nothing is known.
    """
    accepted = entry.accepted_at or (submission.accepted_at if submission else None)
    if accepted:
        return accepted, None
    day = parse_date((submission.filed_date if submission else None) or entry.filed_date)
    return (f"{day.isoformat()}T00:00:00Z", DATE_ONLY) if day else (None, None)


def _originals_first(entries: list[FeedEntry]) -> list[FeedEntry]:
    """The same entries with every 4/A after the originals, each group keeping its order."""
    return [e for e in entries if e.form != "4/A"] + [e for e in entries if e.form == "4/A"]


def _reading_order(entries: Iterable[FeedEntry]) -> list[FeedEntry]:
    """Newest first, then every 4/A moved after the originals."""
    return _originals_first(sorted(entries, key=_recency, reverse=True))


def _owner_ciks(payload: object) -> set[str]:
    """The CIKs of the reporting owners a stored filing's payload lists."""
    owners = payload.get("owners") if isinstance(payload, dict) else None
    return {str(o["cik"]) for o in owners or [] if isinstance(o, dict) and o.get("cik")}


def _filing_day(stamp: str | None, payload: object) -> date | None:
    """The filing date of a stored Form 4: the stored date itself when only the date is known, else
    the Eastern date of its acceptance (EDGAR dates Forms 3, 4 and 5 by the day it accepts them)."""
    if isinstance(payload, dict) and payload.get("published_precision") == DATE_ONLY:
        return parse_date(stamp)
    moment = parse_iso(stamp)
    return to_eastern(moment).date() if moment is not None else None


def _reason_counts(counts: dict[str, int]) -> str:
    ranked = sorted(counts.items(), key=lambda item: (-item[1], NOTE_LABELS.get(item[0], item[0])))
    shown = [f"{NOTE_LABELS.get(code, code)} {n}" for code, n in ranked[:NOTE_REASONS]]
    rest = sum(n for _, n in ranked[NOTE_REASONS:])
    return ", ".join(shown + ([f"other {rest}"] if rest else []))


@dataclass
class _Run:
    """The state of one pass. ``stats`` is the funnel (live filings only); the other counts feed
    the run note. A filing found through an issuer's list is news, counted like a listed filing, or
    context, counted only as context."""

    now: datetime
    stats: RunStats
    attempts: dict[str, int]  # as loaded; updated in place
    network_attempts: dict[str, int]  # as loaded; updated in place
    waiting: dict[str, FeedEntry]  # remembered from earlier passes, by accession
    context_due: dict[str, str]  # as loaded; updated in place
    since: datetime | None = None  # the last listing that worked, before this pass
    catchup: tuple[date, date, int] | None = None  # (first, last, offset): see CATCHUP_KEY
    selected: bool = False  # the filings to read were drawn up, so the waiting list may be rewritten
    queue: list[FeedEntry] = field(default_factory=list)  # over the per-pass limit
    pending: dict[str, FeedEntry] = field(default_factory=dict)  # drawn up for this pass, not read yet
    done: set[str] = field(default_factory=set)  # accessions read, or tried, in this pass
    issuers: set[str] = field(default_factory=set)  # issuers whose list was loaded, or tried
    history: int = 0  # stored as history: older than the alert age limit
    context: int = 0  # stored as context: an issuer's older filings, read for its cluster evidence
    context_left: int = 0  # context filings over the per-issuer limit
    failed: int = 0  # stored as ERROR placeholders, read again in a later pass
    left: int = 0  # not read in this pass, waiting for a later one
    network_failures: int = 0  # network failures or server errors in a row
    stopped: bool = False  # the reading ended early (see NETWORK_FAILURES_TO_STOP)
    notes: list[str] = field(default_factory=list)

    def note(self) -> str:
        """The pass in one line, e.g. "37 new filings: 2 purchases kept, 35 killed (grants 14,
        sales 11, ...), 3 context filings loaded, 363 more waiting for the next run"."""
        s = self.stats
        if s.scanned:
            head = f"{_plural(s.scanned, 'new filing')}: {_plural(s.kept, 'purchase')} kept"
            if s.killed:
                head += f", {s.killed} killed" + (
                    f" ({_reason_counts(s.kill_reasons)})" if s.kill_reasons else ""
                )
            if s.unparsed:
                head += f", {s.unparsed} unreadable"
        else:
            head = "no new filings"
        parts = [head]
        if self.history:
            parts.append(f"{_plural(self.history, 'older filing')} stored as history")
        if self.context:
            parts.append(f"{_plural(self.context, 'context filing')} loaded")
        if self.context_left:
            parts.append(
                f"{_plural(self.context_left, 'context filing')} not loaded "
                f"(at most {MAX_CONTEXT_PER_ISSUER} per issuer and pass)"
            )
        if self.failed:
            parts.append(f"{self.failed} could not be read (asked for again next run)")
        if self.left:
            parts.append(f"{self.left} more waiting for the next run")
        return ", ".join(parts) + "".join(f"; {extra}" for extra in self.notes)


class Form4Watch(Bot):
    """FORM 4 WATCH: open-market insider purchases from SEC Form 4 filings."""

    name = BOT_FORM4

    # -- the bot contract --------------------------------------------------------------------------
    def enabled(self) -> tuple[bool, str]:
        """On only when ``SEC_USER_AGENT`` declares a contact. The reason never repeats the value."""
        if self.settings.sec_contact_declared:
            return True, ""
        problem = (
            "SEC_USER_AGENT does not read as a name and an e-mail address separated by a space"
            if self.settings.sec_user_agent.strip()
            else "SEC_USER_AGENT is not set"
        )
        return False, (
            f"{problem}. SEC asks automated clients to declare a contact, and www.sec.gov refuses those "
            "that do not: set SEC_USER_AGENT to your name and e-mail address (see .env.example)"
        )

    def interval(self) -> float:
        """``FORM4_POLL_SECONDS`` while EDGAR is open; otherwise the time until it opens, kept between
        one minute and one hour."""
        now = self.ctx.now()
        if edgar_is_open(now):
            return float(self.settings.form4_poll_seconds)
        wait = (next_edgar_open(now) - now).total_seconds()
        return min(MAX_CLOSED_INTERVAL, max(MIN_CLOSED_INTERVAL, wait))

    def describe(self) -> dict[str, object]:
        """Thresholds, EDGAR's hours (``next_open`` in UTC while closed), and which way of listing
        filings worked last (``"atom"`` or ``"efts"``) and when; None before the first pass."""
        now = self.ctx.now()
        is_open = edgar_is_open(now)
        state = self.store.kv_get(DISCOVERY_KEY)
        state = state if isinstance(state, dict) else {}
        return {
            "min_usd": self.settings.form4_min_usd,
            "poll_seconds": self.settings.form4_poll_seconds,
            "cluster_days": self.settings.form4_cluster_days,
            "edgar_open": is_open,
            "next_open": None if is_open else iso(next_edgar_open(now)),
            "discovery": state.get("path"),
            "last_feed_at": state.get("at"),
        }

    async def doctor(self) -> list[Check]:
        """The contact (declared or not, never its value), EDGAR's hours, the filing days still to be
        caught up (only while there are some), and, only with a declared contact, one request: a feed
        page of :data:`DOCTOR_FEED_COUNT` entries. Never raises."""
        checks = [self._contact_check(), self._hours_check()]
        gap = self._catchup()
        if gap is not None:
            checks.append(
                Check(
                    "Form 4 catch-up",
                    None,
                    f"filings of {_days(gap[0], gap[1])} are still to be listed through EDGAR full-text search "
                    "(days a listing left out); the coming passes list them, and the run note says how far",
                )
            )
        if self.settings.sec_contact_declared:
            checks.append(await self._feed_check())
        return checks

    def _contact_check(self) -> Check:
        on, why = self.enabled()
        if on:
            return Check("SEC contact", True, "SEC_USER_AGENT declares a contact (the value is never shown)")
        return Check("SEC contact", None, f"{why}; FORM 4 WATCH stays off until then")

    def _hours_check(self) -> Check:
        now = self.ctx.now()
        if edgar_is_open(now):
            return Check("EDGAR hours", None, "open now (06:00-22:00 Eastern on business days)")
        opens = to_eastern(next_edgar_open(now))
        return Check("EDGAR hours", None, f"closed; opens {opens:%a %Y-%m-%d %H:%M} ET")

    async def _feed_check(self) -> Check:
        label = "latest-filings feed"
        try:
            entries = await edgar.current_feed(self.http, start=0, count=DOCTOR_FEED_COUNT)
        except HostBlocked as exc:
            if exc.status == 0:
                return Check(
                    label, False, f"not asked: sec.gov hosts are paused for another {exc.retry_in:.0f} s"
                )
            return Check(
                label,
                False,
                f"www.sec.gov refused the request (HTTP {exc.status}); sec.gov hosts are paused for "
                f"{exc.retry_in:.0f} s. SEC refuses clients without a declared contact and clients that "
                "send too many requests",
            )
        except Exception as exc:  # a doctor reports, it never raises
            return Check(label, False, f"could not be read: {_short(self._error_text(exc))}")
        if not entries:
            return Check(label, None, "answered, but lists no Form 4 right now")
        stamps = [stamp for stamp in (parse_iso(e.accepted_at) for e in entries) if stamp is not None]
        when = (
            f"newest accepted {to_eastern(max(stamps)):%Y-%m-%d %H:%M} ET"
            if stamps
            else "no acceptance time given"
        )
        return Check(
            label,
            True,
            f"{_plural(len(entries), 'filing')} read from the newest {DOCTOR_FEED_COUNT} entries; {when}",
        )

    # -- error text --------------------------------------------------------------------------------
    def _redacted(self, text: str) -> str:
        """``text`` without remembered secrets, the SEC contact or any other e-mail address."""
        return edgar.redact_contact(scrub(text), self.settings.sec_user_agent)

    def _error_text(self, exc: BaseException) -> str:
        """An exception as stored with a placeholder or quoted in a note: its type and message, with
        no credential, SEC contact or other e-mail address in it. A server's error body is cleaned
        before it is cut, so that no piece of an address survives the cut."""
        if isinstance(exc, HTTPError):
            body = self._redacted(exc.body)[:ERROR_BODY_CHARS]
            text = f"{type(exc).__name__}: HTTP {exc.status} for {redact_url(exc.url)}: {body!r}"
        else:
            text = f"{type(exc).__name__}: {exc}"
        return self._redacted(text)[:ERROR_CHARS]

    # -- one pass ----------------------------------------------------------------------------------
    async def run_once(self) -> RunStats:
        """List new filings, read at most :data:`MAX_FILINGS_PER_RUN` of them, store each with its
        verdict, load the issuer context that is due, and emit the signals. Raises when no list can be
        had (the feed and EFTS both failed). ``ConfigurationError`` passes through untouched, and
        ``HostBlocked`` with its status, address and pause, its server text cleaned of the contact.
        A failure of one filing is stored as a placeholder and counted in ``errors`` when it is live."""
        run = _Run(
            now=self.ctx.now(),
            stats=RunStats(),
            attempts=self._counts(ATTEMPTS_KEY),
            network_attempts=self._counts(NETWORK_ATTEMPTS_KEY),
            waiting=self._waiting(),
            context_due=self._context_due(),
            since=self._last_listing(),
            catchup=self._catchup(),
        )
        loaded = (dict(run.attempts), dict(run.network_attempts), dict(run.context_due))
        try:
            listed = await self._discover(run)
            for entry in self._select(run, listed):
                if run.stopped:
                    break
                await self._handle(run, entry, context=False)
                del run.pending[entry.accession]  # only now: a refusal while reading leaves it waiting
            await self._load_due_context(run)
        except HostBlocked as exc:
            raise HostBlocked(exc.status, exc.url, exc.retry_in, self._redacted(exc.body)) from None
        finally:
            self._remember(run, *loaded)
            if run.stats.signals:
                self.ctx.notify()
        run.stats.note = run.note()
        self.log.info("%s", run.stats.note)
        return run.stats

    # listing ------------------------------------------------------------------------------------
    async def _discover(self, run: _Run) -> list[FeedEntry]:
        path = PATH_EFTS
        try:
            first = await edgar.current_feed(self.http, start=0, count=FEED_PAGE_SIZE)
        except (HostBlocked, ConfigurationError):
            raise
        except (EdgarError, HTTPError) as exc:
            listed = await self._search(
                run, f"the latest-filings feed could not be read ({_short(self._error_text(exc))})"
            )
        else:
            if not first and edgar_is_open(run.now):
                listed = await self._search(run, "the latest-filings feed listed nothing while EDGAR is open")
            else:
                listed, path = await self._follow(run, first), PATH_ATOM
        listed = await self._catch_up(run, listed)
        # Only now: a host that refuses the catch-up ends the pass before this listing is drawn up, and
        # the next pass must then count from the listing before it, not from one that was lost.
        self._worked(run, path)
        return listed

    async def _follow(self, run: _Run, page: list[FeedEntry]) -> list[FeedEntry]:
        """Page back through the feed until a page lists nothing that is neither on file (ERROR
        placeholders included) nor waiting, or :data:`MAX_FEED_PAGES` pages were read. A feed that
        ends short of such a page leaves the days it did not reach to the catch-up."""
        listed: dict[str, FeedEntry] = {}
        pages = 1
        cut: str | None = None  # why the feed was not followed back to filings on file
        while True:
            for entry in page:
                listed[entry.accession] = _merge(listed.get(entry.accession), entry)
            stored = self.store.known_filing_ids(SRC_FORM4, [e.accession for e in page], include_errors=True)
            if all(e.accession in stored or e.accession in run.waiting for e in page):
                break  # an empty page included
            if pages >= MAX_FEED_PAGES:
                cut = f"the feed was followed for {MAX_FEED_PAGES} pages without reaching filings on file"
                break
            try:
                page = await edgar.current_feed(self.http, start=pages * FEED_PAGE_SIZE, count=FEED_PAGE_SIZE)
            except (HostBlocked, ConfigurationError):
                raise
            except (EdgarError, HTTPError) as exc:
                text = _short(self._error_text(exc))
                cut = f"feed page {pages + 1} could not be read ({text})"
                self.log.warning("feed page %d could not be read: %s", pages + 1, text)
                break
            pages += 1
        if listed and (cut or not page):
            self._feed_gap(run, list(listed.values()), cut)
        self.log.info("feed: %s read, %s listed", _plural(pages, "page"), _plural(len(listed), "filing"))
        return list(listed.values())

    def _feed_gap(self, run: _Run, entries: list[FeedEntry], cut: str | None) -> None:
        """The feed ended before a page of filings on file: at the page limit or at a page it could
        not read (``cut`` says which), or at its own end. Unless its oldest filing was accepted no
        later than the last listing that worked, the days from that listing to that filing are left
        to the catch-up. The first pass has no such listing: older filings may be missed."""
        reach = parse_iso(min(_recency(entry) for entry in entries))
        if run.since is None or (reach is not None and reach <= run.since):
            if cut:
                run.notes.append(f"{cut}; older filings may be missed")
            return
        first = to_eastern(run.since).date()
        last = to_eastern(reach or run.now).date()
        self._add_gap(run, first, last)
        run.notes.append(
            f"{cut or 'the feed ended before reaching filings on file'}; filings of {_days(first, last)} "
            "are listed through EDGAR full-text search instead"
        )

    async def _search(self, run: _Run, why: str) -> list[FeedEntry]:
        """Today's filings and those of the business day before (Eastern dates) from EFTS, for this
        pass only. The days it leaves out since the last listing that worked, and the days it could
        not finish, are left to the catch-up."""
        self.log.warning("%s; listing through EDGAR full-text search instead", why)
        today = to_eastern(run.now).date()
        start = _business_day_before(today)
        listed: dict[str, FeedEntry] = {}
        offset = total = 0
        finished = False
        for number in range(1, MAX_SEARCH_PAGES + 1):
            try:
                page, total = await edgar.search_form4(self.http, start, today, offset=offset)
            except (HostBlocked, ConfigurationError):
                raise
            except (EdgarError, HTTPError) as exc:
                if number == 1:  # the server's text is in the message, cleaned: it is not chained on
                    raise EdgarError(
                        f"{why}, and EDGAR full-text search failed too: {self._error_text(exc)}"
                    ) from None
                run.notes.append(f"search page {number} could not be read ({_short(self._error_text(exc))})")
                break
            for entry in page:
                listed.setdefault(entry.accession, entry)
            offset += edgar.EFTS_PAGE_SIZE
            finished = not page or offset >= total
            if finished or offset + edgar.EFTS_PAGE_SIZE > edgar.EFTS_MAX_WINDOW:
                break
        else:
            run.notes.append(
                f"EDGAR full-text search lists {total} filings; only the first {len(listed)} were read"
            )
        run.notes.append(f"{why}: listed through EDGAR full-text search instead")
        if run.since is not None:
            self._add_gap(run, to_eastern(run.since).date(), start - timedelta(days=1))
        if not finished:
            days = [day for day in (parse_date(entry.filed_date) for entry in listed.values()) if day]
            self._add_gap(run, start, min(days, default=today))
        return list(listed.values())

    def _add_gap(self, run: _Run, first: date, last: date) -> None:
        """Leave the filing days ``first`` to ``last`` to the catch-up, together with those already left.
        The newest day keeps how far it was listed unless a newer day comes before it."""
        if last < first:
            return
        offset = 0
        if run.catchup is not None:
            since, until, listed = run.catchup
            first = min(first, since)
            if last <= until:
                last, offset = until, listed
        run.catchup = (first, last, offset)

    async def _catch_up(self, run: _Run, listed: list[FeedEntry]) -> list[FeedEntry]:
        """List the filing days kept under :data:`CATCHUP_KEY` through EFTS, one day at a time, newest
        first (step 1 of the module docstring), and return them with ``listed``. A failed request
        leaves the days for the next pass, and so does the end of this pass's pages or a backlog of
        :data:`MAX_FILINGS_PER_RUN` filings waiting to be read."""
        if run.catchup is None:
            return listed
        self._keep_catchup(run.catchup)  # now: a pass that dies before its end leaves the days to the next
        found = {entry.accession: entry for entry in listed}
        since, until, offset = run.catchup
        today = to_eastern(run.now).date()
        horizon = today - timedelta(days=int(self.settings.form4_cluster_days) + CONTEXT_EXTRA_DAYS)
        if since < horizon:
            run.notes.append(
                f"filings of {_days(since, min(until, horizon - timedelta(days=1)))} were not listed: older "
                f"than the {(today - horizon).days} days kept for clusters"
            )
            since = horizon
        done: list[date] = []
        why = ""
        pages = 0
        while until >= since:
            if not is_business_day(until):
                until, offset = until - timedelta(days=1), 0
                continue
            if pages >= MAX_CATCHUP_PAGES:
                break
            if self._backlog(run, found) >= MAX_FILINGS_PER_RUN:
                why = ", once the filings already listed are read"
                break
            try:
                page, total = await edgar.search_form4(self.http, until, until, offset=offset)
            except (HostBlocked, ConfigurationError):
                raise
            except (EdgarError, HTTPError) as exc:
                why = f"; EDGAR full-text search could not list {until} ({_short(self._error_text(exc))})"
                break
            pages += 1
            for entry in page:
                found.setdefault(entry.accession, entry)
            offset += edgar.EFTS_PAGE_SIZE
            if not page or offset >= total or offset + edgar.EFTS_PAGE_SIZE > edgar.EFTS_MAX_WINDOW:
                if page and offset < total:
                    run.notes.append(
                        f"EDGAR full-text search lists {total} filings for {until}; only the first {offset} "
                        "can be read"
                    )
                done.append(until)
                until, offset = until - timedelta(days=1), 0
        run.catchup = (since, until, offset) if until >= since else None
        parts = (
            [f"caught up filings of {_days(min(done), max(done))} through EDGAR full-text search"]
            if done
            else []
        )
        if run.catchup is not None:
            parts.append(
                f"filings of {_days(since, until)} still to be listed through EDGAR full-text search{why}"
            )
        if parts:
            run.notes.append("; ".join(parts))
        self.log.info(
            "catch-up: %s read, %s listed", _plural(pages, "search page"), _plural(len(done), "day")
        )
        return list(found.values())

    def _backlog(self, run: _Run, found: dict[str, FeedEntry]) -> int:
        """Filings listed in this pass or waiting from earlier ones that are not on file yet."""
        ids = list(dict.fromkeys([*found, *run.waiting]))
        return len(ids) - len(self.store.known_filing_ids(SRC_FORM4, ids, include_errors=True))

    def _worked(self, run: _Run, path: str) -> None:
        self.store.kv_set(DISCOVERY_KEY, {"path": path, "at": iso(run.now)})

    def _select(self, run: _Run, listed: list[FeedEntry]) -> list[FeedEntry]:
        """What this pass reads, at most :data:`MAX_FILINGS_PER_RUN`: the filings listed or waiting
        that were never tried, then the ERROR placeholders, each group in :func:`_reading_order`, the
        placeholders the host failed least often first. The order is fixed before the limit cuts (step
        2 of the module docstring), and three placeholders that keep failing cannot keep the others
        from being tried: each failure moves them back."""
        candidates: dict[str, FeedEntry] = {}
        for entry in [*listed, *run.waiting.values(), *self._placeholders()]:
            candidates.setdefault(entry.accession, entry)
        ids = list(candidates)
        on_file = self.store.known_filing_ids(SRC_FORM4, ids, include_errors=True)
        resolved = self.store.known_filing_ids(SRC_FORM4, ids)
        untried = _reading_order(e for e in candidates.values() if e.accession not in on_file)
        retries = sorted(
            _reading_order(
                e for e in candidates.values() if e.accession in on_file and e.accession not in resolved
            ),
            key=lambda entry: run.network_attempts.get(entry.accession, 0),
        )
        fresh = untried + retries
        batch, run.queue = fresh[:MAX_FILINGS_PER_RUN], fresh[MAX_FILINGS_PER_RUN:]
        run.pending = {entry.accession: entry for entry in batch}
        run.selected = True
        return batch

    def _placeholders(self) -> list[FeedEntry]:
        """The ERROR placeholders on file, as listings to read again (the newest pass's worth)."""
        entries: list[FeedEntry] = []
        for row in self.store.recent_filings(source=SRC_FORM4, disposition=ERROR, limit=MAX_FILINGS_PER_RUN):
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            entry = _entry_from(payload.get("listing"))
            if entry is None or entry.accession != row["ext_id"]:
                entry = FeedEntry(
                    row["ext_id"],
                    row.get("form_type") or "4",
                    row.get("published_at"),
                    None,
                    (),
                    (),
                    None,
                    None,
                )
            entries.append(entry)
        return entries

    # reading one filing --------------------------------------------------------------------------
    async def _handle(self, run: _Run, entry: FeedEntry, *, context: bool) -> None:
        run.done.add(entry.accession)
        try:
            doc, evaluation = await self._judge(run, entry, context=context)
        except (HostBlocked, ConfigurationError):
            raise
        except Exception as exc:  # one filing never stops the pass
            self._failed(run, entry, exc, context=context)
            return
        run.network_failures = 0
        await self._store(run, entry, doc, evaluation, context=context)

    async def _judge(self, run: _Run, entry: FeedEntry, *, context: bool) -> tuple[Form4Doc, Evaluation]:
        """Fetch, parse and judge one filing. Raises for any failure; stores nothing."""
        if not entry.ciks:
            raise EdgarError(
                f"the listing of {entry.accession} names no filer, so its file cannot be located"
            )
        submission = await edgar.fetch_submission(self.http, entry.ciks[0], entry.accession)
        doc = await asyncio.to_thread(parse_form4, submission.xml)
        stamp, precision = _published(entry, submission)
        amendment = "4/A" in (entry.form, submission.form_type, doc.document_type)
        history = context or self._is_history(stamp, precision, run.now)
        ctx = Form4Context(
            accession=entry.accession,
            index_url=self._url(entry),
            accepted_at=stamp,
            filed_date=submission.filed_date or entry.filed_date,
            # an amendment for the rules exactly when it is one for the purchases checked below
            form_type="4/A" if amendment else (entry.form or submission.form_type),
            is_backfill=history or (amendment and self._original_is_history(doc, run.now)),
            sic=submission.issuer_sic,
            sector=sector_for_sic(submission.issuer_sic),
            known_purchases=self._stored_purchases(doc.issuer_cik) if amendment else frozenset(),
            amended_purchases=(
                frozenset() if amendment else self._stored_purchases(doc.issuer_cik, amendments_only=True)
            ),
            issuer_tickers=await self._issuer_tickers(doc),
            amends=self._original_accession(doc) if amendment else None,
        )
        evaluation = await asyncio.to_thread(evaluate, doc, ctx, min_usd=float(self.settings.form4_min_usd))
        if precision == DATE_ONLY:
            evaluation.filing.payload["published_precision"] = DATE_ONLY
            if evaluation.signal is not None:
                evaluation.signal.details["published_precision"] = DATE_ONLY
        return doc, evaluation

    def _is_history(self, stamp: str | None, precision: str | None, now: datetime) -> bool:
        """Accepted more than ``ALERT_MAX_AGE_HOURS`` before ``now`` (a stamp that is only a date gets
        CONVERGENCE's day of slack, so that the two agree); unknown counts as old. Never with the
        limit switched off (0)."""
        hours = float(self.settings.alert_max_age_hours)
        if hours <= 0:
            return False
        moment = parse_iso(stamp)
        if moment is None:
            return True
        if precision == DATE_ONLY:
            hours += DATE_PRECISION_SLACK_HOURS
        return now - moment > timedelta(hours=hours)

    def _original_is_history(self, doc: Form4Doc, now: datetime) -> bool:
        """A 4/A whose original was filed before the alert age limit reports purchases that were news
        then: the date it gives for the original stands for that filing, with a day's slack."""
        day = parse_date(doc.date_of_original_submission)
        return day is not None and self._is_history(f"{day.isoformat()}T00:00:00Z", DATE_ONLY, now)

    async def _issuer_tickers(self, doc: Form4Doc) -> tuple[str, ...] | None:
        """The tickers EDGAR lists for an issuer whose document gives no trading symbol, looked up only
        when a purchase row makes them matter (rule e of :mod:`insiderdesk.form4_rules`); None when
        nobody looked. The profile comes from :func:`insiderdesk.sources.edgar.issuer_profile` (cached
        for a month). A filer EDGAR does not know (404) has none; any other failure propagates, so the
        filing is read again later rather than judged without them."""
        if doc.issuer_symbol is not None or not any(row.code == "P" for row in doc.rows):
            return None
        try:
            issuer = await edgar.issuer_profile(self.http, self.store, doc.issuer_cik)
        except EdgarError as exc:
            if exc.status != 404:
                raise
            return ()
        return tuple(issuer.tickers)

    def _stored_purchases(
        self, issuer_cik: str, *, amendments_only: bool = False
    ) -> frozenset[PurchaseSignature]:
        """Signatures of the stored open-market purchases of one issuer (kept, or killed only for the
        threshold), one under every reporting owner of the filing that holds them, since a joint filer
        may amend alone; with ``amendments_only``, only those stored from 4/A filings."""
        sql = (
            "SELECT t.actor_id, t.tx_date, t.shares, t.price, f.payload FROM transactions t "
            "JOIN filings f ON f.id = t.filing_id WHERE t.source = ? AND t.issuer_cik = ? "
            "AND t.tx_code = 'P' AND t.direction = ? AND (t.disposition = ? OR t.kill_reason = ?)"
        )
        if amendments_only:
            sql += " AND f.form_type = '4/A'"
        signatures: set[PurchaseSignature] = set()
        for row in self.store.query(sql, (SRC_FORM4, issuer_cik, DIR_BUY, KEPT, F4_BELOW_THRESHOLD)):
            for owner in _owner_ciks(row["payload"]) | ({row["actor_id"]} if row["actor_id"] else set()):
                signatures.add(purchase_signature(owner, row))
        return frozenset(signatures)

    def _original_accession(self, doc: Form4Doc) -> str | None:
        """The accession of the Form 4 a 4/A amends, when exactly one is on file: a Form 4 with rows
        about the same issuer, filed on the date the 4/A gives for the original (:func:`_filing_day`),
        by one of the 4/A's owners. None when the 4/A gives no such date or the store holds no single
        match."""
        day = parse_date(doc.date_of_original_submission)
        if day is None:
            return None
        rows = self.store.query(
            "SELECT DISTINCT f.ext_id, f.published_at, f.payload FROM filings f "
            "JOIN transactions t ON t.filing_id = f.id WHERE f.source = ? AND f.form_type = '4' "
            "AND t.issuer_cik = ? AND f.published_at >= ? AND f.published_at < ?",
            (
                SRC_FORM4,
                doc.issuer_cik,
                f"{day.isoformat()}T00:00:00Z",
                f"{add_days(day, 2)}T00:00:00Z",
            ),
        )
        owners = {owner.cik for owner in doc.owners}
        found = {
            row["ext_id"]
            for row in rows
            if _filing_day(row["published_at"], row["payload"]) == day
            and owners & _owner_ciks(row["payload"])
        }
        return found.pop() if len(found) == 1 else None

    async def _store(
        self, run: _Run, entry: FeedEntry, doc: Form4Doc, evaluation: Evaluation, *, context: bool
    ) -> None:
        """Store a judged filing, emit its signal, and act on a genuine purchase: earlier signals on the
        issuer are flagged for re-scoring and, unless this is context already, the issuer becomes due
        and its list is loaded. Counted once: when the filing is new (or replaces a placeholder).

        The filing, its signal and the flags are written in one transaction, so a failed write leaves
        none of them on file rather than the filing kept without its signal. When the database fails
        the pass fails, and the filing is read again in a later pass. When the filing's own facts
        break a write, the filing is stored as a placeholder like one that cannot be read, and the
        failure counts against its attempts: one filing never stops the pass."""
        filing = evaluation.filing
        signal_id: int | None = None
        new = False
        try:
            with self.store.atomic():
                filing_id, created = self.store.save_filing(filing)
                if created and evaluation.signal is not None:
                    evaluation.signal.filing_ids = [filing_id]
                    signal_id, new = self.store.upsert_signal(evaluation.signal)
                if created and evaluation.has_valid_purchase:
                    self._rescore(run, filing, doc, signal_id)
                    mark_overlap_rescore(self.store, filing)  # congressional buys this purchase corroborates
        except sqlite3.Error:
            raise
        except Exception as exc:
            self._failed(run, entry, exc, context=context)
            return
        run.attempts.pop(entry.accession, None)
        run.network_attempts.pop(entry.accession, None)
        self.log.debug(
            "%s %s %s: %s%s",
            entry.accession,
            filing.form_type,
            filing.subject or doc.issuer_cik,
            filing.disposition,
            f" ({filing.kill_reason})" if filing.kill_reason else "",
        )
        if not created:
            return  # already on file: the stored copy stands
        self._tally(run, filing, context=context)
        run.stats.signals += int(new)
        if evaluation.has_valid_purchase and not context and doc.issuer_cik not in run.issuers:
            until = run.now + timedelta(days=int(self.settings.form4_cluster_days))
            run.context_due[doc.issuer_cik] = iso(until)
            await self._load_context(run, doc.issuer_cik)

    def _tally(self, run: _Run, filing: Filing, *, context: bool) -> None:
        if context:
            run.context += 1
        elif filing.is_backfill:
            run.history += 1
        else:
            run.stats.count(filing)

    def _rescore(self, run: _Run, filing: Filing, doc: Form4Doc, signal_id: int | None) -> None:
        """Flag the issuer's recent signals for re-scoring: their cluster evidence changed. Signals
        are filed under a ticker (the document's, or the one EDGAR lists) or, without one, under
        ``CIK<issuer>``; all of them are flagged."""
        since = iso(run.now - timedelta(days=2 * int(self.settings.form4_cluster_days) + RESCORE_EXTRA_DAYS))
        subjects = (filing.subject, doc.issuer_symbol, f"CIK{doc.issuer_cik}")
        for subject in dict.fromkeys(s for s in subjects if s):
            self.store.mark_rescore(KIND_INSIDER_BUY, subject, since=since, exclude_id=signal_id)

    async def _load_due_context(self, run: _Run) -> None:
        """Load the issuers still due from earlier passes, each until its deadline (step 4 of the
        module docstring); an issuer already loaded, or tried, in this pass waits for the next."""
        for cik, until in list(run.context_due.items()):
            if run.stopped:
                return
            deadline = parse_iso(until)
            if deadline is None or deadline < run.now:
                run.context_due.pop(cik, None)
            else:
                await self._load_context(run, cik)

    async def _load_context(self, run: _Run, cik: str) -> None:
        """List the issuer's Form 4s of the cluster window (plus :data:`CONTEXT_EXTRA_DAYS`), once per
        pass and issuer, and read those neither on file nor drawn up for this pass: news first, then
        context (step 4 of the module docstring). One request for the list, then one per filing. The
        issuer stops being due once all of them were read, or when EDGAR has no such filer."""
        if cik in run.issuers:
            return
        run.issuers.add(cik)
        since = to_eastern(run.now).date() - timedelta(
            days=int(self.settings.form4_cluster_days) + CONTEXT_EXTRA_DAYS
        )
        try:
            _, payload = await edgar.fetch_issuer(self.http, self.store, cik)
            listed = edgar.recent_form4s(payload, since)
        except (HostBlocked, ConfigurationError):
            raise
        except (EdgarError, HTTPError) as exc:
            text = _short(self._error_text(exc))
            run.notes.append(f"issuer context for CIK {cik} not loaded ({text})")
            self.log.warning("issuer context for CIK %s not loaded: %s", cik, text)
            if _host_failure(exc):
                self._network_failure(run)
            elif isinstance(exc, EdgarError) and exc.status == 404:
                run.context_due.pop(cik, None)  # EDGAR has no such filer: nothing to come back for
            return
        drawn_up = run.done | set(run.pending) | {entry.accession for entry in run.queue}
        others: dict[str, FeedEntry] = {}
        for entry in listed:
            if entry.accession not in drawn_up:
                others.setdefault(entry.accession, entry)
        stored = self.store.known_filing_ids(SRC_FORM4, list(others))
        fresh = [e for e in others.values() if e.accession not in stored]
        history = {e.accession for e in fresh if self._is_history(*_published(e, None), run.now)}
        news = [e for e in fresh if e.accession not in history]
        older = [e for e in fresh if e.accession in history]
        news_now = news[:MAX_CONTEXT_PER_ISSUER]
        run.queue.extend(news[MAX_CONTEXT_PER_ISSUER:])  # they wait for the next pass, like listed filings
        older_now = older[: MAX_CONTEXT_PER_ISSUER - len(news_now)]
        run.context_left += len(older) - len(older_now)
        self.log.debug(
            "issuer %s: %s and %s to read",
            cik,
            _plural(len(news), "new filing"),
            _plural(len(older), "older one"),
        )
        for entry in news_now:
            run.pending.setdefault(entry.accession, entry)
        for entry in _originals_first(news_now):
            if run.stopped:
                return
            await self._handle(run, entry, context=False)
            del run.pending[entry.accession]
        for entry in _originals_first(older_now):
            if run.stopped:
                return
            await self._handle(run, entry, context=True)
        if len(older_now) == len(older) and not run.stopped:
            run.context_due.pop(cik, None)

    # failures -----------------------------------------------------------------------------------
    def _failed(self, run: _Run, entry: FeedEntry, exc: BaseException, *, context: bool) -> None:
        """Store a placeholder for a filing that could not be read, so that it is read again.

        A failure counts against the filing's :data:`MAX_ATTEMPTS` when EDGAR answered and the answer
        was missing or unreadable (404, a body that is not a submission, XML that cannot be parsed or
        judged). A failure of the host (:func:`_host_failure`) does not count: after
        :data:`NETWORK_FAILURES_TO_STOP` in a row the rest of the pass waits for the next one, and a
        filing accepted more than :data:`NETWORK_GIVE_UP_DAYS` ago is given up after
        :data:`MAX_NETWORK_ATTEMPTS` of them. The placeholder of a filing that is history, or context,
        is history too (also when it ages into history while it keeps failing), and only live failures
        are counted in ``errors``."""
        text = self._error_text(exc)
        stamp, precision = _published(entry, None)
        if _host_failure(exc):
            self._network_failure(run)
            failures = run.network_attempts.get(entry.accession, 0) + 1
            if failures >= MAX_NETWORK_ATTEMPTS and _older_than(stamp, NETWORK_GIVE_UP_DAYS, run.now):
                self._give_up(run, entry, text, attempts=failures, context=context)
                return
            run.network_attempts[entry.accession] = failures
            counted = ""
        else:
            run.network_failures = 0
            attempts = run.attempts.get(entry.accession, 0) + 1
            if attempts >= MAX_ATTEMPTS:
                self._give_up(run, entry, text, attempts=attempts, context=context)
                return
            run.attempts[entry.accession] = attempts
            counted = f" (attempt {attempts} of {MAX_ATTEMPTS})"
        history = context or self._is_history(stamp, precision, run.now)
        payload: dict[str, Any] = {"error": text, "listing": asdict(entry)}
        if precision == DATE_ONLY:
            payload["published_precision"] = DATE_ONLY
        filing_id, created = self.store.save_filing(
            Filing(
                source=SRC_FORM4,
                ext_id=entry.accession,
                url=self._url(entry),
                actor=self._actor(entry),
                disposition=ERROR,
                form_type=entry.form or None,
                published_at=stamp,
                is_backfill=history,
                payload=payload,
            )
        )
        if history and not created:  # the placeholder of an earlier pass has aged into history
            self.store.execute(
                "UPDATE filings SET is_backfill = 1 WHERE id = ? AND disposition = ?", (filing_id, ERROR)
            )
        run.failed += 1
        if not history:
            run.stats.errors += 1
        self.log.info("%s could not be read%s: %s", entry.accession, counted, text)

    def _network_failure(self, run: _Run) -> None:
        run.network_failures += 1
        if run.network_failures >= NETWORK_FAILURES_TO_STOP and not run.stopped:
            run.stopped = True
            run.notes.append(
                f"reading stopped after {NETWORK_FAILURES_TO_STOP} network failures or server errors in a row; "
                "the rest wait for the next run"
            )
            self.log.warning("reading stopped after %d network failures in a row", run.network_failures)

    def _give_up(self, run: _Run, entry: FeedEntry, text: str, *, attempts: int, context: bool) -> None:
        """Store a filing that failed too often as UNPARSED (``f4_unreadable``); the stored copy
        replaces its ERROR placeholder and it is not asked for again."""
        stamp, precision = _published(entry, None)
        payload: dict[str, Any] = {"error": text, "attempts": attempts, "listing": asdict(entry)}
        if precision == DATE_ONLY:
            payload["published_precision"] = DATE_ONLY
        filing = Filing(
            source=SRC_FORM4,
            ext_id=entry.accession,
            url=self._url(entry),
            actor=self._actor(entry),
            disposition=UNPARSED,
            kill_reason=F4_UNREADABLE,
            form_type=entry.form or None,
            published_at=stamp,
            is_backfill=context or self._is_history(stamp, precision, run.now),
            payload=payload,
        )
        _, created = self.store.save_filing(filing)
        run.attempts.pop(entry.accession, None)
        run.network_attempts.pop(entry.accession, None)
        if created:
            self._tally(run, filing, context=context)
        self.log.warning(
            "%s stored as unreadable after %d failed attempts: %s", entry.accession, attempts, text
        )

    @staticmethod
    def _url(entry: FeedEntry) -> str:
        """The filing index page: the listing's link when it points into the filing's own folder on
        www.sec.gov (:func:`insiderdesk.sources.edgar.checked_link`), else the address built on its
        first filer, else the latest-filings page."""
        try:
            link = edgar.checked_link(entry.index_url, entry.accession)
            if link is not None:
                return link
            return edgar.index_url(entry.ciks[0], entry.accession) if entry.ciks else LATEST_FILINGS_URL
        except EdgarError:
            return LATEST_FILINGS_URL

    @staticmethod
    def _actor(entry: FeedEntry) -> str:
        return "; ".join(name for name in entry.names if name) or "filer not named in the listing"

    # state kept between passes --------------------------------------------------------------------
    def _counts(self, key: str) -> dict[str, int]:
        """Failure counts by accession, as stored under ``key``."""
        raw = self.store.kv_get(key, {})
        if not isinstance(raw, dict):
            return {}
        return {
            str(accession): count
            for accession, count in raw.items()
            if isinstance(count, int) and not isinstance(count, bool) and count > 0
        }

    def _context_due(self) -> dict[str, str]:
        raw = self.store.kv_get(CONTEXT_KEY, {})
        if not isinstance(raw, dict):
            return {}
        return {str(cik): until for cik, until in raw.items() if isinstance(until, str) and parse_iso(until)}

    def _last_listing(self) -> datetime | None:
        """When a listing last worked (:data:`DISCOVERY_KEY`); None before the first pass."""
        state = self.store.kv_get(DISCOVERY_KEY)
        at = state.get("at") if isinstance(state, dict) else None
        return parse_iso(at) if isinstance(at, str) else None

    def _catchup(self) -> tuple[date, date, int] | None:
        """The filing days still to be listed (:data:`CATCHUP_KEY`): ``(first, last, offset)``, the
        offset being how far ``last`` was listed already; None when there are none."""
        record = self.store.kv_get(CATCHUP_KEY)
        if not isinstance(record, dict):
            return None
        first, last = parse_date(str(record.get("since"))), parse_date(str(record.get("until")))
        if first is None or last is None or last < first:
            return None
        offset = record.get("offset")
        usable = isinstance(offset, int) and 0 <= offset <= edgar.EFTS_MAX_WINDOW - edgar.EFTS_PAGE_SIZE
        return first, last, offset if usable else 0

    def _keep_catchup(self, gap: tuple[date, date, int] | None) -> None:
        if gap is None:
            self.store.kv_delete(CATCHUP_KEY)
            return
        first, last, offset = gap
        self.store.kv_set(
            CATCHUP_KEY, {"since": first.isoformat(), "until": last.isoformat(), "offset": offset}
        )

    def _waiting(self) -> dict[str, FeedEntry]:
        raw = self.store.kv_get(WAITING_KEY, [])
        entries = (_entry_from(item) for item in (raw if isinstance(raw, list) else []))
        return {entry.accession: entry for entry in entries if entry is not None}

    def _on_error(self, accessions: Iterable[str]) -> set[str]:
        """Which of ``accessions`` are on file as ERROR placeholders."""
        ids = list(accessions)
        if not ids:
            return set()
        return self.store.known_filing_ids(SRC_FORM4, ids, include_errors=True) - self.store.known_filing_ids(
            SRC_FORM4, ids
        )

    def _remember(
        self,
        run: _Run,
        attempts: dict[str, int],
        network_attempts: dict[str, int],
        context_due: dict[str, str],
    ) -> None:
        """Write back what the next pass needs, where it changed from what was loaded: failure counts,
        pruned to the filings that are still placeholders, the issuers still due, the filing days still
        to be listed (against the record as stored, which the catch-up writes before it lists), and the
        filings not read in this pass. Runs even when the pass is cut short."""
        placeholders = self._on_error([*run.attempts, *run.network_attempts])
        for key, counts, loaded in (
            (ATTEMPTS_KEY, run.attempts, attempts),
            (NETWORK_ATTEMPTS_KEY, run.network_attempts, network_attempts),
        ):
            kept = {accession: n for accession, n in counts.items() if accession in placeholders}
            if kept != loaded:
                self.store.kv_set(key, kept)
        if run.context_due != context_due:
            self.store.kv_set(CONTEXT_KEY, run.context_due)
        if run.catchup != self._catchup():
            self._keep_catchup(run.catchup)
        if not run.selected:
            return  # nothing was drawn up: the stored waiting list stands
        left = [*run.pending.values(), *run.queue]
        ids = [entry.accession for entry in left]
        resolved = self.store.known_filing_ids(SRC_FORM4, ids)
        stored = self.store.known_filing_ids(SRC_FORM4, ids, include_errors=True)
        run.left = sum(1 for entry in left if entry.accession not in resolved)
        waiting = sorted((e for e in left if e.accession not in stored), key=_recency, reverse=True)
        if len(waiting) > MAX_WAITING:
            run.notes.append(f"{len(waiting) - MAX_WAITING} of the oldest waiting filings were dropped")
            waiting = waiting[:MAX_WAITING]
        self.store.kv_set(WAITING_KEY, [asdict(entry) for entry in waiting])
