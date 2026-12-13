from __future__ import annotations

from datetime import date, datetime, time, timezone

from insiderdesk import timeutil as tu

UTC = timezone.utc


def test_iso_roundtrip_and_naive_is_utc():
    dt = datetime(2026, 12, 11, 21, 32, 5, tzinfo=UTC)
    assert tu.iso(dt) == "2026-12-11T21:32:05Z"
    assert tu.parse_iso("2026-12-11T21:32:05Z") == dt
    assert tu.parse_iso("2026-12-11T16:32:05-05:00") == dt
    assert tu.iso(datetime(2026, 12, 11, 21, 32, 5)) == "2026-12-11T21:32:05Z"
    assert tu.parse_iso("") is None and tu.parse_iso("not a date") is None and tu.parse_iso(None) is None


def test_us_date_parsing():
    assert tu.from_us_date("12/02/2026") == "2026-12-02"
    assert tu.from_us_date("1/5/2026") == "2026-01-05"
    assert tu.from_us_date("01/05/26") == "2026-01-05"
    assert tu.from_us_date("13/40/2026") is None
    assert tu.from_us_date("2026-12-02") is None
    assert tu.from_us_date(None) is None


def test_eastern_conversion_honours_daylight_saving():
    # 16:32 in Washington is 21:32 UTC in winter (EST) and 20:32 UTC in summer (EDT).
    assert tu.eastern_to_utc_iso(datetime(2026, 12, 11, 16, 32)) == "2026-12-11T21:32:00Z"
    assert tu.eastern_to_utc_iso(datetime(2026, 7, 10, 16, 32)) == "2026-07-10T20:32:00Z"


def test_federal_holidays_2026():
    h = tu.us_federal_holidays(2026)
    expected = {
        date(2026, 1, 1),  # New Year's Day (Thursday)
        date(2026, 1, 19),  # MLK
        date(2026, 2, 16),  # Washington's Birthday
        date(2026, 5, 25),  # Memorial Day
        date(2026, 6, 19),  # Juneteenth (Friday)
        date(2026, 7, 3),  # Independence Day falls on Saturday -> observed Friday
        date(2026, 9, 7),  # Labor Day
        date(2026, 10, 12),  # Columbus Day
        date(2026, 11, 11),  # Veterans Day (Wednesday)
        date(2026, 11, 26),  # Thanksgiving
        date(2026, 12, 25),  # Christmas (Friday)
    }
    assert h == expected


def test_new_years_day_observed_in_previous_year():
    # Jan 1, 2022 was a Saturday: the holiday was observed on Friday Dec 31, 2021.
    assert date(2021, 12, 31) in tu.us_federal_holidays(2021)
    assert date(2022, 1, 1) not in tu.us_federal_holidays(2022)
    assert date(2021, 12, 31) not in tu.us_federal_holidays(2022)
    # Jan 1, 2023 was a Sunday: observed Monday Jan 2, 2023.
    assert date(2023, 1, 2) in tu.us_federal_holidays(2023)


def test_business_days_between_counts_form4_deadline():
    # Trade on Thursday Dec 10, filed Monday Dec 14: Fri + Mon = 2 business days -> timely.
    assert tu.business_days_between(date(2026, 12, 10), date(2026, 12, 14)) == 2
    # Trade Wednesday before Thanksgiving, filed the following Monday: Thu is a holiday -> Fri + Mon = 2.
    assert tu.business_days_between(date(2026, 11, 25), date(2026, 11, 30)) == 2
    assert tu.business_days_between(date(2026, 12, 10), date(2026, 12, 10)) == 0
    assert tu.business_days_between(date(2026, 12, 10), date(2026, 12, 9)) == 0
    assert tu.business_days_between(date(2026, 12, 10), date(2026, 12, 17)) == 5


def test_edgar_hours():
    # Friday Dec 11, 2026: open 06:00-22:00 Eastern (11:00-03:00 UTC).
    assert not tu.edgar_is_open(datetime(2026, 12, 11, 10, 59, tzinfo=UTC))  # 05:59 ET
    assert tu.edgar_is_open(datetime(2026, 12, 11, 11, 0, tzinfo=UTC))  # 06:00 ET
    assert tu.edgar_is_open(datetime(2026, 12, 12, 2, 59, tzinfo=UTC))  # Fri 21:59 ET
    assert not tu.edgar_is_open(datetime(2026, 12, 12, 3, 0, tzinfo=UTC))  # Fri 22:00 ET
    assert not tu.edgar_is_open(datetime(2026, 12, 12, 17, 0, tzinfo=UTC))  # Saturday
    assert not tu.edgar_is_open(datetime(2026, 12, 25, 17, 0, tzinfo=UTC))  # Christmas, a Friday


def test_next_edgar_open():
    # Saturday afternoon -> Monday 06:00 ET = 11:00 UTC.
    assert tu.next_edgar_open(datetime(2026, 12, 12, 17, 0, tzinfo=UTC)) == datetime(
        2026, 12, 14, 11, 0, tzinfo=UTC
    )
    # Friday 23:00 ET (the post's "laptop closed at 23:00") -> Monday 06:00 ET.
    assert tu.next_edgar_open(datetime(2026, 12, 12, 4, 0, tzinfo=UTC)) == datetime(
        2026, 12, 14, 11, 0, tzinfo=UTC
    )
    # Tuesday 03:00 ET -> same day 06:00 ET.
    assert tu.next_edgar_open(datetime(2026, 12, 15, 8, 0, tzinfo=UTC)) == datetime(
        2026, 12, 15, 11, 0, tzinfo=UTC
    )
    # Already open -> now.
    now = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
    assert tu.next_edgar_open(now) == now
    # Christmas Eve 23:00 ET (Thursday) -> skips Christmas Friday and the weekend -> Monday Dec 28.
    assert tu.next_edgar_open(datetime(2026, 12, 25, 4, 0, tzinfo=UTC)) == datetime(
        2026, 12, 28, 11, 0, tzinfo=UTC
    )


def test_nyse_early_closes_follow_the_exchange_rule():
    early = [
        date(2018, 12, 24),  # Christmas Eve, a Monday
        date(2019, 12, 24),  # Tuesday
        date(2023, 7, 3),  # July 3, a Monday (July 4 a Tuesday)
        date(2024, 7, 3),  # Wednesday
        date(2024, 11, 29),  # the day after Thanksgiving
        date(2024, 12, 24),
        date(2025, 7, 3),  # Thursday (July 4 a Friday)
        date(2025, 11, 28),
        date(2025, 12, 24),
        date(2026, 11, 27),
        date(2026, 12, 24),  # Thursday
    ]
    for d in early:
        assert tu.nyse_early_close(d), d
        assert tu.nyse_close(d) == time(13, 0), d
    regular = [
        date(2026, 7, 2),  # July 4, 2026 is a Saturday: the 3rd is the holiday, the 2nd a full day
        date(2026, 7, 3),  # the observed holiday itself
        date(2022, 7, 1),  # July 4, 2022 was a Monday: no early close on the Friday before
        date(2027, 7, 2),  # July 4, 2027 is a Sunday: the holiday is Monday the 5th
        date(2021, 12, 24),  # a Friday: the observed Christmas holiday, closed all day
        date(2027, 12, 24),  # likewise
        date(2023, 12, 22),  # Christmas Eve 2023 was a Sunday: the Friday before is a full day
        date(2026, 11, 26),  # Thanksgiving itself
        date(2026, 12, 23),
        date(2026, 12, 31),
        date(2026, 12, 9),
    ]
    for d in regular:
        assert not tu.nyse_early_close(d), d
        assert tu.nyse_close(d) == time(16, 0), d
    # The same closes as instants, daylight saving honoured.
    assert tu.nyse_close_at(date(2026, 12, 24)) == datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
    assert tu.nyse_close_at(date(2025, 7, 3)) == datetime(2025, 7, 3, 17, 0, tzinfo=UTC)
    assert tu.nyse_close_at(date(2026, 12, 9)) == datetime(2026, 12, 9, 21, 0, tzinfo=UTC)
    assert tu.nyse_close_at(date(2026, 7, 1)) == datetime(2026, 7, 1, 20, 0, tzinfo=UTC)


def test_days_between_and_age():
    assert tu.days_between("2026-11-01", "2026-12-11T21:32:05Z") == 40
    assert tu.days_between(None, "2026-12-11") is None
    now = datetime(2026, 12, 11, 21, 33, 5, tzinfo=UTC)
    assert tu.age_seconds("2026-12-11T21:32:05Z", now) == 60
    assert tu.age_seconds(None, now) is None
