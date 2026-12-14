"""Time helpers: UTC ISO stamps, U.S. Eastern conversions, federal holidays and business days,
and the NYSE's closing time (the paper ledger's sessions).

All timestamps stored by insiderdesk are UTC strings ``YYYY-MM-DDTHH:MM:SSZ``; all dates are
``YYYY-MM-DD``. Eastern time matters because EDGAR, the House Clerk and the Senate all publish on
Washington time, and Form 4 timeliness is counted in *business* days.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

UTC = timezone.utc
EASTERN = ZoneInfo("America/New_York")

# EDGAR accepts filings 06:00-22:00 Eastern on business days (SEC "EDGAR Filer Manual", operating hours).
EDGAR_OPEN_HOUR = 6
EDGAR_CLOSE_HOUR = 22

# The NYSE's regular session ends at 16:00 Eastern, and at 13:00 on its early-close days.
NYSE_CLOSE = time(16, 0)
NYSE_EARLY_CLOSE = time(13, 0)

# ISO 8601 as servers write it, read the same on every Python: an extended (2026-12-13) or basic
# (20261213) date; then optionally a time (HH, HH:MM, HH:MM:SS or HHMMSS, a fraction of any length after
# "." or ",") and a zone (Z, +HH, +HHMM, +HH:MM, +HH:MM:SS). Python 3.10's fromisoformat reads only what
# isoformat() writes, 3.11's also week dates and fractional minutes, which no source writes.
_ISO_STAMP = re.compile(
    r"(?P<year>[0-9]{4})(?P<dsep>-?)(?P<month>[0-9]{2})(?P=dsep)(?P<day>[0-9]{2})"
    r"(?:[Tt ](?P<hour>[0-9]{2})"
    r"(?:(?P<tsep>:?)(?P<minute>[0-9]{2})(?:(?P=tsep)(?P<second>[0-9]{2})(?:[.,](?P<fraction>[0-9]+))?)?)?"
    r" ?(?P<zone>[Zz]|(?P<sign>[+-])(?P<zh>[0-9]{2})"
    r"(?::?(?P<zm>[0-9]{2})(?::?(?P<zs>[0-9]{2})(?:\.(?P<zf>[0-9]+))?)?)?)?)?"
)
# The date a value starts with: extended (anything may follow) or basic (no digit may follow).
_DATE_START = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})|([0-9]{4})([0-9]{2})([0-9]{2})(?![0-9])")
_US_DATE = re.compile(r"([0-9]{1,2})/([0-9]{1,2})/([0-9]{4})")


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    """Aware datetime -> ``YYYY-MM-DDTHH:MM:SSZ`` (naive datetimes are assumed to be UTC)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digits(text: str | None, width: int = 0) -> int:
    """Digits as an int, ``None`` as 0; a fraction is cut (not rounded) to ``width`` digits."""
    if not text:
        return 0
    return int(text[:width].ljust(width, "0")) if width else int(text)


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp or date into an aware UTC datetime. Returns None when unparseable,
    as for a value that is not text (a list, an object or a number a stored payload can carry).

    The forms are those of ``_ISO_STAMP``, alike on every Python; a stamp without a zone is UTC."""
    if not isinstance(value, str):
        return None
    match = _ISO_STAMP.fullmatch(value.strip())
    if match is None:
        return None
    part = match.group
    zone = UTC
    if part("sign"):
        minutes, seconds = _digits(part("zm")), _digits(part("zs"))
        if minutes > 59 or seconds > 59:
            return None
        offset = timedelta(
            hours=_digits(part("zh")), minutes=minutes, seconds=seconds, microseconds=_digits(part("zf"), 6)
        )
        try:
            zone = timezone(-offset if part("sign") == "-" else offset)
        except ValueError:  # a day or more
            return None
    try:
        moment = datetime(
            int(part("year")),
            int(part("month")),
            int(part("day")),
            _digits(part("hour")),
            _digits(part("minute")),
            _digits(part("second")),
            _digits(part("fraction"), 6),
            tzinfo=zone,
        )
        return moment.astimezone(UTC)
    except (ValueError, OverflowError):  # no such day or time; before year 1 or after 9999 in UTC
        return None


def parse_date(value: str | None) -> date | None:
    """Parse ``YYYY-MM-DD`` or ``YYYYMMDD`` (or a full ISO timestamp, whose date is taken as written)
    into a date, alike on every Python. Returns None when unparseable, or not text."""
    if not isinstance(value, str):
        return None
    match = _DATE_START.match(value.strip())
    if match is None:
        return None
    year, month, day = (int(piece) for piece in match.groups() if piece is not None)
    try:
        return date(year, month, day)
    except ValueError:
        return None


def from_us_date(value: str | None) -> str | None:
    """``MM/DD/YYYY`` (also ``M/D/YYYY``) -> ``YYYY-MM-DD``; None when unparseable.

    Every source writes the year in full. A year of two, three or five digits is unread, not guessed
    (``12/31/99`` is not 2099-12-31), so a row dated that way counts as unreadable."""
    if not isinstance(value, str):
        return None
    match = _US_DATE.fullmatch(value.strip())
    if match is None:
        return None
    month, day, year = (int(piece) for piece in match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def eastern_to_utc_iso(naive_local: datetime) -> str:
    """A wall-clock time in Washington (no tzinfo) -> UTC ISO stamp, honouring daylight saving."""
    return iso(naive_local.replace(tzinfo=EASTERN))


def to_eastern(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(EASTERN)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=64)
def us_federal_holidays(year: int) -> frozenset[date]:
    """Observed U.S. federal holidays (5 U.S.C. 6103) for ``year``; EDGAR is closed on these days.

    New Year's Day observed on the preceding Friday falls in the previous calendar year, so the set
    for ``year`` also includes Dec 31 of ``year`` when Jan 1 of ``year + 1`` is a Saturday.
    """
    days = {
        _observed(date(year, 1, 1)),  # New Year's Day
        _nth_weekday(year, 1, 0, 3),  # Birthday of Martin Luther King, Jr.
        _nth_weekday(year, 2, 0, 3),  # Washington's Birthday
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 10, 0, 2),  # Columbus Day
        _observed(date(year, 11, 11)),  # Veterans Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving Day
        _observed(date(year, 12, 25)),  # Christmas Day
    }
    if year >= 2021:
        days.add(_observed(date(year, 6, 19)))  # Juneteenth National Independence Day
    days = {d for d in days if d.year == year}
    if date(year + 1, 1, 1).weekday() == 5:
        days.add(date(year, 12, 31))
    return frozenset(days)


def is_business_day(d: date) -> bool:
    return d.weekday() < 5 and d not in us_federal_holidays(d.year)


def nyse_early_close(d: date) -> bool:
    """True on the NYSE's early-close days (13:00 Eastern), by the exchange's standing rule.

    They are the day after Thanksgiving; Christmas Eve when it is a trading day (Monday to
    Thursday: a Friday Dec 24 is the observed Christmas holiday); and July 3 when it is a trading
    day and July 4 a weekday (July 3 Monday to Thursday: a Friday July 3 is the observed
    Independence Day). Closures the exchange announces at short notice cannot be known here.
    """
    if d.month == 11:
        return d == _nth_weekday(d.year, 11, 3, 4) + timedelta(days=1)
    if (d.month, d.day) in ((12, 24), (7, 3)):
        return d.weekday() < 4
    return False


def nyse_close(d: date) -> time:
    """Eastern wall-clock time at which the NYSE's regular session of ``d`` ends."""
    return NYSE_EARLY_CLOSE if nyse_early_close(d) else NYSE_CLOSE


def nyse_close_at(d: date) -> datetime:
    """The moment the NYSE's regular session of ``d`` ends, as an aware UTC datetime."""
    return datetime.combine(d, nyse_close(d), tzinfo=EASTERN).astimezone(UTC)


def business_days_between(start: date, end: date) -> int:
    """Number of business days after ``start`` up to and including ``end`` (0 when end <= start).

    A Form 4 is timely when ``business_days_between(transaction_date, filing_date) <= 2``.
    """
    if end <= start:
        return 0
    count = 0
    d = start
    while d < end:
        d += timedelta(days=1)
        if is_business_day(d):
            count += 1
    return count


def edgar_is_open(now: datetime | None = None) -> bool:
    """True while EDGAR accepts and disseminates filings (06:00-22:00 Eastern, business days)."""
    local = to_eastern(now or utcnow())
    return is_business_day(local.date()) and EDGAR_OPEN_HOUR <= local.hour < EDGAR_CLOSE_HOUR


def next_edgar_open(now: datetime | None = None) -> datetime:
    """The next moment EDGAR opens, as an aware UTC datetime (``now`` itself when already open)."""
    current = now or utcnow()
    if edgar_is_open(current):
        return current.astimezone(UTC)
    local = to_eastern(current)
    day = local.date()
    if not (is_business_day(day) and local.hour < EDGAR_OPEN_HOUR):
        day += timedelta(days=1)
        while not is_business_day(day):
            day += timedelta(days=1)
    opened = datetime(day.year, day.month, day.day, EDGAR_OPEN_HOUR, tzinfo=EASTERN)
    return opened.astimezone(UTC)


def age_seconds(stamp: str | None, now: datetime | None = None) -> float | None:
    dt = parse_iso(stamp)
    if dt is None:
        return None
    return ((now or utcnow()) - dt).total_seconds()


def add_days(day: date, days: int) -> date:
    """``day`` moved by ``days`` days, held at the first or last day of the calendar (year 1, year
    9999) instead of raising: a date filed with a mistyped year must not break the arithmetic
    around it."""
    try:
        return day + timedelta(days=days)
    except OverflowError:
        return date.max if days > 0 else date.min


def days_between(start: str | None, end: str | None) -> int | None:
    """Calendar days from date ``start`` to date ``end`` (either may be a full timestamp)."""
    a, b = parse_date(start), parse_date(end)
    if a is None or b is None:
        return None
    return (b - a).days
