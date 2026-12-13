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
   search (EFTS) lists yesterday's and today's filings (Eastern dates) instead, for this pass only.
   The way that worked is kept under :data:`DISCOVERY_KEY`.
2. **Read.** At most :data:`MAX_FILINGS_PER_RUN` filings that are not on file, newest first, and of
   those the originals before the amendments, so that an amendment meets the purchases it repeats.
   Each is fetched (the complete submission text file), parsed, judged and stored; a kept purchase
   becomes a signal. Filings over the limit are remembered under :data:`WAITING_KEY` and read in
   later passes: the feed is followed only until it repeats itself, so it would not show them again.
3. **Context.** A filing with a genuine open-market purchase (kept, or killed only for being under
   the dollar threshold) changes the cluster evidence of its issuer. The issuer's other recent Form
   4s are loaded once per pass and issuer (at most :data:`MAX_CONTEXT_PER_ISSUER`; context filings
   load no context of their own), and earlier signals on the issuer are flagged for re-scoring.
4. **Failures** of one filing never stop the pass. The filing is stored as an ERROR placeholder and
   read again in later passes; after :data:`MAX_ATTEMPTS` failures that are the filing's own it is
   stored as UNPARSED (``f4_unreadable``) and not asked for again.

What is verified, and what is written from the published format
----------------------------------------------------------------
* **Not verified live.** The Atom feed and the submission text files are served by
  ``www.sec.gov``, which refuses automated clients that do not declare a contact. None was
  configured while this bot was written, so no request was sent there. The bot reads both through
  :mod:`insiderdesk.sources.edgar` (``docs/sources/sec.md``, section 3); its tests run against
  synthetic feed pages and submission files built from the synthetic ownership-XML fixtures.
* **Verified live by the client module** (``docs/sources/sec.md``, section 2): the EFTS list used as
  the fallback, and the submissions API used for an issuer's recent filings, whose acceptance times
  are real UTC. The bot's tests replay those formats with synthetic content.
* **Copied** from the filings: everything a stored filing or signal says about the trade, the
  people and the issuer (in :mod:`insiderdesk.form4_rules`), the acceptance time, and the issuer's
  SIC code from the submission header (no extra request).
* **Computed** here from those and from stored records: whether a filing is history (accepted more
  than ``ALERT_MAX_AGE_HOURS`` before now; such filings are stored, never alerted and not counted in
  the funnel), which stored purchases an amendment may repeat, and the counts of a pass.
* **Judged here**, each explained where it is coded: the limits of one pass (the ``MAX_*``
  constants); that a network failure or a server error is the host's fault and not the filing's, so
  it does not use up one of the filing's attempts, and that :data:`NETWORK_FAILURES_TO_STOP` of them
  in a row end the reading for the pass (:meth:`Form4Watch._failed`); that the listing's acceptance
  time is preferred to the header's (:func:`_published`); that a filing whose acceptance time and
  filing date are both unknown is history, never an alert.

The SEC contact (``SEC_USER_AGENT``) is sent by :class:`insiderdesk.http.Http` to sec.gov hosts only.
This module never logs, stores or shows it, and only ever asks whether one is declared.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, time, timedelta
from typing import Any

from ..form4_rules import (
    F4_BELOW_THRESHOLD,
    Evaluation,
    Form4Context,
    PurchaseSignature,
    evaluate,
    purchase_signature,
)
from ..http import ConfigurationError, HostBlocked, HTTPError, scrub
from ..models import BOT_FORM4, DIR_BUY, ERROR, KEPT, KIND_INSIDER_BUY, SRC_FORM4, UNPARSED, Filing, RunStats
from ..sectors import sector_for_sic
from ..sources import edgar
from ..sources.edgar import EdgarError, FeedEntry, Submission
from ..sources.form4_xml import Form4Doc, parse_form4
from ..timeutil import EASTERN, edgar_is_open, iso, next_edgar_open, parse_date, parse_iso, to_eastern
from .base import Bot, Check
from .convergence import DATE_PRECISION_SLACK_HOURS

FEED_PAGE_SIZE = 100  # entries asked for per feed page; the feed lists a filing once per filer
MAX_FEED_PAGES = 20  # feed pages read in one pass at most
MAX_SEARCH_PAGES = 20  # EFTS pages (100 filings each) read in one pass at most, when the feed is down
MAX_FILINGS_PER_RUN = 400  # filings read in one pass; the rest wait for the next pass
MAX_CONTEXT_PER_ISSUER = 60  # an issuer's other filings read as cluster context in one pass
CONTEXT_EXTRA_DAYS = 5  # context reaches this many days further back than the cluster window
RESCORE_EXTRA_DAYS = 10  # signals published within 2 x the cluster window + this are re-scored
MAX_ATTEMPTS = 5  # failures of one filing (its own, see Form4Watch._failed) before it is unreadable
NETWORK_FAILURES_TO_STOP = 3  # network failures or server errors in a row that end the reading
MAX_WAITING = 5_000  # filings remembered for later passes at most (the newest are kept)
DOCTOR_FEED_COUNT = 10  # feed entries `insiderdesk doctor` asks for
MIN_CLOSED_INTERVAL = 60.0  # while EDGAR is closed the bot waits for the opening, within these
MAX_CLOSED_INTERVAL = 3600.0  # bounds, so that it also makes a pass soon after closing time
NOTE_REASONS = 4  # kill reasons named in the run note; the others are summed as "other"
NOTE_ERROR_CHARS = 120  # an error quoted in the run note is cut to this length

DISCOVERY_KEY = "form4:discovery"  # {"path": "atom" | "efts", "at": UTC ISO of the last success}
ATTEMPTS_KEY = "form4:attempts"  # {accession: failures that counted}, for ERROR placeholders only
WAITING_KEY = "form4:waiting"  # [FeedEntry as a dict, ...]: listed, not read yet, newest first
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


def _error_text(exc: BaseException) -> str:
    """An exception as stored with a placeholder: its type and message, without credentials."""
    return scrub(f"{type(exc).__name__}: {exc}")[:300]


def _short(text: str) -> str:
    """``text`` on one line, cut to :data:`NOTE_ERROR_CHARS`."""
    text = " ".join(text.split())
    return text if len(text) <= NOTE_ERROR_CHARS else text[: NOTE_ERROR_CHARS - 3] + "..."


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _network(exc: BaseException) -> bool:
    """A failure of the network or of the server rather than of the filing: no answer at all
    (status 0) or a 5xx that outlasted the HTTP layer's retries. Refusals are handled before."""
    return isinstance(exc, HTTPError) and (exc.status == 0 or exc.status >= 500)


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


def _reason_counts(counts: dict[str, int]) -> str:
    ranked = sorted(counts.items(), key=lambda item: (-item[1], NOTE_LABELS.get(item[0], item[0])))
    shown = [f"{NOTE_LABELS.get(code, code)} {n}" for code, n in ranked[:NOTE_REASONS]]
    rest = sum(n for _, n in ranked[NOTE_REASONS:])
    return ", ".join(shown + ([f"other {rest}"] if rest else []))


@dataclass
class _Run:
    """The state of one pass. ``stats`` is the funnel (live filings only); the other counts feed
    the run note. Context filings are also counted as new or as history, like any other."""

    now: datetime
    stats: RunStats
    attempts: dict[str, int]  # as loaded; updated in place
    waiting: dict[str, FeedEntry]  # remembered from earlier passes, by accession
    selected: bool = False  # the filings to read were drawn up, so the waiting list may be rewritten
    queue: list[FeedEntry] = field(default_factory=list)  # over the per-pass limit
    pending: dict[str, FeedEntry] = field(default_factory=dict)  # drawn up for this pass, not read yet
    done: set[str] = field(default_factory=set)  # accessions read, or tried, in this pass
    issuers: set[str] = field(default_factory=set)  # issuers whose context was loaded, or tried
    history: int = 0  # stored as history: older than the alert age limit
    context: int = 0  # stored as context of another filing's issuer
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
        """The contact (declared or not, never its value), EDGAR's hours, and, only with a declared
        contact, one request: a feed page of :data:`DOCTOR_FEED_COUNT` entries. Never raises."""
        checks = [self._contact_check(), self._hours_check()]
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
            return Check(label, False, f"could not be read: {_short(_error_text(exc))}")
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

    # -- one pass ----------------------------------------------------------------------------------
    async def run_once(self) -> RunStats:
        """List new filings, read at most :data:`MAX_FILINGS_PER_RUN` of them, store each with its
        verdict and emit the signals. Raises when no list can be had (the feed and EFTS both failed);
        ``HostBlocked`` and ``ConfigurationError`` pass through untouched. A failure of one filing is
        stored as a placeholder and counted in ``errors``."""
        run = _Run(now=self.ctx.now(), stats=RunStats(), attempts=self._attempts(), waiting=self._waiting())
        loaded = dict(run.attempts)
        try:
            listed = await self._discover(run)
            for entry in self._select(run, listed):
                if run.stopped:
                    break
                await self._handle(run, entry, context=False)
                del run.pending[entry.accession]  # only now: a refusal while reading leaves it waiting
        finally:
            self._remember(run, loaded)
            if run.stats.signals:
                self.ctx.notify()
        run.stats.note = run.note()
        self.log.info("%s", run.stats.note)
        return run.stats

    # listing ------------------------------------------------------------------------------------
    async def _discover(self, run: _Run) -> list[FeedEntry]:
        try:
            first = await edgar.current_feed(self.http, start=0, count=FEED_PAGE_SIZE)
        except (HostBlocked, ConfigurationError):
            raise
        except (EdgarError, HTTPError) as exc:
            return await self._search(
                run, f"the latest-filings feed could not be read ({_short(_error_text(exc))})"
            )
        if not first and edgar_is_open(run.now):
            return await self._search(run, "the latest-filings feed listed nothing while EDGAR is open")
        listed = await self._follow(run, first)
        self._worked(run, PATH_ATOM)
        return listed

    async def _follow(self, run: _Run, page: list[FeedEntry]) -> list[FeedEntry]:
        """Page back through the feed until a page lists nothing that is neither on file (ERROR
        placeholders included) nor waiting, or :data:`MAX_FEED_PAGES` pages were read."""
        listed: dict[str, FeedEntry] = {}
        pages = 1
        while True:
            for entry in page:
                listed[entry.accession] = _merge(listed.get(entry.accession), entry)
            stored = self.store.known_filing_ids(SRC_FORM4, [e.accession for e in page], include_errors=True)
            if all(e.accession in stored or e.accession in run.waiting for e in page):
                break  # an empty page included
            if pages >= MAX_FEED_PAGES:
                run.notes.append(
                    f"the feed was followed for {MAX_FEED_PAGES} pages without reaching filings on file; "
                    "older filings may be missed"
                )
                break
            try:
                page = await edgar.current_feed(self.http, start=pages * FEED_PAGE_SIZE, count=FEED_PAGE_SIZE)
            except (HostBlocked, ConfigurationError):
                raise
            except (EdgarError, HTTPError) as exc:
                text = _short(_error_text(exc))
                run.notes.append(
                    f"feed page {pages + 1} could not be read ({text}); older filings may be missed"
                )
                self.log.warning("feed page %d could not be read: %s", pages + 1, text)
                break
            pages += 1
        self.log.info("feed: %s read, %s listed", _plural(pages, "page"), _plural(len(listed), "filing"))
        return list(listed.values())

    async def _search(self, run: _Run, why: str) -> list[FeedEntry]:
        """Yesterday's and today's filings (Eastern dates) from EFTS, for this pass only."""
        self.log.warning("%s; listing through EDGAR full-text search instead", why)
        today = to_eastern(run.now).date()
        listed: dict[str, FeedEntry] = {}
        offset = total = 0
        for number in range(1, MAX_SEARCH_PAGES + 1):
            try:
                page, total = await edgar.search_form4(
                    self.http, today - timedelta(days=1), today, offset=offset
                )
            except (HostBlocked, ConfigurationError):
                raise
            except (EdgarError, HTTPError) as exc:
                if number == 1:
                    raise EdgarError(
                        f"{why}, and EDGAR full-text search failed too: {_error_text(exc)}"
                    ) from exc
                run.notes.append(f"search page {number} could not be read ({_short(_error_text(exc))})")
                break
            for entry in page:
                listed.setdefault(entry.accession, entry)
            offset += edgar.EFTS_PAGE_SIZE
            if not page or offset >= total or offset + edgar.EFTS_PAGE_SIZE > edgar.EFTS_MAX_WINDOW:
                break
        else:
            run.notes.append(
                f"EDGAR full-text search lists {total} filings; only the first {len(listed)} were read"
            )
        run.notes.append(f"{why}: listed through EDGAR full-text search instead")
        self._worked(run, PATH_EFTS)
        return list(listed.values())

    def _worked(self, run: _Run, path: str) -> None:
        self.store.kv_set(DISCOVERY_KEY, {"path": path, "at": iso(run.now)})

    def _select(self, run: _Run, listed: list[FeedEntry]) -> list[FeedEntry]:
        """What this pass reads: every filing listed, waiting or stored as a placeholder that is not
        on file, newest first, at most :data:`MAX_FILINGS_PER_RUN`, originals before amendments."""
        candidates: dict[str, FeedEntry] = {}
        for entry in [*listed, *run.waiting.values(), *self._placeholders()]:
            candidates.setdefault(entry.accession, entry)
        stored = self.store.known_filing_ids(SRC_FORM4, list(candidates))  # placeholders do not count
        fresh = sorted(
            (e for e in candidates.values() if e.accession not in stored), key=_recency, reverse=True
        )
        batch, run.queue = _originals_first(fresh[:MAX_FILINGS_PER_RUN]), fresh[MAX_FILINGS_PER_RUN:]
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
            doc, evaluation = await self._judge(run, entry)
        except (HostBlocked, ConfigurationError):
            raise
        except Exception as exc:  # one filing never stops the pass
            self._failed(run, entry, exc, context=context)
            return
        run.network_failures = 0
        await self._store(run, entry, doc, evaluation, context=context)

    async def _judge(self, run: _Run, entry: FeedEntry) -> tuple[Form4Doc, Evaluation]:
        """Fetch, parse and judge one filing. Raises for any failure; stores nothing."""
        if not entry.ciks:
            raise EdgarError(
                f"the listing of {entry.accession} names no filer, so its file cannot be located"
            )
        submission = await edgar.fetch_submission(self.http, entry.ciks[0], entry.accession)
        doc = parse_form4(submission.xml)
        stamp, precision = _published(entry, submission)
        form_type = entry.form or submission.form_type
        amendment = "4/A" in (form_type, submission.form_type, doc.document_type)
        ctx = Form4Context(
            accession=entry.accession,
            index_url=entry.index_url or edgar.index_url(entry.ciks[0], entry.accession),
            accepted_at=stamp,
            filed_date=submission.filed_date or entry.filed_date,
            form_type=form_type,
            is_backfill=self._is_history(stamp, precision, run.now),
            sic=submission.issuer_sic,
            sector=sector_for_sic(submission.issuer_sic),
            known_purchases=self._known_purchases(doc.issuer_cik) if amendment else frozenset(),
        )
        evaluation = evaluate(doc, ctx, min_usd=float(self.settings.form4_min_usd))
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

    def _known_purchases(self, issuer_cik: str) -> frozenset[PurchaseSignature]:
        """Signatures of the stored open-market purchases of one issuer (kept, or killed only for the
        threshold): what an amendment is checked against."""
        rows = self.store.query(
            "SELECT actor_id, tx_date, shares, price FROM transactions WHERE source = ? AND issuer_cik = ? "
            "AND tx_code = 'P' AND direction = ? AND (disposition = ? OR kill_reason = ?)",
            (SRC_FORM4, issuer_cik, DIR_BUY, KEPT, F4_BELOW_THRESHOLD),
        )
        return frozenset(purchase_signature(row["actor_id"] or "", row) for row in rows)

    async def _store(
        self, run: _Run, entry: FeedEntry, doc: Form4Doc, evaluation: Evaluation, *, context: bool
    ) -> None:
        """Store a judged filing, emit its signal, and act on a genuine purchase: earlier signals on the
        issuer are flagged for re-scoring and, unless this is context already, the issuer's other
        recent filings are loaded. Counted once: when the filing is new (or replaces a placeholder)."""
        filing = evaluation.filing
        filing_id, created = self.store.save_filing(filing)
        run.attempts.pop(entry.accession, None)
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
        signal_id: int | None = None
        if evaluation.signal is not None:
            evaluation.signal.filing_ids = [filing_id]
            signal_id, new = self.store.upsert_signal(evaluation.signal)
            run.stats.signals += int(new)
        if evaluation.has_valid_purchase:
            self._rescore(run, doc, signal_id)
            if not context:
                await self._load_context(run, doc)

    def _tally(self, run: _Run, filing: Filing, *, context: bool) -> None:
        run.context += int(context)
        if filing.is_backfill:
            run.history += 1
        else:
            run.stats.count(filing)

    def _rescore(self, run: _Run, doc: Form4Doc, signal_id: int | None) -> None:
        """Flag the issuer's recent signals for re-scoring: their cluster evidence changed. Signals
        are filed under the ticker or, without one, under ``CIK<issuer>``; both are flagged."""
        since = iso(run.now - timedelta(days=2 * int(self.settings.form4_cluster_days) + RESCORE_EXTRA_DAYS))
        for subject in dict.fromkeys(s for s in (doc.issuer_symbol, f"CIK{doc.issuer_cik}") if s):
            self.store.mark_rescore(KIND_INSIDER_BUY, subject, since=since, exclude_id=signal_id)

    async def _load_context(self, run: _Run, doc: Form4Doc) -> None:
        """Read the issuer's other Form 4s of the cluster window (plus :data:`CONTEXT_EXTRA_DAYS`) that
        are not on file: one request for the list, once per pass and issuer, then one per filing."""
        cik = doc.issuer_cik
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
            text = _short(_error_text(exc))
            run.notes.append(f"issuer context for CIK {cik} not loaded ({text})")
            self.log.warning("issuer context for CIK %s not loaded: %s", cik, text)
            if _network(exc):
                self._network_failure(run)
            return
        others = [e for e in listed if e.accession not in run.done and e.accession not in run.pending]
        stored = self.store.known_filing_ids(SRC_FORM4, [e.accession for e in others])
        fresh = [e for e in others if e.accession not in stored]
        run.context_left += max(0, len(fresh) - MAX_CONTEXT_PER_ISSUER)
        self.log.debug("issuer %s: %s to load as context", cik, _plural(len(fresh), "filing"))
        for entry in _originals_first(fresh[:MAX_CONTEXT_PER_ISSUER]):
            if run.stopped:
                break
            await self._handle(run, entry, context=True)

    # failures -----------------------------------------------------------------------------------
    def _failed(self, run: _Run, entry: FeedEntry, exc: BaseException, *, context: bool) -> None:
        """Store a placeholder for a filing that could not be read, so that it is read again.

        A failure counts against the filing's :data:`MAX_ATTEMPTS` when EDGAR answered and the answer
        was missing or unreadable (404, a body that is not a submission, XML that cannot be parsed or
        judged). A network failure or a 5xx is the host's: it does not count, and after
        :data:`NETWORK_FAILURES_TO_STOP` in a row the rest of the pass waits for the next one."""
        text = _error_text(exc)
        if _network(exc):
            self._network_failure(run)
            counted = ""
        else:
            run.network_failures = 0
            attempts = run.attempts.get(entry.accession, 0) + 1
            if attempts >= MAX_ATTEMPTS:
                self._give_up(run, entry, text, context=context)
                return
            run.attempts[entry.accession] = attempts
            counted = f" (attempt {attempts} of {MAX_ATTEMPTS})"
        self.store.save_filing(
            Filing(
                source=SRC_FORM4,
                ext_id=entry.accession,
                url=self._url(entry),
                actor=self._actor(entry),
                disposition=ERROR,
                form_type=entry.form or None,
                published_at=entry.accepted_at,
                payload={"error": text, "listing": asdict(entry)},
            )
        )
        run.stats.errors += 1
        run.failed += 1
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

    def _give_up(self, run: _Run, entry: FeedEntry, text: str, *, context: bool) -> None:
        """Store a filing that failed :data:`MAX_ATTEMPTS` times as UNPARSED (``f4_unreadable``); the
        stored copy replaces its ERROR placeholder and it is not asked for again."""
        stamp, precision = _published(entry, None)
        payload: dict[str, Any] = {"error": text, "attempts": MAX_ATTEMPTS, "listing": asdict(entry)}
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
            is_backfill=self._is_history(stamp, precision, run.now),
            payload=payload,
        )
        _, created = self.store.save_filing(filing)
        run.attempts.pop(entry.accession, None)
        if created:
            self._tally(run, filing, context=context)
        self.log.warning(
            "%s stored as unreadable after %d failed attempts: %s", entry.accession, MAX_ATTEMPTS, text
        )

    @staticmethod
    def _url(entry: FeedEntry) -> str:
        if entry.index_url:
            return entry.index_url
        try:
            return edgar.index_url(entry.ciks[0], entry.accession) if entry.ciks else LATEST_FILINGS_URL
        except EdgarError:
            return LATEST_FILINGS_URL

    @staticmethod
    def _actor(entry: FeedEntry) -> str:
        return "; ".join(name for name in entry.names if name) or "filer not named in the listing"

    # state kept between passes --------------------------------------------------------------------
    def _attempts(self) -> dict[str, int]:
        raw = self.store.kv_get(ATTEMPTS_KEY, {})
        if not isinstance(raw, dict):
            return {}
        return {
            str(accession): count
            for accession, count in raw.items()
            if isinstance(count, int) and not isinstance(count, bool) and count > 0
        }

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

    def _remember(self, run: _Run, loaded: dict[str, int]) -> None:
        """Write back what the next pass needs: failure counts, pruned to the filings that are still
        placeholders, and the filings not read in this pass. Runs even when the pass is cut short."""
        placeholders = self._on_error(run.attempts)
        attempts = {accession: n for accession, n in run.attempts.items() if accession in placeholders}
        if attempts != loaded:
            self.store.kv_set(ATTEMPTS_KEY, attempts)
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
