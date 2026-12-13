"""Dates as the sources write them, followed from the parser to the bot's verdict.

``tests/test_timeutil.py`` pins the helpers themselves; these tests pin what a misread date would
cost downstream. Helpers come from the source and bot test modules so the fakes stay in one place.
"""

from __future__ import annotations

import pytest

from insiderdesk.config import Settings
from insiderdesk.models import SRC_SENATE
from insiderdesk.sources import edgar
from insiderdesk.store import Store
from insiderdesk.timeutil import from_us_date
from test_congress_bot import SENATE_ID, by_senator, desk, report, row
from test_senate import edited
from test_senate import report as senate_page

SENATE_PAGE = "ptr_corporate_bonds_child_owner.html"


@pytest.mark.parametrize("cut", ["09/16/202", "09/16/26", "09/16/20260"])
def test_a_senate_row_whose_year_is_not_four_digits_is_unread_and_says_so(cut: str):
    page = senate_page(SENATE_PAGE, edited(SENATE_PAGE, r"09/16/2026", cut))
    assert page.rows[0].tx_date is None
    assert page.warnings == [f"row {page.rows[0].row}: transaction date not understood: {cut!r}"]


def test_congress_radar_counts_a_row_with_a_cut_year_as_unreadable_not_as_a_non_member(
    settings: Settings, store: Store
):
    """Read as the year 202, the row would be judged against the roster and killed as not a member's
    trade; unread, it is judged on the filing date and counted as an unreadable row."""
    d = desk(settings, store, senate=True)
    d.roster.terms["O000902"] = [("2021-01-20", "2027-01-03")]  # the real roster always has terms
    d.senate.add(report(by_senator(), [row("1", on=from_us_date("12/03/202"))]))
    d.go()
    (only,) = d.rows(SENATE_ID, SRC_SENATE)
    assert (only["tx_date"], only["kill_reason"]) == (None, "ptr_unreadable_row")


@pytest.mark.parametrize(
    "served, stamp",
    [
        ("2026-12-11T16:31:39-05:00", "2026-12-11T21:31:39Z"),
        ("2026-12-11T16:31:39-0500", "2026-12-11T21:31:39Z"),
        ("2026-12-11T21:31:39.5Z", "2026-12-11T21:31:39Z"),
        ("2026-12-11T21:31:39,123456789+00", "2026-12-11T21:31:39Z"),
    ],
)
def test_every_edgar_time_with_a_zone_is_read_on_every_python(served: str, stamp: str):
    """EDGAR's client takes any fraction and offsets with or without a colon as a stamp with a zone;
    the shared parser has to read all of them, or the acceptance time is lost on Python 3.10 only."""
    assert edgar._has_zone(served)
    assert edgar._utc_stamp(served) == stamp
