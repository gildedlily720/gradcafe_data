"""Senate eFD source: parsers against captured pages, the gate classifier, the handshake client.

Everything here runs offline. The fixtures are raw captures made on 2026-12-13 and the golden
files were derived without the parser under test (``tests/fixtures/senate/MANIFEST.md`` says how).
``FakeSite`` replays the site's gate the way the real one was seen to answer; where a test needs
an answer nobody has seen (a refusal, a changed agreement text), the test says that it is made up.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from helpers import FIXTURES, no_sleep, run
from insiderdesk.bots.base import Context
from insiderdesk.bots.congress import CongressRadar
from insiderdesk.config import Settings
from insiderdesk.engine import Engine
from insiderdesk.http import Http, HTTPError
from insiderdesk.models import SRC_SENATE
from insiderdesk.sources import senate
from insiderdesk.sources.ptr import ReportRef
from insiderdesk.sources.senate import (
    AgreementChanged,
    AgreementRequired,
    SenateEFD,
    SenateError,
    SenateNotFound,
    SenateRefused,
    classify,
    parse_agreement,
    parse_paper_page,
    parse_ptr_page,
    parse_search,
)
from insiderdesk.store import Store
from insiderdesk.timeutil import iso
from insiderdesk.web import create_app

SENATE = FIXTURES / "senate"
DOCS = FIXTURES.parent.parent / "docs"
ACCEPTED_SHA256 = "a28497d13861e886c61c800339d2956bc3cdcab9e3610e973f0c74952ba5a9d8"
NOW = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)
SINCE = date(2026, 11, 13)
REQUEST_ID = "0.1a2b3c4d.1797138000.5e6f7a8b"  # the shape of the site's X-Request-ID; the value is made up

REPORT_FIXTURES = sorted(p.name for p in SENATE.glob("ptr_*.html")) + sorted(
    p.name for p in SENATE.glob("paper_*.html")
)
SEARCH_FIXTURES = sorted(p.name for p in SENATE.glob("search_*.json"))
HOME_FIXTURES = ["home_agreement.html", "home_agreement_gate_notice.html"]


def raw(name: str) -> bytes:
    return (SENATE / name).read_bytes()


def golden(name: str) -> dict:
    return json.loads((SENATE / "expected" / f"{Path(name).stem}.json").read_text(encoding="utf-8"))


def ref_for(name: str) -> ReportRef:
    """The ReportRef a report fixture is parsed with: built from the search row that listed it."""
    refs, _, warnings = parse_search(
        {"result": "ok", "recordsTotal": 1, "data": [golden(name)["search_row"]]}
    )
    assert warnings == [] and len(refs) == 1
    return refs[0]


def report(name: str, html: str | bytes | None = None):
    parser = parse_paper_page if name.startswith("paper_") else parse_ptr_page
    return parser(raw(name) if html is None else html, ref_for(name))


def edited(name: str, pattern: str, replacement: str) -> str:
    """A captured page with exactly one spot changed (for cases no capture holds)."""
    text, count = re.subn(pattern, replacement, raw(name).decode("utf-8"), count=1, flags=re.S)
    assert count == 1, pattern
    return text


# --- parsers against the golden files ---------------------------------------------------------------
def test_every_fixture_has_a_golden_file_and_the_other_way_round():
    parsed = set(REPORT_FIXTURES) | set(SEARCH_FIXTURES) | set(HOME_FIXTURES)
    assert len(REPORT_FIXTURES) == 16 and len(SEARCH_FIXTURES) == 5
    assert {golden(name)["fixture"] for name in parsed} == parsed
    assert {p.stem for p in (SENATE / "expected").glob("*.json")} == {Path(name).stem for name in parsed}


@pytest.mark.parametrize("name", REPORT_FIXTURES)
def test_report_fixture_parses_to_exactly_its_golden(name: str):
    want = golden(name)
    ref = ref_for(name)
    assert dataclasses.asdict(ref) == want["ref"]
    for page in (raw(name), raw(name).decode("utf-8")):  # bytes and str input give the same result
        got = dataclasses.asdict(report(name, page))
        assert got.pop("ref") == want["ref"]
        assert got == want["report"]


@pytest.mark.parametrize("name", SEARCH_FIXTURES)
def test_search_fixture_parses_to_exactly_its_golden(name: str):
    want = golden(name)
    refs, total, warnings = parse_search(json.loads(raw(name)))
    assert total == want["records_total"] and warnings == want["warnings"]
    assert [dataclasses.asdict(ref) for ref in refs] == want["refs"]


def test_facts_read_off_the_raw_pages_by_hand():
    """Independent of the golden files: values typed while reading the captured HTML."""
    exchange = report("ptr_exchange_row.html")
    (row,) = exchange.rows
    assert (row.tx_type, row.ticker, row.owner, row.tx_date) == ("exchange", "AMCR", "spouse", "2025-04-30")
    assert row.details["tickers"] == [None, "AMCR"]
    assert row.details["assets"] == [
        "BERY - Berry Global Group, Inc. (Exchanged)",
        "Amcor plc Ordinary Shares (Received)",
    ]
    # Filed 08/08/2026 @ 8:05 PM in Washington is already 9 August in UTC, which is what the link text shows.
    assert exchange.filed_at == "2026-08-09T00:05:00Z" and exchange.ref.filing_date == "2026-08-08"
    assert exchange.ref.extra["link_date"] == "2026-08-09"

    no_minutes = report("ptr_filed_stamp_without_minutes.html")  # "Filed 07/24/2026 @ 3 PM"
    assert (no_minutes.filed_at, no_minutes.filed_precision) == ("2026-07-24T19:00:00Z", "minute")
    assert no_minutes.filer_name == "Bernie Moreno" and no_minutes.extra["courtesy_title"] == "Mr."

    late = report("ptr_filed_late_evening_utc_next_day.html")  # "Filed 12/02/2026 @ 11:32 PM", winter time
    assert late.filed_at == "2026-12-03T04:32:00Z" and late.ref.filing_date == "2026-12-02"
    assert late.extra["report_date"] == "2026-12-02" and late.ref.extra["link_date"] == "2026-12-03"

    bond = report("ptr_corporate_bonds_child_owner.html").rows[0]
    assert (bond.owner, bond.asset_type, bond.asset_type_raw, bond.ticker) == (
        "child",
        "other",
        "Corporate Bond",
        None,
    )
    assert bond.details == {"rate_coupon": "5.6%", "matures": "2033-09-15"}
    assert (bond.amount_min, bond.amount_max, bond.comment) == (1001.0, 15000.0, None)

    (top,) = report("ptr_non_public_stock_over_50m.html").rows
    assert (top.amount_min, top.amount_max, top.amount_raw) == (50000001.0, None, "Over $50,000,000")
    assert top.details == {
        "company": "Greenbrier Hotel Corporation and Affiliates (White Sulphur Springs, WV)",
        "description": "Hospitality",
    }

    in_name = report("ptr_ticker_inside_asset_name.html").rows[0]
    assert in_name.ticker is None and in_name.asset_name == "AAPL - Apple Inc. - Common Stock"
    assert in_name.details == {"ticker_in_name": "AAPL"}

    second = report("ptr_amendment_2.html")
    assert second.ref.amendment == 2 and second.extra["amendment"] == 2
    assert second.ref.original_report_date == "2024-11-15" and second.ref.filing_date == "2026-08-05"
    assert len(report("ptr_longest_33_rows.html").rows) == 33

    scanned = report("paper_scanned_4_pages.html")
    assert scanned.paper and scanned.rows == [] and scanned.extra["pages"] == 4
    assert (
        scanned.extra["images"][0] == "https://efd-media-public.senate.gov/media/2026/2/000/000/000000513.gif"
    )
    assert (scanned.filed_at, scanned.filed_precision) == ("2026-08-21T00:00:00Z", "date")


def test_the_fixture_set_covers_every_value_seen_on_the_site():
    rows = [row for name in REPORT_FIXTURES for row in report(name).rows]
    assert {row.owner for row in rows} == {"self", "spouse", "joint", "child"}
    assert {row.tx_type for row in rows} == {"purchase", "sale_full", "sale_partial", "exchange"}
    assert (
        {row.asset_type_raw for row in rows}
        == {
            "Stock",
            "Municipal Security",
            "Corporate Bond",
            "Non-Public Stock",
            "Other",
        }
        == set(senate.ASSET_TYPES_SEEN)
    )
    assert {row.amount_raw for row in rows} == {
        "$1,001 - $15,000",
        "$15,001 - $50,000",
        "$50,001 - $100,000",
        "$100,001 - $250,000",
        "$250,001 - $500,000",
        "$500,001 - $1,000,000",
        "$1,000,001 - $5,000,000",
        "Over $50,000,000",
    }
    assert {report(name).extra["courtesy_title"] for name in REPORT_FIXTURES if name.startswith("ptr_")} == {
        "The Honorable",
        "Mr.",
        "Mrs.",
        "Ms.",
    }
    assert all(row.amount_min is not None and row.tx_date for row in rows)


def test_search_rows_keep_the_site_s_name_quirks_traceable():
    refs, total, _ = parse_search(json.loads(raw("search_12mo_page1.json")))
    assert (len(refs), total) == (100, 156)
    assert all(
        ref.source == SRC_SENATE and ref.url.startswith("https://efdsearch.senate.gov/search/view/")
        for ref in refs
    )
    by_last = {ref.extra["raw_last"]: ref for ref in refs}
    moran = by_last["Moran,  "]  # trailing comma and spaces in the site's own data
    assert (moran.last_name, moran.filer_name) == ("Moran", "Jerry Moran")
    paper = next(ref for ref in refs if ref.paper)
    assert (
        "/search/view/paper/" in paper.url
        and paper.extra["raw_first"] == "RICHARD "
        and paper.first_name == "RICHARD"
    )
    amended = [ref for ref in refs if ref.amendment]
    assert amended and all(ref.original_report_date == ref.extra["link_date"] for ref in amended)
    assert all(ref.original_report_date is None for ref in refs if not ref.amendment)


def test_parse_search_skips_rows_it_cannot_tie_to_a_report_and_never_guesses():
    good = golden("ptr_one_row_stock_sale.html")["search_row"]
    uuid = "e67c6e56-c81e-4e74-b960-849a460165e2"
    rows = [
        good,
        good[:4],  # four columns
        [*good[:3], "no link here", good[4]],
        [*good[:3], f'<a href="/search/view/annual/{uuid}/">Annual Report for CY 2025</a>', good[4]],
        [
            *good[:3],
            f'<a href="https://example.org/search/view/ptr/{uuid}/">Periodic Transaction Report for 09/14/2026</a>',
            good[4],
        ],
        [*good[:3], f'<a href="/search/view/ptr/{uuid}/">Annual Report for CY 2025</a>', good[4]],
        [
            *good[:3],
            '<a href="/search/view/ptr/not-a-uuid/">Periodic Transaction Report for 09/14/2026</a>',
            good[4],
        ],
        [*good[:4], "yesterday"],  # the link is fine, the date column is not
    ]
    refs, total, warnings = parse_search({"result": "ok", "recordsTotal": 8, "data": rows})
    assert total == 8 and [ref.report_id for ref in refs] == [uuid, uuid]
    assert refs[0].filing_date == "2026-09-14" and refs[1].filing_date is None
    assert len(warnings) == 7 and sum("skipped" in w for w in warnings) == 6
    assert "date column" in warnings[-1]


@pytest.mark.parametrize(
    "payload",
    [
        {"result": "error", "data": [], "recordsTotal": 0},
        {"result": "ok", "data": None, "recordsTotal": 0},
        {"result": "ok", "data": []},
        {"result": "ok", "data": [], "recordsTotal": "12"},
        ["not", "an", "object"],
    ],
)
def test_parse_search_refuses_an_answer_without_the_verified_shape(payload):
    with pytest.raises(SenateError):
        parse_search(payload)


# --- pages that are not what was asked for ----------------------------------------------------------
@pytest.mark.parametrize(
    "name",
    [
        "home_agreement.html",
        "home_agreement_gate_notice.html",
        "not_found_404.html",
        "search_form_page.html",
        "paper_scanned_4_pages.html",
    ],
)
def test_parse_ptr_page_refuses_any_other_page(name: str):
    with pytest.raises(SenateError, match="not an electronic PTR page"):
        parse_ptr_page(raw(name), ref_for("ptr_one_row_stock_sale.html"))


@pytest.mark.parametrize(
    "name", ["home_agreement.html", "not_found_404.html", "search_form_page.html", "ptr_exchange_row.html"]
)
def test_parse_paper_page_refuses_any_other_page(name: str):
    with pytest.raises(SenateError, match="not a scanned filing page"):
        parse_paper_page(raw(name), ref_for("paper_scanned_4_pages.html"))


def test_a_table_that_changed_its_columns_or_went_missing_is_not_read_as_an_empty_report():
    name = "ptr_corporate_bonds_child_owner.html"
    with pytest.raises(SenateError, match="verified columns"):
        report(name, edited(name, r'<th scope="col">Ticker</th>', '<th scope="col">Symbol</th>'))
    with pytest.raises(SenateError, match="verified columns"):
        report(name, edited(name, r"<table.*?</table>", ""))


@pytest.mark.parametrize(
    ("pattern", "replacement"), [(r"<tbody>.*?</tbody>", "<tbody></tbody>"), (r"<table.*?</table>", "")]
)
def test_a_report_that_states_zero_transactions_is_legal(pattern: str, replacement: str):
    """Made up from a capture (no real report without rows was seen): an empty table, or none, and "0 total"."""
    name = "ptr_corporate_bonds_child_owner.html"
    page = edited(name, pattern, replacement).replace("(2 transactions total)", "(0 transactions total)")
    empty = report(name, page)
    assert empty.rows == [] and empty.warnings == [] and empty.filer_name == "John Fetterman"
    assert empty.extra["stated_total"] == 0 and empty.filed_at == "2026-10-07T22:13:00Z"


@pytest.mark.parametrize(
    ("pattern", "replacement", "expected_warning", "check"),
    [
        (
            r"<td>Child</td>",
            "<td>Trustee</td>",
            "unknown owner 'Trustee'",
            lambda r: (r.rows[0].owner, r.rows[0].owner_raw) == (None, "Trustee"),
        ),
        (
            r"<td>Purchase</td>",
            "<td>Gift</td>",
            "unknown transaction type 'Gift'",
            lambda r: (r.rows[0].tx_type, r.rows[0].tx_type_raw) == (None, "Gift"),
        ),
        (
            r"<td>\$1,001 - \$15,000</td>",
            "<td>a lot</td>",
            "amount not understood: 'a lot'",
            lambda r: (
                (r.rows[0].amount_min, r.rows[0].amount_max, r.rows[0].amount_raw) == (None, None, "a lot")
            ),
        ),
        (r"09/16/2026", "sometime", "transaction date not understood", lambda r: r.rows[0].tx_date is None),
        (
            r"\(2 transactions total\)",
            "(3 transactions total)",
            "2 rows were read but the page states 3 transactions",
            lambda r: len(r.rows) == 2,
        ),
        (
            r"The Honorable John",
            "Dr. John",
            "without a known courtesy title",
            lambda r: r.filer_name == "Dr. John Fetterman",
        ),
        (
            r" @ 6:13 PM",
            "",
            "has no time of day",
            lambda r: (r.filed_at, r.filed_precision) == ("2026-10-07T00:00:00Z", "date"),
        ),
        (
            r"Filed  10/07/2026 @ 6:13 PM",
            "",
            "no 'Filed' stamp",
            lambda r: (r.filed_at, r.filed_precision) == ("2026-10-07T00:00:00Z", "date"),
        ),
        (
            r"for 10/07/2026",
            "for 10/07/2026 (Amendment 1)",
            "the page says amendment 1, the search row said 0",
            lambda r: r.extra["amendment"] == 1,
        ),
        (
            r"Filed  10/07/2026",
            "Filed  10/08/2026",
            "the page was filed on 2026-10-08, the search row said 2026-10-07",
            lambda r: r.filed_at == "2026-10-08T22:13:00Z",
        ),
    ],
)
def test_oddities_become_warnings_and_the_rest_is_still_returned(
    pattern, replacement, expected_warning, check
):
    name = "ptr_corporate_bonds_child_owner.html"
    odd = report(name, edited(name, pattern, replacement))
    assert len(odd.warnings) == 1 and expected_warning in odd.warnings[0]
    assert check(odd)


def test_a_row_with_the_wrong_number_of_cells_is_skipped_with_a_warning():
    name = "ptr_corporate_bonds_child_owner.html"
    odd = report(name, edited(name, r"<td>--</td>(\s*</tr>)", r"\1"))  # the first row loses its comment cell
    assert [row.row for row in odd.rows] == ["1"]
    assert len(odd.warnings) == 2
    assert (
        "8 cells instead of 9" in odd.warnings[0]
        and "1 rows were read but the page states 2" in odd.warnings[1]
    )


def test_ticker_cells_nobody_has_seen_yet_are_not_guessed():
    """Made up from the exchange capture: two linked symbols, and link text that is not a symbol."""
    name = "ptr_exchange_row.html"
    two_links = edited(
        name,
        r'--(\s*<br/>\s*<a href="https://finance.yahoo.com/quote/AMCR")',
        r'<a href="https://finance.yahoo.com/quote/BERY" target="_blank">BERY</a>\1',
    )
    (row,) = (both := report(name, two_links)).rows
    assert row.ticker is None and row.details["tickers"] == ["BERY", "AMCR"]
    assert len(both.warnings) == 1 and "lists 2 symbols (BERY, AMCR)" in both.warnings[0]

    (row,) = (unread := report(name, edited(name, r">AMCR</a>", ">amcor plc</a>"))).rows
    assert row.ticker is None and row.details["ticker_raw"] == "-- / amcor plc"
    assert len(unread.warnings) == 1 and "ticker text not understood" in unread.warnings[0]


@pytest.mark.parametrize(
    ("label", "kind"), [("Stock Option", "option"), ("Cryptocurrency", "other"), ("Common Stock", "other")]
)
def test_asset_types_outside_the_sample_fall_back_safely_and_say_so(label: str, kind: str):
    """Made up: none of these labels was in the sample. The raw text is kept, the class follows the
    documented rule, and a warning says so: a renamed "Stock" would otherwise turn every stock row into
    "other" without a trace, and CONGRESS RADAR drops "other" rows."""
    name = "ptr_one_row_stock_sale.html"
    odd = report(name, edited(name, r"<td>Stock</td>", f"<td>{label}</td>"))
    (row,) = odd.rows
    assert (row.asset_type, row.asset_type_raw) == (kind, label)
    assert odd.warnings == [
        f"row 1: asset type {label!r} was not seen on 2026-12-13; it was read as {kind!r}"
    ]
    assert row.details == ({"ticker_in_name": "EA"} if kind == "option" else {})


TICKER_CELL = r"<td>\s*--\s*</td>(\s*<td>\s*EA - Electronic)"  # in ptr_one_row_stock_sale.html
ASSET_CELL = r"(<td>)\s*EA - Electronic Arts Inc\s*(</td>)"
YAHOO = "https://finance.yahoo.com/quote/MSFT"


@pytest.mark.parametrize(
    ("cell", "replacement", "expected_warning", "check"),
    [
        (
            TICKER_CELL,
            rf'<td><div><a href="{YAHOO}">MSFT</a></div></td>\1',
            "the ticker cell holds markup not seen on 2026-12-13 (a <div> block), so no ticker was taken from it; "
            "its text: 'MSFT'",
            lambda row: row.ticker is None and row.details["ticker_raw"] == "MSFT",
        ),
        (
            TICKER_CELL,
            rf'<td><a href="{YAHOO}"></a></td>\1',
            f"the ticker cell holds markup not seen on 2026-12-13 (a link without text to '{YAHOO}'), so no "
            "ticker was taken from it",
            lambda row: row.ticker is None and "ticker_raw" not in row.details,
        ),
        (
            TICKER_CELL,
            rf'<td>--<br/><a href="{YAHOO}"> </a></td>\1',
            "(a link without text to",
            lambda row: row.ticker is None,
        ),
        (
            TICKER_CELL,
            rf'<td><a href="{YAHOO}">MSFT</a><div class="text-muted">NASDAQ</div></td>\1',
            "(a <div> block)",
            lambda row: row.ticker is None and row.details["ticker_raw"] == "MSFT / NASDAQ",
        ),
        (
            ASSET_CELL,
            r"\1<div>EA - Electronic Arts Inc</div>\2",
            "the asset cell holds a block that is not a detail block (div.text-muted), which was not seen on "
            "2026-12-13; the cell's text: 'EA - Electronic Arts Inc'",
            lambda row: row.asset_name == "" and row.details == {"asset_raw": "EA - Electronic Arts Inc"},
        ),
        (
            ASSET_CELL,
            r'\1EA - Electronic Arts Inc<div class="note"><em>Rate/Coupon:</em> 5%</div>\2',
            "not a detail block (div.text-muted)",
            lambda row: (
                row.asset_name == "EA - Electronic Arts Inc"
                and row.details["asset_raw"] == "EA - Electronic Arts Inc / Rate/Coupon: 5%"
                and "rate_coupon" not in row.details
            ),
        ),
        (ASSET_CELL, r"\1\2", "the asset cell has no asset name", lambda row: row.asset_name == ""),
    ],
)
def test_ticker_and_asset_cells_in_markup_nobody_has_seen_are_never_dropped_silently(
    cell, replacement, expected_warning, check
):
    """Made up from the one-row capture. On all 36 captured pages the ticker cell holds only "--" and links
    with text, and the asset cell only its text and div.text-muted blocks. Text in any other markup is kept
    in ``details`` with a warning; a ticker cell that may hide a symbol yields no ticker."""
    name = "ptr_one_row_stock_sale.html"
    odd = report(name, edited(name, cell, replacement))
    (row,) = odd.rows
    assert any(expected_warning in warning for warning in odd.warnings), odd.warnings
    assert check(row), row


@pytest.mark.parametrize(
    ("asset_name", "asset_type", "hint"),
    [
        ("WBD", "Stock", "WBD"),
        ("BRK.B", "Stock", "BRK.B"),
        ("WBD", "Other", None),
        ("Nestle ADR", "Stock", None),
        ("Tesla", "Stock", None),
        ("WBD Inc", "Stock", None),
    ],
)
def test_a_stock_named_by_its_symbol_alone_offers_the_symbol_as_a_hint(asset_name, asset_type, hint):
    """Captured report 8f97b859-75e2-4739-8392-d375744aea97 (not in the repository) has a Stock row whose
    ticker cell is "--" and whose asset name is "WBD" and nothing else. Made up from the one-row capture
    with that name. ``ticker`` stays None: the hint is not a ticker."""
    name = "ptr_one_row_stock_sale.html"
    page = edited(name, r"EA - Electronic Arts Inc(\s*</td>\s*<td>)Stock", rf"{asset_name}\1{asset_type}")
    odd = report(name, page)
    (row,) = odd.rows
    assert (row.ticker, row.asset_name, row.asset_type_raw) == (None, asset_name, asset_type)
    assert row.details.get("ticker_in_name") == hint
    assert odd.warnings == []


def test_a_page_cut_off_anywhere_is_never_read_as_a_shorter_report():
    """Made up: a page cut inside the last cell still has nine cells and the stated row count, so the
    shortened text would pass for the whole value. Any page without its closing </html> is refused."""
    name = "ptr_one_row_stock_sale.html"
    comment = "Sold in connection with the settlement of an estate account"
    page = edited(name, r"<td>--</td>(\s*</tr>)", rf"<td>{comment}</td>\1")
    assert report(name, page).rows[0].comment == comment
    with pytest.raises(
        SenateError, match="PTR page ends before its closing </html> tag: it arrived incomplete"
    ):
        report(name, page[: page.index("Sold in conn") + len("Sold in conn")])
    for twentieth in range(1, 20):
        with pytest.raises(SenateError):
            report(name, page[: len(page) * twentieth // 20])

    paper = raw("paper_scanned_4_pages.html").decode("utf-8")
    with pytest.raises(SenateError, match="scanned filing page ends before"):
        report("paper_scanned_4_pages.html", paper[: paper.index("Page 3 of 4")])

    # The agreement page: cut inside the checkbox label, the text would read as a changed agreement and
    # switch the feed off. It is a broken answer instead.
    home = raw("home_agreement.html").decode("utf-8")
    with pytest.raises(SenateError, match="agreement page ends before") as caught:
        parse_agreement(home[: home.index("prohibitions on obtaining and use of financial disclosure")])
    assert not isinstance(caught.value, AgreementChanged)


@pytest.mark.parametrize(
    ("written", "named"),
    [
        ("&#1a;", "&#1a;"),
        ("&#9e5;", "&#9e5;"),
        ("&#0F ", "&#0F"),
        ("&#x;&#x;", "&#x;"),
        ("&#;", "&#;"),
        ("&#a;", "&#a;"),
    ],
)
def test_a_reference_html_parser_can_take_for_the_rest_of_the_page_makes_the_page_unreadable(written, named):
    """Made up: the 33-row report with an odd reference in its first row. html.parser of Python 3.13
    reads '&#', digits and a letter a to f as a reference cut off by the end of the page and hands the
    whole rest of the page on as that reference: the report would read 0 rows. Releases without that
    rule (3.10) do the same with a '&#' they cannot read and no ';' after it, and with every such '&#'
    after the first. So a page with any '&#' html.parser cannot read as a reference is not read at all,
    and the error names it, the way a page cut off is refused instead of read as a shorter report."""
    name = "ptr_longest_33_rows.html"
    assert len(report(name).rows) == 33
    page = edited(name, r"(<td>\s*)(MH Built to Last LLC)", rf"\1Fund {written} \2")
    line = page[: page.index(written)].count("\n") + 1
    with pytest.raises(SenateError, match=rf"line {line} has {re.escape(repr(named))}"):
        report(name, page)
    home = edited("home_agreement.html", r"It shall be unlawful", f"It shall {written} be unlawful")
    with pytest.raises(SenateError, match="nothing was parsed") as caught:
        parse_agreement(home)
    assert not isinstance(caught.value, AgreementChanged)


def test_references_html_parser_reads_as_a_browser_does_still_parse():
    """'&#35;' and '&#x27;' are in the captured report pages; a reference without its ';' or with a letter
    after its hex digits is still one reference to html.parser and to a browser."""
    name = "ptr_longest_33_rows.html"
    for written in ("&#35;", "&#x27;", "&#X41;", "&#65 x", "&#x41g", "&#38;#1a;"):
        page = edited(name, r"(<td>\s*)(MH Built to Last LLC)", rf"\1Fund {written} \2")
        assert len(report(name, page).rows) == 33, written


# --- the agreement page -----------------------------------------------------------------------------
@pytest.mark.parametrize("name", HOME_FIXTURES)
def test_parse_agreement_reads_both_committed_home_pages(name: str):
    want = golden(name)["agreement"]
    for page in (raw(name), raw(name).decode("utf-8")):
        agreement = parse_agreement(page)
        assert agreement.sha256 == ACCEPTED_SHA256 == want["canonical_text_sha256"]
        assert agreement.heading == want["heading"] and agreement.lead == want["lead"]
        assert agreement.citation == want["citation"] and agreement.items == want["items"]
        assert agreement.checkbox_label == want["checkbox_label"]
    text = agreement.text()
    assert text.startswith(
        "Get Access\n\nYou must agree to the following to be able to search reports.\n\nTitle 1 of"
    )
    assert (
        "\n1. It shall be unlawful for any person to obtain or use a report:\n   1. for any unlawful purpose;\n"
        in text
    )
    assert "\n   2. for any commercial purpose, other than by news and communications media" in text
    assert "\n   4. for use, directly or indirectly, in the solicitation of money" in text
    assert "\n2. The Attorney General may bring a civil action against any person" in text
    assert text.endswith(
        "\n\n[checkbox] I understand the prohibitions on obtaining and use of financial disclosure reports."
    )
    assert agreement.csrf_token == "x" * 64 and agreement.csrf_token not in repr(agreement)


def test_the_documents_print_the_agreement_exactly_as_the_page_shows_it():
    agreement = parse_agreement(raw("home_agreement.html"))
    for document in ("SENATE_AGREEMENT.md", "sources/senate.md"):
        text = (DOCS / document).read_text(encoding="utf-8")
        assert agreement.text() in text, document
        assert ACCEPTED_SHA256 in text, document
    assert (
        Settings().senate_agreement_sha256 == ACCEPTED_SHA256 and Settings().senate_accept_agreement is False
    )


def test_the_recipe_in_the_agreement_document_reproduces_the_fingerprint():
    """docs/SENATE_AGREEMENT.md tells the reader how to check the fingerprint by hand; do exactly that."""
    document = (DOCS / "SENATE_AGREEMENT.md").read_text(encoding="utf-8")
    block = re.search(r"```text\nGet Access\n\n(You must agree.*?)\n```", document, flags=re.S).group(1)
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    parts = [re.sub(r"^(\d+\. |\[checkbox\] )", "", line) for line in lines]
    canonical = "\n".join(parts)
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == ACCEPTED_SHA256
    assert (len(parts), len(canonical), len(canonical.encode("utf-8"))) == (9, 1000, 1001)
    assert 'parts = [re.sub(r"^(\\d+\\. |\\[checkbox\\] )", "", line) for line in lines]' in document


def test_the_fingerprint_ignores_whitespace_and_nothing_else():
    page = raw("home_agreement.html").decode("utf-8")
    assert parse_agreement(page.replace("\n", " \r\n\t ")).sha256 == ACCEPTED_SHA256
    assert parse_agreement(page.replace("$10,000", "$50,000")).sha256 != ACCEPTED_SHA256
    assert (
        parse_agreement(page.replace("for any unlawful purpose;", "for any unlawful purpose,")).sha256
        != ACCEPTED_SHA256
    )


@pytest.mark.parametrize(
    ("written", "char"),
    [
        ("\u1680", "\u1680"),  # Ogham space mark: a stroke in most fonts
        ("\x0b", "\x0b"),
        ("\x0c", "\x0c"),  # form feed: white space in markup, a box of its own in text
        ("\x1c", "\x1c"),
        ("\x1f", "\x1f"),
        ("\x85", "\x85"),
        ("&#x1680;", "\u1680"),
        ("&#X1680;", "\u1680"),
        ("&#5760;", "\u1680"),
        ("&#11;", "\x0b"),
        ("&#12;", "\x0c"),
        ("&#x1f;", "\x1f"),
    ],
)
def test_a_space_to_python_that_a_browser_draws_as_a_mark_is_a_change_of_layout(written, char, monkeypatch):
    """Made up: the space in "shall be" written as a character Python counts as white space. The
    fingerprint folds it into one space, so without the check the page would pass as the accepted
    agreement, while a browser draws a visible mark there: U+1680 as a stroke, the control characters
    as boxes."""
    page = edited("home_agreement.html", r"It shall be unlawful", f"It shall{written}be unlawful")
    with pytest.raises(AgreementChanged, match="layout") as caught:
        parse_agreement(page)
    assert f"has U+{ord(char):04X} in the agreement card" in str(caught.value)
    assert caught.value.page_text and "x" * 64 not in str(caught.value)
    assert senate._squash(f"shall{char}be") == "shall be"
    monkeypatch.setattr(senate, "_odd_space", lambda char: False)
    assert parse_agreement(page).sha256 == ACCEPTED_SHA256  # what the fingerprint alone cannot tell apart


@pytest.mark.parametrize(
    "written",
    [
        " ",
        "\t",
        "\n",
        "\r",
        "\r\n",
        "\xa0",
        "&nbsp;",
        "&#160;",
        "&#xA0;",
        "&#32;",
        "&#9;",
        "&#10;",
        "&#13;",
        "&Tab;",
        "&NewLine;",
        "\u2000",
        "\u2003",
        "\u200a",
        "\u2028",
        "\u2029",
        "\u202f",
        "\u205f",
        "\u3000",
        "&emsp;",
        "&ThinSpace;",
        "&#x2009;",
        "&#8232;",
        "&#x3000;",
    ],
)
def test_spaces_a_browser_shows_as_spaces_keep_the_accepted_fingerprint(written):
    """Space, tab, line feed and carriage return a browser folds as the fingerprint does; the no-break
    space, U+2000 to U+200A, U+2028, U+2029, U+202F, U+205F and U+3000 it draws as blank space, wider or
    narrower, where the fingerprint reads one space. Written as such or as a reference, they change
    nothing."""
    page = edited("home_agreement.html", r"It shall be unlawful", f"It shall{written}be unlawful")
    assert parse_agreement(page).sha256 == ACCEPTED_SHA256


def test_the_characters_refused_as_marks_are_exactly_the_spaces_a_browser_does_not_draw_blank():
    """Python takes 29 characters for white space (str.split and the fingerprint fold them all). Headless
    Chromium draws U+000B, U+000C, U+001C to U+001F and U+0085 as boxes and U+1680 as a glyph: those are
    refused in the card. It folds or draws as blank space all the others."""
    spaces = {chr(code) for code in range(0x110000) if chr(code).isspace()}
    refused = {char for char in spaces if senate._odd_space(char)}
    assert len(spaces) == 29
    assert refused == {"\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\u1680"}
    blank = {" ", "\t", "\n", "\r", "\xa0", *map(chr, range(0x2000, 0x200B)), "\u2028", "\u2029", "\u202f"}
    assert spaces - refused == blank | {"\u205f", "\u3000"}
    assert senate._odd_space("x") is False and senate._odd_space("\u200b") is False  # no space to Python


def test_the_refusal_of_a_mark_names_the_line_the_character_is_on():
    """Made up: U+1680 on the fourth line of the text of item 2, a text that starts after its <li> on line
    237 of the page."""
    page = edited("home_agreement.html", r"Such remedy shall be", "Such remedy shall\u1680be")
    with pytest.raises(AgreementChanged, match=r"line 240 has U\+1680 in the agreement card"):
        parse_agreement(page)


@pytest.mark.parametrize("written", ["&#x110000;", "&#xD800;", "&#0;", "&#" + "1" * 30 + ";"])
def test_a_numeric_reference_that_names_no_character_changes_the_fingerprint(written):
    """Made up: a reference to no character in the card. BeautifulSoup and a browser read U+FFFD, so the
    fingerprint is another one, and nothing but a parsed agreement comes out."""
    page = edited("home_agreement.html", r"It shall be unlawful", f"It shall{written}be unlawful")
    assert parse_agreement(page).sha256 != ACCEPTED_SHA256


@pytest.mark.parametrize("written", ["&#133;", "&#x85;", "&#X85;"])
def test_a_reference_to_u_0085_reads_through_windows_1252_and_changes_the_fingerprint(written):
    """Made up: the space in "shall be" written as &#133;. U+0085 is white space to Python, but
    BeautifulSoup and a browser read the numbers 128 to 159 through windows-1252: an ellipsis, which is
    no space. The page parses, with another fingerprint."""
    page = edited("home_agreement.html", r"It shall be unlawful", f"It shall{written}be unlawful")
    agreement = parse_agreement(page)
    assert agreement.sha256 != ACCEPTED_SHA256
    assert agreement.items[0]["text"].startswith("It shall\u2026be unlawful")


@pytest.mark.parametrize("char", ["\x0c", "\u1680"])
def test_a_mark_outside_the_card_keeps_the_accepted_fingerprint(char):
    """Made up: form feed or U+1680 right before the card and right after its end tag. The fingerprint
    covers the card only, and what the page shows around it is not checked (docs/SENATE_AGREEMENT.md)."""
    for pattern, replacement in (
        (r'(<div class="card-body">)', rf"{char}\1"),
        (r"(</form>\s*</div>)", rf"\1{char}"),
    ):
        assert parse_agreement(edited("home_agreement.html", pattern, replacement)).sha256 == ACCEPTED_SHA256


def test_a_reference_reads_as_beautifulsoup_and_a_browser_read_it():
    """0, a surrogate and a number above U+10FFFF name no character: U+FFFD. 128 to 159 go through
    windows-1252, except the five numbers windows-1252 leaves undefined."""
    for name in ("0", "x0", "55296", "xD800", "xdfff", "X110000", "1114112", "1" * 30):
        assert senate._charref_char(name) == "\ufffd", name
    assert [senate._charref_char(name) for name in ("133", "x85", "x81", "160", "x1680")] == [
        "\u2026",
        "\u2026",
        "\x81",
        "\xa0",
        "\u1680",
    ]


@pytest.mark.parametrize("written", ["\x00", "\ud800", "\udfff", "&#0;", "&#xD800;"])
def test_nul_and_lone_surrogates_are_fingerprinted_as_u_fffd(written):
    """Made up: a NUL or a lone surrogate in the card, or a reference to one. BeautifulSoup 4.12 hands
    them on as they are, where 4.15 and a browser read U+FFFD: the fingerprint reads U+FFFD, so it is the
    same on every version, and a lone surrogate cannot stop it with an encoding error."""
    page = edited("home_agreement.html", r"It shall be unlawful", f"It shall{written}be unlawful")
    replaced = edited("home_agreement.html", r"It shall be unlawful", "It shall\ufffdbe unlawful")
    assert parse_agreement(page).sha256 == parse_agreement(replaced).sha256 != ACCEPTED_SHA256
    shown = parse_agreement(page).text()  # what senate-agreement prints: the text fingerprinted
    assert "\ufffd" in shown and not senate._NO_CHARACTER.search(shown)
    shown.encode("utf-8")
    if not written.startswith("&"):
        items = [{"text": "item", "subitems": [f"sub{written}"]}]
        want = senate.agreement_fingerprint("lead", "", [{"text": "item", "subitems": ["sub\ufffd"]}], "box")
        assert senate.agreement_fingerprint("lead", "", items, "box") == want


def test_a_card_nested_deeper_than_the_recursion_limit_is_a_change_of_layout():
    """Made up: 3000 nested <span> in the citation. Walking the card's elements recursively ran out of
    stack (a RecursionError, which named no change); the walk keeps its own stack now."""
    nested = "<span>" * 3000 + "x" + "</span>" * 3000
    page = edited("home_agreement.html", r"<p>(\s*)Title 1", "<p>" + nested + r"\1Title 1")
    with pytest.raises(AgreementChanged, match="markup differs at <span>"):
        parse_agreement(page)


@pytest.mark.any_html_parser
def test_a_page_beautifulsoup_cannot_parse_raises_a_senate_error(monkeypatch):
    """Made up: a decimal reference of 5000 digits, which BeautifulSoup reads with int(), which raises
    ValueError; and a marked section of an unknown kind, on which html.parser of releases without the 2025
    fixes gives up with an AssertionError that BeautifulSoup passes on as ParserRejectedMarkup (simulated
    on a parser with the fixes). Either comes out as a SenateError, as every other page the source cannot
    read does, also on a Python whose html.parser lacks the fixes."""
    page = edited("home_agreement.html", r"It shall be unlawful", "It shall&#" + "9" * 5000 + ";be unlawful")
    with pytest.raises(SenateError, match="could not be parsed"):
        parse_agreement(page)
    _parser_before_2025(monkeypatch, "marked sections")
    for name in ("home_agreement.html", "ptr_exchange_row.html", "paper_scanned_4_pages.html"):
        page = edited(name, r"</head>", "<![x[ ]]></head>")
        read = parse_agreement if name.startswith("home") else lambda page, name=name: report(name, page)
        with pytest.raises(SenateError, match=r"could not be parsed \(ParserRejectedMarkup\)") as caught:
            read(page)
        assert not isinstance(caught.value, AgreementChanged)


@pytest.mark.parametrize(
    "name",
    ["search_form_page.html", "not_found_404.html", "ptr_exchange_row.html", "data_403_csrf_failed.html"],
)
def test_parse_agreement_refuses_a_page_that_is_not_the_agreement_page(name: str):
    with pytest.raises(SenateError, match="not the eFD agreement page") as caught:
        parse_agreement(raw(name))
    assert not isinstance(caught.value, AgreementChanged)


@pytest.mark.parametrize(
    ("pattern", "replacement", "refusal"),
    [
        # text the fingerprint rule would not cover
        (
            r"(<hr>\s*<form )",
            r"<p>By continuing you also agree to something new.</p>\1",
            "no longer has the layout",
        ),
        (r"(<hr>\s*<form )", r"<ul><li>One more condition.</li></ul>\1", "text outside the layout"),
        (r"(<hr>\s*<form )", r"One more condition, as loose text.\1", "text outside the layout"),
        (r"<label>(.*?)</label>", r"\1", "no longer has the layout"),
        (r"<h4>.*?</h4>", "", "no longer has the layout"),
        # a form that would submit something else, or somewhere else
        (
            r'value="1" name="prohibition_agreement"',
            'value="yes" name="prohibition_agreement"',
            "not the form verified",
        ),
        (
            r'(<input type="hidden" name="csrfmiddlewaretoken")',
            r'<input type="hidden" name="newsletter" value="1">\1',
            "not the form verified",
        ),
        (
            r'<form action="" method="POST"',
            '<form action="/somewhere/else/" method="POST"',
            "not the form verified",
        ),
        (r'<form action="" method="POST"', '<form action="" method="GET"', "not the form verified"),
        # words in the heading, which the fingerprint does not cover
        (
            r"</i>Get Access</h4>",
            "</i>Get Access - additional terms of use apply</h4>",
            "its heading reads 'Get Access - additional terms of use apply'",
        ),
        (r"</i>Get Access</h4>", "</i>Get access</h4>", "its heading reads"),
        # the list nested another way: the fingerprint holds items and sub-items as one flat sequence
        (r'<ol class="card__list">', '<ol class="card__list"><li>A new first item.</li>', "its list is not"),
        (r"(</ol>\s*</li>\s*)<li>", r"<li>", "its list is not"),  # item 2 becomes sub-item 5
        (r"(;</li>\s*)(<li>for any commercial)", r"\1</ol><ol>\2", "its list is not"),  # two nested lists
        (r"<ol>(\s*<li>for any unlawful.*?other purpose\.</li>\s*)</ol>", r"<ul>\1</ul>", "its list is not"),
        (
            r"<li>(for determining or establishing )(the credit rating of any individual; or)</li>",
            r"<li>\1<ol><li>\2</li></ol></li>",
            "its list is not",
        ),  # a third level: the same words, so the same flat sequence
        # words the rule does cover, in the verified layout: it parses, with another fingerprint
        (r"to obtain or use a report:", "to obtain, copy or use a report:", None),
    ],
)
def test_text_or_fields_outside_the_verified_layout_never_pass_as_the_accepted_agreement(
    pattern, replacement, refusal
):
    """Made up: what a redesigned agreement card could look like. None of it may be accepted unseen."""
    page = edited("home_agreement.html", pattern, replacement)
    if refusal is None:
        changed = parse_agreement(page)
        assert changed.sha256 != ACCEPTED_SHA256
        assert (
            "\n1. It shall be unlawful for any person to obtain, copy or use a report:\n   1. "
            in changed.text()
        )
    else:
        with pytest.raises(AgreementChanged, match=re.escape(refusal)):
            parse_agreement(page)


def _sub_item_4_moved_up() -> str:
    """The captured card with sub-item 4 taken out of the nested list and made an item of its own."""
    page = raw("home_agreement.html").decode("utf-8")
    sub_item_4 = re.search(r"\s*<li>for use, directly or indirectly.*?</li>", page, flags=re.S).group(0)
    moved, count = re.subn(
        r"(</ol>\s*</li>)", lambda m: m.group(1) + sub_item_4, page.replace(sub_item_4, "", 1)
    )
    assert count == 1
    return moved


def test_the_flat_fingerprint_would_miss_a_re_nested_list_so_the_layout_is_checked():
    """Made up: sub-item 4 moved up to the outer list. Same words in the same order, so the same
    fingerprint, but the reader would now see the penalty as item 3 while it speaks of "paragraph (1)"."""
    want = golden("home_agreement.html")["agreement"]
    first, second = want["items"]
    regrouped = [
        {"text": first["text"], "subitems": first["subitems"][:3]},
        {"text": first["subitems"][3], "subitems": []},
        second,
    ]
    flat = senate.agreement_fingerprint(want["lead"], want["citation"], regrouped, want["checkbox_label"])
    assert flat == ACCEPTED_SHA256  # what the fingerprint alone cannot tell apart
    with pytest.raises(AgreementChanged, match="its list is not two items with four sub-items"):
        parse_agreement(_sub_item_4_moved_up())


EXTRA_TERMS = "You also agree to use the reports for commercial purposes only with written consent."
BEFORE_FORM = r"(<hr>\s*<form )"
ADDED_STYLE = '.card__list > li:last-child::after {content: " ADDED TERM"}'
DATA_STYLE = "data:text/css,.card__list%3Eli:last-child::after%7Bcontent:%22 ADDED TERM%22%7D"


@pytest.mark.parametrize(
    ("pattern", "replacement"),
    [
        # numbering: the browser draws the numbers, and these attributes change them without a word changing
        (r'<ol class="card__list">', '<ol class="card__list" start="3">'),
        (r'<ol class="card__list">', '<ol class="card__list" reversed>'),
        (r'<ol class="card__list">', '<ol class="card__list" type="a">'),
        (r"<li>It shall be unlawful", '<li value="7">It shall be unlawful'),
        (r"(obtain or use a report:\s*)<ol>", r'\1<ol type="I" start="4">'),
        (r'<ol class="card__list">', '<ol class="card__list" dir="rtl">'),
        # text a browser shows that is not text of the page as served
        (BEFORE_FORM, rf'<script>document.write("<p>{EXTRA_TERMS}</p>")</script>\1'),
        (BEFORE_FORM, rf'<style>.card__list::after {{content: "{EXTRA_TERMS}"}}</style>\1'),
        (
            r"</head>",
            rf'<style>.card__list::after {{content: "{EXTRA_TERMS}"; display: block}}</style></head>',
        ),
        (r"</head>", r'<style>.card__list::after {cont\\65nt: "x"}</style></head>'),  # a CSS escape
        (r"</head>", r'<style>.card__list::after {content/**/: "x"}</style></head>'),  # a CSS comment
        (
            r"</head>",
            r'<link rel="stylesheet" href="data:text/css,.card__list::after{content:%22x%22}"></head>',
        ),
        # a style sheet of the page that renumbers or hides without generated text
        (r"</head>", "<style>.card__list { counter-reset: list-item 2 }</style></head>"),
        (r"</head>", '<style>.card__list > li { list-style-type: "Rule 9. " }</style></head>'),
        (r"</head>", "<style>.card__list > li:nth-child(2) { display: none }</style></head>"),
        (BEFORE_FORM, rf'<img src="/static/terms.png" alt="{EXTRA_TERMS}">\1'),
        (BEFORE_FORM, rf'<input type="text" readonly value="{EXTRA_TERMS}">\1'),
        (BEFORE_FORM, rf"<template><p>{EXTRA_TERMS}</p></template>\1"),
        (BEFORE_FORM, r'<iframe src="/search/terms/"></iframe>\1'),
        (BEFORE_FORM, r'<object data="/search/terms.pdf"></object>\1'),
        (BEFORE_FORM, r'<div id="terms"></div><script src="/static/terms.js"></script>\1'),
        (BEFORE_FORM, rf"<noscript>{EXTRA_TERMS}</noscript>\1"),
        # words shown otherwise than the text says: hidden, struck through
        (r"<p>(\s*Title 1)", r"<p hidden>\1"),
        (r"<p>(\s*Title 1)", r'<p style="display:none">\1'),
        (
            r"other than by news and communications media for dissemination to the general public",
            r'<span style="display:none">other than by news and communications media for dissemination to '
            r"the general public</span>",
        ),
        (
            r"other than by news and communications media for dissemination to the general public",
            r"<s>other than by news and communications media for dissemination to the general public</s>",
        ),
        (r'<i class="fa fa-search mr-sm-1"', '<i class="fa fa-ban mr-sm-1"'),
        (r'(<input type="hidden")', r'<input type="hidden" name="csrfmiddlewaretoken" value="y">\1'),
        # an attribute written twice: a browser keeps the first value, html.parser the last
        (r'<input type="hidden"', f'<input type="text" value="{EXTRA_TERMS}" type="hidden"'),
        (r'<input type="checkbox"', f'<input type="text" value="{EXTRA_TERMS}" type="checkbox"'),
        (r'<ol class="card__list">', '<ol class="d-none" class="card__list">'),
        (r"</head>", f'<link rel="stylesheet" rel="icon" href="{DATA_STYLE}"></head>'),
        (r"</head>", f'<link rel="stylesheet" href="{DATA_STYLE}" href="/static/css/main.css"></head>'),
        # markup html.parser ends elsewhere than a browser: Python 3.10 reads <!--> on to the next -->,
        # and a browser ends <![CDATA[ at the first > outside SVG and MathML
        (r"(</ol>\s*<hr>)", rf"\1<!--><p>{EXTRA_TERMS}</p><!---->"),
        (r"</head>", f"<![CDATA[><style>{ADDED_STYLE}</style><!--]]>--></head>"),
        # an attribute of the card itself
        (r'<div class="card-body">', '<div class="card-body" style="text-decoration:line-through">'),
    ],
)
def test_markup_that_can_change_what_the_card_shows_is_a_change_of_layout(pattern, replacement):
    """Made up: the card keeps its words (and so, mostly, its fingerprint) while a browser would show
    something else. Only the elements and attributes of the card of 2026-12-13 are accepted, and no
    style sheet written into the page."""
    page = edited("home_agreement.html", pattern, replacement)
    with pytest.raises(AgreementChanged) as caught:
        parse_agreement(page)
    assert caught.value.page_text and "x" * 64 not in str(caught.value)


TAB_IN_SCHEME = DATA_STYLE.replace("data:", "da&#9;ta:")
NEWLINE_IN_SCHEME = DATA_STYLE.replace("data:", "da\nta:")
FOOTER = r'(<footer id="footer")'


@pytest.mark.parametrize(
    ("pattern", "replacement"),
    [
        # formatting left open before the card, or around it: a browser carries it into the card
        (r"<li>phone (\(202\) 224-0322 )</li>", r"<li><s>phone \1</li>"),
        (r"<li>phone (\(202\) 224-0322 )</li>", r'<li><font color="#ffffff">phone \1</li>'),
        (r'(<div class="card card__info">)', r"<s></s><s>\1"),
        # in the card: an element written self-closed or left open, which a browser leaves open
        (r"<em>(You must agree.*?)</em>", r"<em/>\1"),
        (r"<em>(You must agree.*?)</em>", r"<em>\1"),
        (r'(<i class="fa fa-search mr-sm-1" aria-hidden="true" title="search icon")></i>', r"\1/>"),
        (r"(other purpose\.</li>\s*)</ol>", r"\1"),  # a browser makes item 2 sub-item 5
        # text a browser reads as markup, or markup it reads as text
        (
            r"</body>",
            f'<script src="/x.js"/><textarea></script><style>{ADDED_STYLE}</style><script></textarea></body>',
        ),
        (
            r"</head>",
            f"<script><!--<script>a</script><textarea>--></script><style>{ADDED_STYLE}</style><script>"
            "</textarea><script></script></head>",
        ),
        (r"</body>", f"<svg><title><style>{ADDED_STYLE}</style></title></svg></body>"),
        (r"</head>", f"<noscript><!--</noscript><style>{ADDED_STYLE}</style><!-- --></noscript></head>"),
        (r"</head>", f"<!--><style>{ADDED_STYLE}</style><!----></head>"),  # Python 3.10: on to the next -->
        (r"</head>", f"<!---><style>{ADDED_STYLE}</style><!----></head>"),
        (r"</head>", "<?xml-stylesheet href='x'?></head>"),
        # markup that replaces the card or merges attributes into the elements around it
        (
            r'(<div class="card card__info">)',
            rf'\1<template shadowrootmode="open"><p>{EXTRA_TERMS}</p></template>',
        ),
        (r"</head>", '</head><frameset><frame src="/search/home/terms/"></frameset>'),
        (FOOTER, r'<body style="text-decoration:line-through">\1'),
        (FOOTER, r'<html style="text-decoration:line-through">\1'),
        (
            r'<div class="card card__info">',
            '<div class="card card__info" style="text-decoration:line-through">',
        ),
        (r'<div class="card card__info">', '<div class="card card__info" hidden>'),
        # an address a browser reads as data:, and words or class names it reads otherwise
        (r"</head>", f'<link rel="stylesheet" href="{TAB_IN_SCHEME}"></head>'),
        (r"</head>", f'<link rel="stylesheet" href="{NEWLINE_IN_SCHEME}"></head>'),
        (r"(dissemination to the general public);", r"\1&semi"),  # a browser shows "&semi", not ";"
        (r'<ol class="card__list">', '<ol class="card__list&nbsp;">'),  # a browser has no class card__list
    ],
)
def test_markup_html_parser_reads_otherwise_than_a_browser_is_a_change_of_layout(pattern, replacement):
    """Made up: the card keeps its words and BeautifulSoup reads the same card as on the captured
    page, while a browser reads the page otherwise. In headless Chromium with every request blocked
    most of these pages show the card struck through, in white or in italics, with a word added or
    written otherwise, with item 2 as sub-item 5, or not at all. The processing instruction and the
    no-break space in a class name change nothing visible by themselves; they are refused because
    html.parser and a browser read them differently (as a comment; as another class name)."""
    page = edited("home_agreement.html", pattern, replacement)
    with pytest.raises(AgreementChanged, match="layout") as caught:
        parse_agreement(page)
    assert caught.value.page_text and "x" * 64 not in str(caught.value)


KELVIN = "\u212a"  # the Kelvin sign: str.lower() turns it into "k", a browser keeps it
CARD_BOX = r'(<div class="card card__info">.*?</form>\s*</div>\s*</div>)'  # the card and the box around it
CARD_BOX_START = r'(<div class="card card__info">)'


def _card_box_moved(after_body: bool) -> str:
    """The captured page with the card's box cut out and put back between </head> and a <body hidden>, or
    after the </body> of a <body style="color:#ffffff">."""
    page = raw("home_agreement.html").decode("utf-8")
    box = re.search(CARD_BOX, page, flags=re.S)
    assert box is not None
    rest = page[: box.start()] + page[box.end() :]
    if after_body:
        rest = rest.replace("<body>", '<body style="color:#ffffff">', 1)
        return rest.replace("</body>", "</body>" + box[0], 1)
    return rest.replace("</head>", "</head>" + box[0], 1).replace("<body>", "<body hidden>", 1)


@pytest.mark.parametrize(
    "new_page",
    [
        lambda: edited("home_agreement.html", CARD_BOX, r"<spacer hidden>\1</spacer>"),
        lambda: edited(
            "home_agreement.html", CARD_BOX, r'<menuitem style="text-decoration:line-through">\1</menuitem>'
        ),
        lambda: edited("home_agreement.html", CARD_BOX, r'<command style="color:#ffffff">\1</command>'),
        lambda: edited("home_agreement.html", CARD_BOX, r"<isindex hidden>\1</isindex>"),
        lambda: edited("home_agreement.html", CARD_BOX, r'<nextid style="color:#ffffff">\1</nextid>'),
        lambda: edited("home_agreement.html", CARD_BOX_START, rf"<lin{KELVIN} hidden>\1"),
        lambda: edited("home_agreement.html", CARD_BOX_START, rf'<trac{KELVIN} style="font-style:italic">\1'),
        lambda: edited("home_agreement.html", CARD_BOX_START, rf"<mark hidden></mar{KELVIN}>\1"),
        lambda: edited("home_agreement.html", r"(<body>)", rf"\1<mark hidden></mar{KELVIN}>"),
        lambda: edited("home_agreement.html", r'(<div class="card-body">)', rf"<strike></stri{KELVIN}e>\1"),
        lambda: edited("home_agreement.html", CARD_BOX_START, "<x\u00c0 hidden></x\u00e0>" + r"\1"),
        lambda: edited(
            "home_agreement.html",
            CARD_BOX_START,
            '<x\u0394 style="text-decoration:line-through"></x\u03b4>' + r"\1",
        ),
        lambda: _card_box_moved(after_body=False),
        lambda: _card_box_moved(after_body=True),
    ],
    ids=[
        "spacer",
        "menuitem",
        "command",
        "isindex",
        "nextid",
        "Kelvin sign in <link>",
        "Kelvin sign in <track>",
        "Kelvin sign in </mark>",
        "Kelvin sign in </mark> after <body>",
        "Kelvin sign in </strike> in the card's box",
        "Latin capital in a tag name",
        "Greek capital in a tag name",
        "card before <body hidden>",
        "card after </body>",
    ],
)
def test_an_element_a_browser_shows_around_the_card_is_a_change_of_layout(new_page):
    """Made up: the card keeps its words and its parents in the tree read here, while a browser shows it
    inside another element. BeautifulSoup reads spacer, menuitem, command, isindex and nextid as having
    no end tag. html.parser lowers tag names with str.lower(), which also lowers letters outside A to Z
    and turns the Kelvin sign into k: it reads "lin" with a Kelvin sign as <link>, which has no end tag,
    and an end tag "mar" with a Kelvin sign as </mark>, where a browser lowers A to Z only. A card
    outside <body> a browser puts into the body element, with the attributes of the page's <body> tag.
    In headless Chromium with every request blocked, the card of each page is hidden, struck through,
    in white or in italics."""
    with pytest.raises(AgreementChanged, match="layout") as caught:
        parse_agreement(new_page())
    assert caught.value.page_text and "x" * 64 not in str(caught.value)


def test_elements_that_are_closed_before_the_card_are_not_a_change():
    """The same elements, closed before the card with an end tag a browser reads alike, hold nothing
    and change nothing in headless Chromium."""
    page = raw("home_agreement.html").decode("utf-8")
    for before, at in (
        ("<mark hidden></mark>", '<div class="card card__info">'),
        ("<spacer hidden></spacer>", '<div class="card-body">'),
    ):
        assert parse_agreement(page.replace(at, before + at, 1)).sha256 == ACCEPTED_SHA256


def test_a_tag_with_thousands_of_attributes_is_checked_in_linear_time():
    """Made up: a <meta> with 40000 attribute names, a page of 274 KiB. When the check for an attribute
    written twice counted each name anew in the whole list, this page took 16 s to read."""
    import time

    meta = "<meta " + " ".join(f"a{i}" for i in range(40000)) + ">"
    page = raw("home_agreement.html").decode("utf-8").replace("</head>", meta + "</head>", 1)
    started = time.perf_counter()
    assert parse_agreement(page).sha256 == ACCEPTED_SHA256
    assert time.perf_counter() - started < 4


@pytest.mark.any_html_parser
def test_markup_an_older_html_parser_reads_otherwise_is_a_change_of_layout_too(monkeypatch):
    """Made up, and read the way html.parser of Python releases without the 2025 fixes reads pages:
    <title> and <noembed> as markup, and only "-->" ending a comment. Such a parser reads no agreement
    page at all (see the next test). With that check set aside, the checks of the tokens still refuse
    each page below, whose style sheet a browser applies and such a parser files under a title or a
    comment."""
    import html.parser

    monkeypatch.setattr(html.parser.HTMLParser, "CDATA_CONTENT_ELEMENTS", ("script", "style"))
    monkeypatch.setattr(html.parser.HTMLParser, "RCDATA_CONTENT_ELEMENTS", (), raising=False)
    monkeypatch.setattr(html.parser, "commentclose", re.compile(r"--\s*>"))
    page = raw("home_agreement.html").decode("utf-8")
    with pytest.raises(SenateError, match="html.parser"):
        parse_agreement(page)
    monkeypatch.setattr(senate, "_html_parser_misreads", lambda: None)
    assert parse_agreement(page).sha256 == ACCEPTED_SHA256
    for extra in (
        f"<title><!--</title><style>{ADDED_STYLE}</style><!-- --></title>",
        f"<noembed><!--</noembed><style>{ADDED_STYLE}</style><!-- --></noembed>",
        f"<!-- a --!><style>{ADDED_STYLE}</style><!-- b -->",
    ):
        with pytest.raises(AgreementChanged, match="layout"):
            parse_agreement(page.replace("</head>", extra + "</head>", 1))


# html.parser of CPython 3.10.18, from before the 2025 fixes, as far as the tests below need it
OLD_ATTRFIND = re.compile(
    r'((?<=[\'"\s/])[^\s/>][^\s/=>]*)(\s*=+\s*'
    r'(\'[^\']*\'|"[^"]*"|(?![\'"])[^>\s]*))?(?:\s|/(?!>))*'
)
OLD_TAGFIND = re.compile(r"([a-zA-Z][^\t\n\r\f />\x00]*)(?:\s|/(?!>))*")
OLD_ENDTAGFIND = re.compile(r"</\s*([a-zA-Z][-.a-zA-Z0-9:_]*)\s*>")


def _old_parse_endtag(self, i):
    """HTMLParser.parse_endtag of CPython 3.10.18, which reads '</ a>' as the end tag of <a>."""
    rawdata = self.rawdata
    gtpos = rawdata.find(">", i + 1) + 1
    if not gtpos:
        return -1
    match = OLD_ENDTAGFIND.match(rawdata, i)
    if not match:
        if self.cdata_elem is not None:
            self.handle_data(rawdata[i:gtpos])
            return gtpos
        namematch = OLD_TAGFIND.match(rawdata, i + 2)
        if not namematch:
            return i + 3 if rawdata[i : i + 3] == "</>" else self.parse_bogus_comment(i)
        self.handle_endtag(namematch.group(1).lower())
        return rawdata.find(">", namematch.end()) + 1
    elem = match.group(1).lower()
    if self.cdata_elem is not None and elem != self.cdata_elem:
        self.handle_data(rawdata[i:gtpos])
        return gtpos
    self.handle_endtag(elem)
    self.clear_cdata_mode()
    return gtpos


def _parser_before_2025(monkeypatch, what: str) -> None:
    """Make html.parser read ``what`` as releases without the 2025 fixes do, and nothing else."""
    import html.parser

    parser = html.parser.HTMLParser
    if what == "attributes":
        monkeypatch.setattr(html.parser, "attrfind_tolerant", OLD_ATTRFIND)
    elif what == "end tags":
        monkeypatch.setattr(parser, "parse_endtag", _old_parse_endtag)
    elif what == "comments":
        monkeypatch.setattr(html.parser, "commentclose", re.compile(r"--\s*>"))
    elif what == "title":
        monkeypatch.setattr(parser, "RCDATA_CONTENT_ELEMENTS", (), raising=False)
    elif what == "xmp":
        monkeypatch.setattr(parser, "CDATA_CONTENT_ELEMENTS", ("script", "style"))
    elif what == "marked sections":  # read by _markupbase, which gives up on a kind it does not know
        declaration = parser.parse_html_declaration

        def marked_section_first(self, i):
            return self.parse_marked_section(i) if self.rawdata.startswith("<![", i) else declaration(self, i)

        monkeypatch.setattr(parser, "parse_html_declaration", marked_section_first)
    else:
        assert what == "plaintext"
        set_cdata_mode = parser.set_cdata_mode

        def without_plaintext(self, elem, **kwargs):
            if elem != "plaintext":
                set_cdata_mode(self, elem, **kwargs)

        monkeypatch.setattr(parser, "set_cdata_mode", without_plaintext)


TOKEN_INPUT = r'<input type="hidden" name="csrfmiddlewaretoken" value="x{64}">'
READ_OTHERWISE_BEFORE_2025 = [
    (TOKEN_INPUT, f'<input type=="hidden" name="csrfmiddlewaretoken" value="{EXTRA_TERMS}">'),
    (TOKEN_INPUT, f'<input type\x0b="hidden" name="csrfmiddlewaretoken" value="{EXTRA_TERMS}">'),
    (TOKEN_INPUT, f'<input type\xa0="hidden" name="csrfmiddlewaretoken" value="{EXTRA_TERMS}">'),
    (r'<input type="checkbox"', '<input type=="checkbox"'),
    (CARD_BOX_START, r"<s>x</ s>\1"),
    (CARD_BOX_START, r'<font color="#ffffff">x</ font>\1'),
]


@pytest.mark.parametrize("what", ["attributes", "end tags", "comments", "title", "xmp", "plaintext"])
def test_an_html_parser_without_the_2025_fixes_reads_no_agreement_page(monkeypatch, what: str):
    """Made up, and read the way html.parser of Python releases without the 2025 fixes reads pages,
    one difference at a time (requires-python allows such releases). With the first two differences
    such a parser accepts pages whose token input a browser shows as a text box holding an added term,
    or whose card it strikes through or shows in white, and no check of the tokens it hands on can see
    that. So it reads no agreement page at all, the captured ones neither, and the error says why."""
    assert senate._html_parser_misreads() is None  # the html.parser of this Python has every fix
    _parser_before_2025(monkeypatch, what)
    pages = [raw(name).decode("utf-8") for name in HOME_FIXTURES]
    pages += [edited("home_agreement.html", pattern, new) for pattern, new in READ_OTHERWISE_BEFORE_2025]
    for page in pages:
        with pytest.raises(SenateError, match="html.parser") as caught:
            parse_agreement(page)
        assert not isinstance(caught.value, AgreementChanged)
        assert f"needs Python {senate.NEEDED_PYTHON}" in str(caught.value)


def test_markup_html_parser_and_a_browser_read_alike_is_not_a_change():
    """A reference written out in full in the card, and markup commented out outside it, read the
    same in a browser and here."""
    page = edited("home_agreement.html", r"(dissemination to the general public);", r"\1&semi;")
    assert parse_agreement(page).sha256 == ACCEPTED_SHA256
    page = edited("home_agreement.html", r"</head>", "<!-- <p>an old note</p> --></head>")
    assert parse_agreement(page).sha256 == ACCEPTED_SHA256


def test_scripts_and_style_sheet_files_outside_the_card_are_not_a_change():
    """The page holds 15 scripts outside the card and links 6 style sheet files, none of which can be
    read here (see the docs): one more of either, or an empty <style>, is not a change of layout."""
    page = raw("home_agreement.html").decode("utf-8")
    assert len(re.findall(r"<script\b", page)) == 15 and "<style" not in page
    extra = '<link rel="stylesheet" href="/static/css/more.css"><style> </style></head>'
    page = page.replace("</head>", extra, 1).replace("</body>", "<script>var x = 1;</script></body>", 1)
    assert parse_agreement(page).sha256 == ACCEPTED_SHA256


def test_every_captured_home_page_answer_names_utf_8_and_reads_as_the_accepted_text():
    """What the site declared on 2026-12-13: every answer of the home page says 'Content-Type: text/html;
    charset=utf-8', and both pages name utf-8 in a <meta charset> in their first 1024 bytes."""
    exchanges = json.loads(raw("exchanges.json"))["exchanges"]
    declared = [
        exchange["response"]["headers"]["Content-Type"]
        for exchange in exchanges
        if exchange["request"]["url"] == senate.HOME_URL and exchange["request"]["method"] == "GET"
    ]
    assert declared == ["text/html; charset=utf-8"] * 3
    for name in HOME_FIXTURES:
        assert raw(name).index(b'<meta charset="utf-8">') < 1024
        assert parse_agreement(raw(name), content_type=declared[0]).sha256 == ACCEPTED_SHA256


@pytest.mark.parametrize(
    "content_type",
    [
        None,  # a page read from a file
        "text/html; charset=UTF-8",
        'text/html;charset="utf-8"',
        "text/html; charset=utf8",
        "TEXT/HTML ; Charset=Unicode-1-1-UTF-8",
    ],
)
def test_a_home_page_a_browser_reads_as_utf_8_keeps_the_accepted_fingerprint(content_type):
    """Pages are read as UTF-8 here. A browser takes the encoding from a byte order mark, else from the
    charset of the Content-Type header, else from a <meta> in the first 1024 bytes: all name UTF-8, and a
    live answer names it in its header, as a browser reads a MIME type."""
    page = raw("home_agreement.html")
    for variant in (
        page,
        b"\xef\xbb\xbf" + page,
        edited("home_agreement.html", r'<meta charset="UTF-8">', ""),
    ):
        assert parse_agreement(variant, content_type=content_type).sha256 == ACCEPTED_SHA256


@pytest.mark.parametrize(
    ("content_type", "pattern", "replacement", "named"),
    [
        ("text/html; charset=windows-1252", None, None, "windows-1252"),
        ("text/html; charset=ISO-8859-1", None, None, "ISO-8859-1"),
        ("text/html; charset=utf-8; charset=windows-1252", None, None, "windows-1252"),
        # two Content-Type headers, which the HTTP client joins with a comma
        ("text/html; charset=utf-8, text/html; charset=windows-1252", None, None, "windows-1252"),
        ("text/html; charset = utf-8", None, None, "charset = utf-8"),  # a browser takes no charset from it
        ("text/html", None, None, "reads 'text/html', not"),  # a live answer must name UTF-8 in its header
        ("", None, None, "reads '', not"),  # and must come with a header
        (";charset=utf-8", None, None, "';charset=utf-8'"),  # a browser takes it for no MIME type
        ("text/plain; charset=utf-8", None, None, "text/plain"),  # a browser shows it as plain text
        ('text/html; foo="x; charset=utf-8;y"', None, None, "foo="),  # only in a quoted value: no charset
        ("text/html; charset*=utf-8''utf-8", None, None, "charset*="),  # a browser reads no such charset
        (None, r'<meta charset="utf-8">', '<meta charset="windows-1252">', "windows-1252"),
        (None, r'<meta charset="UTF-8">', '<meta charset="iso-8859-1">', "iso-8859-1"),  # the second one
        (
            None,
            r'<meta charset="utf-8">',
            '<meta http-equiv="Content-Type" content="text/html; charset=koi8-r">',
            "koi8-r",
        ),
        # no label: a browser skips this <meta> and reads the next one, but it is refused all the same
        (None, r'<meta charset="utf-8">', '<meta charset="utf-8/">', "utf-8/"),
        ("text/html; charset=utf-8", r"</head>", '<meta charset="shift_jis"></head>', "shift_jis"),
        (None, r"</head>", "<script>var a = '<meta charset=gbk>';</script></head>", "gbk"),
    ],
)
def test_a_home_page_a_browser_can_read_in_another_encoding_is_a_change_of_layout(
    content_type, pattern, replacement, named, monkeypatch
):
    """Made up: a header or a <meta> that names another encoding than UTF-8, or names one in a form a
    browser does not read as UTF-8, or a live answer whose header does not say text/html in UTF-8. A
    browser would show the page's bytes through another encoding, so what it shows can differ from the
    text read here: nothing is accepted. A <meta> counts wherever it is: behind a header that names UTF-8
    already, or in a script, where only the encoding prescan of a browser reads it. Refusing more than a
    browser reads is the safe side."""
    page = raw("home_agreement.html")
    if pattern is not None:
        page = edited("home_agreement.html", pattern, replacement).encode("utf-8")
    with pytest.raises(AgreementChanged, match="layout") as caught:
        parse_agreement(page, content_type=content_type)
    assert named in str(caught.value) and caught.value.page_text
    monkeypatch.setattr(senate, "_encoding_problem", lambda html, content_type: None)
    assert parse_agreement(page, content_type=content_type).sha256 == ACCEPTED_SHA256


def test_a_home_page_that_names_no_encoding_or_starts_with_a_utf_16_mark_is_a_change_of_layout():
    """Made up: both <meta charset> taken out, no charset in the header: a browser guesses the encoding,
    often windows-1252. And a UTF-16 byte order mark, which a browser obeys before any header."""
    page = raw("home_agreement.html").decode("utf-8")
    unnamed = re.sub(r'<meta charset="utf-8">', "", page, flags=re.I).encode("utf-8")
    with pytest.raises(AgreementChanged, match="names no encoding where a browser looks for one"):
        parse_agreement(unnamed)  # a page read from a file
    for content_type in ("text/html", ""):  # a live answer whose header names no charset, or none at all
        with pytest.raises(AgreementChanged, match="not text/html with a charset of UTF-8"):
            parse_agreement(unnamed, content_type=content_type)
    assert parse_agreement(unnamed, content_type="text/html; charset=utf-8").sha256 == ACCEPTED_SHA256
    late = re.sub(
        r"</head>", '<meta charset="utf-8"></head>', page.replace("<head>", "<head>" + " " * 1100), count=1
    )
    with pytest.raises(AgreementChanged, match="names no encoding"):  # only past the first 1024 bytes
        parse_agreement(re.sub(r'<meta charset="utf-8">', "", late, count=2, flags=re.I).encode("utf-8"))
    for mark in (b"\xff\xfe", b"\xfe\xff"):
        with pytest.raises(AgreementChanged, match="UTF-16 byte order mark"):
            parse_agreement(mark + raw("home_agreement.html"), content_type="text/html; charset=utf-8")


@pytest.mark.parametrize(
    "markup",
    [
        '<!-- --!><meta charset="windows-1252"><!-- -->',  # a browser ends the comment at "--!>"
        '<script>var s = "<!--";</script><meta charset="windows-1252"><!-- -->',  # "<!--" in a script
        "<script>var a = '<meta charset=\"utf-8\">';</script>",  # read as a <meta> by the prescan only
    ],
)
def test_a_header_that_names_utf_8_settles_markup_a_browser_reads_otherwise_than_the_prescan(markup):
    """Made up, from a review: markup at the top of the page that the encoding prescan read here and a
    browser's reading of the page take differently. A browser's parser ends a comment at "--!>" and
    sees a <meta> behind it, and does not take a <meta> inside a script for one, where the prescan does
    the opposite. Behind a header that names UTF-8 none of it matters, since a browser then keeps UTF-8
    whatever a <meta> says; a live answer whose header names no charset is refused, whatever its
    markup."""
    page = edited("home_agreement.html", r"<head>", "<head>" + markup)
    assert parse_agreement(page, content_type="text/html; charset=utf-8").sha256 == ACCEPTED_SHA256
    with pytest.raises(AgreementChanged, match="reads 'text/html', not text/html with a charset of UTF-8"):
        parse_agreement(page, content_type="text/html")


@pytest.mark.parametrize(
    ("pattern", "replacement", "shown"),
    [
        (r"search reports\.</em>", "search</em>reports.", "searchreports."),
        (r"<em>You must", "You<em>must", "Youmust"),
        (r"(<i [^>]*>)(</i>)Get Access", r"\1Get\2Access", "GetAccess"),
        (r"(<label>\s*)(<input [^>]*/>) I understand", r"\1I\2understand", "Iunderstand"),
    ],
)
def test_two_words_a_browser_shows_together_are_a_change_of_layout(pattern, replacement, shown, monkeypatch):
    """Made up: words moved across the start or end of an inline element (the <em> of the lead, the icon
    of the heading, the checkbox), so that no space is left between them. The fingerprint reads the text
    on either side apart and keeps the words apart; a browser shows them together, as "searchreports."
    or with the checkbox between "I" and "understand"."""
    page = edited("home_agreement.html", pattern, replacement)
    with pytest.raises(AgreementChanged, match="layout") as caught:
        parse_agreement(page)
    assert f"a browser shows {shown!r}" in str(caught.value) and caught.value.page_text
    monkeypatch.setattr(senate, "_joined_words", lambda card: None)
    assert parse_agreement(page).sha256 == ACCEPTED_SHA256  # what the fingerprint alone cannot tell apart


def test_a_card_without_white_space_between_its_tags_keeps_the_accepted_fingerprint():
    """Made up: the card written without white space around its tags. A browser starts each paragraph,
    list and item on a line of its own and keeps the checkbox before the label's text, as the fingerprint
    reads them: minified markup alone is no change."""
    page = raw("home_agreement.html").decode("utf-8")
    start, end = page.index('<div class="card-body">'), page.index("</form>") + len("</form>")
    minified = page[:start] + re.sub(r"\s*(<[^>]*>)\s*", r"\1", page[start:end]) + page[end:]
    assert "report:<ol><li>for any unlawful purpose;</li><li>" in minified and "/>I understand" in minified
    assert parse_agreement(minified).sha256 == ACCEPTED_SHA256


def test_no_fixture_keeps_a_form_token_value():
    token = re.compile(rb'name="csrfmiddlewaretoken" value="([^"]*)"')
    found = [value for path in SENATE.glob("*.html") for value in token.findall(path.read_bytes())]
    assert len(found) == 3 and set(found) == {b"x" * 64}


# --- telling the site's answers apart ---------------------------------------------------------------
HTML = {"Content-Type": "text/html; charset=utf-8"}
# made up: a title html.unescape cannot read, a decimal reference of 5000 digits (int() refuses them)
UNREADABLE_TITLE = b"<html><head><title>eFD: Home&#" + b"9" * 5000 + b";</title></head><body></body></html>"


@pytest.mark.parametrize(
    ("status", "headers", "body", "verdict"),
    [
        # captured gate answers
        (403, HTML, raw("data_403_agreement_required.txt"), "agreement_required"),
        (403, HTML, raw("data_403_agreement_required.txt").decode() + "\n", "agreement_required"),
        (403, HTML, raw("data_403_csrf_failed.html"), "csrf_failed"),
        (404, HTML, raw("not_found_404.html"), "not_found"),
        (200, HTML, raw("home_agreement.html"), "agreement_required"),
        (200, HTML, raw("home_agreement_gate_notice.html"), "agreement_required"),
        # captured pages behind the agreement
        (200, HTML, raw("search_form_page.html"), "ok"),
        (200, HTML, raw("ptr_exchange_row.html"), "ok"),
        (200, HTML, raw("paper_scanned_4_pages.html").decode("utf-8"), "ok"),
        (200, {"content-type": "application/json"}, raw("search_30d_newest_first.json"), "ok"),
        # redirects exactly as captured (empty bodies), then variants of them
        (302, {"Location": "/search/home/"}, b"", "agreement_required"),
        (302, {"Location": "/search/"}, b"", "unknown_report"),
        (302, {"location": "https://efdsearch.senate.gov/search/home/"}, None, "agreement_required"),
        (302, {"Location": "https://example.org/search/home/"}, b"", "refused"),
        (302, {"Location": "/somewhere/else/"}, b"", "refused"),
        (302, {}, b"", "refused"),
        (302, {"Location": "https://[invalid"}, b"", "refused"),  # urlsplit raises ValueError
        (302, {"Location": "//[::1"}, b"", "refused"),
        # made up: refusals were never seen, so anything unknown counts as one
        (
            403,
            HTML,
            b"<html><head><title>Access Denied</title></head><body>Reference #18.2f</body></html>",
            "refused",
        ),
        (403, None, b"", "refused"),
        (429, {"Retry-After": "60"}, b"Too Many Requests", "refused"),
        *((status, HTML, b"", "refused") for status in (400, 401, 405, 408, 410, 451)),
        (200, HTML, b"<html><head><title>Just a moment...</title></head><body></body></html>", "refused"),
        (200, HTML, b"", "refused"),
        (200, HTML, UNREADABLE_TITLE, "refused"),  # a page that cannot be read
        (503, HTML, b"Service Unavailable", "refused"),
    ],
)
def test_classify(status, headers, body, verdict):
    assert classify(status, headers, body) == verdict


# --- the client against a replay of the site --------------------------------------------------------
def answer(status: int, body: bytes = b"", *cookies: str, **headers: str) -> httpx.Response:
    lines = [("Content-Type", "text/html; charset=utf-8"), ("X-Request-ID", REQUEST_ID)]
    lines += [(name.replace("_", "-"), value) for name, value in headers.items()]
    lines += [("Set-Cookie", cookie) for cookie in cookies]
    return httpx.Response(status, headers=lines, content=body)


class FakeSite:
    """The eFD gate, replayed from the captures of 2026-12-13 (docs/sources/senate.md, sections 3 to 6).

    Cookie values contain the word SECRET so a test can prove that none of them is ever logged.
    """

    def __init__(self, router: respx.MockRouter) -> None:
        self.log: list[str] = []  # "METHOD path" of every request, in order
        self.requests: list[httpx.Request] = []
        self.home_page = raw("home_agreement.html")
        self.search_pages = {0: raw("search_30d_newest_first.json")}  # ``start`` -> answer
        self.reports: dict[str, bytes] = {}  # report id -> page
        self.sessions: set[str] = set()  # the session ids the site still honours
        self.keeps_sessions = True
        self.csrf = "CSRFSECRET0001"
        self.csrf_cookie = "csrftoken"  # the name the site gives the CSRF cookie
        self.issued = 0
        self.canned: dict[str, object] = {}  # "METHOD path" -> factory of an answer that overrides the gate
        router.get(senate.HOME_URL).mock(side_effect=self._home)
        router.post(senate.HOME_URL).mock(side_effect=self._accept)
        router.get(senate.SEARCH_URL).mock(side_effect=self._search_page)
        router.post(senate.DATA_URL).mock(side_effect=self._data)
        router.get(
            url__regex=r"^https://efdsearch\.senate\.gov/search/view/(?:ptr|paper)/(?P<report_id>[^/]+)/$"
        ).mock(side_effect=self._report)

    def _seen(self, request: httpx.Request) -> tuple[dict[str, str], httpx.Response | None]:
        key = f"{request.method} {request.url.path}"
        self.log.append(key)
        self.requests.append(request)
        cookies = dict(pair.split("=", 1) for pair in request.headers.get("cookie", "").split("; ") if pair)
        return cookies, self.canned[key]() if key in self.canned else None

    def _home(self, request: httpx.Request) -> httpx.Response:
        cookies, canned = self._seen(request)
        if canned is not None:
            return canned
        page, set_cookies = (
            self.home_page,
            [
                f"{self.csrf_cookie}={self.csrf}; Max-Age=31449600; Path=/; SameSite=Lax; Secure",
                "bm_s=BMSECRET; Domain=.senate.gov; Path=/; Max-Age=2678400; Secure; HttpOnly",
            ],
        )
        if "messages" in cookies:  # the notice of a bounced request is shown once, then its cookie is deleted
            page = raw("home_agreement_gate_notice.html")
            set_cookies.append('messages=""; expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; Path=/')
        return answer(200, page, *set_cookies)

    @staticmethod
    def _bounce() -> httpx.Response:
        """What a page request without the agreement gets: 302 to the agreement page and a notice cookie."""
        return answer(
            302, b"", "messages=NOTICE; HttpOnly; Path=/; SameSite=Strict; Secure", Location="/search/home/"
        )

    def _accept(self, request: httpx.Request) -> httpx.Response:
        cookies, canned = self._seen(request)
        if canned is not None:
            return canned
        form = dict(parse_qsl(request.content.decode(), keep_blank_values=True))
        as_verified = (
            form == {"prohibition_agreement": "1", "csrfmiddlewaretoken": "x" * 64}
            and request.headers.get("referer") == senate.HOME_URL
            and cookies.get(self.csrf_cookie) == self.csrf
        )
        if not as_verified:
            return answer(403, raw("data_403_csrf_failed.html"))
        self.issued += 1
        session = f"SESSIONSECRET{self.issued:04d}"
        if self.keeps_sessions:
            self.sessions.add(session)
        return answer(
            302, b"", f"sessionid={session}; HttpOnly; Path=/; SameSite=Strict; Secure", Location="/search/"
        )

    def _search_page(self, request: httpx.Request) -> httpx.Response:
        cookies, canned = self._seen(request)
        if canned is not None:
            return canned
        if cookies.get("sessionid") not in self.sessions:
            return self._bounce()
        return answer(
            200,
            raw("search_form_page.html"),
            f"{self.csrf_cookie}={self.csrf}; Max-Age=31449600; Path=/; SameSite=Lax; Secure",
        )

    def _data(self, request: httpx.Request) -> httpx.Response:
        cookies, canned = self._seen(request)
        if canned is not None:
            return canned
        csrf_passes = (
            request.headers.get("referer", "").startswith("https://efdsearch.senate.gov/")
            and cookies.get(self.csrf_cookie) == self.csrf
            and request.headers.get("x-csrftoken") == self.csrf
        )
        if not csrf_passes:
            return answer(403, raw("data_403_csrf_failed.html"))
        if cookies.get("sessionid") not in self.sessions:
            return answer(403, raw("data_403_agreement_required.txt"), Connection="close")
        form = dict(parse_qsl(request.content.decode(), keep_blank_values=True))
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "X-Request-ID": REQUEST_ID},
            content=self.search_pages[int(form["start"])],
        )

    def _report(self, request: httpx.Request, report_id: str) -> httpx.Response:
        cookies, canned = self._seen(request)
        if canned is not None:
            return canned
        if cookies.get("sessionid") not in self.sessions:
            return self._bounce()
        if report_id not in self.reports:
            return answer(302, b"", Location="/search/")
        return answer(200, self.reports[report_id])

    def form(self, index: int) -> dict[str, str]:
        return dict(parse_qsl(self.requests[index].content.decode(), keep_blank_values=True))

    def cookies(self, index: int) -> dict[str, str]:
        header = self.requests[index].headers.get("cookie", "")
        return dict(pair.split("=", 1) for pair in header.split("; ") if pair)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def site():
    with respx.mock(assert_all_called=False) as router:
        yield FakeSite(router)


@pytest.fixture
def opted_in(settings: Settings) -> Settings:
    settings.senate_accept_agreement = True
    return settings


def drive(settings: Settings, store: Store | None, scenario, *, clock=None, sleep=no_sleep):
    """Run ``scenario(client, http)`` with a fresh HTTP layer and client on one event loop."""

    async def go():
        async with Http(settings, store, sleep=sleep) as http:
            return await scenario(SenateEFD(http, settings, store, now=clock or Clock()), http)

    return run(go())


HANDSHAKE = ["GET /search/home/", "POST /search/home/"]
SEARCH = "POST /search/report/data/"


def test_the_feed_is_off_by_default_and_sends_nothing(site: FakeSite, settings: Settings, store: Store):
    async def scenario(client: SenateEFD, http: Http):
        assert client.source == SRC_SENATE
        on, why = client.enabled()
        assert on is False
        assert "SENATE_EFD_ACCEPT_AGREEMENT=true" in why and "`insiderdesk senate-agreement`" in why
        for call in (
            client.discover(SINCE),
            client.fetch(ref_for("ptr_exchange_row.html")),
            client.accept_agreement(),
        ):
            with pytest.raises(AgreementRequired, match="SENATE_EFD_ACCEPT_AGREEMENT"):
                await call

    drive(settings, store, scenario)
    assert site.log == []
    assert store.kv_get(senate.KV_SESSION) is None and store.kv_get(senate.KV_ACCEPTED) is None


def test_the_reason_names_the_command_as_it_is_typed_in_the_project_folder(
    site: FakeSite, settings: Settings, store: Store, monkeypatch, tmp_path
):
    """The reasons reach the web terminal and the brief. A desk started as .venv/bin/insiderdesk, the
    virtual environment not activated, is told to run that in the project folder; a path outside the
    project folder, which would name the home folder, is never in them."""
    from insiderdesk import config

    project = tmp_path / "desk"
    program = project / ".venv" / "bin" / "insiderdesk"
    program.parent.mkdir(parents=True)
    program.write_text("")
    (project / "pyproject.toml").write_text("")  # a checkout of the desk
    (project / "src" / "insiderdesk").mkdir(parents=True)
    monkeypatch.setattr(config, "PROJECT_DIR", Path(os.path.realpath(project)))
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [config.PROJECT_DIR / ".env"])
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    monkeypatch.setattr(config.sys, "argv", [str(program), "run"])
    settings.db_path = config.PROJECT_DIR / "var" / "insiderdesk.db"  # the one a plain run there opens

    async def scenario(client: SenateEFD, http: Http):
        return client.enabled()

    on, why = drive(settings, store, scenario)
    assert on is False and "`.venv/bin/insiderdesk senate-agreement` in the project folder (or in" in why
    assert str(tmp_path) not in why
    # Another database: the command reads the desk's own, so it is given that one. One inside the
    # project folder is named from there; one outside it is not named (its path may name the user).
    settings.db_path = tmp_path / "data" / "x.db"
    on, why = drive(settings, store, scenario)
    assert (
        "`.venv/bin/insiderdesk senate-agreement` in the project folder, with --db and the full path of "
        "the database this desk uses (or in" in why
    )
    assert str(tmp_path) not in why
    settings.db_path = config.PROJECT_DIR / "data" / "my desk.db"
    on, why = drive(settings, store, scenario)
    assert (
        "`.venv/bin/insiderdesk senate-agreement --db 'data/my desk.db'` in the project folder (or in" in why
    )
    # The one the project's .env names is the one a plain run opens: nothing to add.
    (project / ".env").write_text('INSIDERDESK_DB="data/my desk.db"\n')
    on, why = drive(settings, store, scenario)
    assert "`.venv/bin/insiderdesk senate-agreement` in the project folder (or in" in why
    (project / ".env").unlink()
    settings.db_path = config.PROJECT_DIR / "var" / "insiderdesk.db"
    monkeypatch.setattr(config.sys, "argv", [str(tmp_path / "tools" / "insiderdesk"), "run"])
    on, why = drive(settings, store, scenario)
    assert "Read it with `insiderdesk senate-agreement` (or in" in why and str(tmp_path) not in why
    # A .venv that is a link to a folder elsewhere is still the project's own, typed by hand or run by
    # the background service, which starts the script where the virtual environment really is.
    venvs = tmp_path / "venvs" / "desk"
    (venvs / "bin").mkdir(parents=True)
    (venvs / "bin" / "insiderdesk").write_text("")
    linked = tmp_path / "linked"
    (linked / "src" / "insiderdesk").mkdir(parents=True)
    (linked / "pyproject.toml").write_text("")
    (linked / ".venv").symlink_to(venvs)
    monkeypatch.setattr(config, "PROJECT_DIR", Path(os.path.realpath(linked)))
    settings.db_path = config.PROJECT_DIR / "var" / "insiderdesk.db"
    for started in (linked / ".venv" / "bin" / "insiderdesk", venvs / "bin" / "insiderdesk"):
        monkeypatch.setattr(config.sys, "argv", [str(started), "run"])
        on, why = drive(settings, store, scenario)
        assert "`.venv/bin/insiderdesk senate-agreement` in the project folder (or in" in why, started
        assert str(tmp_path) not in why
    # No checkout of the desk (installed with pip, PROJECT_DIR only the folder it was started in), and a
    # program outside the home folder: the bare name, never a path from that folder. A new window opens in
    # the home folder, where a plain run opens another database: the reader is told to give the desk's.
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "insiderdesk").write_text("")
    monkeypatch.setenv("HOME", str(home))
    plain = tmp_path / "plain"
    (plain / "bin").mkdir(parents=True)
    (plain / "bin" / "insiderdesk").write_text("")
    monkeypatch.setattr(config, "PROJECT_DIR", Path(os.path.realpath(tmp_path)))
    settings.db_path = config.PROJECT_DIR / "var" / "insiderdesk.db"
    monkeypatch.setattr(config.sys, "argv", [str(plain / "bin" / "insiderdesk"), "run"])
    on, why = drive(settings, store, scenario)
    assert (
        "Read it with `insiderdesk senate-agreement`, with --db and the full path of the database this desk "
        "uses (or in" in why
    )
    assert "plain" not in why and str(tmp_path) not in why
    # Started from the home folder, where a new Terminal window opens: named from there, which names no
    # path outside it.
    monkeypatch.setattr(config, "PROJECT_DIR", home)
    settings.db_path = home / "var" / "insiderdesk.db"
    monkeypatch.setattr(config.sys, "argv", [str(home / ".local" / "bin" / "insiderdesk"), "run"])
    on, why = drive(settings, store, scenario)
    assert "Read it with `.local/bin/insiderdesk senate-agreement` in your home folder (or in" in why
    assert str(tmp_path) not in why
    assert site.log == []


def test_a_desk_started_as_a_module_is_named_with_its_python(
    site: FakeSite, settings: Settings, store: Store, monkeypatch, tmp_path
):
    """``python -m insiderdesk.cli`` puts the package's cli.py first in sys.argv. Plain ``insiderdesk``
    may find nothing where the virtual environment is not activated, so the reason names the python the
    desk runs on: the project's .venv/bin/python, from the project folder, even where .venv is a link to
    a virtual environment made elsewhere. Any other python is not named by its path."""
    from insiderdesk import config

    project = tmp_path / "desk"
    (project / "src" / "insiderdesk").mkdir(parents=True)
    (project / "pyproject.toml").write_text("")
    venv = tmp_path / "venvs" / "desk"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("")
    (project / ".venv").symlink_to(venv)
    monkeypatch.setattr(config, "PROJECT_DIR", Path(os.path.realpath(project)))
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [])
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    monkeypatch.setattr(config.sys, "argv", [str(config.PACKAGE_DIR / "cli.py"), "run"])
    settings.db_path = config.PROJECT_DIR / "var" / "insiderdesk.db"

    async def scenario(client: SenateEFD, http: Http):
        return client.enabled()

    for python in (project / ".venv" / "bin" / "python", venv / "bin" / "python"):
        monkeypatch.setattr(config.sys, "executable", str(python))
        monkeypatch.setattr(config.sys, "prefix", str(venv))
        on, why = drive(settings, store, scenario)
        assert "`.venv/bin/python -m insiderdesk.cli senate-agreement` in the project folder (or in" in why
        assert str(tmp_path) not in why
    monkeypatch.setattr(config.sys, "executable", str(tmp_path / "elsewhere" / "python3"))
    monkeypatch.setattr(config.sys, "prefix", str(tmp_path / "elsewhere"))
    on, why = drive(settings, store, scenario)
    assert "Read it with `insiderdesk senate-agreement` (or in" in why and str(tmp_path) not in why
    assert site.log == []


def test_reading_the_agreement_works_while_the_feed_is_off_and_submits_nothing(
    site: FakeSite, settings: Settings, store: Store
):
    async def scenario(client: SenateEFD, http: Http):
        return await client.agreement()

    agreement = drive(settings, store, scenario)
    assert agreement.sha256 == ACCEPTED_SHA256 and agreement.text().startswith("Get Access")
    assert site.log == ["GET /search/home/"]
    assert "referer" not in site.requests[0].headers and "cookie" not in site.requests[0].headers
    assert store.kv_get(senate.KV_CHANGED) is None and store.kv_get(senate.KV_ACCEPTED) is None


def test_first_discover_does_the_handshake_then_the_search_as_verified(
    site: FakeSite, opted_in: Settings, store: Store
):
    async def scenario(client: SenateEFD, http: Http):
        assert client.enabled() == (True, "")
        return await client.discover(SINCE), http.blocked_for(senate.DATA_URL)

    refs, blocked = drive(opted_in, store, scenario)
    assert site.log == [*HANDSHAKE, SEARCH]  # no fourth request: the 302 after the form was not followed
    home, accept, search = site.requests
    assert all(request.headers["user-agent"] == opted_in.user_agent for request in site.requests)

    assert "referer" not in home.headers and "cookie" not in home.headers

    assert site.form(1) == {"prohibition_agreement": "1", "csrfmiddlewaretoken": "x" * 64}
    assert accept.headers["referer"] == "https://efdsearch.senate.gov/search/home/"
    assert accept.headers["content-type"] == "application/x-www-form-urlencoded"
    assert "x-csrftoken" not in accept.headers and "x-requested-with" not in accept.headers
    assert site.cookies(1) == {"csrftoken": "CSRFSECRET0001", "bm_s": "BMSECRET"}

    assert search.headers["referer"] == "https://efdsearch.senate.gov/search/"
    assert search.headers["x-csrftoken"] == "CSRFSECRET0001"
    assert search.headers["x-requested-with"] == "XMLHttpRequest"
    assert site.cookies(2) == {
        "csrftoken": "CSRFSECRET0001",
        "bm_s": "BMSECRET",
        "sessionid": "SESSIONSECRET0001",
    }
    assert site.form(2) == {
        "start": "0",
        "length": "100",
        "report_types": "[11]",
        "filer_types": "[]",
        "submitted_start_date": "11/13/2026 00:00:00",
        "submitted_end_date": "",
        "candidate_state": "",
        "senator_state": "",
        "office_id": "",
        "first_name": "",
        "last_name": "",
        "order[0][column]": "4",
        "order[0][dir]": "desc",
    }

    assert [dataclasses.asdict(ref) for ref in refs] == golden("search_30d_newest_first.json")["refs"]
    assert refs[0].filing_date == "2026-12-09" and refs[0].filing_date >= refs[-1].filing_date  # newest first
    assert store.kv_get(senate.KV_ACCEPTED) == {"accepted_at": iso(NOW), "sha256": ACCEPTED_SHA256}
    assert blocked == 0


def test_the_form_is_not_submitted_when_the_site_shows_another_text(
    site: FakeSite, opted_in: Settings, store: Store
):
    """Made up: the captured page with the penalty changed, i.e. an agreement the operator has not read."""
    site.home_page = site.home_page.replace(b"$10,000", b"$50,000")
    new_sha256 = parse_agreement(site.home_page).sha256
    assert new_sha256 != ACCEPTED_SHA256

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(AgreementChanged, match="insiderdesk senate-agreement"):
            await client.discover(SINCE)
        assert site.log == ["GET /search/home/"]  # read, compared, not submitted
        on, why = client.enabled()
        assert on is False and f"SENATE_EFD_AGREEMENT_SHA256={new_sha256}" in why
        assert "changed" in why and "`insiderdesk senate-agreement`" in why
        for call in (
            client.discover(SINCE),
            client.fetch(ref_for("ptr_exchange_row.html")),
            client.accept_agreement(),
        ):
            with pytest.raises(AgreementChanged):
                await call
        assert site.log == ["GET /search/home/"]  # and nothing more is sent while the record stands

    drive(opted_in, store, scenario)
    assert store.kv_get(senate.KV_CHANGED) == {
        "sha256": new_sha256,
        "seen_at": iso(NOW),
        "accepted_sha256": ACCEPTED_SHA256,
    }
    assert store.kv_get(senate.KV_ACCEPTED) is None and store.kv_get(senate.KV_SESSION) is None

    # A new process sees the record too. Once the operator has read the new text and set its fingerprint,
    # the feed works again and the record is cleared.
    async def later(client: SenateEFD, http: Http):
        assert client.enabled()[0] is False
        opted_in.senate_agreement_sha256 = new_sha256
        assert client.enabled() == (True, "")
        return await client.discover(SINCE)

    assert len(drive(opted_in, store, later)) == 11
    assert site.log == ["GET /search/home/", *HANDSHAKE, SEARCH]
    assert store.kv_get(senate.KV_CHANGED) is None
    assert store.kv_get(senate.KV_ACCEPTED)["sha256"] == new_sha256


@pytest.mark.parametrize(
    "new_page",
    [
        lambda: edited("home_agreement.html", r"(<hr>\s*<form )", r"<p>One more condition.</p>\1"),
        lambda: edited(
            "home_agreement.html",
            r"</i>Get Access</h4>",
            "</i>Get Access - additional terms of use apply</h4>",
        ),
        _sub_item_4_moved_up,
        lambda: edited(
            "home_agreement.html", r'<ol class="card__list">', '<ol class="card__list" start="3">'
        ),
    ],
    ids=["paragraph added", "heading changed", "sub-item moved up", "list renumbered"],
)
def test_an_agreement_page_with_a_new_layout_switches_the_feed_off(
    site: FakeSite, opted_in: Settings, store: Store, new_page
):
    """Made up: a paragraph added to the card, words added to its heading, its list nested another way or
    numbered from 3. The fingerprint does not cover any of them (it stays the accepted one for the last
    three), so nothing is accepted."""
    site.home_page = new_page().encode()

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(AgreementChanged, match="layout"):
            await client.discover(SINCE)
        return client.enabled()

    on, why = drive(opted_in, store, scenario)
    assert site.log == ["GET /search/home/"]  # read, not submitted
    assert on is False and "layout" in why and "`insiderdesk senate-agreement`" in why
    assert store.kv_get(senate.KV_CHANGED)["sha256"] is None
    assert store.kv_get(senate.KV_ACCEPTED) is None and store.kv_get(senate.KV_SESSION) is None


@pytest.mark.parametrize(
    "new_page",
    [
        lambda: edited("home_agreement.html", CARD_BOX, r"<spacer hidden>\1</spacer>"),
        lambda: edited("home_agreement.html", CARD_BOX_START, rf"<lin{KELVIN} hidden>\1"),
        lambda: edited("home_agreement.html", CARD_BOX_START, rf"<mark hidden></mar{KELVIN}>\1"),
        lambda: _card_box_moved(after_body=False),
    ],
    ids=["spacer", "Kelvin sign in <link>", "Kelvin sign in </mark>", "card before <body hidden>"],
)
def test_a_card_a_browser_shows_inside_another_element_is_not_accepted(
    site: FakeSite, opted_in: Settings, store: Store, new_page
):
    """Made up: pages whose card a browser hides, though it keeps its words and its parents in the tree
    read here (see test_an_element_a_browser_shows_around_the_card_is_a_change_of_layout)."""
    site.home_page = new_page().encode()

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(AgreementChanged, match="layout"):
            await client.discover(SINCE)

    drive(opted_in, store, scenario)
    assert site.log == ["GET /search/home/"]  # read, not submitted
    assert store.kv_get(senate.KV_CHANGED)["sha256"] is None
    assert store.kv_get(senate.KV_ACCEPTED) is None and store.kv_get(senate.KV_SESSION) is None


@pytest.mark.parametrize(
    ("content_type", "named"),
    [
        ("text/html; charset=windows-1252", "windows-1252"),
        ("text/html", "reads 'text/html'"),
        (None, "reads ''"),
    ],
)
def test_a_home_page_served_in_another_encoding_is_read_but_never_submitted(
    site: FakeSite, opted_in: Settings, store: Store, content_type, named
):
    """Made up: the home page as captured, answered with 'charset=windows-1252', with no charset, or with
    no Content-Type at all. A browser shows the bytes of the first through windows-1252; for the others
    it falls back on a <meta>, which a browser's parser can read otherwise than the prescan here, so a
    live answer must name UTF-8 in its header, as every captured one does. Nothing is accepted and the
    feed is off until the operator has read the page again."""
    headers = {"X-Request-ID": REQUEST_ID} | ({} if content_type is None else {"Content-Type": content_type})
    site.canned["GET /search/home/"] = lambda: httpx.Response(200, headers=headers, content=site.home_page)

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(AgreementChanged, match=named):
            await client.discover(SINCE)
        return client.enabled()

    on, why = drive(opted_in, store, scenario)
    assert site.log == ["GET /search/home/"]  # read, not submitted
    assert on is False and "`insiderdesk senate-agreement`" in why
    assert store.kv_get(senate.KV_CHANGED)["sha256"] is None
    assert store.kv_get(senate.KV_ACCEPTED) is None and store.kv_get(senate.KV_SESSION) is None


@pytest.mark.any_html_parser
def test_an_html_parser_without_the_2025_fixes_keeps_the_feed_off_and_sends_nothing(
    site: FakeSite, opted_in: Settings, store: Store, monkeypatch
):
    """Made up: html.parser reads attributes as releases without the 2025 fixes do. No agreement page
    could be read, so the feed is off, says why and names the releases it needs, and sends nothing.
    Nothing is recorded as a new text or layout, since the page did not change; reading the agreement
    by hand (`insiderdesk senate-agreement`) gets the page and stops with the same reason."""
    _parser_before_2025(monkeypatch, "attributes")

    async def scenario(client: SenateEFD, http: Http):
        on, why = client.enabled()
        assert on is False and why.startswith("Senate feed is off: the html.parser of this Python")
        assert f"needs Python {senate.NEEDED_PYTHON}" in why
        for call in (client.discover(SINCE), client.fetch(ref_for("ptr_exchange_row.html"))):
            with pytest.raises(SenateError, match="html.parser") as caught:
                await call
            assert not isinstance(caught.value, AgreementChanged)
        assert site.log == []
        with pytest.raises(SenateError, match="nothing was submitted") as caught:
            await client.agreement()
        assert f"needs Python {senate.NEEDED_PYTHON}" in str(caught.value)

    drive(opted_in, store, scenario)
    assert site.log == ["GET /search/home/"]  # read by hand, not submitted
    assert store.kv_get(senate.KV_CHANGED) is None
    assert store.kv_get(senate.KV_ACCEPTED) is None and store.kv_get(senate.KV_SESSION) is None


def test_a_lapsed_session_costs_exactly_one_new_handshake_and_one_retry(
    site: FakeSite, opted_in: Settings, store: Store
):
    site.reports["5ecc9b5c-07c1-4ec1-bd4a-2db759eff299"] = raw("ptr_exchange_row.html")

    async def scenario(client: SenateEFD, http: Http):
        first = await client.discover(SINCE)
        site.sessions.clear()  # the site forgets the session, as it does when one lapses
        site.log.clear()
        second = await client.discover(SINCE)
        search_log = list(site.log)
        search_cookies = [site.cookies(index).get("sessionid") for index in range(-4, 0)]
        site.sessions.clear()
        site.log.clear()
        fetched = await client.fetch(ref_for("ptr_exchange_row.html"))
        return (
            first,
            second,
            search_log,
            search_cookies,
            fetched,
            http.blocked_for(senate.HOST),
            http.stats[senate.HOST].blocked_until,
        )

    first, second, search_log, search_cookies, fetched, blocked, blocked_until = drive(
        opted_in, store, scenario
    )
    assert search_log == [SEARCH, *HANDSHAKE, SEARCH]  # the 53-byte 403, one handshake, one retry
    # The rejected session is not shown to the home page: the handshake runs the way a new visitor's does.
    assert search_cookies == ["SESSIONSECRET0001", None, None, "SESSIONSECRET0002"]
    assert second == first and len(second) == 11
    view = "GET /search/view/ptr/5ecc9b5c-07c1-4ec1-bd4a-2db759eff299/"
    assert site.log == [view, *HANDSHAKE, view]  # the 302 to the agreement page was not followed either
    # The bounce left its one-shot notice, so this handshake read the agreement off the page with the notice.
    assert [("messages" in site.cookies(index)) for index in range(-4, 0)] == [False, True, False, False]
    assert dataclasses.asdict(fetched)["rows"] == golden("ptr_exchange_row.html")["report"]["rows"]
    # The two 403s were answers of the application, not refusals: the HTTP layer keeps no cool-down for them.
    assert blocked == 0 and blocked_until == 0
    assert site.issued == 3 and store.kv_get(senate.KV_PAUSED) is None


def test_an_agreement_that_does_not_stick_is_submitted_once_and_then_the_feed_pauses(
    site: FakeSite, opted_in: Settings, store: Store
):
    """Made up: the site accepts the form but keeps asking for it. The form must not be sent in a loop."""
    site.keeps_sessions = False
    clock = Clock()

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(AgreementRequired, match="right after it had been accepted"):
            await client.discover(SINCE)
        assert site.log == [*HANDSHAKE, SEARCH]
        on, why = client.enabled()
        assert on is False and "paused until 2026-12-14T05:00:00Z" in why
        with pytest.raises(SenateRefused):
            await client.discover(SINCE)
        assert site.log == [*HANDSHAKE, SEARCH]
        clock.now = NOW + timedelta(hours=24, seconds=1)
        return client.enabled()

    assert drive(opted_in, store, scenario, clock=clock) == (True, "")


def test_paging_reads_every_row_and_keeps_one_ref_per_report(
    site: FakeSite, opted_in: Settings, store: Store
):
    site.search_pages = {0: raw("search_12mo_page1.json"), 100: raw("search_12mo_page2.json")}

    async def scenario(client: SenateEFD, http: Http):
        return await client.discover(date(2025, 12, 13))

    refs = drive(opted_in, store, scenario)
    assert site.log == [*HANDSHAKE, SEARCH, SEARCH]
    assert [site.form(2)["start"], site.form(3)["start"]] == ["0", "100"]
    assert site.form(3)["submitted_start_date"] == "12/13/2025 00:00:00"
    wanted = golden("search_12mo_page1.json")["refs"] + golden("search_12mo_page2.json")["refs"]
    assert [dataclasses.asdict(ref) for ref in refs] == wanted
    assert len({ref.report_id for ref in refs}) == 156
    assert sum(ref.paper for ref in refs) == 10 and sum(1 for ref in refs if ref.amendment) == 17


def test_a_row_that_shows_up_on_two_pages_is_returned_once(site: FakeSite, opted_in: Settings, store: Store):
    """Made up from the captures: a filing arrives between two requests, so page 2 repeats the last row of page 1."""
    first, second = json.loads(raw("search_12mo_page1.json")), json.loads(raw("search_12mo_page2.json"))
    second["data"] = [first["data"][-1], *second["data"][:-1]]
    site.search_pages = {0: raw("search_12mo_page1.json"), 100: json.dumps(second).encode()}

    async def scenario(client: SenateEFD, http: Http):
        return await client.discover(date(2025, 12, 13))

    refs = drive(opted_in, store, scenario)
    ids = [ref.report_id for ref in refs]
    assert len(ids) == len(set(ids)) == 155
    assert ids[:100] == [ref["report_id"] for ref in golden("search_12mo_page1.json")["refs"]]


def test_an_ignored_date_filter_is_noticed_instead_of_trusted(
    site: FakeSite, opted_in: Settings, store: Store
):
    """The captured answer to a date the site could not read: recordsTotal 2442, rows older than asked for."""
    site.search_pages = {0: raw("search_bad_date_filter_ignored.json")}

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(SenateError, match="date filter was not applied") as caught:
            await client.discover(date(2026, 12, 8))  # rows: 12/09, 12/07 (one day early: tolerated), 12/04
        return caught.value

    error = drive(opted_in, store, scenario)
    assert "79f071aa-f042-4d52-b525-8ebc5808d09c" in str(error) and "2026-12-04" in str(error)
    assert not isinstance(error, SenateRefused | AgreementRequired)
    assert site.log == [*HANDSHAKE, SEARCH]  # it stopped at the first page instead of reading 2,442 rows
    assert store.kv_get(senate.KV_PAUSED) is None


def test_a_row_whose_date_column_cannot_be_read_is_passed_on_without_a_date(
    site: FakeSite, opted_in: Settings, store: Store, caplog: pytest.LogCaptureFixture
):
    """Made up from the 30-day capture: one row's date column is empty. That says nothing about the date
    filter, so the answer is used; the report is listed without a filing date and its page has the stamp."""
    payload = json.loads(raw("search_30d_newest_first.json"))
    payload["data"][3][4] = ""
    site.search_pages = {0: json.dumps(payload).encode()}

    async def scenario(client: SenateEFD, http: Http):
        return await client.discover(SINCE)

    refs = drive(opted_in, store, scenario)
    wanted = golden("search_30d_newest_first.json")["refs"]
    wanted[3]["filing_date"] = None
    assert [dataclasses.asdict(ref) for ref in refs] == wanted
    assert (
        refs[3].report_id == "2c6aa6e3-1d8d-4ac5-a68a-f9b181eec9f1"
        and refs[3].extra["link_date"] == "2026-12-03"
    )
    assert "its date column is not a date: ''" in caplog.text
    assert site.log == [*HANDSHAKE, SEARCH] and store.kv_get(senate.KV_PAUSED) is None


@pytest.mark.parametrize("amendment", [False, True])
def test_without_a_date_column_the_link_date_of_an_original_report_still_shows_an_ignored_filter(
    site: FakeSite, opted_in: Settings, store: Store, amendment: bool
):
    """Made up from the capture of the ignored filter: its oldest row (12/04, three days before the search)
    loses its date column. The link text of an original report dates it too, so the ignored filter is still
    noticed. An amendment's link text names the amended report's date, which proves nothing."""
    payload = json.loads(raw("search_bad_date_filter_ignored.json"))
    payload["recordsTotal"] = payload["recordsFiltered"] = 3
    payload["data"][2][4] = ""
    if amendment:
        payload["data"][2][3] = payload["data"][2][3].replace("12/04/2026<", "12/04/2026 (Amendment 1)<")
    site.search_pages = {0: json.dumps(payload).encode()}

    async def scenario(client: SenateEFD, http: Http):
        if not amendment:
            with pytest.raises(SenateError, match="date filter was not applied") as caught:
                await client.discover(date(2026, 12, 8))
            return caught.value
        return await client.discover(date(2026, 12, 8))

    result = drive(opted_in, store, scenario)
    if amendment:
        assert [(ref.filing_date, ref.amendment) for ref in result] == [
            ("2026-12-09", 0),
            ("2026-12-07", 0),
            (None, 1),
        ]
    else:
        assert "79f071aa-f042-4d52-b525-8ebc5808d09c dated 2026-12-04 in its link text" in str(result)
        assert "its date column cannot be read" in str(result)


def test_a_search_that_never_ends_stops_at_the_page_cap(site: FakeSite, opted_in: Settings, store: Store):
    """Made up: every page claims 2,442 rows and no row is old enough to give the ignored filter away."""
    endless = raw("search_bad_date_filter_ignored.json")
    site.search_pages = {start: endless for start in range(0, 3 * senate.MAX_PAGES, 3)}

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(SenateError, match="did not end within 30 pages"):
            await client.discover(date(2026, 12, 1))

    drive(opted_in, store, scenario)
    assert site.log.count(SEARCH) == senate.MAX_PAGES == 30


def test_an_empty_search_answer_is_an_empty_list(site: FakeSite, opted_in: Settings, store: Store):
    site.search_pages = {0: raw("search_empty_result.json")}

    async def scenario(client: SenateEFD, http: Http):
        return await client.discover(date(2026, 12, 12))

    assert drive(opted_in, store, scenario) == []
    assert site.log == [*HANDSHAKE, SEARCH]


@pytest.mark.parametrize(
    ("canned", "status"),
    [
        (
            lambda: answer(
                403, b"<html><head><title>Access Denied</title></head><body>Reference #18.2f</body></html>"
            ),
            403,
        ),
        (lambda: answer(429, b"Too Many Requests", Retry_After="1"), 429),
        (lambda: answer(200, b"<html><head><title>Just a moment...</title></head><body></body></html>"), 200),
    ],
)
def test_a_refusal_by_the_edge_stops_the_feed_without_a_retry(
    site: FakeSite, opted_in: Settings, store: Store, canned, status: int
):
    """Made up: no refusal was ever seen. An unknown 403, a 429 and a challenge page all count as one."""
    clock = Clock()

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.log.clear()
        site.canned[SEARCH] = canned
        with pytest.raises(SenateRefused) as caught:
            await client.discover(SINCE)
        assert site.log == [SEARCH]  # one request: not retried, and the agreement was not submitted again
        on, why = client.enabled()
        assert on is False and "paused until 2026-12-14T05:00:00Z" in why and REQUEST_ID in why
        with pytest.raises(SenateRefused) as again:
            await client.fetch(ref_for("ptr_exchange_row.html"))
        with pytest.raises(SenateRefused):
            await client.accept_agreement()
        assert site.log == [SEARCH]  # nothing is sent during the pause
        clock.now = NOW + timedelta(hours=23, minutes=59)
        assert client.enabled()[0] is False
        clock.now = NOW + timedelta(hours=24, minutes=1)
        assert client.enabled() == (True, "")
        return caught.value, again.value, http.blocked_for(senate.DATA_URL)

    first, again, blocked = drive(opted_in, store, scenario, clock=clock)
    assert (first.status, first.request_id) == (status, REQUEST_ID)
    assert (again.status, again.request_id) == (status, REQUEST_ID)
    assert store.kv_get(senate.KV_PAUSED)["until"] == "2026-12-14T05:00:00Z"
    assert blocked == 0  # the pause is this source's own record; the shared HTTP layer is left alone


@pytest.mark.parametrize("status", [400, 401, 405, 408, 410, 451])
def test_every_other_4xx_is_a_refusal_as_well(site: FakeSite, opted_in: Settings, store: Store, status: int):
    """Made up: statuses no capture holds. They must stop the feed for a day like an unknown 403 or a 429;
    raised as a plain HTTP error instead, they would let the next poll, 15 minutes later, send again."""

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.log.clear()
        site.canned[SEARCH] = lambda: answer(status, b"Request refused")
        with pytest.raises(SenateRefused) as caught:
            await client.discover(SINCE)
        assert site.log == [SEARCH]  # not retried
        on, why = client.enabled()
        assert on is False and f"(HTTP {status})" in why and REQUEST_ID in why
        for call in (
            client.discover(SINCE),
            client.fetch(ref_for("ptr_exchange_row.html")),
            client.accept_agreement(),
        ):
            with pytest.raises(SenateRefused):
                await call
        assert site.log == [SEARCH]  # nothing is sent during the pause
        return caught.value, http.blocked_for(senate.DATA_URL)

    error, blocked = drive(opted_in, store, scenario)
    assert (error.status, error.request_id) == (status, REQUEST_ID)
    pause = store.kv_get(senate.KV_PAUSED)
    assert (pause["status"], pause["request_id"], pause["until"]) == (
        status,
        REQUEST_ID,
        "2026-12-14T05:00:00Z",
    )
    assert blocked == 0


class _Trickle(httpx.AsyncByteStream):
    """A page that never ends: a byte every 50 ms."""

    async def __aiter__(self):
        while True:
            await asyncio.sleep(0.05)
            yield b"x"


def test_a_refusal_whose_page_trickles_still_stops_the_feed(site: FakeSite, opted_in: Settings, store: Store):
    """R4H-02: every 4xx is in the ``ok_statuses`` this client gives the HTTP layer (it classifies them
    itself), and the page of one was read like an answer: one that trickled past the deadline gave
    DeadlineExceeded, no pause was recorded, and the next poll sent the search again."""
    headers = [("Content-Type", "text/html"), ("X-Request-ID", REQUEST_ID), ("Retry-After", "1")]

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.log.clear()
        site.canned[SEARCH] = lambda: httpx.Response(429, headers=headers, stream=_Trickle())
        http.deadline = 0.5
        with pytest.raises(SenateRefused) as caught:
            await client.discover(SINCE)
        with pytest.raises(SenateRefused):  # the next poll
            await client.discover(SINCE)
        assert site.log == [SEARCH]  # one request: not retried, and nothing is sent during the pause
        return caught.value

    error = drive(opted_in, store, scenario)
    assert (error.status, error.request_id) == (429, REQUEST_ID)
    pause = store.kv_get(senate.KV_PAUSED)
    assert (pause["status"], pause["until"]) == (429, "2026-12-14T05:00:00Z")


def test_a_redirect_elsewhere_whose_body_trickles_still_stops_the_feed(
    site: FakeSite, opted_in: Settings, store: Store
):
    """R5H-01: a 3xx comes back to this client unfollowed, and its body was read like an answer, for the
    whole deadline: a redirect to another site (a refusal for ``classify``) whose body trickled gave
    DeadlineExceeded, no pause was recorded, and the next poll sent the search again."""
    headers = [("Location", "https://example.org/challenge"), ("X-Request-ID", REQUEST_ID)]

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.log.clear()
        site.canned[SEARCH] = lambda: httpx.Response(302, headers=headers, stream=_Trickle())
        http.deadline = 0.5
        with pytest.raises(SenateRefused) as caught:
            await client.discover(SINCE)
        with pytest.raises(SenateRefused):  # the next poll
            await client.discover(SINCE)
        assert site.log == [SEARCH]  # one request: not retried, and nothing is sent during the pause
        return caught.value

    error = drive(opted_in, store, scenario)
    assert (error.status, error.request_id) == (302, REQUEST_ID)
    pause = store.kv_get(senate.KV_PAUSED)
    assert (pause["status"], pause["until"]) == (302, "2026-12-14T05:00:00Z")


def test_a_redirect_whose_location_cannot_be_parsed_is_a_refusal(
    site: FakeSite, opted_in: Settings, store: Store
):
    """A Location such as 'https://[invalid' made urlsplit raise ValueError in classify: no pause was
    recorded and every poll sent the search again. A redirect to anywhere but the eFD site is a refusal."""

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.log.clear()
        site.canned[SEARCH] = lambda: httpx.Response(302, headers=[("Location", "https://[invalid")])
        with pytest.raises(SenateRefused) as caught:
            await client.discover(SINCE)
        with pytest.raises(SenateRefused):  # the next poll
            await client.discover(SINCE)
        assert site.log == [SEARCH]  # nothing is sent during the pause
        return caught.value

    error = drive(opted_in, store, scenario)
    assert error.status == 302
    assert store.kv_get(senate.KV_PAUSED)["status"] == 302


class _Pieces(httpx.AsyncByteStream):
    """A page in four pieces, ``every`` seconds apart: whole only after four times that."""

    def __init__(self, page: bytes, every: float) -> None:
        size = -(-len(page) // 4)
        self.pieces = [page[at : at + size] for at in range(0, len(page), size)]
        self.every = every

    async def __aiter__(self):
        for piece in self.pieces:
            await asyncio.sleep(self.every)
            yield piece


@pytest.mark.parametrize(
    ("page", "sent"),
    [
        ("data_403_csrf_failed.html", [SEARCH, "GET /search/", SEARCH]),
        ("data_403_agreement_required.txt", [SEARCH, *HANDSHAKE, SEARCH]),
    ],
)
def test_a_gate_page_that_arrives_slowly_is_still_told_apart_from_a_refusal(
    site: FakeSite, opted_in: Settings, store: Store, monkeypatch: pytest.MonkeyPatch, page: str, sent
):
    """R5H-03: the site's own two 403 pages differ from a refusal only in their words, and the page of
    every 4xx was read for the five seconds of an error page whose status line decides
    (``ERROR_PAGE_SECONDS``, a tenth of a second here): on a slow line the CSRF page (its words 829
    bytes in) or the agreement sentence was cut before its words, so one reload of the search page, or
    one handshake, became a refusal and a day without polls."""
    from insiderdesk import http as http_module

    monkeypatch.setattr(http_module, "ERROR_PAGE_SECONDS", 0.1)
    headers = [("Content-Type", "text/html; charset=utf-8"), ("X-Request-ID", REQUEST_ID)]
    answers = [lambda: httpx.Response(403, headers=headers, stream=_Pieces(raw(page), 0.15))]

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.log.clear()
        site.canned[SEARCH] = lambda: answers.pop()() if answers else None  # once, then the site's own
        return await client.discover(SINCE)

    refs = drive(opted_in, store, scenario)
    assert len(refs) == 11 and site.log == sent
    assert store.kv_get(senate.KV_PAUSED) is None


REPORT_VIEW = "GET /search/view/ptr/5ecc9b5c-07c1-4ec1-bd4a-2db759eff299/"


@pytest.mark.parametrize(
    ("refused", "status", "sent"),
    [
        ("GET /search/home/", 451, ["GET /search/home/"]),
        ("POST /search/home/", 400, HANDSHAKE),
        ("GET /search/", 410, [*HANDSHAKE, SEARCH, SEARCH, "GET /search/"]),
        (REPORT_VIEW, 401, [*HANDSHAKE, SEARCH, REPORT_VIEW]),
        ("agreement()", 405, ["GET /search/home/"]),
    ],
)
def test_a_4xx_on_any_kind_of_request_pauses_the_feed(
    site: FakeSite, opted_in: Settings, store: Store, refused: str, status: int, sent: list[str]
):
    """Made up: the home page, the agreement form, the reload of the search page, a report page, and the
    read-only check behind `insiderdesk senate-agreement`. Each refusal pauses; nothing follows it."""
    site.reports["5ecc9b5c-07c1-4ec1-bd4a-2db759eff299"] = raw("ptr_exchange_row.html")

    async def scenario(client: SenateEFD, http: Http):
        if refused == "agreement()":
            site.canned["GET /search/home/"] = lambda: answer(status)
            call = client.agreement()
        elif refused.endswith(" /search/home/"):
            site.canned[refused] = lambda: answer(status)
            call = client.discover(SINCE)
        else:
            await client.discover(SINCE)
            site.canned[refused] = lambda: answer(status)
            if refused == "GET /search/":
                site.csrf = "CSRFSECRET0002"  # the next search fails the CSRF check, so the page is reloaded
                call = client.discover(SINCE)
            else:
                call = client.fetch(ref_for("ptr_exchange_row.html"))
        with pytest.raises(SenateRefused) as caught:
            await call
        with pytest.raises(SenateRefused):
            await client.discover(SINCE)
        return caught.value, client.enabled()

    error, (on, why) = drive(opted_in, store, scenario)
    assert site.log == sent  # the refused request was the last one
    assert error.status == status and on is False and f"(HTTP {status})" in why
    assert store.kv_get(senate.KV_PAUSED)["status"] == status
    nothing_accepted = refused in ("GET /search/home/", "POST /search/home/", "agreement()")
    assert (store.kv_get(senate.KV_ACCEPTED) is None) == nothing_accepted


def test_a_5xx_ends_the_call_and_the_next_poll_tries_again(site: FakeSite, opted_in: Settings, store: Store):
    """Made up: a server error is not a refusal. The call fails with the HTTP layer's error, nothing is
    retried inside it, nothing is paused, and the next call sends the request again."""

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.log.clear()
        site.canned[SEARCH] = lambda: answer(503, b"Service Unavailable")
        with pytest.raises(HTTPError) as caught:
            await client.discover(SINCE)
        assert site.log == [SEARCH]
        del site.canned[SEARCH]
        assert client.enabled() == (True, "")
        return caught.value, await client.discover(SINCE), http.blocked_for(senate.DATA_URL)

    error, refs, blocked = drive(opted_in, store, scenario)
    assert error.status == 503 and not isinstance(error, SenateError) and len(refs) == 11
    assert site.log == [SEARCH, SEARCH] and store.kv_get(senate.KV_PAUSED) is None and blocked == 0


def test_a_refusal_before_any_session_exists_accepts_nothing(
    site: FakeSite, opted_in: Settings, store: Store
):
    site.canned["GET /search/home/"] = lambda: answer(403, b"<html><title>Access Denied</title></html>")

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(SenateRefused):
            await client.discover(SINCE)

    drive(opted_in, store, scenario)
    assert site.log == ["GET /search/home/"]
    assert store.kv_get(senate.KV_ACCEPTED) is None and store.kv_get(senate.KV_SESSION) is None


def test_a_home_page_whose_title_cannot_be_read_is_a_refusal_and_nothing_is_submitted(
    site: FakeSite, opted_in: Settings, store: Store
):
    """Made up: a 200 answer whose title html.unescape cannot read. A page that cannot be read is
    refused, by the read-only check behind `insiderdesk senate-agreement` and by doctor's probe alike: a
    SenateError, not a ValueError, and the agreement form is never sent."""
    site.canned["GET /search/home/"] = lambda: answer(200, UNREADABLE_TITLE)

    async def scenario(client: SenateEFD, http: Http):
        errors = []
        for call in (client.agreement, client.probe, client.accept_agreement):
            with pytest.raises(SenateError) as caught:
                await call()
            errors.append(caught.value)
        return errors

    errors = drive(opted_in, store, scenario)
    assert [type(error) for error in errors] == [SenateRefused] * 3
    assert site.log == ["GET /search/home/"] * 2  # the form is held back by the pause the refusal left
    assert store.kv_get(senate.KV_PAUSED)["status"] == 200
    assert store.kv_get(senate.KV_ACCEPTED) is None and store.kv_get(senate.KV_SESSION) is None


def test_reading_the_agreement_by_hand_lifts_a_pause(site: FakeSite, opted_in: Settings, store: Store):
    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.canned[SEARCH] = lambda: answer(429)
        with pytest.raises(SenateRefused):
            await client.discover(SINCE)
        del site.canned[SEARCH]
        assert client.enabled()[0] is False
        await client.agreement()  # what `insiderdesk senate-agreement` does
        assert client.enabled() == (True, "")
        return await client.discover(SINCE)

    assert len(drive(opted_in, store, scenario)) == 11
    assert store.kv_get(senate.KV_PAUSED) is None


def test_the_session_is_stored_and_a_new_client_needs_no_second_handshake(
    site: FakeSite, opted_in: Settings, store: Store
):
    async def scenario(client: SenateEFD, http: Http):
        return await client.discover(SINCE)

    first = drive(opted_in, store, scenario)
    assert site.log == [*HANDSHAKE, SEARCH]
    stored = store.kv_get(senate.KV_SESSION)
    assert stored["saved_at"] == iso(NOW)
    assert {cookie["name"]: cookie["domain"] for cookie in stored["cookies"]} == {
        "csrftoken": "efdsearch.senate.gov",
        "sessionid": "efdsearch.senate.gov",
        "bm_s": ".senate.gov",
    }

    site.log.clear()
    second = drive(
        opted_in, store, scenario
    )  # a new HTTP layer with an empty jar, a new client, the same store
    assert site.log == [SEARCH]
    assert second == first
    assert site.cookies(-1) == {
        "csrftoken": "CSRFSECRET0001",
        "sessionid": "SESSIONSECRET0001",
        "bm_s": "BMSECRET",
    }
    assert site.requests[-1].headers["x-csrftoken"] == "CSRFSECRET0001"
    assert site.issued == 1

    site.log.clear()
    assert drive(opted_in, None, scenario) == first  # without a store nothing is remembered: handshake again
    assert site.log == [*HANDSHAKE, SEARCH]


def test_a_stored_session_from_another_format_or_host_is_ignored(
    site: FakeSite, opted_in: Settings, store: Store
):
    store.kv_set(
        senate.KV_SESSION,
        {
            "cookies": [
                {"name": "sessionid", "value": "ELSEWHERE", "domain": "example.org", "path": "/"},
                {
                    "name": "sessionid",
                    "value": "OLD",
                    "domain": "efdsearch.senate.gov",
                    "path": "/",
                    "expires": 1,
                },
                "garbage",
            ]
        },
    )

    async def scenario(client: SenateEFD, http: Http):
        return await client.discover(SINCE)

    assert len(drive(opted_in, store, scenario)) == 11
    assert site.log == [*HANDSHAKE, SEARCH] and "cookie" not in site.requests[0].headers


def test_fetch_returns_the_parsed_report_and_names_an_unknown_id(
    site: FakeSite, opted_in: Settings, store: Store
):
    site.reports = {
        "5ecc9b5c-07c1-4ec1-bd4a-2db759eff299": raw("ptr_exchange_row.html"),
        "ec20cd93-6702-4a29-b3a6-983f4b17f365": raw("paper_scanned_4_pages.html"),
    }
    missing = dataclasses.replace(
        ref_for("ptr_exchange_row.html"),
        report_id="00000000-0000-0000-0000-000000000000",
        url="https://efdsearch.senate.gov/search/view/ptr/00000000-0000-0000-0000-000000000000/",
    )

    async def scenario(client: SenateEFD, http: Http):
        electronic = await client.fetch(ref_for("ptr_exchange_row.html"))
        scanned = await client.fetch(ref_for("paper_scanned_4_pages.html"))
        site.log.clear()
        with pytest.raises(SenateNotFound, match="no such report"):
            await client.fetch(missing)  # answered 302 to /search/, as captured for an id that does not exist
        assert site.log == ["GET /search/view/ptr/00000000-0000-0000-0000-000000000000/"]
        site.canned[site.log[0]] = lambda: answer(404, raw("not_found_404.html"))
        with pytest.raises(SenateNotFound):
            await client.fetch(missing)
        return electronic, scanned, client.enabled()

    electronic, scanned, enabled = drive(opted_in, store, scenario)
    for name, got in (("ptr_exchange_row.html", electronic), ("paper_scanned_4_pages.html", scanned)):
        as_dict = dataclasses.asdict(got)
        assert as_dict.pop("ref") == golden(name)["ref"] and as_dict == golden(name)["report"]
    assert site.requests[2].headers["referer"] == "https://efdsearch.senate.gov/search/"
    assert "x-csrftoken" not in site.requests[2].headers
    assert enabled == (True, "")  # a missing report is not a refusal
    assert (
        site.issued == 1 and store.kv_get(senate.KV_PAUSED) is None
    )  # and no reason to ask for a new session


def test_fetch_refuses_urls_that_are_not_report_pages_and_pages_that_are_not_the_report(
    site: FakeSite, opted_in: Settings, store: Store
):
    ref = ref_for("ptr_exchange_row.html")
    site.reports[ref.report_id] = raw("search_form_page.html")  # made up: a 200 that is some other eFD page

    async def scenario(client: SenateEFD, http: Http):
        for url in (
            "https://example.org/search/view/ptr/5ecc9b5c-07c1-4ec1-bd4a-2db759eff299/",
            "http://efdsearch.senate.gov/search/view/ptr/5ecc9b5c-07c1-4ec1-bd4a-2db759eff299/",
            "https://efdsearch.senate.gov/search/home/",
        ):
            with pytest.raises(SenateError, match="not an eFD report page"):
                await client.fetch(dataclasses.replace(ref, url=url))
        assert site.log == []
        with pytest.raises(SenateError, match="not an electronic PTR page"):
            await client.fetch(ref)

    drive(opted_in, store, scenario)


def test_a_csrf_failure_reloads_the_search_page_once_and_retries_once(
    site: FakeSite, opted_in: Settings, store: Store
):
    """Made up: the site stops accepting the CSRF cookie it issued. The failure page itself is a capture."""

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.log.clear()
        site.csrf = "CSRFSECRET0002"  # the search page sets it, as it was seen to do for an agreed session
        refs = await client.discover(SINCE)
        recovered = list(site.log)
        reload = site.requests[-2]
        assert "referer" not in reload.headers and "x-csrftoken" not in reload.headers
        assert site.requests[-1].headers["x-csrftoken"] == "CSRFSECRET0002"
        assert {c["name"]: c["value"] for c in store.kv_get(senate.KV_SESSION)["cookies"]}[
            "csrftoken"
        ] == "CSRFSECRET0002"

        site.log.clear()
        site.canned[SEARCH] = lambda: answer(403, raw("data_403_csrf_failed.html"))
        with pytest.raises(SenateError, match="rejected the CSRF token again") as caught:
            await client.discover(SINCE)
        return refs, recovered, caught.value, client.enabled(), http.blocked_for(senate.DATA_URL)

    refs, recovered, error, (on, why), blocked = drive(opted_in, store, scenario)
    assert len(refs) == 11 and recovered == [SEARCH, "GET /search/", SEARCH]
    assert site.log == [SEARCH, "GET /search/", SEARCH]  # one reload, one retry, then it gives up
    assert not isinstance(error, SenateRefused | AgreementRequired)
    # A second rejection pauses the feed: a new handshake would not change how the site checks CSRF.
    assert on is False and "paused until" in why and blocked == 0 and site.issued == 1
    assert store.kv_get(senate.KV_SESSION) is not None  # the session the site never rejected is kept


def test_a_csrf_failure_with_a_lapsed_session_ends_in_one_handshake(
    site: FakeSite, opted_in: Settings, store: Store
):
    """Made up: both cookies stopped working. The search page redirects to the agreement, so the handshake runs."""

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.log.clear()
        site.csrf = "CSRFSECRET0002"
        site.sessions.clear()
        return await client.discover(SINCE)

    assert len(drive(opted_in, store, scenario)) == 11
    assert site.log == [SEARCH, "GET /search/", *HANDSHAKE, SEARCH]
    assert site.cookies(-1) == {
        "csrftoken": "CSRFSECRET0002",
        "bm_s": "BMSECRET",
        "sessionid": "SESSIONSECRET0002",
    }


def poll_repeatedly(client: SenateEFD, clock: Clock, settings: Settings, polls: int) -> list[SenateError]:
    """``polls`` calls of discover, one Senate interval apart, as the bot makes them; their errors."""

    async def go() -> list[SenateError]:
        errors = []
        for _poll in range(polls):
            try:
                await client.discover(SINCE)
            except SenateError as exc:
                errors.append(exc)
            clock.now += timedelta(seconds=settings.senate_poll_seconds)
        return errors

    return go()


def test_a_csrf_check_that_keeps_failing_pauses_the_feed_after_one_submission(
    site: FakeSite, opted_in: Settings, store: Store
):
    """Made up: the site's CSRF check rejects every search (it might want the token some other way). After
    one reload and one retry the feed pauses for a day; the agreement is not submitted again on every poll,
    and the session the site never rejected is kept for the poll after the pause."""
    site.canned[SEARCH] = lambda: answer(403, raw("data_403_csrf_failed.html"))
    clock = Clock()

    async def scenario(client: SenateEFD, http: Http):
        errors = await poll_repeatedly(client, clock, opted_in, 4)
        paused = client.enabled()
        clock.now = NOW + timedelta(hours=24, seconds=1)
        errors += await poll_repeatedly(client, clock, opted_in, 4)
        return errors, paused

    errors, (on, why) = drive(opted_in, store, scenario, clock=clock)
    attempt = [SEARCH, "GET /search/", SEARCH]  # one reload and one retry, then the pause
    assert site.log == [*HANDSHAKE, *attempt, *attempt] and site.issued == 1
    assert len(errors) == 8 and type(errors[0]) is SenateError and type(errors[4]) is SenateError
    assert all(isinstance(error, SenateRefused) for error in errors[1:4] + errors[5:])
    first = str(errors[0])
    assert "rejected the CSRF token" in first and "paused until 2026-12-14T05:00:00Z" in first
    assert on is False and "rejected the CSRF token" in why and REQUEST_ID in why
    assert store.kv_get(senate.KV_PAUSED)["until"] == "2026-12-15T05:00:01Z"
    cookies = {c["name"]: c["value"] for c in store.kv_get(senate.KV_SESSION)["cookies"]}
    assert cookies["sessionid"] == "SESSIONSECRET0001"


def test_a_site_that_stops_setting_the_csrf_cookie_pauses_the_feed_after_one_submission(
    site: FakeSite, opted_in: Settings, store: Store
):
    """Made up: the site renames its CSRF cookie, so the search page never sets ``csrftoken`` again. The
    error says so (no token was rejected), and the agreement is not submitted again on every poll."""
    site.csrf_cookie = "csrftoken_v2"
    clock = Clock()

    async def scenario(client: SenateEFD, http: Http):
        errors = await poll_repeatedly(client, clock, opted_in, 4)
        clock.now = NOW + timedelta(hours=24, seconds=1)
        errors += await poll_repeatedly(client, clock, opted_in, 2)
        return errors, client.enabled()

    errors, (on, why) = drive(opted_in, store, scenario, clock=clock)
    assert site.log == [*HANDSHAKE, "GET /search/", "GET /search/"] and site.issued == 1
    assert len(errors) == 6 and type(errors[0]) is SenateError and type(errors[4]) is SenateError
    for text in (str(errors[0]), why):
        assert "did not set the csrftoken cookie" in text and "rejected" not in text
    assert on is False and "paused until 2026-12-15T05:00:01Z" in why
    assert "sessionid" in {c["name"] for c in store.kv_get(senate.KV_SESSION)["cookies"]}


def test_a_stored_session_without_the_csrf_cookie_gets_one_from_the_search_page(
    site: FakeSite, opted_in: Settings, store: Store
):
    async def scenario(client: SenateEFD, http: Http):
        return await client.discover(SINCE)

    drive(opted_in, store, scenario)
    saved = store.kv_get(senate.KV_SESSION)
    saved["cookies"] = [cookie for cookie in saved["cookies"] if cookie["name"] != "csrftoken"]
    store.kv_set(senate.KV_SESSION, saved)
    site.log.clear()

    assert len(drive(opted_in, store, scenario)) == 11
    assert site.log == ["GET /search/", SEARCH] and site.issued == 1


def test_discover_takes_a_datetime_for_a_date(site: FakeSite, opted_in: Settings, store: Store):
    async def scenario(client: SenateEFD, http: Http):
        return await client.discover(datetime(2026, 11, 13, 17, 30, tzinfo=timezone.utc))

    assert len(drive(opted_in, store, scenario)) == 11
    assert site.form(2)["submitted_start_date"] == "11/13/2026 00:00:00"


def test_a_form_that_is_not_accepted_as_verified_is_not_submitted_again(
    site: FakeSite, opted_in: Settings, store: Store
):
    """Made up: the site answers the form with the agreement page again instead of the 302 to /search/."""
    site.canned["POST /search/home/"] = lambda: answer(200, site.home_page)

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(SenateError, match="did not accept the agreement form") as caught:
            await client.discover(SINCE)
        with pytest.raises(SenateRefused):
            await client.discover(SINCE)
        return caught.value, client.enabled()

    error, (on, why) = drive(opted_in, store, scenario)
    assert site.log == HANDSHAKE
    assert not isinstance(error, SenateRefused) and on is False and "paused until" in why
    assert store.kv_get(senate.KV_ACCEPTED) is None and store.kv_get(senate.KV_SESSION) is None


def test_a_search_answer_that_is_not_json_is_not_parsed(site: FakeSite, opted_in: Settings, store: Store):
    """Made up: the data endpoint answers 200 with an eFD page instead of JSON."""
    site.canned[SEARCH] = lambda: answer(200, raw("search_form_page.html"))

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(SenateError, match="without JSON"):
            await client.discover(SINCE)

    drive(opted_in, store, scenario)
    assert site.log == [*HANDSHAKE, SEARCH]


def test_a_search_answer_nested_deeper_than_the_json_parser_goes_is_not_parsed(
    site: FakeSite, opted_in: Settings, store: Store
):
    """Made up: json.loads raises RecursionError, not ValueError, for an array nested a hundred thousand deep."""
    site.canned[SEARCH] = lambda: answer(200, b"[" * 100_000, Content_Type="application/json")

    async def scenario(client: SenateEFD, http: Http):
        with pytest.raises(SenateError, match="JSON that cannot be decoded"):
            await client.discover(SINCE)

    drive(opted_in, store, scenario)
    assert site.log == [*HANDSHAKE, SEARCH]


def test_the_home_page_of_an_agreed_session_may_redirect_and_the_text_is_still_read(
    site: FakeSite, opted_in: Settings, store: Store
):
    """Made up: what the home page answers to an agreed session was not observed. If it redirects, the text is
    read as a new visitor would see it, and the stored session is left alone."""

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.log.clear()
        answers = iter([answer(302, b"", Location="/search/")])
        site.canned["GET /search/home/"] = lambda: next(answers, None)
        return await client.agreement()

    agreement = drive(opted_in, store, scenario)
    assert agreement.sha256 == ACCEPTED_SHA256
    assert site.log == ["GET /search/home/", "GET /search/home/"]
    assert "sessionid" in site.cookies(-2) and "sessionid" not in site.cookies(-1)
    assert {cookie["name"] for cookie in store.kv_get(senate.KV_SESSION)["cookies"]} >= {
        "sessionid",
        "csrftoken",
    }


def test_two_calls_at_once_share_one_handshake(site: FakeSite, opted_in: Settings, store: Store):
    site.reports = {
        "5ecc9b5c-07c1-4ec1-bd4a-2db759eff299": raw("ptr_exchange_row.html"),
        "ec20cd93-6702-4a29-b3a6-983f4b17f365": raw("paper_scanned_4_pages.html"),
    }

    async def yielding_sleep(_seconds: float) -> None:
        await asyncio.sleep(0)  # lets the other call run while this one waits for its pacing slot

    async def scenario(client: SenateEFD, http: Http):
        return await asyncio.gather(
            client.fetch(ref_for("ptr_exchange_row.html")),
            client.fetch(ref_for("paper_scanned_4_pages.html")),
            client.discover(SINCE),
        )

    electronic, scanned, refs = drive(opted_in, store, scenario, sleep=yielding_sleep)
    assert len(electronic.rows) == 1 and scanned.paper and len(refs) == 11
    assert site.log.count("GET /search/home/") == 1 and site.log.count("POST /search/home/") == 1
    assert site.issued == 1 and len(site.log) == 5


def test_cookie_and_token_values_never_reach_the_log_or_an_error_message(
    site: FakeSite, opted_in: Settings, store: Store, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG)
    messages: list[str] = []

    async def scenario(client: SenateEFD, http: Http):
        await client.discover(SINCE)
        site.sessions.clear()
        await client.discover(SINCE)
        messages.append(repr(await client.agreement()))
        site.csrf = "CSRFSECRET0002"
        await client.discover(SINCE)
        for canned in (
            lambda: answer(403, raw("data_403_csrf_failed.html")),
            lambda: answer(403, b"<title>Access Denied</title> sessionid=SESSIONSECRET0002"),
        ):
            site.canned[SEARCH] = canned
            store.kv_delete(senate.KV_PAUSED)  # each answer is sent and read: no pause stands in the way
            with pytest.raises(SenateError) as caught:
                await client.discover(SINCE)
            messages.append(str(caught.value))
        messages.append(client.enabled()[1])

    drive(opted_in, store, scenario)
    assert any(record.name == "insiderdesk.sources.senate" for record in caplog.records)
    for text in (caplog.text, *messages):
        assert "SECRET" not in text and "x" * 64 not in text


def test_cookies_and_tokens_echoed_by_an_error_page_never_reach_bot_runs_the_log_or_the_api(
    site: FakeSite, opted_in: Settings, store: Store, caplog: pytest.LogCaptureFixture
):
    """Made up: an error page (a 502 from a proxy, say) that quotes the request back, cookies and form
    included. The first poll fails on the agreement form, the second on the search after a normal
    handshake."""
    caplog.set_level(logging.DEBUG)
    clock = Clock()

    def echo() -> httpx.Response:
        sent = site.requests[-1]  # the request being answered
        quoted = (
            f"cookie={sent.headers.get('cookie')} x-csrftoken={sent.headers.get('x-csrftoken')} "
            f"form={sent.content.decode()}"
        )
        return answer(502, quoted.encode())

    async def scenario() -> Engine:
        async with Http(opted_in, store, sleep=no_sleep) as http:
            source = SenateEFD(http, opted_in, store, now=clock)
            radar = CongressRadar(Context(opted_in, store, http, now=clock), sources=[source])
            engine = Engine(opted_in, store=store, http=http, bots={"congress": radar}, now=clock)
            site.canned["POST /search/home/"] = echo
            assert await engine.run_bot("congress") is None
            del site.canned["POST /search/home/"]
            site.canned[SEARCH] = echo
            clock.now = NOW + timedelta(minutes=16)  # the next Senate poll is due
            assert await engine.run_bot("congress") is None
            return engine

    engine = run(scenario())
    assert site.log == [*HANDSHAKE, *HANDSHAKE, SEARCH]
    echoed = site.canned[SEARCH]().text
    assert "SESSIONSECRET0001" in echoed and "CSRFSECRET0001" in echoed  # the page did quote them
    runs = store.query("SELECT error, note FROM bot_runs ORDER BY id")
    assert [run_["error"].split(":", 1)[0] for run_ in runs] == ["HTTPError", "HTTPError"]
    assert "HTTP 502 for https://efdsearch.senate.gov/search/home/" in runs[0]["error"]
    assert "HTTP 502 for https://efdsearch.senate.gov/search/report/data/" in runs[1]["error"]
    with TestClient(create_app(opted_in, store, engine), base_url="http://127.0.0.1") as client:
        overview = client.get("/api/overview?window=all").text
    assert "HTTP 502" in overview  # the error is shown, without the values it quoted
    for text in (json.dumps(runs), caplog.text, overview):
        assert "SECRET" not in text and "x" * 64 not in text
    # The stored session is kept as it was: the next run needs no handshake.
    assert {c["name"]: c["value"] for c in store.kv_get(senate.KV_SESSION)["cookies"]}["sessionid"] == (
        "SESSIONSECRET0001"
    )


# --- the real site ----------------------------------------------------------------------------------
LIVE_OPT_IN = os.environ.get("SENATE_EFD_ACCEPT_AGREEMENT", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
    "y",
}


@pytest.mark.live
@pytest.mark.skipif(
    not LIVE_OPT_IN,
    reason="needs SENATE_EFD_ACCEPT_AGREEMENT=true in the environment: the operator's own acceptance of the eFD agreement",
)
def test_live_search_and_one_report(tmp_path: Path):
    """Against efdsearch.senate.gov itself: a handful of requests, only with the operator's opt-in."""
    settings = Settings.load(dict(os.environ), use_files=False)
    settings.db_path = tmp_path / "live.db"
    store = Store(settings.db_path)

    async def go():
        async with Http(settings, store) as http:
            client = SenateEFD(http, settings, store)
            refs = await client.discover((datetime.now(timezone.utc) - timedelta(days=30)).date())
            electronic = next((ref for ref in refs if not ref.paper), None)
            return refs, await client.fetch(electronic) if electronic else None

    try:
        refs, fetched = run(go())
    finally:
        store.close()
    assert all(ref.source == SRC_SENATE and ref.filing_date for ref in refs)
    assert len({ref.report_id for ref in refs}) == len(refs)
    if fetched is not None:
        assert fetched.filed_precision == "minute" and fetched.filed_at
        assert fetched.extra["stated_total"] == len(fetched.rows)
        assert fetched.warnings == []


def test_the_pause_sentence_ends_with_the_command_and_what_it_needs(tmp_path, monkeypatch):
    """The command that lifts a pause comes last, so what it needs (--db, INSIDERDESK_HOME) closes the
    sentence: never "... set as it is for this desk tests access"."""
    from insiderdesk import config as config_module
    from insiderdesk.sources import senate as senate_module

    pause = {"until": "2026-12-15T22:00:00Z", "reason": "the site refused a request (HTTP 403)"}
    for command in (
        "`insiderdesk senate-agreement`",
        "`.venv/bin/insiderdesk senate-agreement` in the project folder, with --db and the full path of the database "
        "this desk uses, and with INSIDERDESK_HOME set as it is for this desk",
    ):
        monkeypatch.setattr(senate_module, "_agreement_command", lambda settings, command=command: command)
        source = senate_module.SenateEFD.__new__(senate_module.SenateEFD)
        source.settings = config_module.Settings.load({}, use_files=False)
        assert source._pause_reason(pause) == (
            "Senate feed is paused until 2026-12-15T22:00:00Z: the site refused a request (HTTP 403). Nothing is "
            "sent to efdsearch.senate.gov before then. To test access, and lift the pause if the site answers, "
            f"run {command}."
        )
