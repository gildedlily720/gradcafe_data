from __future__ import annotations

import pytest

from insiderdesk.sources.ptr import clean_ticker, normalize_owner, parse_amount


@pytest.mark.parametrize(
    "text, expected",
    [
        ("$1,001 - $15,000", (1001.0, 15000.0)),
        ("$15,001 - $50,000", (15001.0, 50000.0)),
        ("$1,000,001 - $5,000,000", (1000001.0, 5000000.0)),
        ("$25,000,001 - $50,000,000", (25000001.0, 50000000.0)),
        ("Over $50,000,000", (50000001.0, None)),
        ("over  $1,000,000", (1000001.0, None)),
        ("$50,000,001 +", (50000001.0, None)),
        ("$1,001 -\n$15,000", (1001.0, 15000.0)),  # PDF text wraps inside the cell
        ("$1,001 – $15,000", (1001.0, 15000.0)),  # en dash
        ("$1,234.56", (1234.56, 1234.56)),
        ("", (None, None)),
        (None, (None, None)),
        ("None", (None, None)),
        ("$50,000 - $1,001", (None, None)),  # inverted: refuse rather than guess
    ],
)
def test_parse_amount(text, expected):
    assert parse_amount(text) == expected


@pytest.mark.parametrize(
    "text, blank_self, expected",
    [
        ("Self", False, "self"),
        ("Spouse", False, "spouse"),
        ("SP", False, "spouse"),
        ("JT", False, "joint"),
        ("Joint", False, "joint"),
        ("DC", False, "child"),
        ("Child", False, "child"),
        ("Dependent  Child", False, "child"),
        ("", True, "self"),
        (None, True, "self"),
        ("", False, None),
        ("Trustee", False, None),
    ],
)
def test_normalize_owner(text, blank_self, expected):
    assert normalize_owner(text, blank_means_self=blank_self) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("msft", "MSFT"),
        (" BRK.B ", "BRK.B"),
        ("BRK/B", "BRK/B"),
        ("BF-B", "BF-B"),
        ("FWONK", "FWONK"),
        ("--", None),
        ("", None),
        (None, None),
        ("N/A", None),
        ("NOT A TICKER", None),
        ("12345", None),
        ("TOOLONGSYM", None),
    ],
)
def test_clean_ticker(text, expected):
    assert clean_ticker(text) == expected
