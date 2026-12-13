"""The ownership-XML parser and the helpers that classify reporting owners.

Every document used here is synthetic: the files under ``tests/fixtures/sec/form4`` and the snippets
built in this module were written by hand from the published ownership schema. Nothing was
downloaded, so these tests prove the parser against the documented format, not against EDGAR.
"""

from __future__ import annotations

import re

import pytest

from helpers import FIXTURES
from insiderdesk.sources import form4_xml
from insiderdesk.sources.form4_xml import (
    ROLE_ORDER,
    TABLE_DERIVATIVE,
    TABLE_NON_DERIVATIVE,
    Form4Doc,
    Form4Error,
    Form4Holding,
    Form4Row,
    ReportingOwner,
    best_role,
    clean_symbol,
    footnote_text,
    is_entity_name,
    parse_form4,
    role_class,
    role_title,
)

FORM4 = FIXTURES / "sec" / "form4"
FIXTURE_FILES = sorted(FORM4.glob("*.xml"))
SYNTHETIC = "<!-- SYNTHETIC fixture written for insiderdesk tests. Not a real SEC filing. -->"
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


# --- builders for small synthetic documents ---------------------------------------------------------
HEAD = (
    "<schemaVersion>X0508</schemaVersion><documentType>4</documentType>"
    "<periodOfReport>2026-12-09</periodOfReport>"
)
ISSUER = (
    "<issuer><issuerCik>0000999001</issuerCik><issuerName>Example Robotics Inc</issuerName>"
    "<issuerTradingSymbol>EXRB</issuerTradingSymbol></issuer>"
)


def owner_xml(cik: str | None = "0000999101", name: str = "DOE JANE Q", relationship: str = "") -> str:
    cik_xml = f"<rptOwnerCik>{cik}</rptOwnerCik>" if cik is not None else ""
    return (
        f"<reportingOwner><reportingOwnerId>{cik_xml}<rptOwnerName>{name}</rptOwnerName></reportingOwnerId>"
        f"<reportingOwnerRelationship>{relationship}</reportingOwnerRelationship></reportingOwner>"
    )


def document(body: str = "", *, head: str = HEAD, issuer: str = ISSUER, owners: str | None = None) -> str:
    owners = owner_xml(relationship="<isDirector>1</isDirector>") if owners is None else owners
    return f'<?xml version="1.0"?>\n<ownershipDocument>{head}{issuer}{owners}{body}</ownershipDocument>'


def v(tag: str, text: str, note: str = "") -> str:
    """``<tag><value>text</value></tag>``, optionally with a footnote reference."""
    reference = f'<footnoteId id="{note}"/>' if note else ""
    return f"<{tag}><value>{text}</value>{reference}</{tag}>"


def transaction(
    *,
    code: str | None = "P",
    shares: str = "1000",
    price: str = "10.00",
    acquired: str = "A",
    date: str = "2026-12-09",
    after: str = "5000",
    tag: str = "nonDerivativeTransaction",
    title: str = "Common Stock",
    extra: str = "",
) -> str:
    code_xml = f"<transactionCode>{code}</transactionCode>" if code is not None else ""
    return (
        f"<{tag}>{v('securityTitle', title)}{v('transactionDate', date)}"
        f"<transactionCoding><transactionFormType>4</transactionFormType>{code_xml}"
        "<equitySwapInvolved>0</equitySwapInvolved></transactionCoding>"
        f"<transactionAmounts>{v('transactionShares', shares)}{v('transactionPricePerShare', price)}"
        f"{v('transactionAcquiredDisposedCode', acquired)}</transactionAmounts>"
        f"<postTransactionAmounts>{v('sharesOwnedFollowingTransaction', after)}</postTransactionAmounts>"
        f"<ownershipNature>{v('directOrIndirectOwnership', 'D')}</ownershipNature>{extra}</{tag}>"
    )


def non_derivative(*rows: str) -> str:
    return f"<nonDerivativeTable>{''.join(rows)}</nonDerivativeTable>"


def derivative(*rows: str) -> str:
    return f"<derivativeTable>{''.join(rows)}</derivativeTable>"


def first_row(**fields: str | None) -> Form4Row:
    return parse_form4(document(non_derivative(transaction(**fields)))).rows[0]


# --- the fixtures themselves ------------------------------------------------------------------------
def test_there_are_enough_fixtures() -> None:
    assert len(FIXTURE_FILES) >= 16


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.name)
def test_fixture_is_marked_synthetic_and_carries_no_personal_data(path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("<?xml")
    assert lines[1] == SYNTHETIC
    assert not EMAIL.search("\n".join(lines))
    doc = parse_form4(path.read_bytes())
    assert doc.issuer_cik.startswith("0000999")
    assert all(owner.cik.startswith("0000999") for owner in doc.owners)
    assert doc.issuer_name.startswith("Example ")


def test_manifest_lists_every_fixture_once_and_says_they_are_synthetic() -> None:
    manifest = (FORM4 / "MANIFEST.md").read_text(encoding="utf-8")
    listed = re.findall(r"^\| `([^`]+\.xml)` \| \S", manifest, flags=re.M)
    assert sorted(listed) == [p.name for p in FIXTURE_FILES]
    assert "SYNTHETIC" in manifest and "None of them is" in manifest
    assert not EMAIL.search(manifest)


# file -> (document type, owners, codes of the rows in seq order, holdings, 10b5-1 box, symbol)
SHAPES = {
    "amendment_adds_purchase.xml": ("4/A", 1, "PP", 0, False, "EXRB"),
    "amendment_repeats_purchase.xml": ("4/A", 1, "P", 0, False, "EXRB"),
    "ceo_single_purchase.xml": ("4", 1, "P", 0, False, "EXRB"),
    "code_p_disposed.xml": ("4", 1, "P", 0, False, "EXRG"),
    "director_indirect_trust.xml": ("4", 1, "P", 1, False, "EXBK"),
    "gift.xml": ("4", 1, "G", 0, False, "EXRB"),
    "grant_and_tax_withholding.xml": ("4", 1, "AF", 0, False, "EXRB"),
    "holdings_only.xml": ("4", 1, "", 3, False, "EXBK"),
    "joint_filers_entities.xml": ("4", 3, "P", 0, False, "EXBI"),
    "mixed_grant_and_purchase.xml": ("4", 1, "AP", 0, False, "EXSW"),
    "multi_row_weighted_average.xml": ("4", 1, "PPP", 0, False, "EXBI"),
    "officer_title_see_remarks.xml": ("4", 1, "P", 0, False, "EXSM"),
    "old_schema_no_aff10b5.xml": ("4", 1, "P", 0, None, "EXSM"),
    "option_exercise_same_day_sale.xml": ("4", 1, "MSM", 0, False, "EXSM"),
    "purchase_10b5_1_box.xml": ("4", 1, "P", 0, True, "EXBK"),
    "purchase_below_threshold.xml": ("4", 1, "P", 0, False, "EXEP"),
    "purchase_footnote_negates_10b5_1.xml": ("4", 1, "P", 0, False, "EXRG"),
    "purchase_footnote_only_price.xml": ("4", 1, "P", 0, False, "EXRG"),
    "purchase_private_placement_footnote.xml": ("4", 1, "P", 0, False, "EXBI"),
    "purchase_underwritten_offering_footnote.xml": ("4", 1, "P", 0, False, "EXEP"),
    "sale_10b5_1_box.xml": ("4", 1, "SS", 0, True, "EXSW"),
    "ticker_none.xml": ("4", 1, "P", 0, False, None),
}


def test_every_fixture_has_an_expected_shape() -> None:
    assert sorted(SHAPES) == [p.name for p in FIXTURE_FILES]


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_fixture_shape(name: str) -> None:
    document_type, owners, codes, holdings, box, symbol = SHAPES[name]
    doc = parse_form4((FORM4 / name).read_bytes())
    assert doc.document_type == document_type
    assert len(doc.owners) == owners
    assert "".join(row.code for row in doc.rows) == codes
    assert [row.seq for row in doc.rows] == list(range(1, len(codes) + 1))
    assert len(doc.holdings) == holdings
    assert doc.aff10b5_one is box
    assert doc.issuer_symbol == symbol


def test_single_purchase_reads_every_field() -> None:
    doc = parse_form4((FORM4 / "ceo_single_purchase.xml").read_bytes())
    assert doc == Form4Doc(
        schema_version="X0508",
        document_type="4",
        period_of_report="2026-12-09",
        date_of_original_submission=None,
        not_subject_to_section16=False,
        aff10b5_one=False,
        issuer_cik="0000999001",
        issuer_name="Example Robotics Inc",
        issuer_symbol="EXRB",
        owners=[
            ReportingOwner(
                cik="0000999101",
                name="QUILLFEATHER MARTA J",
                is_director=True,
                is_officer=True,
                is_ten_percent_owner=False,
                is_other=False,
                officer_title="President and Chief Executive Officer",
                other_text=None,
            )
        ],
        rows=[
            Form4Row(
                seq=1,
                table=TABLE_NON_DERIVATIVE,
                security_title="Common Stock",
                tx_date="2026-12-09",
                deemed_execution_date=None,
                form_type="4",
                code="P",
                equity_swap=False,
                timeliness="",
                shares=10000.0,
                price=25.5,
                acquired_disposed="A",
                shares_after=110000.0,
                value_after=None,
                ownership="D",
                nature_of_ownership=None,
            )
        ],
        holdings=[],
        footnotes={},
        remarks="",
        signatures=[{"name": "/s/ Marta J. Quillfeather", "date": "2026-12-10"}],
    )


def test_amendment_carries_the_date_of_the_original() -> None:
    doc = parse_form4((FORM4 / "amendment_adds_purchase.xml").read_bytes())
    assert doc.document_type == "4/A"
    assert doc.date_of_original_submission == "2026-12-10"
    assert [(row.tx_date, row.shares, row.price) for row in doc.rows] == [
        ("2026-12-09", 10000.0, 25.5),
        ("2026-12-10", 4000.0, 25.8),
    ]


def test_derivative_row_follows_the_non_derivative_rows_and_keeps_its_own_fields() -> None:
    doc = parse_form4((FORM4 / "option_exercise_same_day_sale.xml").read_bytes())
    assert [(row.seq, row.table, row.code) for row in doc.rows] == [
        (1, TABLE_NON_DERIVATIVE, "M"),
        (2, TABLE_NON_DERIVATIVE, "S"),
        (3, TABLE_DERIVATIVE, "M"),
    ]
    option = doc.rows[2]
    assert option.security_title == "Stock Option (Right to Buy)"
    assert option.conversion_price == 8.25
    assert option.exercise_date is None  # the cell holds only a footnote reference
    assert option.expiration_date == "2031-03-01"
    assert (option.underlying_title, option.underlying_shares) == ("Common Stock", 5000.0)
    assert (option.shares, option.price, option.acquired_disposed) == (5000.0, 0.0, "D")
    assert option.shares_after == 15000.0
    assert option.footnote_ids == ["F2"]
    stock = doc.rows[0]
    assert (stock.conversion_price, stock.exercise_date, stock.expiration_date) == (None, None, None)
    assert (stock.underlying_title, stock.underlying_shares) == (None, None)


def test_rows_are_numbered_non_derivative_first_even_when_the_tables_are_swapped() -> None:
    body = derivative(
        transaction(code="M", tag="derivativeTransaction", title="Stock Option")
    ) + non_derivative(transaction(code="S", date="2026-12-08"), transaction(code="P", date="2026-12-09"))
    rows = parse_form4(document(body)).rows
    assert [(row.seq, row.table, row.code) for row in rows] == [
        (1, TABLE_NON_DERIVATIVE, "S"),
        (2, TABLE_NON_DERIVATIVE, "P"),
        (3, TABLE_DERIVATIVE, "M"),
    ]


def test_holdings_of_both_tables() -> None:
    doc = parse_form4((FORM4 / "holdings_only.xml").read_bytes())
    assert doc.rows == []
    assert doc.holdings == [
        Form4Holding(TABLE_NON_DERIVATIVE, "Common Stock", 12000.0, None, "D", None, []),
        Form4Holding(TABLE_NON_DERIVATIVE, "Common Stock", 3000.0, None, "I", "By Spouse", []),
        Form4Holding(TABLE_DERIVATIVE, "Stock Option (Right to Buy)", 4000.0, None, "D", None, ["F1"]),
    ]
    assert doc.remarks == "This form reports holdings only."


def test_securities_reported_by_value() -> None:
    holding = (
        f"<nonDerivativeHolding>{v('securityTitle', '5% Notes due 2030')}<postTransactionAmounts>"
        f"{v('valueOwnedFollowingTransaction', '250,000')}</postTransactionAmounts>"
        f"<ownershipNature>{v('directOrIndirectOwnership', 'D')}</ownershipNature></nonDerivativeHolding>"
    )
    row = transaction().replace(
        v("sharesOwnedFollowingTransaction", "5000"), v("valueOwnedFollowingTransaction", "75000")
    )
    doc = parse_form4(document(non_derivative(row, holding)))
    assert (doc.rows[0].shares_after, doc.rows[0].value_after) == (None, 75000.0)
    assert (doc.holdings[0].shares, doc.holdings[0].value) == (None, 250000.0)


def test_joint_filers_keep_document_order() -> None:
    doc = parse_form4((FORM4 / "joint_filers_entities.xml").read_bytes())
    assert [(o.cik, o.name) for o in doc.owners] == [
        ("0000999120", "Example Ventures Fund II, L.P."),
        ("0000999121", "Example Ventures GP LLC"),
        ("0000999122", "Example Capital Management Inc"),
    ]
    assert all(o.is_ten_percent_owner and not o.is_officer and not o.is_director for o in doc.owners)
    assert [s["date"] for s in doc.signatures] == ["2026-12-11"] * 3


# --- footnotes --------------------------------------------------------------------------------------
def test_footnote_texts_are_collapsed_to_one_line() -> None:
    doc = parse_form4((FORM4 / "multi_row_weighted_average.xml").read_bytes())
    assert sorted(doc.footnotes) == ["F1", "F2", "F3"]
    for text in doc.footnotes.values():
        assert "\n" not in text and "  " not in text
    assert doc.footnotes["F1"].startswith("The price reported in Column 4 is a weighted average price. These")
    assert doc.footnotes["F1"].endswith("within the range set forth in this footnote.")
    assert [row.footnote_ids for row in doc.rows] == [["F1"], ["F2"], ["F3"]]
    assert footnote_text(doc, doc.rows[1]) == doc.footnotes["F2"]


def test_footnote_ids_are_collected_in_document_order_without_repeats() -> None:
    row = (
        "<nonDerivativeTransaction>"
        + v("securityTitle", "Common Stock")
        + v("transactionDate", "2026-12-09", note="F2")
        + "<transactionCoding><transactionCode>P</transactionCode></transactionCoding>"
        + "<transactionAmounts>"
        + v("transactionShares", "100", note="F1")
        + v("transactionPricePerShare", "10", note="F2")
        + v("transactionAcquiredDisposedCode", "A")
        + "</transactionAmounts>"
        + f"<postTransactionAmounts>{v('sharesOwnedFollowingTransaction', '600', note='F3')}</postTransactionAmounts>"
        + f"<ownershipNature>{v('directOrIndirectOwnership', 'I')}{v('natureOfOwnership', 'By LLC', note='F9')}"
        + "</ownershipNature></nonDerivativeTransaction>"
    )
    notes = (
        '<footnotes><footnote id="F1">About the   shares.</footnote>'
        '<footnote id="F2">About the\n price.</footnote><footnote id="F3">About the holding.</footnote>'
        '<footnote id="F4">Nobody refers to this one.</footnote></footnotes>'
    )
    doc = parse_form4(document(non_derivative(row) + notes))
    parsed = doc.rows[0]
    assert parsed.footnote_ids == ["F2", "F1", "F3", "F9"]
    # The amount-owned and ownership-form columns describe the holding, not the transaction.
    assert parsed.tx_footnote_ids == ["F2", "F1"]
    # One line per footnote, in the row's order; F9 has no text and is skipped.
    assert footnote_text(doc, parsed) == "About the price.\nAbout the shares.\nAbout the holding."
    assert doc.footnotes["F4"] == "Nobody refers to this one."


def test_footnote_ids_are_read_without_surrounding_spaces() -> None:
    row = transaction().replace(v("transactionShares", "1000"), v("transactionShares", "1000", note=" F1 "))
    notes = '<footnotes><footnote id=" F1 ">Purchased in the open market.</footnote></footnotes>'
    doc = parse_form4(document(non_derivative(row) + notes))
    assert doc.rows[0].footnote_ids == doc.rows[0].tx_footnote_ids == ["F1"]
    assert footnote_text(doc, doc.rows[0]) == "Purchased in the open market."


def test_stray_markup_inside_a_footnote_or_the_remarks_keeps_all_of_its_text() -> None:
    body = (
        non_derivative(transaction())
        + '<footnotes><footnote id="F1">Purchased in the <b>open market</b> on Nasdaq.</footnote></footnotes>'
        + "<remarks>Exhibit 24 - <i>Power of Attorney</i></remarks>"
    )
    doc = parse_form4(document(body))
    # the text of an element is all the text inside it, as XPath reads it
    assert doc.footnotes["F1"] == "Purchased in the open market on Nasdaq."
    assert doc.remarks == "Exhibit 24 - Power of Attorney"


def test_row_without_footnotes_has_empty_text() -> None:
    doc = parse_form4((FORM4 / "ceo_single_purchase.xml").read_bytes())
    assert footnote_text(doc, doc.rows[0]) == ""


# --- tolerance --------------------------------------------------------------------------------------
def test_bom_leading_whitespace_and_encoding_declaration() -> None:
    xml = document(non_derivative(transaction())).replace(
        '<?xml version="1.0"?>', '<?xml version="1.0" encoding="UTF-8"?>'
    )
    from_bytes = parse_form4(b"\xef\xbb\xbf \r\n\t" + xml.encode("utf-8"))
    from_text = parse_form4("﻿\n  " + xml)
    assert from_bytes == from_text
    assert from_bytes.rows[0].shares == 1000.0


def test_bytes_like_input_is_read_like_bytes() -> None:
    data = document(non_derivative(transaction())).encode("utf-8")
    expected = parse_form4(data)
    assert parse_form4(bytearray(data)) == expected
    assert parse_form4(memoryview(data)) == expected


def test_wrapper_tag_inside_the_document_is_not_mistaken_for_the_submission_wrapper() -> None:
    # Only an <XML> tag before the root opens the complete-submission wrapper.
    remarks = "<remarks><![CDATA[Exhibit list: <XML> attachments follow.]]></remarks>"
    doc = parse_form4(document(non_derivative(transaction()) + remarks))
    assert doc.remarks == "Exhibit list: <XML> attachments follow."
    assert len(doc.rows) == 1


def test_non_ascii_text_survives() -> None:
    xml = document(owners=owner_xml(name="NUÑEZ-GARCÍA ZOË", relationship="<isDirector>1</isDirector>"))
    xml = xml.replace('<?xml version="1.0"?>', '<?xml version="1.0" encoding="ISO-8859-1"?>')
    assert parse_form4(xml.encode("iso-8859-1")).owners[0].name == "NUÑEZ-GARCÍA ZOË"


def test_minimal_document_reads_with_defaults() -> None:
    doc = parse_form4(
        "<ownershipDocument><issuer><issuerCik>999001</issuerCik></issuer>"
        "<reportingOwner><reportingOwnerId><rptOwnerCik>999101</rptOwnerCik></reportingOwnerId>"
        "</reportingOwner></ownershipDocument>"
    )
    assert doc == Form4Doc(
        schema_version=None,
        document_type="",
        period_of_report=None,
        date_of_original_submission=None,
        not_subject_to_section16=False,
        aff10b5_one=None,
        issuer_cik="0000999001",
        issuer_name="",
        issuer_symbol=None,
        owners=[ReportingOwner(cik="0000999101", name="")],
    )


def test_row_with_every_optional_part_missing() -> None:
    doc = parse_form4(document(non_derivative("<nonDerivativeTransaction/>")))
    assert doc.rows == [
        Form4Row(
            seq=1,
            table=TABLE_NON_DERIVATIVE,
            security_title="",
            tx_date=None,
            deemed_execution_date=None,
            form_type=None,
            code="",
            equity_swap=False,
            timeliness="",
            shares=None,
            price=None,
            acquired_disposed=None,
            shares_after=None,
            value_after=None,
            ownership=None,
            nature_of_ownership=None,
        )
    ]


def test_empty_value_elements_read_as_missing() -> None:
    row = (
        "<nonDerivativeTransaction><securityTitle><value/></securityTitle><transactionDate><value></value>"
        "</transactionDate><transactionCoding><transactionCode></transactionCode></transactionCoding>"
        "<transactionAmounts><transactionShares><value/></transactionShares><transactionPricePerShare>"
        "<value>   </value></transactionPricePerShare></transactionAmounts></nonDerivativeTransaction>"
    )
    parsed = parse_form4(document(non_derivative(row))).rows[0]
    assert (parsed.security_title, parsed.tx_date, parsed.code) == ("", None, "")
    assert (parsed.shares, parsed.price) == (None, None)


def test_row_without_a_code_and_code_in_lower_case() -> None:
    assert first_row(code=None).code == ""
    assert first_row(code="p").code == "P"
    assert first_row(code=" s ").code == "S"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("10000", 10000.0),
        ("10,000", 10000.0),
        ("1,234,567.50", 1234567.5),
        ("0.5", 0.5),
        (".5", 0.5),
        ("5.", 5.0),
        (" 12.5 ", 12.5),
        ("+7", 7.0),
        ("-100", -100.0),  # read as written; the rules decide that a negative count is unusable
        ("0", 0.0),
        ("1,00", None),  # separators in the wrong place: not guessed
        ("10,0000", None),
        ("1.000,50", None),
        ("1e5", None),
        ("NaN", None),
        ("Infinity", None),
        ("1" + "0" * 400, None),  # plain digits, but too large for a float: overflows to infinity
        ("$5", None),
        ("five", None),
        ("", None),
    ],
)
def test_numbers(text: str, expected: float | None) -> None:
    row = first_row(shares=text, price=text, after=text)
    assert row.shares == expected
    assert row.price == expected
    assert row.shares_after == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1", True),
        ("0", False),
        ("true", True),
        ("false", False),
        ("TRUE", True),
        ("False", False),
        (" 1 ", True),
        ("yes", False),
        ("", False),
    ],
)
def test_relationship_flags(text: str, expected: bool) -> None:
    relationship = (
        f"<isDirector>{text}</isDirector><isOfficer>{text}</isOfficer>"
        f"<isTenPercentOwner>{text}</isTenPercentOwner><isOther>{text}</isOther>"
    )
    owner = parse_form4(document(owners=owner_xml(relationship=relationship))).owners[0]
    assert (owner.is_director, owner.is_officer, owner.is_ten_percent_owner, owner.is_other) == (
        expected,
    ) * 4


def test_officer_title_and_other_text_are_read() -> None:
    relationship = (
        "<isOfficer>1</isOfficer><officerTitle> EVP &amp; CFO </officerTitle>"
        "<isOther>1</isOther><otherText>Member of a 13(d) group</otherText>"
    )
    owner = parse_form4(document(owners=owner_xml(relationship=relationship))).owners[0]
    assert (owner.officer_title, owner.other_text) == ("EVP & CFO", "Member of a 13(d) group")
    group_member = owner_xml(
        relationship="<isOther>1</isOther><otherText>Member of a 13(d) group</otherText>"
    )
    assert role_title(parse_form4(document(owners=group_member)).owners[0]) == "Member of a 13(d) group"


@pytest.mark.parametrize(
    ("element", "expected"),
    [
        ("<aff10b5One>1</aff10b5One>", True),
        ("<aff10b5One>true</aff10b5One>", True),
        ("<aff10b5One>True</aff10b5One>", True),
        ("<aff10b5One>0</aff10b5One>", False),
        ("<aff10b5One>FALSE</aff10b5One>", False),
        ("<aff10b5One></aff10b5One>", None),
        ("<aff10b5One>maybe</aff10b5One>", None),
        ("", None),  # documents older than the 2023 schema have no such element
    ],
)
def test_10b5_1_box_is_three_valued(element: str, expected: bool | None) -> None:
    assert parse_form4(document(element)).aff10b5_one is expected


def test_not_subject_to_section_16_and_equity_swap_flags() -> None:
    head = HEAD + "<notSubjectToSection16>true</notSubjectToSection16>"
    row = transaction().replace("<equitySwapInvolved>0<", "<equitySwapInvolved>1<")
    doc = parse_form4(document(non_derivative(row), head=head))
    assert doc.not_subject_to_section16 is True
    assert doc.rows[0].equity_swap is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-12-09", "2026-12-09"),
        ("2026-12-09-05:00", "2026-12-09"),
        ("2026-12-09T16:30:00", "2026-12-09"),
        ("12/09/2026", None),
        ("2026-13-45", None),
        ("soon", None),
        ("", None),
    ],
)
def test_dates(text: str, expected: str | None) -> None:
    doc = parse_form4(
        document(non_derivative(transaction(date=text)), head=f"<periodOfReport>{text}</periodOfReport>")
    )
    assert doc.period_of_report == expected
    assert doc.rows[0].tx_date == expected


@pytest.mark.parametrize(("text", "expected"), [("", ""), ("E", "E"), ("L", "L"), ("l", "L"), ("late", "")])
def test_timeliness(text: str, expected: str) -> None:
    extra = f"<transactionTimeliness><value>{text}</value></transactionTimeliness>"
    assert first_row(extra=extra).timeliness == expected


def test_deemed_execution_date_and_ownership_nature() -> None:
    extra = v("deemedExecutionDate", "2026-12-08")
    row = transaction(extra=extra).replace(
        v("directOrIndirectOwnership", "D"),
        v("directOrIndirectOwnership", "i") + v("natureOfOwnership", "By  Family\n Trust"),
    )
    parsed = parse_form4(document(non_derivative(row))).rows[0]
    assert parsed.deemed_execution_date == "2026-12-08"
    assert (parsed.ownership, parsed.nature_of_ownership) == ("I", "By Family Trust")


@pytest.mark.parametrize(
    ("filed", "expected"), [("4", "4"), ("4/A", "4/A"), ("4/a", "4/A"), ("5", "5"), ("3/A", "3/A")]
)
def test_document_type_is_reported_as_filed(filed: str, expected: str) -> None:
    head = f"<documentType>{filed}</documentType>"
    assert parse_form4(document(head=head)).document_type == expected


def test_ciks_are_zero_padded_to_ten_digits() -> None:
    issuer = "<issuer><issuerCik> 999001 </issuerCik></issuer>"
    doc = parse_form4(document(issuer=issuer, owners=owner_xml(cik="999101")))
    assert (doc.issuer_cik, doc.owners[0].cik) == ("0000999001", "0000999101")


def test_namespaced_document_is_tolerated() -> None:
    xml = document(non_derivative(transaction())).replace(
        "<ownershipDocument>", '<ownershipDocument xmlns="http://www.example.org/ownership">'
    )
    doc = parse_form4(xml)
    assert doc.issuer_cik == "0000999001"
    assert doc.rows[0].code == "P"


def test_document_inside_a_complete_submission_text_file() -> None:
    wrapped = (
        "<SEC-DOCUMENT>0000999001-26-000001.txt : 20261210\n<DOCUMENT>\n<TYPE>4\n<SEQUENCE>1\n"
        "<FILENAME>form4.xml\n<TEXT>\n<XML>\n"
        + document(non_derivative(transaction()))
        + "\n</XML>\n</TEXT>\n"
        "</DOCUMENT>\n</SEC-DOCUMENT>\n"
    )
    for data in (wrapped, wrapped.encode("utf-8")):
        doc = parse_form4(data)
        assert (doc.issuer_cik, len(doc.rows)) == ("0000999001", 1)


def test_remarks_are_collapsed_and_signatures_listed() -> None:
    body = (
        "<remarks>  Exhibit 24:\n   Power of Attorney  </remarks>"
        "<ownerSignature><signatureName>/s/ Jane Q. Doe</signatureName><signatureDate>2026-12-10</signatureDate>"
        "</ownerSignature><ownerSignature><signatureName>/s/ Attorney-in-Fact</signatureName></ownerSignature>"
    )
    doc = parse_form4(document(body))
    assert doc.remarks == "Exhibit 24: Power of Attorney"
    assert doc.signatures == [
        {"name": "/s/ Jane Q. Doe", "date": "2026-12-10"},
        {"name": "/s/ Attorney-in-Fact", "date": None},
    ]


# --- malformed input --------------------------------------------------------------------------------
ENTITY_BOMB = (
    '<?xml version="1.0"?><!DOCTYPE ownershipDocument [<!ENTITY a "aaaaaaaaaa">'
    '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><ownershipDocument><issuer><issuerCik>&b;</issuerCik></issuer>'
    "</ownershipDocument>"
)
# Digits that str.isdigit() accepts but a CIK never uses ("999001" written in other scripts).
FULL_WIDTH_CIK = "\uff19\uff19\uff19\uff10\uff10\uff11"
ARABIC_INDIC_CIK = "\u0669\u0669\u0669\u0660\u0660\u0661"
EXTERNAL_ENTITY = (
    '<?xml version="1.0"?><!DOCTYPE ownershipDocument [<!ENTITY x SYSTEM "file:///nonexistent">]>'
    "<ownershipDocument><issuer><issuerCik>&x;</issuerCik></issuer></ownershipDocument>"
)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"", "not well-formed"),
        (b"   \n ", "not well-formed"),
        ("", "not well-formed"),
        (b"Too many requests. Please slow down.", "not well-formed"),
        (b"<ownershipDocument><issuer><issuerCik>999001</issuerCik>", "not well-formed"),
        (b"\x00\x01\x02\xff", "not well-formed"),
        (b"<html><body>Not Found</body></html>", "root element is <html>"),
        ("<edgarSubmission><issuer><issuerCik>999001</issuerCik></issuer></edgarSubmission>", "root element"),
        (document(issuer="<issuer><issuerName>Example Robotics Inc</issuerName></issuer>"), "issuer CIK"),
        (document(issuer="<issuer><issuerCik>ABC123</issuerCik></issuer>"), "issuer CIK"),
        (document(issuer="<issuer><issuerCik>12345678901</issuerCik></issuer>"), "issuer CIK"),
        (document(issuer=f"<issuer><issuerCik>{FULL_WIDTH_CIK}</issuerCik></issuer>"), "issuer CIK"),
        (document(issuer=f"<issuer><issuerCik>{ARABIC_INDIC_CIK}</issuerCik></issuer>"), "issuer CIK"),
        (document(issuer=""), "issuer CIK"),
        (document(owners=""), "no reporting owner"),
        (document(owners=owner_xml(cik=None)), "reporting owner has no usable CIK"),
        (document(owners=owner_xml() + owner_xml(cik="not-a-cik")), "reporting owner has no usable CIK"),
        (ENTITY_BOMB, "not well-formed"),
        (EXTERNAL_ENTITY, "not well-formed"),
        (None, "bytes or str"),
        (12345, "bytes or str"),
    ],
)
def test_malformed_input_raises_form4_error(data, message: str) -> None:
    with pytest.raises(Form4Error, match=re.escape(message)):
        parse_form4(data)


def test_form4_error_is_a_value_error() -> None:
    assert issubclass(Form4Error, ValueError)


def test_oversized_document_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    xml = document(non_derivative(transaction()))
    monkeypatch.setattr(form4_xml, "MAX_DOCUMENT_BYTES", len(xml) - 1)
    with pytest.raises(Form4Error, match="larger than"):
        parse_form4(xml)
    monkeypatch.setattr(form4_xml, "MAX_DOCUMENT_BYTES", len(xml))
    assert parse_form4(xml).issuer_cik == "0000999001"


# --- trading symbols --------------------------------------------------------------------------------
@pytest.mark.parametrize("placeholder", ["", "   ", "NONE", "none", "N/A", "n/a", "NA", "--", "N.A.", "0"])
def test_placeholder_symbols_read_as_no_symbol(placeholder: str) -> None:
    issuer = f"<issuer><issuerCik>0000999008</issuerCik><issuerTradingSymbol>{placeholder}</issuerTradingSymbol></issuer>"
    assert parse_form4(document(issuer=issuer)).issuer_symbol is None


def test_missing_symbol_element_reads_as_no_symbol() -> None:
    assert (
        parse_form4(document(issuer="<issuer><issuerCik>0000999008</issuerCik></issuer>")).issuer_symbol
        is None
    )


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("EXRB", "EXRB"),
        ("exrb", "EXRB"),
        (" Exrb ", "EXRB"),
        ("NYSE: EXRB", "EXRB"),
        ("(NASDAQ:EXRB)", "EXRB"),
        ("EXRB (NYSE)", "EXRB"),
        ("EXRB, EXRBW", "EXRB"),
        ("EXR.B", "EXR.B"),
        ("EXR-B", "EXR-B"),
        ("EXR/B", "EXR/B"),
        ("Not Applicable", None),
        ("EXRB WS", None),
        ("see remarks", None),
        (None, None),
    ],
)
def test_clean_symbol(typed: str | None, expected: str | None) -> None:
    assert clean_symbol(typed) == expected


# --- roles ------------------------------------------------------------------------------------------
def officer(title: str | None, **boxes: bool) -> ReportingOwner:
    return ReportingOwner(cik="0000999101", name="DOE JANE Q", is_officer=True, officer_title=title, **boxes)


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # the cases named in the contract
        ("Chief Executive Officer", "ceo"),
        ("President and CEO", "ceo"),
        ("Co-CEO", "ceo"),
        ("Interim CEO", "ceo"),
        ("Principal Executive Officer", "ceo"),
        ("EVP & CFO", "cfo"),
        ("Chief Financial Officer", "cfo"),
        ("Executive Chairman", "chair"),
        ("Chairman of the Board", "chair"),
        ("Vice Chairman", "officer"),
        ("President", "president"),
        ("Vice President", "officer"),
        ("Senior Vice President, Sales", "officer"),
        ("Chief Operating Officer", "coo"),
        ("General Counsel", "officer"),
        ("", "officer"),
        (None, "officer"),
        # spelling and layout
        ("chief executive officer", "ceo"),
        ("C.E.O.", "ceo"),
        ("Pres. & CEO", "ceo"),
        ("Chief Executive Officer (Interim)", "ceo"),
        ("President (Principal Executive Officer)", "ceo"),
        ("Chairman, President & CEO", "ceo"),
        ("EVP & Chief Financial Officer", "cfo"),
        ("VP Finance and CFO", "cfo"),
        ("CFO and VP, Finance", "cfo"),
        ("Principal Financial and Accounting Officer", "cfo"),
        ("Chair of the Board", "chair"),
        ("COO", "coo"),
        ("CEO of the General Partner", "ceo"),
        ("CEO & Director", "ceo"),
        ("CEO, Director", "ceo"),
        ("Chief Exec. Officer", "ceo"),
        ("President and Chief Executive", "ceo"),
        ("PEO", "ceo"),
        ("Chief Financial and Accounting Officer", "cfo"),
        ("PFO", "cfo"),
        ("COB", "chair"),
        ("Pres.", "president"),
        ("Chief Operations Officer", "coo"),
        ("Chief Accounting Officer", "officer"),
        ("Treasurer and Secretary", "officer"),
        # somebody else's office, or not held now
        ("Deputy CEO", "officer"),
        ("Former CEO", "officer"),
        ("Assistant to the President", "officer"),
        ("Office of the CEO", "officer"),
        ("Chairman Emeritus", "officer"),
        ("CEO-Elect", "officer"),
        ("Vice-Chairman", "officer"),
        ("Executive Vice President", "officer"),
        # a preposition reaches every office listed after it; a modifier binds one word
        ("Assistant to the President and CEO", "officer"),
        ("Chief of Staff to the Chairman, President and CEO", "officer"),
        ("Office of the CEO and President", "officer"),
        ("Executive Assistant to the CEO", "officer"),
        ("Vice President and Chief Financial Officer", "cfo"),
        ("Assistant to the President; Chief Financial Officer", "cfo"),  # a new clause is not reached
        ("Assistant to the President and Director of Finance and CFO", "cfo"),  # nor a later title
        ("Assistant to the President and the CEO", "officer"),
        # scoped to a unit of the company
        ("CEO, North America", "officer"),
        ("President - Refining", "officer"),
        ("Division President", "officer"),
        ("President of Example Subsidiary", "officer"),
        ("President and CEO, Example Division", "officer"),
        ("CEO North America", "officer"),
        ("President Asia Pacific", "officer"),
        ("CEO of Example Division, Member of the Board of Directors", "officer"),  # "of" stops at the comma
        # a scope or a "not now" binds its own title only
        ("President of Example Subsidiary and Chief Financial Officer", "cfo"),
        ("CEO, North America and CFO", "cfo"),
        ("Chief Financial Officer and CEO-Elect", "cfo"),
        # stated at company level
        ("Chief Executive Officer for the General Partner", "ceo"),
        ("CFO at the Company", "cfo"),
        # a bracket that only dates the office, or a footnote mark, does not scope it
        ("Chief Executive Officer (effective December 1, 2026)", "ceo"),
        ("CEO (until 12/31/2026)", "ceo"),
        ("Chief Executive Officer (since 2019)", "ceo"),
        ("Chief Executive Officer *", "ceo"),
        ("Chief Financial Officer (1)", "cfo"),
        ("Chief Executive Officer (Retired)", "officer"),
    ],
)
def test_role_class_from_officer_title(title: str | None, expected: str) -> None:
    assert role_class(officer(title)) == expected


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Chairman and CEO", "ceo"),
        ("Chairman and CFO", "cfo"),
        ("CFO and COO", "cfo"),
        ("Chairman and President", "chair"),
        ("President and COO", "president"),
        ("COO and General Counsel", "coo"),
    ],
)
def test_role_class_takes_the_highest_role_in_a_title(title: str, expected: str) -> None:
    assert role_class(officer(title)) == expected


def test_role_order_is_the_precedence_highest_first() -> None:
    assert ROLE_ORDER == (
        "ceo", "cfo", "chair", "president", "coo", "officer", "director", "ten_percent_owner", "other",
    )  # fmt: skip


def test_role_class_from_the_relationship_boxes() -> None:
    def boxes(**ticked: bool) -> ReportingOwner:
        return ReportingOwner(cik="0000999101", name="DOE JANE Q", **ticked)

    assert role_class(boxes(is_director=True)) == "director"
    assert role_class(boxes(is_ten_percent_owner=True)) == "ten_percent_owner"
    assert role_class(boxes(is_director=True, is_ten_percent_owner=True)) == "director"
    assert role_class(boxes(is_other=True)) == "other"
    assert role_class(boxes()) == "other"
    # an officer who is also a director is ranked as the officer
    assert role_class(officer("Vice President", is_director=True)) == "officer"
    assert (
        role_class(officer("Chief Executive Officer", is_director=True, is_ten_percent_owner=True)) == "ceo"
    )
    # the officer box decides whether the title counts at all, and the title shown agrees with the class
    stray_title = ReportingOwner("0000999101", "DOE JANE Q", is_director=True, officer_title="CEO")
    assert role_class(stray_title) == "director"
    assert role_title(stray_title) == "Director"


def test_other_text_names_a_chief_office_without_the_officer_box() -> None:
    chair = ReportingOwner(
        "0000999101", "DOE JANE Q", is_director=True, is_other=True, other_text="Chairman of the Board"
    )
    assert (role_class(chair), role_title(chair)) == ("chair", "Director, Chairman of the Board")
    # other text that names no chief office leaves the boxes in charge, and is shown after them
    group = ReportingOwner(
        "0000999120",
        "Example Fund LP",
        is_ten_percent_owner=True,
        is_other=True,
        other_text="Member of group",
    )
    assert (role_class(group), role_title(group)) == ("ten_percent_owner", "10% Owner, Member of group")
    # nor does text that points at the remarks, which describe somebody else's offices
    pointer = ReportingOwner(
        "0000999121", "EXAMPLE LLC", is_ten_percent_owner=True, is_other=True, other_text="See Remark 1"
    )
    remarks = "Remark 1: Jane Doe is the Chairman and Chief Executive Officer of Example LLC."
    assert (role_class(pointer, remarks), role_title(pointer, remarks)) == ("ten_percent_owner", "10% Owner")
    # without the other box the text is not read
    unticked = ReportingOwner(
        "0000999101", "DOE JANE Q", is_director=True, other_text="Chairman of the Board"
    )
    assert (role_class(unticked), role_title(unticked)) == ("director", "Director")


def test_role_class_reads_the_remarks_only_when_the_title_points_there() -> None:
    assert role_class(officer("See Remarks"), "Chief Financial Officer and Treasurer") == "cfo"
    assert role_class(officer("see remarks below"), "President and Chief Executive Officer") == "ceo"
    assert role_class(officer("See Remarks"), "") == "officer"
    assert role_class(officer("See Remarks")) == "officer"
    assert role_class(officer("Vice President"), "Chief Executive Officer") == "officer"
    assert role_class(officer(None), "Chief Executive Officer") == "officer"
    # somebody else's office named in the remarks is not the owner's
    reports = "Chief Financial Officer. The reporting person reports to the President and CEO."
    assert role_class(officer("See Remarks"), reports) == "cfo"
    # the pointer is cut out of a title that also names an office, and the remarks start a new clause
    assert (
        role_class(officer("Chief Financial Officer, see Remarks"), "Exhibit 24 - Power of Attorney") == "cfo"
    )
    assert role_class(officer("See Remark 1"), "Chief Executive Officer") == "ceo"


# Labelled titles in the shape of two real filings (the wording is shortened and the names left out).
LABELLED_CEO = (
    "Officer title: Chief Executive Officer. This Form 4 has been compiled to reflect the specific "
    "transactions described herein and is not intended to disclose all securities held by the Reporting Person."
)
LABELLED_SVP = "Title: Senior Vice President of Quality and Enabling Functions"


@pytest.mark.parametrize(
    ("remarks", "expected"),
    [
        (LABELLED_CEO, "ceo"),
        (LABELLED_SVP, "officer"),
        ("Exhibit 24 - Power of Attorney. Officer's title: Chief Financial Officer", "cfo"),
        # the labelled title is read alone, so a later sentence cannot raise the class
        (
            "Title: Vice President, Sales. The reporting person reports to the Chief Executive Officer.",
            "officer",
        ),
        ("Officer title: Chief Financial Officer. The Chairman and CEO of the Issuer is her spouse.", "cfo"),
    ],
)
def test_role_class_reads_a_labelled_title_in_the_remarks(remarks: str, expected: str) -> None:
    assert role_class(officer("See Remarks"), remarks) == expected


@pytest.mark.parametrize(
    ("owner", "remarks", "expected"),
    [
        (officer("President and CEO"), "", "President and CEO"),
        (officer("  Senior  Vice President,\n Sales "), "", "Senior Vice President, Sales"),
        (officer("President and CEO", is_director=True), "", "President and CEO"),
        (ReportingOwner("1", "X", is_director=True), "", "Director"),
        (ReportingOwner("1", "X", is_ten_percent_owner=True), "", "10% Owner"),
        (ReportingOwner("1", "X", is_director=True, is_ten_percent_owner=True), "", "Director, 10% Owner"),
        (officer(None), "", "Officer"),
        (officer(None, is_director=True), "", "Director, Officer"),
        (
            ReportingOwner("1", "X", is_other=True, other_text="Member of a 13(d) group"),
            "",
            "Member of a 13(d) group",
        ),
        (ReportingOwner("1", "X", is_other=True), "", "Insider"),
        (ReportingOwner("1", "X"), "", "Insider"),
        (
            officer("See Remarks"),
            "Chief Financial Officer and Treasurer",
            "Chief Financial Officer and Treasurer",
        ),
        (officer("See Remarks"), "", "See Remarks"),
        (officer("See Remarks"), "Exhibit 24 - Power of Attorney", "See Remarks"),
        (officer("See Remarks"), "Chief Financial Officer. " + "Additional explanation. " * 5, "See Remarks"),
        (officer("Vice President"), "Chief Executive Officer", "Vice President"),
        # a title the remarks label is taken whatever the length of the remarks
        (officer("See Remarks"), LABELLED_CEO, "Chief Executive Officer"),
        (officer("See Remarks"), LABELLED_SVP, "Senior Vice President of Quality and Enabling Functions"),
        (
            officer("See Remarks"),
            "Title: Sr. Vice President, Sales. Exhibit 24 - Power of Attorney",
            "Sr. Vice President, Sales",
        ),
        (officer("See Remarks"), "Title: CEO. Exhibit 24 - Power of Attorney", "CEO"),
        (officer("See Remarks"), "Remark 1: Officer Title: President & COO; Exhibit 24", "President & COO"),
        (
            officer("See Remarks"),
            "Exhibit 24 - Officer Title: Chief Financial Officer",
            "Chief Financial Officer",
        ),
        (
            officer("See Remarks"),
            "Officer title: Chief Financial Officer,; Exhibit 24",
            "Chief Financial Officer",
        ),
        (officer("See Remark 1"), "Chief Executive Officer", "Chief Executive Officer"),
        (
            officer("see remarks"),
            "Exhibit 24. Officer's title: Chief Financial Officer.",
            "Chief Financial Officer",
        ),
        # not a label, or a label with nothing usable after it
        (officer("See Remarks"), "Security title: Common Stock", "See Remarks"),
        (officer("See Remarks"), "Title:", "See Remarks"),
        (officer("See Remarks"), "Title: 2026-12-09", "See Remarks"),
        (officer("See Remarks"), "Title: " + "Senior Vice President " * 5, "See Remarks"),
        # a label is only read when the title field points at the remarks
        (officer("Vice President"), "Officer title: Chief Executive Officer", "Vice President"),
    ],
)
def test_role_title(owner: ReportingOwner, remarks: str, expected: str) -> None:
    assert role_title(owner, remarks) == expected


def minimal_doc(owners: list[ReportingOwner], remarks: str = "") -> Form4Doc:
    return Form4Doc(
        schema_version="X0508",
        document_type="4",
        period_of_report="2026-12-09",
        date_of_original_submission=None,
        not_subject_to_section16=False,
        aff10b5_one=False,
        issuer_cik="0000999001",
        issuer_name="Example Robotics Inc",
        issuer_symbol="EXRB",
        owners=owners,
        remarks=remarks,
    )


def test_best_role_picks_the_highest_ranked_owner() -> None:
    director = ReportingOwner("0000999101", "DOE JANE Q", is_director=True)
    cfo = ReportingOwner(
        "0000999102", "ROE RICHARD", is_officer=True, officer_title="Chief Financial Officer"
    )
    ceo = ReportingOwner("0000999103", "POE ALEX", is_officer=True, officer_title="CEO")
    assert best_role(minimal_doc([director, cfo, ceo])) == ("ceo", ceo)
    assert best_role(minimal_doc([director, cfo])) == ("cfo", cfo)
    assert best_role(minimal_doc([director])) == ("director", director)


def test_best_role_keeps_the_first_owner_on_a_tie() -> None:
    first = ReportingOwner("0000999120", "Example Ventures Fund II, L.P.", is_ten_percent_owner=True)
    second = ReportingOwner("0000999121", "Example Ventures GP LLC", is_ten_percent_owner=True)
    role, owner = best_role(minimal_doc([first, second]))
    assert role == "ten_percent_owner"
    assert owner is first


def test_best_role_uses_the_remarks() -> None:
    doc = parse_form4((FORM4 / "officer_title_see_remarks.xml").read_bytes())
    role, owner = best_role(doc)
    assert (role, owner.name) == ("cfo", "ELMSWORTH CLARA V")
    assert role_title(owner, doc.remarks) == "Chief Financial Officer and Treasurer"
    assert role_title(owner) == "See Remarks"


# --- entity names -----------------------------------------------------------------------------------
ENTITY_TOKENS = [
    "LLC", "L.L.C.", "LP", "L.P.", "LLP", "Inc", "Corp", "Corporation", "Ltd", "Limited", "PLC", "GmbH", "AG",
    "S.A.", "N.V.", "B.V.", "Trust", "Fund", "Partners", "Capital", "Holdings", "Management", "Advisors",
    "Advisers", "Associates", "Group", "Foundation", "Investments", "Ventures", "Bank", "Company", "& Co",
]  # fmt: skip


@pytest.mark.parametrize("token", ENTITY_TOKENS)
def test_entity_tokens_mark_an_entity_in_any_case(token: str) -> None:
    assert is_entity_name(f"Example {token}")
    assert is_entity_name(f"EXAMPLE {token.upper()}")
    assert is_entity_name(f"example river {token.lower()}")


@pytest.mark.parametrize(
    "name",
    [
        "EXAMPLE CAPITAL PARTNERS LP",
        "Example Ventures Fund II, L.P.",
        "Example Ventures GP LLC",
        "DOE FAMILY TRUST",
        "Doe Jane Q Revocable Trust",
        "BANK OF EXAMPLE",
        "EXAMPLE CORP /DE/",
        "EXAMPLE AG /FI/",  # EDGAR's state or country tag is not the last word of the name
        "EXAMPLE INDUSTRIAS S.A.B. DE C.V.",  # a dotted form that is not the last word
        "Example Holdings, Inc.",
        "EXAMPLE & CO",
        "EXAMPLE BANCORP",
        "US BANCORP \\DE\\",  # EDGAR's tag with backslashes
        "Example S.p.A.",
        "Example SE",
        "Example K.K.",
        "BOEING CO",
        "A.P. Moller - Maersk A/S",
        "Example Stichting",
        "Stichting Example Pensioenfonds",
        "EXAMPLE BANCSHARES INC /TX/",
    ],
)
def test_entity_names(name: str) -> None:
    assert is_entity_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "DOE JANE Q",
        "TRUSTY JOHN",
        "BANKS TYRA",
        "FUNDERBURK AMY",
        "GROUPER FINN",
        "INCE MARK",
        "CORPUS ELENA",
        "DOE VINCENT A",  # "INC" inside a word is not the word
        "ROE RALPH J",  # nor "LP"
        "DOE A.GRACE",  # initials run into a name are not a dotted form ("A.G")
        "ROE N.VALERIE",
        "BANK JANE Q",  # EDGAR writes the surname first, so a first word alone is a surname
        "HOLDING JANE Q",
        "CORP ALEX",
        "DE SA JOAO",
        "QUILLFEATHER MARTA J",
        "Smith",
        "",
        # a short company suffix counts in a mixed-case name only when typed in capitals
        "Lee Sa",
        "Kim Ag",
        "Mendes Da Costa Ana Sa",
        "Park Se",
    ],
)
def test_person_names(name: str) -> None:
    assert not is_entity_name(name)
