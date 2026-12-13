"""FORM 4 WATCH's kill rules: what dies, why, and what a surviving purchase looks like downstream.

Documents are either the synthetic fixtures under ``tests/fixtures/sec/form4`` (parsed from XML)
or built here from the parser's dataclasses. Nothing in this module came from a real filing, and
the footnote sentences are invented in the style filers use.
"""

from __future__ import annotations

import dataclasses

import pytest

from helpers import FIXTURES
from insiderdesk import briefing, form4_rules, scoring
from insiderdesk.form4_rules import (
    CODE_REASONS,
    MAX_TEXT_CHARS,
    PURCHASE_REASON_PRIORITY,
    Evaluation,
    Form4Context,
    TextFinding,
    evaluate,
    not_open_market,
    plan_10b5_1,
    purchase_signature,
    says_open_market,
    says_price_range,
)
from insiderdesk.models import (
    BOT_FORM4,
    DIR_BUY,
    DIR_OTHER,
    DIR_SELL,
    KEPT,
    KILL_REASONS,
    KILLED,
    KIND_INSIDER_BUY,
    SRC_FORM4,
    Filing,
    Signal,
    Transaction,
)
from insiderdesk.scoring.evidence import Evidence, gather
from insiderdesk.sources.form4_xml import (
    TABLE_DERIVATIVE,
    TABLE_NON_DERIVATIVE,
    Form4Doc,
    Form4Error,
    Form4Holding,
    Form4Row,
    ReportingOwner,
    parse_form4,
)
from insiderdesk.timeutil import business_days_between

FORM4 = FIXTURES / "sec" / "form4"
FIXTURE_FILES = sorted(FORM4.glob("*.xml"))
MIN_USD = 100_000.0
ACCESSION = "0000999001-26-000042"
INDEX_URL = "https://www.sec.gov/Archives/edgar/data/999001/000099900126000042/0000999001-26-000042-index.htm"
ACCEPTED = "2026-12-10T21:05:00Z"

CEO = ReportingOwner(
    "0000999101", "DOE JANE Q", is_director=True, is_officer=True, officer_title="Chief Executive Officer"
)
DIRECTOR = ReportingOwner("0000999102", "ROE RICHARD", is_director=True)
OFFICER = ReportingOwner("0000999103", "POE ALEX", is_officer=True, officer_title="Vice President")
FUND = ReportingOwner("0000999120", "Example Ventures Fund II, L.P.", is_ten_percent_owner=True)


# --- builders ---------------------------------------------------------------------------------------
def row(
    code: str = "P",
    *,
    shares: float | None = 10_000.0,
    price: float | None = 25.0,
    acquired: str | None = "A",
    date: str | None = "2026-12-09",
    after: float | None = 110_000.0,
    ownership: str | None = "D",
    nature: str | None = None,
    table: str = TABLE_NON_DERIVATIVE,
    title: str = "Common Stock",
    notes: tuple[str, ...] = (),
    holding_notes: tuple[str, ...] = (),
    swap: bool = False,
) -> Form4Row:
    """One transaction row; by default an open-market purchase worth $250,000. ``notes`` are
    footnotes on the transaction side, ``holding_notes`` on the amount-owned / ownership columns."""
    return Form4Row(
        seq=0,
        table=table,
        security_title=title,
        tx_date=date,
        deemed_execution_date=None,
        form_type="4",
        code=code,
        equity_swap=swap,
        timeliness="",
        shares=shares,
        price=price,
        acquired_disposed=acquired,
        shares_after=after,
        value_after=None,
        ownership=ownership,
        nature_of_ownership=nature,
        footnote_ids=[*notes, *holding_notes],
        tx_footnote_ids=list(notes),
    )


def doc(
    *rows: Form4Row,
    owners: tuple[ReportingOwner, ...] = (CEO,),
    notes: dict[str, str] | None = None,
    remarks: str = "",
    box: bool | None = False,
    document_type: str = "4",
    holdings: tuple[Form4Holding, ...] = (),
    symbol: str | None = "EXRB",
    original: str | None = None,
) -> Form4Doc:
    return Form4Doc(
        schema_version="X0508",
        document_type=document_type,
        period_of_report="2026-12-09",
        date_of_original_submission=original,
        not_subject_to_section16=False,
        aff10b5_one=box,
        issuer_cik="0000999001",
        issuer_name="Example Robotics Inc",
        issuer_symbol=symbol,
        owners=list(owners),
        rows=[dataclasses.replace(r, seq=seq) for seq, r in enumerate(rows, 1)],
        holdings=list(holdings),
        footnotes=dict(notes or {}),
        remarks=remarks,
    )


def ctx(**changes) -> Form4Context:
    base = {
        "accession": ACCESSION,
        "index_url": INDEX_URL,
        "accepted_at": ACCEPTED,
        "filed_date": "2026-12-10",
        "form_type": "4",
    }
    base.update(changes)
    return Form4Context(**base)


def judge(document: Form4Doc, context: Form4Context | None = None, *, min_usd: float = MIN_USD) -> Evaluation:
    return evaluate(document, context or ctx(form_type=document.document_type), min_usd=min_usd)


def reasons(ev: Evaluation) -> list[str | None]:
    return [t.kill_reason for t in ev.filing.transactions]


def flags(ev: Evaluation) -> list[str]:
    return ev.filing.payload["footnote_flags"]


def load(name: str) -> Form4Doc:
    return parse_form4((FORM4 / name).read_bytes())


def noted(text: str, *, holding_side: bool = False, **fields) -> Form4Doc:
    """A document with one purchase that carries one footnote."""
    where = {"holding_notes": ("F1",)} if holding_side else {"notes": ("F1",)}
    return doc(row(**where), notes={"F1": text}, **fields)


# --- rule a and b: the table and the code -----------------------------------------------------------
@pytest.mark.parametrize("code", ["P", "A", "M", "S", "C", ""])
def test_derivative_table_rows_die_whatever_their_code(code: str) -> None:
    ev = judge(doc(row(code, table=TABLE_DERIVATIVE, title="Stock Option (Right to Buy)"), box=True))
    assert reasons(ev) == ["f4_derivative"]
    assert (ev.filing.disposition, ev.filing.kill_reason) == (KILLED, "f4_derivative")
    assert ev.filing.transactions[0].asset_type == TABLE_DERIVATIVE
    assert ev.signal is None and not ev.has_valid_purchase


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("A", "f4_grant_award"),
        ("S", "f4_sale"),
        ("M", "f4_option_exercise"),
        ("X", "f4_option_exercise"),
        ("C", "f4_option_exercise"),
        ("O", "f4_option_exercise"),
        ("F", "f4_tax_withholding"),
        ("G", "f4_gift"),
        ("D", "f4_other_code"),
        ("I", "f4_other_code"),
        ("E", "f4_other_code"),
        ("H", "f4_other_code"),
        ("L", "f4_other_code"),
        ("W", "f4_other_code"),
        ("Z", "f4_other_code"),
        ("J", "f4_other_code"),
        ("K", "f4_other_code"),
        ("U", "f4_other_code"),
        ("V", "f4_other_code"),
        ("Q", "f4_other_code"),
        ("", "f4_other_code"),
    ],
)
def test_non_purchase_codes_are_killed_by_code(code: str, reason: str) -> None:
    ev = judge(doc(row(code)))
    tx = ev.filing.transactions[0]
    assert (tx.disposition, tx.kill_reason) == (KILLED, reason)
    assert tx.tx_code == (code or "?")
    assert tx.direction == (DIR_SELL if code == "S" else DIR_OTHER)
    assert (ev.filing.disposition, ev.filing.kill_reason) == (KILLED, reason)
    assert ev.signal is None
    assert not ev.has_valid_purchase
    assert ev.purchase_signatures == []


# --- rule c: code P reported as a disposition -------------------------------------------------------
def test_purchase_code_reported_as_disposed_is_not_a_buy() -> None:
    ev = judge(doc(row(acquired="D")))
    assert reasons(ev) == ["f4_disposition"]
    assert ev.filing.transactions[0].direction == DIR_OTHER
    assert ev.filing.kill_reason == "f4_disposition"
    assert load("code_p_disposed.xml").rows[0].acquired_disposed == "D"
    assert judge(load("code_p_disposed.xml")).filing.kill_reason == "f4_disposition"


def test_purchase_without_an_acquired_or_disposed_code_counts_as_acquired() -> None:
    ev = judge(doc(row(acquired=None)))
    assert reasons(ev) == [None]
    assert ev.filing.transactions[0].direction == DIR_BUY


# --- rule d: Rule 10b5-1 ----------------------------------------------------------------------------
PLAN_STATEMENTS = [
    "The purchases reported in this Form 4 were effected pursuant to a Rule 10b5-1 trading plan adopted by "
    "the reporting person on March 1, 2026.",
    "Purchased under 10b5-1 plan.",
    "Purchases were made pursuant to a written plan intended to satisfy the affirmative defense conditions of "
    "Rule 10b5-1(c).",
    "Pursuant to a 10b5-1 plan, the broker purchased the shares on the dates shown.",
    "The reporting person adopted a 10b5-1 plan under which the shares were purchased.",
    "10b5-1 plan purchase.",
    "Rule 10b5-1(c) trading plan transaction.",
    "These purchases were effected pursuant to a previously adopted Rule 10b5-1 trading plan.",
    "Pursuant to a previously adopted Rule 10b5-1 plan, the broker purchased these shares.",
    "The reporting person purchased 1,000 shares pursuant to a Rule 10b5-1 plan.",
    "This transaction was executed in multiple trades pursuant to a 10b5-1 plan.",
    "The transactions reported on this form were made in accordance with a Rule 10b5-1 trading arrangement.",
    "The purchases were made pursuant to Trading Plan No. 2, a Rule 10b5-1 plan.",  # "No. 2" is not a negation
    "Purchased in connection with the reporting person's Rule 10b5-1 trading plan.",
    "The purchases were made pursuant to a Rule 10b5-1 plan that also provides for sales.",
    # the linking word nearest the rule decides, and the last buy-or-sell word before it
    "Pursuant to instructions given by the reporting person, the shares were purchased under a Rule 10b5-1 plan.",
    "The reporting person sold shares in October and purchased these shares pursuant to a Rule 10b5-1 plan.",
    # "non-" and "without" negate only what directly follows them
    "The shares were purchased pursuant to a non-discretionary Rule 10b5-1 trading plan.",
    "The purchase was effected automatically, without any action by the reporting person, pursuant to a Rule "
    "10b5-1 trading plan.",
    # abbreviations do not end the sentence, and "via" links like "through"
    "Pursuant to a Rule 10b5-1 trading plan adopted on Nov. 3, 2026, the broker purchased these shares.",
    "Under a Rule 10b5-1 plan entered into by Messrs. Doe and Roe, the shares were purchased.",
    "Shares bought via 10b5-1 plan.",
]
PLAN_MENTIONS = [
    "This purchase was not made pursuant to a Rule 10b5-1 trading plan.",
    "The purchase reported on this Form 4 was made in the open market and was not made pursuant to a Rule "
    "10b5-1 trading plan.",
    "No 10b5-1 plan was in effect.",
    "The reporting person adopted a Rule 10b5-1 plan on March 1 covering future sales.",
    "The sales reported above were effected pursuant to a 10b5-1 plan.",
    "The purchase was made under a plan not intended to qualify under Rule 10b5-1.",
    "Includes shares purchased under a 10b5-1 plan.",
    "Neither this purchase nor any other transaction by the reporting person was made pursuant to a 10b5-1 plan.",
    "The sales were made pursuant to a 10b5-1 plan, while the purchases were made at the reporting person's "
    "discretion.",
    "The reporting person intends to purchase additional shares pursuant to a 10b5-1 plan.",
    "The reporting person may purchase shares pursuant to a Rule 10b5-1 plan in the future.",
    "Pursuant to a 10b5-1 plan adopted in March, shares may be purchased.",
    "The reporting person has a 10b5-1 plan under which shares may be purchased in the future.",
    "Non-10b5-1 purchase.",
    "This is not a 10b5-1 plan purchase.",
    "Shares were purchased in the open market and not under any Rule 10b5-1 plan.",
    "The purchase was made other than pursuant to a Rule 10b5-1 plan.",
    "The reporting person's 10b5-1 plan does not cover purchases; these shares were bought at her discretion.",
    "Future 10b5-1 plan purchases will be reported separately.",
    "Each future 10b5-1 plan purchase is reported on a separate Form 4.",
    "The purchase was made under a trading plan adopted outside Rule 10b5-1.",
    "The purchase was made at the reporting person's discretion rather than pursuant to a Rule 10b5-1 plan.",
    "The purchase was made at the reporting person's discretion instead of under a Rule 10b5-1 plan.",
    "The purchase was made under a trading plan independent of Rule 10b5-1.",
    "The reporting person adopted a Rule 10b5-1 purchase plan on March 1, 2026.",  # names the plan only
    "Under the reporting person's Rule 10b5-1 plan, no shares were purchased.",
    # plan trades reported somewhere else
    "Mr. Doe's 10b5-1 plan purchases are reported on a separate Form 4.",
    "Transactions under the reporting person's Rule 10b5-1 plan are reported separately.",
    "Purchases under the reporting person's 10b5-1 plan, if any, are reported on separate Forms 4.",
    "Mr. Doe's spouse made trades under a Rule 10b5-1 plan, which are not reported herein.",
    # about sales
    "The shares were sold pursuant to a Rule 10b5-1 plan.",
    "The shares were disposed of pursuant to a Rule 10b5-1 plan.",
    "These sales were 10b5-1 plan transactions.",
    "Pursuant to a Rule 10b5-1 plan, the broker sold the reporting person's shares of another issuer and the "
    "reporting person purchased these shares.",
    "The reporting person has a Rule 10b5-1 plan under which shares are sold, and these shares were purchased "
    "separately.",
    # a new clause, or too far from the purchase to be tied to it
    "The shares were purchased by the reporting person, and her spouse has an arrangement under Rule 10b5-1.",
    "The shares were purchased pursuant to the Issuer's insider trading policy, which requires every director "
    "and officer to pre-clear each trade with the general counsel at least two business days in advance, "
    "observe the quarterly blackout periods set by the Issuer's board of directors and follow the Issuer's "
    "rules governing the adoption of a Rule 10b5-1 plan.",
    "These shares were purchased on December 9, 2026 at the prices reported in Column 4 by the trust "
    "established for the benefit of the reporting person's children, whose trustee administers the trust's "
    "other investments pursuant to a Rule 10b5-1 plan.",
]
NOT_THE_RULE = [
    "The reporting person disclaims liability under Rule 10b-5.",
    "Purchased in the open market.",
    "See Section 10(b) of the Exchange Act.",
    "See Exchange Act Rule 10b-5 17 CFR 240.10b-5.",  # "10b-5" followed by another number
    "",
]


@pytest.mark.parametrize("text", PLAN_STATEMENTS)
def test_plan_statement_is_recognised(text: str) -> None:
    assert plan_10b5_1(text) == TextFinding(stated=True, mentioned=True)


@pytest.mark.parametrize("text", PLAN_MENTIONS)
def test_plan_mention_is_not_a_statement(text: str) -> None:
    assert plan_10b5_1(text) == TextFinding(stated=False, mentioned=True)


@pytest.mark.parametrize("text", NOT_THE_RULE)
def test_text_without_the_rule(text: str) -> None:
    assert plan_10b5_1(text) == TextFinding(stated=False, mentioned=False)


@pytest.mark.parametrize(
    "spelling",
    ["10b5-1", "10B5-1", "10b5-1(c)", "10b5-1(c)(1)", "10b-5-1", "10b5 1", "10(b)5-1", "10b5–1", "10b5—1"],
)
def test_spellings_of_the_rule(spelling: str) -> None:
    text = f"The purchase was made pursuant to a Rule {spelling} trading plan."
    assert plan_10b5_1(text) == TextFinding(stated=True, mentioned=True)
    assert reasons(judge(noted(text))) == ["f4_plan_10b5_1"]


def test_checked_box_kills_every_purchase() -> None:
    ev = judge(doc(row(), row(date="2026-12-10"), box=True))
    assert reasons(ev) == ["f4_plan_10b5_1", "f4_plan_10b5_1"]
    assert (ev.filing.disposition, ev.filing.kill_reason) == (KILLED, "f4_plan_10b5_1")
    assert ev.signal is None and not ev.has_valid_purchase


def test_checked_box_wins_over_a_footnote_that_denies_the_plan() -> None:
    ev = judge(noted("This purchase was not made pursuant to a Rule 10b5-1 trading plan.", box=True))
    assert reasons(ev) == ["f4_plan_10b5_1"]


def test_checked_box_does_not_turn_a_sale_into_a_plan_kill() -> None:
    ev = judge(load("sale_10b5_1_box.xml"))
    assert reasons(ev) == ["f4_sale", "f4_sale"]
    assert ev.filing.kill_reason == "f4_sale"
    assert flags(ev) == []


def test_purchase_fixture_with_the_box_checked() -> None:
    ev = judge(load("purchase_10b5_1_box.xml"))
    assert reasons(ev) == ["f4_plan_10b5_1"]
    assert ev.filing.transactions[0].value == 180_000.0  # over the threshold: the plan is what kills it
    assert ev.signal is None


@pytest.mark.parametrize("box", [False, None])
@pytest.mark.parametrize("text", PLAN_STATEMENTS)
def test_footnote_stating_a_plan_kills_without_the_box(text: str, box: bool | None) -> None:
    ev = judge(noted(text, box=box))
    assert reasons(ev) == ["f4_plan_10b5_1"]
    assert ev.signal is None


@pytest.mark.parametrize("text", PLAN_MENTIONS)
def test_footnote_mentioning_the_rule_keeps_the_purchase_with_a_flag(text: str) -> None:
    ev = judge(noted(text))
    assert reasons(ev) == [None]
    assert flags(ev) == ["plan_hint"]
    assert ev.signal is not None and ev.signal.details["footnote_flags"] == ["plan_hint"]


def test_negated_plan_fixture_is_kept() -> None:
    ev = judge(load("purchase_footnote_negates_10b5_1.xml"))
    assert ev.filing.disposition == KEPT
    assert flags(ev) == ["plan_hint"]
    assert ev.signal is not None and ev.signal.amount_usd == 176_000.0


def test_plan_statement_on_the_amount_owned_column_still_kills() -> None:
    ev = judge(noted("The purchase was made pursuant to a Rule 10b5-1 trading plan.", holding_side=True))
    assert reasons(ev) == ["f4_plan_10b5_1"]


def test_remarks_stating_a_plan_kill_every_purchase() -> None:
    remarks = "The purchases reported on this Form 4 were made pursuant to a Rule 10b5-1 trading plan."
    ev = judge(doc(row(), row(date="2026-12-10"), remarks=remarks, box=None))
    assert reasons(ev) == ["f4_plan_10b5_1", "f4_plan_10b5_1"]


@pytest.mark.parametrize(
    "remarks",
    [
        "Mr. Doe's 10b5-1 plan purchases are reported on a separate Form 4.",
        "Transactions under the reporting person's Rule 10b5-1 plan are reported separately.",
        "Purchases under the reporting person's 10b5-1 plan, if any, are reported on separate Forms 4.",
        "Mr. Doe's spouse made trades under a Rule 10b5-1 plan, which are not reported herein.",
    ],
)
def test_remarks_saying_plan_trades_are_reported_elsewhere_only_flag(remarks: str) -> None:
    ev = judge(doc(row(), remarks=remarks))
    assert reasons(ev) == [None]
    assert flags(ev) == ["plan_hint"]


def test_checked_box_meant_for_a_sale_spares_a_purchase_that_denies_the_plan() -> None:
    notes = {
        "F1": "The sale was effected pursuant to a Rule 10b5-1 trading plan adopted on June 1, 2026.",
        "F2": "This purchase was not made pursuant to a Rule 10b5-1 trading plan.",
    }
    sale = row("S", acquired="D", shares=5_000.0, price=30.0, notes=("F1",))
    ev = judge(doc(sale, row(notes=("F2",)), notes=notes, box=True))
    assert reasons(ev) == ["f4_sale", None]
    assert flags(ev) == ["plan_hint"]  # doubtful, so flagged
    # without the denial, or without another row that names the plan, the box still kills
    assert reasons(judge(doc(sale, row(), notes=notes, box=True))) == ["f4_sale", "f4_plan_10b5_1"]
    lone = doc(row("S", acquired="D", shares=5_000.0, price=30.0), row(notes=("F2",)), notes=notes, box=True)
    assert reasons(judge(lone)) == ["f4_sale", "f4_plan_10b5_1"]


def test_remarks_about_sales_under_a_plan_only_flag_the_purchase() -> None:
    remarks = "The sales reported on this Form 4 were effected pursuant to a Rule 10b5-1 trading plan."
    ev = judge(doc(row("S", acquired="D"), row(), remarks=remarks))
    assert reasons(ev) == ["f4_sale", None]
    assert flags(ev) == ["plan_hint"]


def test_plan_footnote_of_another_row_does_not_touch_the_purchase() -> None:
    note = {"F1": "The sales reported on this Form 4 were effected pursuant to a Rule 10b5-1 trading plan."}
    ev = judge(doc(row("S", acquired="D", notes=("F1",)), row(), notes=note))
    assert reasons(ev) == ["f4_sale", None]
    assert flags(ev) == []
    # even a statement about purchases belongs to the row it is attached to
    note = {"F1": "The purchase was made pursuant to a Rule 10b5-1 trading plan."}
    ev = judge(doc(row(notes=("F1",)), row(date="2026-12-10"), notes=note))
    assert reasons(ev) == ["f4_plan_10b5_1", None]


def test_footnote_no_row_refers_to_is_read_like_the_remarks() -> None:
    note = {
        "F7": "The transactions reported on this form were effected pursuant to a Rule 10b5-1 trading plan."
    }
    assert reasons(judge(doc(row(), notes=note))) == ["f4_plan_10b5_1"]


def test_footnote_of_a_holding_line_is_not_read_as_document_text() -> None:
    note = {"F1": "The shares held by the trust were purchased pursuant to a Rule 10b5-1 trading plan."}
    trust = Form4Holding(TABLE_NON_DERIVATIVE, "Common Stock", 9_000.0, None, "I", "By Trust", ["F1"])
    ev = judge(doc(row(), notes=note, holdings=(trust,)))
    assert reasons(ev) == [None]
    assert flags(ev) == []


def test_negation_in_one_sentence_does_not_shield_the_next() -> None:
    text = (
        "The reporting person did not sell any shares. The purchase was made pursuant to a Rule 10b5-1 plan."
    )
    assert plan_10b5_1(text).stated
    two_footnotes = "No shares were sold.\nThe purchase was made pursuant to a Rule 10b5-1 plan."
    assert plan_10b5_1(two_footnotes).stated
    without_a_period = "No shares were sold\nThe purchase was made pursuant to a Rule 10b5-1 plan."
    assert plan_10b5_1(without_a_period).stated
    semicolon = (
        "The reporting person did not sell any shares; the purchase was made pursuant to a Rule 10b5-1 plan."
    )
    assert plan_10b5_1(semicolon).stated


# --- rule e: not an open-market purchase ------------------------------------------------------------
VENUE_STATEMENTS = [
    "The shares were purchased in the Issuer's underwritten public offering at the public offering price of "
    "$15.00 per share.",
    "Purchased in the Issuer's registered offering.",
    "The shares were acquired in the Issuer's follow-on public offering.",
    "The shares were purchased in a rights offering.",
    "Purchased in the Issuer's initial public offering.",
    "Purchased from the underwriters in the IPO.",
    "The purchase was made in the Issuer's registered direct offering.",
    "The shares were acquired in a private placement.",
    "Purchased in a private placement transaction.",
    "The transaction was a private placement.",
    "Shares purchased in the PIPE financing.",
    "The reported securities were acquired pursuant to a Securities Purchase Agreement, dated as of December 1, "
    "2026, between the Issuer and the reporting person.",
    "Acquired pursuant to a subscription agreement with the Issuer.",
    "Shares purchased directly from the Issuer.",
    "The reporting person purchased these shares directly from the Issuer in a registered direct offering.",
    "These shares were acquired under the Company's dividend reinvestment plan.",
    "Purchased with reinvested dividends.",
    "Purchased under the Employee Stock Purchase Plan.",
    "Purchased through the reporting person's 401(k) plan.",
    "Purchased through the directed share program.",
    "Acquired upon conversion of Series A Preferred Stock.",
    "Shares acquired upon exercise of stock options.",
    "Acquired in a privately negotiated transaction.",
    "Shares were purchased from an unaffiliated third party in a privately negotiated transaction.",
    "Purchased in the Issuer's at-the-market offering.",
    "Shares purchased in the Company's ATM program.",
    "Shares purchased in the Issuer's registered direct financing.",
    "Shares acquired in the Issuer's tender offer.",
    "The shares were purchased from the underwriters at the public offering price.",
    "The shares were acquired pursuant to a purchase agreement with a selling stockholder.",
    "Shares acquired through the deferred compensation plan.",
    "The shares were purchased pursuant to the Issuer's offering circular.",  # the circular is the offering
    # plurals read like the singular
    "Shares purchased in the PIPE transactions.",
    "Acquired upon conversions of the Issuer's convertible notes.",
    "Purchased through the reporting person's savings plans.",
    "The shares were purchased in the Issuer's concurrent IPOs in the United States and Canada.",
    "The shares were purchased in two private placements by the Issuer.",
    "The shares were acquired in two tender offers commenced by the reporting person.",
    "The reporting person purchased these shares through two directed share programs.",
    "Purchased through the reporting person's deferred compensation plans.",
    # the action word nearest the linking word decides
    "The shares purchased in 2025 were sold, and the reporting person acquired these shares in a private "
    "placement.",
    # "non-" negates only the word it is joined to
    "Purchased in a non-brokered private placement.",
    "The reporting person, a non-U.S. person, purchased the shares in the Issuer's Regulation S offering.",
    "Purchased under the Issuer's Non-Employee Director Stock Purchase Plan.",
    # an open market named only to be denied or set aside
    "The shares were not acquired by the reporting person on the open market; they were purchased from the "
    "Issuer in a private placement.",
    "Unlike the reporting person's prior open market purchases, these shares were purchased in the Issuer's "
    "registered direct offering.",
    # a bare PIPE, quoted or not
    "Shares purchased in the PIPE.",
    "Shares purchased in a 'PIPE' financing.",
    "Shares purchased in the \u201cPIPE\u201d transaction.",
    # "approx." does not end the sentence
    "The shares were purchased at approx. the offering price in the Issuer's registered direct offering.",
]
VENUE_MENTIONS = [
    "Following the issuer's public offering in March, the reporting person purchased these shares.",
    "The reporting person previously acquired shares in the issuer's IPO.",
    "PIPE transaction.",
    "This purchase was not part of the Issuer's concurrent offering.",
    "Includes 250 shares acquired under the ESPP.",
    "The purchase price equals the public offering price.",
    "No shares were purchased in the offering.",
    "The reporting person had purchased shares in the offering.",
    "The purchase price is lower than the price in the Issuer's recent offering.",
    "Does not include 5,000 shares that were acquired in the Issuer's IPO and are held by the reporting person's "
    "spouse.",
    "The reporting person may be deemed to have acquired shares in the private placement.",
    "The reporting person did not participate in the offering.",
    "Purchased in the open market following the Issuer's at-the-market offering.",
    "The Securities Purchase Agreement is filed as Exhibit 10.1 to the Issuer's Form 8-K.",
    "The securities purchase agreements are filed as exhibits to the Issuer's Form 8-K.",
    "The offering memorandum describes the transfer restrictions on the shares.",
    # negated, or moved to another time or person
    "The reporting person has never acquired shares in a private placement.",
    "Purchased without participating in the Issuer's offering.",
    "The reporting person didn't purchase any shares in the offering.",
    "The reporting person didn\u2019t purchase any shares in the offering.",
    "Prior to this purchase, the reporting person acquired shares in the Issuer's IPO.",
    "The reporting person would have purchased shares in the offering at a higher price.",
    "The reporting person expects to purchase additional shares in the Issuer's offering.",
    "If any shares are purchased in the offering, they will be reported on a separate Form 4.",
    "The shares are held by the reporting person's spouse, who purchased them in the Issuer's IPO.",
    # a description of the holding
    "The amount shown is the reporting person's total holding, including shares acquired in the Issuer's IPO.",
    "The reporting person holds 50,000 shares, of which 10,000 were acquired in the Issuer's IPO.",
    # another clause, a market, or the money used comes between the purchase and the venue
    "The reporting person purchased the shares, and the Issuer sold other shares in a public offering.",
    "The reporting person purchased these shares but the Issuer sold shares in its offering.",
    "The reporting person purchased these shares because demand in the offering exceeded supply.",
    "The shares were purchased on the exchange in connection with the Issuer's public offering.",
    "The reporting person purchased the shares out of proceeds received in the Issuer's IPO.",
    "The reporting person purchased the shares with cash received in the Issuer's IPO.",
    "The shares were purchased in a transaction funded with proceeds from the IPO.",
    # the words between the linking word and the venue start something else, or it is not a venue
    "The shares were purchased in December after the Issuer's offering.",
    "The shares were purchased in December following the Issuer's IPO.",
    "The reporting person also holds shares acquired in other offerings by the Issuer.",
    "The reporting person purchased these shares before this offering.",  # "is" inside "this" is no link
    "The shares were purchased in the IPO price stabilization period.",
    # the venue belongs to a clause that describes something else
    "Shares purchased after the expiration of the lock-up agreement entered into in connection with the IPO.",
    "Shares purchased in a brokerage transaction at a price below the price paid in the Issuer's IPO.",
    "The reporting person purchased these shares through a brokerage firm that also acted as an underwriter "
    "in the Issuer's offering.",
    # too far from the purchase to be tied to it
    "These shares were purchased on December 9, 2026 at the prices reported in Column 4 by the reporting "
    "person's spouse for an account held in the name of the Doe Family Trust established in 2019 for the "
    "benefit of the reporting person's children, whose trustee also holds shares received under the Issuer's "
    "employee stock purchase plan.",
]
NO_VENUE = [
    "The price reported in Column 4 is a weighted average price. These shares were purchased in multiple "
    "transactions at prices ranging from $24.90 to $25.40, inclusive. The reporting person undertakes to provide "
    "to the Issuer, any security holder of the Issuer, or the staff of the Securities and Exchange Commission, "
    "upon request, full information regarding the number of shares purchased at each separate price.",
    "The reporting person purchased the shares with a loan from the Company.",
    "The shares were purchased from the Issuer's former chief executive officer.",
    "The exercise price of the option is $5.00.",
    "The shares were purchased on the exercise date.",
    "Shares are held by the Doe Family Trust, of which the reporting person is trustee.",
    "The reporting person is the Chief Executive Officer of the Company.",
    "The shares were purchased at the market price on the Nasdaq Global Market.",
    "The shares were purchased from a director of the Company.",
    "The shares were purchased from one of the underwriters' clients.",
    "The terms of the purchase agreement are described in the Issuer's Form 8-K.",
    "The reporting person exercises sole voting power over the shares purchased.",
    "",
]
OPEN_MARKET = [
    "Purchased in the open market.",
    "Open-market purchase.",
    "The shares were purchased in open market transactions on the Nasdaq Global Select Market.",
    "The shares were purchased in the open market and not in the Issuer's public offering.",
    "Purchased in the open market following the Issuer's initial public offering.",
    "These shares were acquired in open-market purchases; the reporting person did not participate in the "
    "offering.",
    "The shares were purchased in the Issuer's public offering. An additional lot was purchased in the open "
    "market.",
    "The shares were not acquired from the Issuer but were purchased in the open market.",
]


@pytest.mark.parametrize("text", VENUE_STATEMENTS)
def test_venue_statement_is_recognised(text: str) -> None:
    assert not_open_market(text) == TextFinding(stated=True, mentioned=True)


@pytest.mark.parametrize("text", VENUE_MENTIONS)
def test_venue_mention_is_not_a_statement(text: str) -> None:
    assert not_open_market(text) == TextFinding(stated=False, mentioned=True)


@pytest.mark.parametrize("text", NO_VENUE)
def test_text_without_a_venue(text: str) -> None:
    assert not_open_market(text) == TextFinding(stated=False, mentioned=False)


@pytest.mark.parametrize("text", VENUE_STATEMENTS)
def test_footnote_stating_another_venue_kills(text: str) -> None:
    ev = judge(noted(text))
    assert reasons(ev) == ["f4_not_open_market"]
    assert (ev.filing.disposition, ev.filing.kill_reason) == (KILLED, "f4_not_open_market")
    assert ev.signal is None and not ev.has_valid_purchase


@pytest.mark.parametrize("text", VENUE_MENTIONS)
def test_footnote_mentioning_a_venue_keeps_the_purchase_with_a_flag(text: str) -> None:
    ev = judge(noted(text))
    assert reasons(ev) == [None]
    assert flags(ev) == ["offering_hint"]


@pytest.mark.parametrize("text", NO_VENUE)
def test_footnote_without_a_venue_raises_no_offering_flag(text: str) -> None:
    ev = judge(noted(text))
    assert reasons(ev) == [None]
    assert "offering_hint" not in flags(ev)


@pytest.mark.parametrize("text", OPEN_MARKET)
def test_open_market_wording_never_kills(text: str) -> None:
    assert says_open_market(text)
    assert reasons(judge(noted(text))) == [None]


def test_open_market_in_another_footnote_of_the_row_blocks_the_kill() -> None:
    notes = {"F1": "The shares were acquired in a private placement.", "F2": "Purchased in the open market."}
    ev = judge(doc(row(notes=("F1", "F2")), notes=notes))
    assert reasons(ev) == [None]
    assert flags(ev) == ["offering_hint"]  # the contradiction is left to the caution flag


def test_open_market_in_the_remarks_blocks_the_kill() -> None:
    # Joint filers sometimes describe every row at once in the remarks instead of a footnote.
    remarks = "The transactions reported herein reflect open market purchases."
    ev = judge(noted("The shares were acquired in a private placement.", remarks=remarks))
    assert reasons(ev) == [None]
    assert flags(ev) == ["offering_hint"]
    # a footnote no row refers to is read like the remarks
    notes = {"F1": "The shares were acquired in a private placement.", "F9": remarks}
    ev = judge(doc(row(notes=("F1",)), notes=notes))
    assert reasons(ev) == [None]
    assert flags(ev) == ["offering_hint"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Shares were not purchased in the open market.", False),
        ("The purchase was not an open market purchase.", False),
        ("Acquired in a private placement.", False),
        ("", False),
        ("None of these shares were acquired in open market transactions.", False),
        ("The reporting person has not sold any shares in the open market.", False),
        # about sales, or about earlier purchases set aside by "unlike"
        ("The reporting person sold shares in the open market in 2025.", False),
        (
            "The reporting person has agreed not to sell any shares in the open market until the lock-up period "
            "expires.",
            False,
        ),
        (
            "The reporting person is not permitted to sell shares in the open market until June 30, 2027.",
            False,
        ),
        (
            "Unlike the reporting person's prior open market purchases, these shares were purchased in the "
            "Issuer's registered direct offering.",
            False,
        ),
        ("The reporting person previously purchased shares in the open market.", False),
        # still said: a clause of its own, or a purchase word after the phrase
        ("The reporting person, who is a director, purchased the shares in the open market.", True),
        ("All transactions reported on this Form 4 were effected in the open market.", True),
    ],
)
def test_negated_or_absent_open_market(text: str, expected: bool) -> None:
    assert says_open_market(text) is expected


@pytest.mark.parametrize(
    "remarks",
    [
        "The reporting person has agreed not to sell any shares in the open market until the lock-up period "
        "expires.",
        "The reporting person is not permitted to sell shares in the open market until June 30, 2027.",
    ],
)
def test_remarks_about_not_selling_in_the_open_market_do_not_rescue_a_placement(remarks: str) -> None:
    ev = judge(noted("Purchased from the Issuer in a private placement at $8.00 per share.", remarks=remarks))
    assert reasons(ev) == ["f4_not_open_market"]
    assert ev.signal is None and not ev.has_valid_purchase


def test_negated_open_market_does_not_block_the_kill() -> None:
    text = "The shares were acquired in a private placement. They were not purchased in the open market."
    assert reasons(judge(noted(text))) == ["f4_not_open_market"]


def test_venue_statement_on_the_amount_owned_column_only_flags() -> None:
    ev = judge(noted("The shares were acquired in a private placement.", holding_side=True))
    assert reasons(ev) == [None]
    assert flags(ev) == ["offering_hint"]


def test_venue_mention_on_the_amount_owned_column_is_ignored() -> None:
    ev = judge(noted("Includes 250 shares acquired under the ESPP.", holding_side=True))
    assert reasons(ev) == [None]
    assert flags(ev) == []


def test_remarks_describing_an_offering_flag_but_never_kill() -> None:
    ev = judge(doc(row(), remarks="The shares were purchased in the Issuer's underwritten public offering."))
    assert reasons(ev) == [None]
    assert flags(ev) == ["offering_hint"]


def test_offering_fixtures_are_killed() -> None:
    for name, value in (
        ("purchase_private_placement_footnote.xml", 200_000.0),
        ("purchase_underwritten_offering_footnote.xml", 300_000.0),
    ):
        ev = judge(load(name))
        assert reasons(ev) == ["f4_not_open_market"], name
        assert ev.filing.transactions[0].value == value  # over the threshold: the footnote is what kills it
        assert ev.signal is None


def test_abbreviations_do_not_split_a_sentence() -> None:
    # If "Inc." ended the sentence, "were purchased in the offering." would read as a statement.
    assert not_open_market("No shares of Example Robotics Inc. were purchased in the offering.") == (
        False,
        True,
    )
    assert not_open_market("Example Robotics Inc. shares were purchased in the offering.").stated
    assert not_open_market("No shares held by Jane A. Doe were purchased in the offering.") == (False, True)


def test_a_long_footnote_is_read_to_its_end() -> None:
    # Weighted-average boilerplate followed by the sentence that matters, all in one footnote.
    footnote = NO_VENUE[0] + " " + PLAN_STATEMENTS[0] + " " + VENUE_STATEMENTS[0]
    assert len(footnote) > 600
    assert plan_10b5_1(footnote) == TextFinding(True, True)
    assert not_open_market(footnote) == TextFinding(True, True)
    assert reasons(judge(noted(footnote))) == ["f4_plan_10b5_1"]


def test_only_the_first_part_of_an_oversized_text_is_read() -> None:
    statement = "The shares were acquired in a private placement."
    padding = "The reporting person is a director. " * (MAX_TEXT_CHARS // 36 + 1)
    assert not_open_market(statement + " " + padding).stated
    assert not_open_market(padding + statement) == TextFinding(False, False)
    huge = "purchased in the offering in the 10b5-1 plan " * 50_000
    assert not_open_market(huge).mentioned
    # the cut is made on the text as given: padding inside the limit is collapsed, beyond it is dropped
    assert plan_10b5_1("Rule 10" + " " * 50 + "b5-1 plan purchase.") == TextFinding(True, True)
    assert plan_10b5_1("Rule 10" + " " * MAX_TEXT_CHARS + "b5-1 plan purchase.") == TextFinding(False, False)


def test_the_amount_owned_column_is_read_apart_from_an_oversized_transaction_footnote() -> None:
    # The two sides of a row are read separately, so a transaction footnote that fills the length cap
    # does not push a statement on the amount-owned column out of what is read.
    padding = "The reporting person is a director. " * (MAX_TEXT_CHARS // 36 + 1)
    document = doc(
        row(notes=("F1",), holding_notes=("F2",)),
        notes={"F1": padding, "F2": "The shares were acquired in a private placement."},
    )
    ev = judge(document)
    assert reasons(ev) == [None]
    assert flags(ev) == ["offering_hint"]


# --- rule f: no usable share count or price ---------------------------------------------------------
@pytest.mark.parametrize(
    ("shares", "price"),
    [
        (None, 25.0),
        (0.0, 25.0),
        (-100.0, 25.0),
        (10_000.0, None),
        (10_000.0, 0.0),
        (10_000.0, -1.0),
        (None, None),
    ],
)
def test_purchase_without_usable_shares_or_price(shares: float | None, price: float | None) -> None:
    ev = judge(doc(row(shares=shares, price=price)))
    assert reasons(ev) == ["f4_no_price"]
    assert ev.filing.kill_reason == "f4_no_price"
    assert ev.filing.transactions[0].direction == DIR_BUY
    assert ev.signal is None and not ev.has_valid_purchase and ev.purchase_signatures == []


def test_price_given_only_in_a_footnote() -> None:
    document = load("purchase_footnote_only_price.xml")
    assert (document.rows[0].shares, document.rows[0].price) == (12_000.0, None)
    ev = judge(document)
    assert reasons(ev) == ["f4_no_price"]
    assert ev.filing.transactions[0].value is None


# --- first match wins -------------------------------------------------------------------------------
def test_rules_apply_in_order() -> None:
    placement = {"F1": "The shares were acquired in a private placement."}
    plan = {"F1": "The purchase was made pursuant to a Rule 10b5-1 trading plan."}
    known = frozenset({(CEO.cik, "2026-12-09", 10, 5.0)})
    amended = ctx(form_type="4/A", known_purchases=known)
    cases = [
        # a before c and d: a derivative row reported as disposed, with the box checked
        (doc(row(table=TABLE_DERIVATIVE, acquired="D"), box=True), None, "f4_derivative"),
        # c before d: disposed, with the box checked
        (doc(row(acquired="D"), box=True), None, "f4_disposition"),
        # d before e: a plan statement and a placement statement on the same row
        (doc(row(notes=("F1", "F2")), notes={**plan, "F2": placement["F1"]}), None, "f4_plan_10b5_1"),
        # d before f, e before f: no price
        (doc(row(price=None), box=True), None, "f4_plan_10b5_1"),
        (doc(row(price=None, notes=("F1",)), notes=placement), None, "f4_not_open_market"),
        # e before g: a repeated purchase whose footnote names a placement
        (
            doc(row(shares=10.0, price=5.0, notes=("F1",)), notes=placement, document_type="4/A"),
            amended,
            "f4_not_open_market",
        ),
        # g before h: a repeated purchase that is also under the threshold
        (doc(row(shares=10.0, price=5.0), document_type="4/A"), amended, "f4_amendment_duplicate"),
    ]
    for document, context, expected in cases:
        assert reasons(judge(document, context)) == [expected]


# --- rule g: amendments ------------------------------------------------------------------------------
def test_purchase_signature() -> None:
    assert purchase_signature("0000999101", row()) == ("0000999101", "2026-12-09", 10_000, 25.0)
    assert purchase_signature("0000999101", row(shares=10_000.4, price=25.50004)) == (
        "0000999101", "2026-12-09", 10_000, 25.5,
    )  # fmt: skip
    assert purchase_signature("0000999101", row(shares=9_999.6, price=12.34564)) == (
        "0000999101", "2026-12-09", 10_000, 12.3456,
    )  # fmt: skip
    stored = {"tx_date": "2026-12-09", "shares": 10_000.0, "price": 25.5, "tx_code": "P"}
    assert purchase_signature("0000999101", stored) == ("0000999101", "2026-12-09", 10_000, 25.5)
    assert purchase_signature("0000999101", row(shares=None, price=None, date=None)) == (
        "0000999101",
        None,
        0,
        0.0,
    )


def test_amendment_repeating_a_known_purchase_is_a_duplicate() -> None:
    original = judge(load("ceo_single_purchase.xml"))
    assert original.purchase_signatures == [("0000999101", "2026-12-09", 10_000, 25.5)]
    known = frozenset(original.purchase_signatures)
    ev = judge(load("amendment_repeats_purchase.xml"), ctx(form_type="4/A", known_purchases=known))
    assert reasons(ev) == ["f4_amendment_duplicate"]
    assert (ev.filing.disposition, ev.filing.kill_reason, ev.filing.form_type) == (
        KILLED,
        "f4_amendment_duplicate",
        "4/A",
    )
    assert ev.signal is None and not ev.has_valid_purchase and ev.purchase_signatures == []


def test_amendment_seen_before_its_original_is_kept() -> None:
    ev = judge(load("amendment_repeats_purchase.xml"), ctx(form_type="4/A"))
    assert reasons(ev) == [None]
    assert ev.signal is not None
    assert ev.signal.details["form_type"] == "4/A"
    assert ev.signal.details["amends"] is None  # the original is not on file
    assert ev.purchase_signatures == [("0000999101", "2026-12-09", 10_000, 25.5)]


def test_amendment_adding_a_purchase_keeps_only_the_new_row() -> None:
    known = frozenset(judge(load("ceo_single_purchase.xml")).purchase_signatures)
    context = ctx(form_type="4/A", known_purchases=known, amends="0000999001-26-000040")
    ev = judge(load("amendment_adds_purchase.xml"), context)
    assert reasons(ev) == ["f4_amendment_duplicate", None]
    assert ev.filing.disposition == KEPT
    signal = ev.signal
    assert signal is not None
    assert (signal.amount_usd, signal.quantity, signal.entry_price) == (103_200.0, 4_000.0, 25.8)
    assert signal.event_time == "2026-12-10"
    details = signal.details
    assert (details["rows"], details["first_tx_date"], details["last_tx_date"]) == (
        1,
        "2026-12-10",
        "2026-12-10",
    )
    assert details["amends"] == "0000999001-26-000040"  # the accession of the original
    assert details["shares_after"] == 114_000.0
    assert details["holding_increase_pct"] == pytest.approx(4_000 / 110_000 * 100)
    assert ev.purchase_signatures == [("0000999101", "2026-12-10", 4_000, 25.8)]


def test_known_purchases_only_matter_for_amendments() -> None:
    known = frozenset({(CEO.cik, "2026-12-09", 10_000, 25.0)})
    assert reasons(judge(doc(row()), ctx(known_purchases=known))) == [None]
    assert reasons(judge(doc(row(), document_type="4/A"), ctx(form_type="4/A", known_purchases=known))) == [
        "f4_amendment_duplicate"
    ]


def test_feed_or_document_can_say_it_is_an_amendment() -> None:
    known = frozenset({(CEO.cik, "2026-12-09", 10_000, 25.0)})
    by_feed = judge(doc(row(), document_type="4"), ctx(form_type="4/A", known_purchases=known))
    by_document = judge(doc(row(), document_type="4/A"), ctx(form_type="4", known_purchases=known))
    for ev in (by_feed, by_document):
        assert reasons(ev) == ["f4_amendment_duplicate"]
        assert ev.filing.form_type == "4/A"


def test_duplicate_is_matched_on_any_joint_filer() -> None:
    known = frozenset({(FUND.cik, "2026-12-09", 10_000, 25.0)})
    document = doc(row(), owners=(CEO, FUND), document_type="4/A")
    assert reasons(judge(document, ctx(form_type="4/A", known_purchases=known))) == ["f4_amendment_duplicate"]


@pytest.mark.parametrize(
    "signature",
    [
        (CEO.cik, "2026-12-09", 10_000, 25.01),  # corrected price
        (CEO.cik, "2026-12-09", 9_000, 25.0),  # corrected share count
        (CEO.cik, "2026-12-08", 10_000, 25.0),  # corrected date
        (DIRECTOR.cik, "2026-12-09", 10_000, 25.0),  # somebody else's purchase
    ],
)
def test_corrected_purchase_in_an_amendment_is_not_a_duplicate(signature) -> None:
    context = ctx(form_type="4/A", known_purchases=frozenset({signature}))
    assert reasons(judge(doc(row(), document_type="4/A"), context)) == [None]


def test_sub_cent_price_correction_is_not_a_duplicate() -> None:
    document = doc(row(price=12.3456), document_type="4/A")
    same = frozenset({(CEO.cik, "2026-12-09", 10_000, 12.3456)})
    in_cents = frozenset({(CEO.cik, "2026-12-09", 10_000, 12.35)})
    assert reasons(judge(document, ctx(form_type="4/A", known_purchases=same))) == ["f4_amendment_duplicate"]
    assert reasons(judge(document, ctx(form_type="4/A", known_purchases=in_cents))) == [None]


def test_amends_key_exists_only_for_amendments() -> None:
    plain = judge(doc(row()), ctx(amends="0000999001-26-000040")).signal
    amended = judge(
        doc(row(), document_type="4/A", original="2026-12-01"),
        ctx(form_type="4/A", amends="0000999001-26-000040"),
    ).signal
    unknown = judge(doc(row(), document_type="4/A", original="2026-12-01")).signal
    assert plain is not None and "amends" not in plain.details
    assert amended is not None and amended.details["amends"] == "0000999001-26-000040"
    # the date of the original submission is not an accession: unknown stays None
    assert unknown is not None and unknown.details["amends"] is None


def test_original_whose_amendment_was_stored_first_is_a_duplicate() -> None:
    # The amendment came first (the original failed or was queued) and already carries the purchase.
    amended = frozenset({(CEO.cik, "2026-12-09", 10_000, 25.0)})
    ev = judge(doc(row(), row(shares=4_000.0, date="2026-12-10")), ctx(amended_purchases=amended))
    assert reasons(ev) == ["f4_amendment_duplicate", None]
    assert ev.filing.disposition == KEPT and ev.signal is not None and ev.signal.amount_usd == 100_000.0
    # a 4/A is checked against stored purchases, not against other amendments
    again = judge(doc(row(), document_type="4/A"), ctx(form_type="4/A", amended_purchases=amended))
    assert reasons(again) == [None]


# --- rule h: the dollar threshold -------------------------------------------------------------------
def test_threshold_is_applied_to_the_combined_value() -> None:
    ev = judge(
        doc(row(shares=2_400.0, after=102_400.0), row(shares=2_000.0, date="2026-12-10", after=104_400.0))
    )
    assert [t.value for t in ev.filing.transactions] == [60_000.0, 50_000.0]  # each alone is under $100,000
    assert reasons(ev) == [None, None]
    assert ev.signal is not None and ev.signal.amount_usd == 110_000.0


def test_valid_purchases_under_the_threshold_are_killed_together() -> None:
    ev = judge(doc(row(shares=2_400.0), row(shares=1_200.0, date="2026-12-10")))
    assert reasons(ev) == ["f4_below_threshold", "f4_below_threshold"]
    assert (ev.filing.disposition, ev.filing.kill_reason) == (KILLED, "f4_below_threshold")
    assert ev.signal is None
    # still genuine open-market purchases: cluster evidence for the issuer changed
    assert ev.has_valid_purchase
    assert ev.purchase_signatures == [
        (CEO.cik, "2026-12-09", 2_400, 25.0),
        (CEO.cik, "2026-12-10", 1_200, 25.0),
    ]
    assert [t.direction for t in ev.filing.transactions] == [DIR_BUY, DIR_BUY]


@pytest.mark.parametrize(
    ("min_usd", "kept"), [(250_000.0, True), (250_000.01, False), (249_999.99, True), (0.0, True)]
)
def test_threshold_boundary(min_usd: float, kept: bool) -> None:
    ev = judge(doc(row()), min_usd=min_usd)  # exactly $250,000
    assert (ev.signal is not None) is kept
    assert reasons(ev) == [None if kept else "f4_below_threshold"]


def test_rows_killed_for_another_reason_do_not_count_toward_the_threshold() -> None:
    note = {"F1": "The purchase was made pursuant to a Rule 10b5-1 trading plan."}
    ev = judge(doc(row(shares=2_400.0, notes=("F1",)), row(shares=2_400.0, date="2026-12-10"), notes=note))
    assert reasons(ev) == ["f4_plan_10b5_1", "f4_below_threshold"]
    assert ev.filing.kill_reason == "f4_below_threshold"
    assert ev.purchase_signatures == [(CEO.cik, "2026-12-10", 2_400, 25.0)]


def test_below_threshold_fixture() -> None:
    ev = judge(load("purchase_below_threshold.xml"))
    assert reasons(ev) == ["f4_below_threshold"]
    assert ev.filing.transactions[0].value == 9_000.0
    assert ev.has_valid_purchase and ev.signal is None


# --- the filing verdict -----------------------------------------------------------------------------
PRIORITY = [
    "f4_below_threshold",
    "f4_plan_10b5_1",
    "f4_not_open_market",
    "f4_no_price",
    "f4_amendment_duplicate",
    "f4_disposition",
]
ROW_FOR_REASON = {
    "f4_below_threshold": row(shares=10.0, price=5.0, date="2026-12-01"),
    "f4_plan_10b5_1": row(notes=("PLAN",)),
    "f4_not_open_market": row(notes=("PLACEMENT",)),
    "f4_no_price": row(price=None),
    "f4_amendment_duplicate": row(shares=777.0, price=11.0),
    "f4_disposition": row(acquired="D"),
}
PRIORITY_NOTES = {
    "PLAN": "The purchase was made pursuant to a Rule 10b5-1 trading plan.",
    "PLACEMENT": "The shares were acquired in a private placement.",
}


def test_priority_list_is_the_documented_one() -> None:
    assert list(PURCHASE_REASON_PRIORITY) == PRIORITY


@pytest.mark.parametrize("first", range(len(PRIORITY)))
def test_killed_filing_with_a_purchase_reports_the_reason_that_explains_it(first: int) -> None:
    present = PRIORITY[first:]
    # lowest priority first, and one grant row: every reason is as common as the grant, so the tie is
    # broken by what explains the purchase
    rows = [ROW_FOR_REASON[reason] for reason in reversed(present)] + [row("A")]
    # only the footnotes a row refers to: one that no row refers to would be read like the remarks
    notes = {note_id: PRIORITY_NOTES[note_id] for r in rows for note_id in r.footnote_ids}
    known = frozenset({(CEO.cik, "2026-12-09", 777, 11.0)})
    ev = judge(doc(*rows, notes=notes, document_type="4/A"), ctx(form_type="4/A", known_purchases=known))
    assert reasons(ev) == [*reversed(present), "f4_grant_award"]
    assert (ev.filing.disposition, ev.filing.kill_reason) == (KILLED, present[0])


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        # docs/ARCHITECTURE.md rule 3: the reason shared by most rows names the filing
        (
            (row(price=None), row("S", acquired="D"), row("S", acquired="D"), row("S", acquired="D")),
            "f4_sale",
        ),
        ((row(acquired="D"), *[row("A")] * 4), "f4_grant_award"),
        ((row(price=None), row(price=None), row("S", acquired="D")), "f4_no_price"),
    ],
)
def test_most_common_reason_names_a_killed_filing_even_with_a_purchase(rows, expected: str) -> None:
    ev = judge(doc(*rows))
    assert (ev.filing.disposition, ev.filing.kill_reason) == (KILLED, expected)


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        ("ASS", "f4_sale"),  # most frequent
        ("AS", "f4_grant_award"),  # tie: the earliest row
        ("SA", "f4_sale"),
        ("MAS", "f4_option_exercise"),
        ("AAMX", "f4_grant_award"),  # two grants, two exercises: the grant row comes first
        ("FGG", "f4_gift"),
        ("JJA", "f4_other_code"),
    ],
)
def test_killed_filing_without_a_purchase_reports_the_most_frequent_reason(codes: str, expected: str) -> None:
    ev = judge(doc(*(row(code) for code in codes)))
    assert (ev.filing.disposition, ev.filing.kill_reason) == (KILLED, expected)


def test_derivative_rows_count_when_reasons_are_tallied() -> None:
    option = row("M", table=TABLE_DERIVATIVE, title="Stock Option (Right to Buy)")
    assert judge(doc(row("A"), option, option)).filing.kill_reason == "f4_derivative"
    exercise = judge(load("option_exercise_same_day_sale.xml"))
    assert reasons(exercise) == ["f4_option_exercise", "f4_sale", "f4_derivative"]
    assert exercise.filing.kill_reason == "f4_option_exercise"
    assert [t.direction for t in exercise.filing.transactions] == [DIR_OTHER, DIR_SELL, DIR_OTHER]


def test_grant_and_withholding_and_gift_fixtures() -> None:
    grant = judge(load("grant_and_tax_withholding.xml"))
    assert reasons(grant) == ["f4_grant_award", "f4_tax_withholding"]
    assert grant.filing.kill_reason == "f4_grant_award"
    gift = judge(load("gift.xml"))
    assert reasons(gift) == ["f4_gift"]
    assert gift.filing.kill_reason == "f4_gift"


def test_filing_is_kept_when_any_row_survives() -> None:
    ev = judge(load("mixed_grant_and_purchase.xml"))
    assert reasons(ev) == ["f4_grant_award", None]
    assert [t.disposition for t in ev.filing.transactions] == [KILLED, KEPT]
    assert (ev.filing.disposition, ev.filing.kill_reason) == (KEPT, None)
    assert [t.seq for t in ev.filing.kept_transactions()] == [2]
    assert ev.signal is not None
    assert (ev.signal.amount_usd, ev.signal.details["rows"]) == (200_000.0, 1)


def test_no_transaction_rows_at_all() -> None:
    for document in (doc(), load("holdings_only.xml")):
        ev = judge(document)
        assert ev.filing.transactions == []
        assert (ev.filing.disposition, ev.filing.kill_reason) == (KILLED, "f4_no_transactions")
        assert ev.signal is None and not ev.has_valid_purchase


@pytest.mark.parametrize("document_type", ["3", "3/A", "5", "5/A", "", "144"])
def test_other_forms_are_refused(document_type: str) -> None:
    with pytest.raises(Form4Error, match="not a Form 4"):
        evaluate(doc(row(), document_type=document_type), ctx(), min_usd=MIN_USD)


def test_feed_form_type_is_checked_and_normalised() -> None:
    with pytest.raises(Form4Error, match="not a Form 4"):
        evaluate(doc(row()), ctx(form_type="5"), min_usd=MIN_USD)
    assert evaluate(doc(row()), ctx(form_type=""), min_usd=MIN_USD).filing.form_type == "4"
    assert evaluate(doc(row()), ctx(form_type=" 4/a "), min_usd=MIN_USD).filing.form_type == "4/A"


def test_every_reason_the_rules_can_give_is_a_known_kill_code() -> None:
    constants = {value for name, value in vars(form4_rules).items() if name.startswith("F4_")}
    assert constants == {code for code in KILL_REASONS if code.startswith("f4_")} - {"f4_unreadable"}
    assert set(CODE_REASONS.values()) | set(PURCHASE_REASON_PRIORITY) <= constants


# --- what a filing and its rows look like -----------------------------------------------------------
QUILLFEATHER = {
    "cik": "0000999101",
    "name": "QUILLFEATHER MARTA J",
    "is_officer": True,
    "is_director": True,
    "is_ten_percent_owner": False,
    "officer_title": "President and Chief Executive Officer",
}


def test_filing_and_row_fields() -> None:
    ev = judge(load("ceo_single_purchase.xml"), ctx(sic="3569", sector="industrials"))
    assert ev.filing == Filing(
        source=SRC_FORM4,
        ext_id=ACCESSION,
        url=INDEX_URL,
        actor="QUILLFEATHER MARTA J",
        disposition=KEPT,
        kill_reason=None,
        actor_id="0000999101",
        subject="EXRB",
        subject_name="Example Robotics Inc",
        form_type="4",
        published_at=ACCEPTED,
        is_backfill=False,
        transactions=[
            Transaction(
                seq=1,
                tx_code="P",
                direction=DIR_BUY,
                disposition=KEPT,
                kill_reason=None,
                actor="QUILLFEATHER MARTA J",
                actor_id="0000999101",
                actor_role="President and Chief Executive Officer",
                ticker="EXRB",
                asset_name="Common Stock",
                asset_type="non_derivative",
                tx_date="2026-12-09",
                shares=10_000.0,
                price=25.5,
                value=255_000.0,
                owner="D",
                details={
                    "issuer_cik": "0000999001",
                    "nature": None,
                    "shares_after": 110_000.0,
                    "footnote_ids": [],
                },
            )
        ],
        payload={
            "schema": "X0508",
            "period": "2026-12-09",
            "aff10b5_one": False,
            "owners": [QUILLFEATHER],
            "footnote_flags": [],
        },
    )
    assert ev.has_valid_purchase


def test_signal_matches_the_insider_buy_contract() -> None:
    ev = judge(load("ceo_single_purchase.xml"), ctx(sic="3569", sector="industrials"))
    assert ev.signal == Signal(
        kind=KIND_INSIDER_BUY,
        key=ACCESSION,
        bot=BOT_FORM4,
        subject="EXRB",
        subject_name="Example Robotics Inc",
        actor="QUILLFEATHER MARTA J",
        direction=DIR_BUY,
        official_url=INDEX_URL,
        actor_role="President and Chief Executive Officer",
        amount_usd=255_000.0,
        quantity=10_000.0,
        entry_price=25.5,
        event_time="2026-12-09",
        published_at=ACCEPTED,
        is_backfill=False,
        filing_ids=[],
        details={
            "issuer_cik": "0000999001",
            "accession": ACCESSION,
            "form_type": "4",
            "owners": [QUILLFEATHER],
            "role_class": "ceo",
            "is_entity": False,
            "rows": 1,
            "first_tx_date": "2026-12-09",
            "last_tx_date": "2026-12-09",
            "shares_after": 110_000.0,
            "holding_increase_pct": 10.0,
            "new_position": False,
            "business_days_to_file": 1,
            "counted_from": "2026-12-09",
            "late": False,
            "date_problems": [],
            "footnote_flags": [],
            "sic": "3569",
            "sector": "industrials",
            "security_titles": ["Common Stock"],
            "equity_swap": False,
        },
    )


def test_several_rows_are_summed_and_volume_weighted() -> None:
    ev = judge(load("multi_row_weighted_average.xml"), ctx(filed_date="2026-12-11"))
    assert [t.value for t in ev.filing.transactions] == [48_400.0, 37_050.0, 37_215.0]
    signal = ev.signal
    assert signal is not None
    assert signal.amount_usd == 122_665.0
    assert signal.quantity == 10_000.0
    assert signal.entry_price == 12.2665  # 122,665 / 10,000, not the mean of the three prices
    assert signal.event_time == "2026-12-10"
    details = signal.details
    assert (details["rows"], details["first_tx_date"], details["last_tx_date"]) == (
        3,
        "2026-12-09",
        "2026-12-10",
    )
    assert (details["shares_after"], details["holding_increase_pct"]) == (60_000.0, 20.0)
    assert details["role_class"] == "cfo"
    assert details["footnote_flags"] == ["price_range"]
    # counted from the first purchase (12-09); every purchase was reported in time
    assert (details["business_days_to_file"], details["late"]) == (2, False)
    assert [t.details["footnote_ids"] for t in ev.filing.transactions] == [["F1"], ["F2"], ["F3"]]


def test_event_time_is_the_latest_kept_date_whatever_the_row_order() -> None:
    ev = judge(doc(row(date="2026-12-10"), row(date="2026-12-08"), row(date="2026-12-09")))
    assert ev.signal is not None
    assert ev.signal.event_time == "2026-12-10"
    assert (ev.signal.details["first_tx_date"], ev.signal.details["last_tx_date"]) == (
        "2026-12-08",
        "2026-12-10",
    )


@pytest.mark.parametrize("tickers", [None, ()])
def test_purchase_in_an_issuer_without_a_trading_symbol_is_not_an_open_market_buy(tickers) -> None:
    # No symbol in the document and none listed by EDGAR: there is no public market to buy in.
    ev = judge(load("ticker_none.xml"), ctx(issuer_tickers=tickers))
    assert reasons(ev) == ["f4_not_open_market"]
    assert (ev.filing.disposition, ev.filing.kill_reason) == (KILLED, "f4_not_open_market")
    assert ev.signal is None and not ev.has_valid_purchase and ev.purchase_signatures == []
    assert ev.filing.subject is None and ev.filing.transactions[0].ticker is None


def test_issuer_without_a_symbol_is_tracked_by_cik() -> None:
    # A footnote that says open market keeps the purchase, flagged as doubtful.
    ev = judge(noted("Purchased in the open market.", symbol=None), ctx(issuer_tickers=()))
    assert reasons(ev) == [None]
    assert flags(ev) == ["offering_hint"]
    assert ev.filing.subject is None
    assert ev.filing.transactions[0].ticker is None
    assert ev.signal is not None
    assert ev.signal.subject == "CIK0000999001"
    assert ev.signal.subject_name == "Example Robotics Inc"
    assert ev.signal.details["issuer_cik"] == "0000999001"


def test_symbol_missing_from_the_document_but_listed_by_edgar() -> None:
    ev = judge(load("ticker_none.xml"), ctx(issuer_tickers=("EXHC",)))
    assert reasons(ev) == [None]
    assert flags(ev) == []
    assert ev.signal is not None
    # the one ticker EDGAR lists is the issuer's trading symbol
    assert (ev.filing.subject, ev.filing.transactions[0].ticker, ev.signal.subject) == (
        "EXHC",
        "EXHC",
        "EXHC",
    )
    # with several listed tickers the document does not say which one was bought
    several = judge(load("ticker_none.xml"), ctx(issuer_tickers=("EXHC", "EXHCP")))
    assert reasons(several) == [None]
    assert several.signal is not None and several.signal.subject == "CIK0000999008"
    assert several.filing.subject is None


def test_best_ranked_owner_leads_the_rows_and_the_signal() -> None:
    ev = judge(doc(row(), owners=(DIRECTOR, CEO, OFFICER)))
    filing, signal = ev.filing, ev.signal
    assert signal is not None
    assert filing.actor == "ROE RICHARD; DOE JANE Q; POE ALEX"
    assert filing.actor_id == DIRECTOR.cik  # the first owner as filed
    tx = filing.transactions[0]
    assert (tx.actor, tx.actor_id, tx.actor_role) == ("DOE JANE Q", CEO.cik, "Chief Executive Officer")
    assert (signal.actor, signal.actor_role) == ("DOE JANE Q and 2 others", "Chief Executive Officer")
    assert signal.details["role_class"] == "ceo"
    assert [o["cik"] for o in filing.payload["owners"]] == [DIRECTOR.cik, CEO.cik, OFFICER.cik]
    assert [o["cik"] for o in signal.details["owners"]] == [CEO.cik, DIRECTOR.cik, OFFICER.cik]
    assert ev.purchase_signatures == [(CEO.cik, "2026-12-09", 10_000, 25.0)]
    assert judge(doc(row(), owners=(DIRECTOR, CEO))).signal.actor == "DOE JANE Q and 1 other"


def test_joint_entity_filers() -> None:
    ev = judge(load("joint_filers_entities.xml"))
    signal = ev.signal
    assert signal is not None
    assert (
        ev.filing.actor
        == "Example Ventures Fund II, L.P.; Example Ventures GP LLC; Example Capital Management Inc"
    )
    assert ev.filing.actor_id == "0000999120"
    assert (signal.actor, signal.actor_role) == ("Example Ventures Fund II, L.P. and 2 others", "10% Owner")
    assert signal.details["role_class"] == "ten_percent_owner"
    assert signal.details["is_entity"] is True
    assert [o["name"] for o in signal.details["owners"]] == [
        "Example Ventures Fund II, L.P.",
        "Example Ventures GP LLC",
        "Example Capital Management Inc",
    ]
    assert signal.details["holding_increase_pct"] == 4.0  # 100,000 on top of 2,500,000


def test_one_natural_person_among_the_owners_is_not_an_entity_filing() -> None:
    assert judge(doc(row(), owners=(FUND, DIRECTOR))).signal.details["is_entity"] is False
    assert judge(doc(row(), owners=(FUND,))).signal.details["is_entity"] is True
    # the fund leads (first of two equal roles), but a person files with it
    person = ReportingOwner("0000999123", "WINTERBOURNE ADA J", is_ten_percent_owner=True)
    signal = judge(doc(row(), owners=(FUND, person))).signal
    assert signal is not None
    assert signal.actor == f"{FUND.name} and 1 other"
    assert signal.details["is_entity"] is False


def test_title_taken_from_the_remarks() -> None:
    ev = judge(load("officer_title_see_remarks.xml"))
    assert ev.signal is not None
    assert ev.signal.actor_role == "Chief Financial Officer and Treasurer"
    assert ev.signal.details["role_class"] == "cfo"
    assert ev.filing.transactions[0].actor_role == "Chief Financial Officer and Treasurer"
    assert ev.signal.details["owners"][0]["officer_title"] == "See Remarks"  # as filed
    assert flags(ev) == []  # a title in the remarks is not a caution


def test_owner_without_a_name_is_shown_by_cik() -> None:
    ev = judge(doc(row(), owners=(ReportingOwner("0000999150", "", is_director=True),)))
    assert ev.filing.actor == "CIK 0000999150"
    assert ev.signal is not None and ev.signal.actor == "CIK 0000999150"


def test_backfill_and_feed_fields_are_carried() -> None:
    ev = judge(doc(row()), ctx(is_backfill=True, accepted_at="2026-12-10T22:15:00Z"))
    assert ev.filing.is_backfill is True
    assert ev.filing.published_at == "2026-12-10T22:15:00Z"
    assert ev.signal is not None
    assert ev.signal.is_backfill is True
    assert ev.signal.published_at == "2026-12-10T22:15:00Z"
    assert (ev.signal.key, ev.signal.official_url, ev.filing.url) == (ACCESSION, INDEX_URL, INDEX_URL)


@pytest.mark.parametrize(
    ("sic", "sector", "expected"),
    [
        ("3674", None, "technology"),
        ("3674", "industrials", "industrials"),
        (None, None, None),
        ("zzzz", None, None),
    ],
)
def test_sector_comes_from_the_feed_or_from_the_sic_code(sic, sector, expected) -> None:
    signal = judge(doc(row()), ctx(sic=sic, sector=sector)).signal
    assert signal is not None
    assert (signal.details["sic"], signal.details["sector"]) == (sic, expected)


def test_row_values_and_sides() -> None:
    document = doc(
        row("S", acquired="D", shares=1_000.0, price=40.0),
        row("A", price=0.0),
        row(price=None),
        row("", shares=None, price=None, ownership="I", nature="By Spouse", after=500.0),
    )
    txs = judge(document).filing.transactions
    assert [t.value for t in txs] == [40_000.0, 0.0, None, None]
    assert [t.tx_code for t in txs] == ["S", "A", "P", "?"]
    assert [t.direction for t in txs] == [DIR_SELL, DIR_OTHER, DIR_BUY, DIR_OTHER]
    assert [t.owner for t in txs] == ["D", "D", "D", "I"]
    assert txs[3].details == {
        "issuer_cik": "0000999001",
        "nature": "By Spouse",
        "shares_after": 500.0,
        "footnote_ids": [],
    }


def test_old_schema_document_without_the_box() -> None:
    document = load("old_schema_no_aff10b5.xml")
    assert document.aff10b5_one is None
    ev = judge(document, ctx(accepted_at="2019-05-15T20:10:00Z", filed_date="2019-05-15"))
    assert ev.filing.payload["aff10b5_one"] is None
    assert ev.filing.payload["schema"] == "X0306"
    assert ev.signal is not None
    assert (ev.signal.amount_usd, ev.signal.details["holding_increase_pct"]) == (120_000.0, 5.0)
    assert (ev.signal.details["business_days_to_file"], ev.signal.details["late"]) == (1, False)


# --- holding arithmetic -----------------------------------------------------------------------------
def holding(shares: float | None, *, table: str = TABLE_NON_DERIVATIVE, ownership: str = "D") -> Form4Holding:
    return Form4Holding(
        table, "Common Stock", shares, None, ownership, None if ownership == "D" else "By Spouse", []
    )


def stake(document: Form4Doc, context: Form4Context | None = None) -> tuple[float | None, float | None, bool]:
    signal = judge(document, context).signal
    assert signal is not None
    details = signal.details
    return details["shares_after"], details["holding_increase_pct"], details["new_position"]


def test_single_purchase_on_top_of_an_existing_holding() -> None:
    assert stake(doc(row(shares=10_000.0, after=110_000.0))) == (110_000.0, 10.0, False)


def test_running_balance_over_several_rows() -> None:
    document = doc(row(shares=4_000.0, after=54_000.0), row(shares=6_000.0, after=60_000.0))
    assert stake(document) == (60_000.0, 20.0, False)  # 10,000 bought on top of 50,000


def test_percentage_is_exact_for_round_numbers() -> None:
    document = doc(row(shares=10_000.0, after=110_000.0), row(shares=4_000.0, after=114_000.0))
    assert stake(document) == (114_000.0, 14.0, False)


def test_final_total_repeated_on_every_row() -> None:
    # Filers sometimes print the closing balance on each line instead of a running balance.
    repeated = doc(row(shares=2_000.0, after=12_000.0), row(shares=2_000.0, after=12_000.0))
    assert stake(repeated) == (12_000.0, 50.0, False)  # 4,000 bought on top of 8,000
    first_shares = doc(row(shares=2_000.0, after=4_000.0), row(shares=2_000.0, after=4_000.0))
    assert stake(first_shares) == (4_000.0, None, True)


def test_repeated_closing_balance_undoes_sales_made_after_the_first_purchase() -> None:
    sale = row("S", acquired="D", shares=2_000.0, price=26.0, after=12_000.0)
    between = doc(row(shares=2_000.0, after=12_000.0), sale, row(shares=2_000.0, after=12_000.0))
    assert stake(between) == (12_000.0, 40.0, False)  # 12,000 - (2,000 - 2,000 + 2,000) = 10,000 before
    trailing = doc(row(after=105_000.0), row("S", acquired="D", shares=5_000.0, after=105_000.0))
    assert stake(trailing) == (105_000.0, 10.0, False)  # 105,000 + 5,000 - 10,000 = 100,000 before
    # a grant before the first purchase is already inside the balance that purchase started from
    grant = row("A", shares=1_000.0, price=0.0, after=12_000.0)
    assert stake(doc(grant, row(shares=4_000.0, after=12_000.0))) == (12_000.0, 50.0, False)


def test_repeated_closing_balance_with_a_row_that_cannot_be_undone_is_unknown() -> None:
    unknown = row("J", acquired=None, shares=None, price=None, after=12_000.0)
    document = doc(row(shares=2_000.0, after=12_000.0), unknown, row(shares=2_000.0, after=12_000.0))
    assert stake(document) == (12_000.0, None, False)
    no_side = dataclasses.replace(unknown, shares=500.0)
    document = doc(row(shares=2_000.0, after=12_000.0), no_side, row(shares=2_000.0, after=12_000.0))
    assert stake(document) == (12_000.0, None, False)
    no_count = dataclasses.replace(unknown, acquired_disposed="D")
    document = doc(row(shares=2_000.0, after=12_000.0), no_count, row(shares=2_000.0, after=12_000.0))
    assert stake(document) == (12_000.0, None, False)


def test_kept_purchase_without_a_side_counts_as_acquired_in_a_repeated_balance() -> None:
    document = doc(row(shares=2_000.0, acquired=None, after=12_000.0), row(shares=2_000.0, after=12_000.0))
    assert stake(document) == (12_000.0, 50.0, False)


def test_sale_between_two_purchases_keeps_the_running_balance_reading() -> None:
    document = doc(
        row(shares=2_000.0, after=12_000.0),
        row("S", acquired="D", shares=2_000.0, price=26.0, after=10_000.0),
        row(shares=2_000.0, after=12_000.0),
    )
    assert stake(document) == (12_000.0, 40.0, False)  # 4,000 bought, 10,000 held before the first purchase
    # the purchases happen to end on the same balance, but the sales between and after them show that
    # the column is a running balance
    later_sale = row("S", acquired="D", shares=1_000.0, price=26.0, after=11_000.0)
    assert stake(doc(*document.rows, later_sale)) == (12_000.0, 40.0, False)


def test_rows_of_another_ownership_line_or_table_do_not_decide_how_the_balance_is_read() -> None:
    purchases = (row(shares=2_000.0, after=12_000.0), row(shares=2_000.0, after=12_000.0))
    trust = row("J", acquired="A", shares=500.0, price=None, after=30_000.0, ownership="I", nature="By Trust")
    assert stake(doc(*purchases, trust)) == (12_000.0, 50.0, False)  # 4,000 bought on top of 8,000
    # a derivative row typed with the same security title is still another table
    option = row("M", table=TABLE_DERIVATIVE, shares=500.0, price=5.0, after=5_000.0)
    assert stake(doc(*purchases, option)) == (12_000.0, 50.0, False)


def test_first_shares_are_a_new_position() -> None:
    assert stake(doc(row(shares=4_000.0, after=4_000.0))) == (4_000.0, None, True)
    assert stake(load("ticker_none.xml"), ctx(issuer_tickers=("EXHC",))) == (10_000.0, None, True)


@pytest.mark.parametrize(
    ("holdings", "new_position"),
    [
        ((holding(9_000.0, ownership="I"),), False),  # shares held another way
        ((holding(None),), False),  # a holding line whose amount is only in a footnote
        ((holding(0.0),), True),  # a line that says nothing is held
        ((holding(5_000.0, table=TABLE_DERIVATIVE),), True),  # options are not shares
    ],
)
def test_new_position_needs_no_other_shares_in_the_document(holdings, new_position: bool) -> None:
    document = doc(row(shares=4_000.0, after=4_000.0), holdings=holdings)
    assert stake(document) == (4_000.0, None, new_position)


def test_shares_left_on_another_transaction_line_rule_out_a_new_position() -> None:
    def sale(after: float) -> Form4Row:
        return row("S", acquired="D", shares=100.0, ownership="I", nature="By Trust", after=after)

    assert stake(doc(row(shares=4_000.0, after=4_000.0), sale(900.0))) == (4_000.0, None, False)
    assert stake(doc(row(shares=4_000.0, after=4_000.0), sale(0.0))) == (4_000.0, None, True)
    other_class = row("A", title="Class B Common Stock", price=0.0, after=50_000.0)
    assert stake(doc(row(shares=4_000.0, after=4_000.0), other_class)) == (4_000.0, None, False)


def test_inconsistent_balance_gives_no_percentage() -> None:
    # Fewer shares owned afterwards than were bought: the balance cannot be read, so nothing is claimed.
    assert stake(doc(row(shares=4_000.0, after=3_000.0))) == (3_000.0, None, False)
    assert stake(doc(row(shares=10_000.0, after=5_000.0))) == (5_000.0, None, False)
    assert stake(doc(row(shares=10_000.0, after=0.0))) == (0.0, None, False)
    assert stake(doc(row(shares=3_000.0, price=50.0, after=2_000.0))) == (2_000.0, None, False)


def test_missing_amount_owned_means_unknown() -> None:
    assert stake(doc(row(shares=4_000.0, after=None))) == (None, None, False)
    assert stake(doc(row(shares=4_000.0, after=None), row(shares=4_000.0, after=8_000.0))) == (
        8_000.0,
        None,
        False,
    )
    assert stake(doc(row(shares=4_000.0, after=4_000.0), row(shares=4_000.0, after=None))) == (
        None,
        None,
        False,
    )


def test_line_with_the_most_purchased_dollars_is_measured() -> None:
    direct = row(shares=2_000.0, price=10.0, after=12_000.0)  # $20,000
    trust = row(shares=10_000.0, price=10.0, after=30_000.0, ownership="I", nature="By Trust")  # $100,000
    assert stake(doc(direct, trust)) == (30_000.0, 50.0, False)
    assert stake(doc(trust, direct)) == (30_000.0, 50.0, False)


def test_indirect_lines_are_told_apart_by_their_nature_text() -> None:
    same_line = doc(
        row(shares=2_000.0, after=22_000.0, ownership="I", nature="By Family Trust"),
        row(shares=2_000.0, after=24_000.0, ownership="I", nature="by  family trust"),
    )
    assert stake(same_line) == (24_000.0, 20.0, False)  # 4,000 on top of 20,000
    two_lines = doc(
        row(shares=3_000.0, after=13_000.0, ownership="I", nature="By Trust A"),  # $75,000
        row(shares=2_000.0, after=2_000.0, ownership="I", nature="By Trust B"),  # $50,000
    )
    assert stake(two_lines) == (13_000.0, 30.0, False)


def test_indirect_trust_fixture() -> None:
    ev = judge(load("director_indirect_trust.xml"))
    assert ev.signal is not None
    details = ev.signal.details
    assert (details["shares_after"], details["holding_increase_pct"], details["new_position"]) == (
        25_000.0,
        25.0,
        False,
    )
    assert details["footnote_flags"] == ["indirect"]
    assert details["role_class"] == "director"
    assert ev.signal.actor_role == "Director"
    tx = ev.filing.transactions[0]
    assert (tx.owner, tx.details["nature"], tx.details["footnote_ids"]) == ("I", "By Family Trust", ["F1"])


# --- timeliness -------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("traded", "filed", "days", "late"),
    [
        ("2026-12-09", "2026-12-09", 0, False),  # Wednesday, same day
        ("2026-12-09", "2026-12-10", 1, False),
        ("2026-12-09", "2026-12-11", 2, False),  # the last timely day
        ("2026-12-09", "2026-12-14", 3, True),  # Monday: one business day too many
        ("2026-12-11", "2026-12-15", 2, False),  # Friday -> Tuesday: the weekend does not count
        ("2026-12-11", "2026-12-14", 1, False),
        ("2026-12-11", "2026-12-16", 3, True),
        ("2026-12-12", "2026-12-15", 2, False),  # a Saturday trade date
        ("2026-12-24", "2026-12-29", 2, False),  # Thursday -> Tuesday: Christmas Day (Friday) and the weekend
        ("2026-12-24", "2026-12-30", 3, True),
        ("2026-12-31", "2027-01-05", 2, False),  # New Year's Day 2027 is a Friday
        ("2026-12-31", "2027-01-06", 3, True),
        ("2026-12-10", "2026-12-10", 0, False),  # filed on the trade day
        ("2026-12-10", "2026-12-09", None, None),  # filed "before" the trade: the dates contradict
    ],
)
def test_business_days_to_file(traded: str, filed: str, days: int | None, late: bool | None) -> None:
    signal = judge(doc(row(date=traded)), ctx(filed_date=filed, accepted_at=None)).signal
    assert signal is not None
    assert (signal.details["business_days_to_file"], signal.details["late"]) == (days, late)


def test_timeliness_counts_from_the_earliest_kept_transaction() -> None:
    # Section 16(a) gives every purchase its own two business days: the 12-08 one was due by 12-10.
    document = doc(row(date="2026-12-08"), row(date="2026-12-10"))
    signal = judge(document, ctx(filed_date="2026-12-14")).signal
    assert signal is not None
    assert (signal.details["business_days_to_file"], signal.details["late"]) == (4, True)
    assert signal.event_time == "2026-12-10"  # the news is still dated by the latest purchase


def test_one_late_purchase_makes_the_filing_late_however_recent_the_others_are() -> None:
    """Monday 2026-11-30 and Thursday 2026-12-10 on one Form 4 filed on Friday 2026-12-11: the 12-10
    purchase is on time, the 11-30 one was reported nine business days after it happened."""
    document = doc(row(date="2026-11-30"), row(date="2026-12-10"))
    signal = judge(document, ctx(filed_date="2026-12-11", accepted_at="2026-12-11T21:31:00Z")).signal
    assert signal is not None
    details = signal.details
    assert (details["first_tx_date"], details["last_tx_date"]) == ("2026-11-30", "2026-12-10")
    assert (details["business_days_to_file"], details["late"]) == (9, True)


@pytest.mark.parametrize(
    ("dates", "days", "late"),
    [
        (("2026-12-09", "2026-12-14"), 1, None),  # a purchase dated after the filing: the dates contradict
        (("2026-12-01", "2026-12-14"), 7, True),  # still late: the 12-01 purchase was due by 12-03
        (("2026-12-14",), None, None),
        (("2026-12-09", None), 1, None),  # an undated purchase could have been late
        (("2026-12-09", "2026-12-10"), 1, False),  # every purchase dated and on time
    ],
)
def test_timely_needs_every_kept_purchase_on_time(dates, days, late) -> None:
    signal = judge(doc(*(row(date=d) for d in dates)), ctx(filed_date="2026-12-10")).signal
    assert signal is not None
    assert (signal.details["business_days_to_file"], signal.details["late"]) == (days, late)


TIMING = ("business_days_to_file", "counted_from", "late")


def test_the_filers_late_mark_denies_timely_but_the_dates_decide_late() -> None:
    def marked(date: str, mark: str) -> Form4Doc:
        return doc(dataclasses.replace(row(date=date), timeliness=mark))

    on_time_dates = judge(marked("2026-12-09", "L"), ctx(filed_date="2026-12-10")).signal
    assert (on_time_dates.details["business_days_to_file"], on_time_dates.details["late"]) == (1, None)
    late_dates = judge(marked("2026-12-03", "L"), ctx(filed_date="2026-12-10")).signal
    assert (late_dates.details["business_days_to_file"], late_dates.details["late"]) == (5, True)
    # A row marked E (reported early: one that could have been reported later) is not judged, so a
    # filing of such rows alone has no timeliness either way.
    early = judge(marked("2026-12-09", "E"), ctx(filed_date="2026-12-10")).signal
    assert tuple(early.details[key] for key in TIMING) == (None, None, None)


def test_filing_date_falls_back_to_the_eastern_day_of_acceptance() -> None:
    # 03:00 UTC on Tuesday is 22:00 on Monday in New York: two business days after Thursday, not three.
    late_evening = ctx(filed_date=None, accepted_at="2026-12-15T03:00:00Z")
    signal = judge(doc(row(date="2026-12-10")), late_evening).signal
    assert signal is not None
    assert (signal.details["business_days_to_file"], signal.details["late"]) == (2, False)
    # the feed's own filing date wins over the acceptance time
    both = ctx(filed_date="2026-12-15", accepted_at="2026-12-15T03:00:00Z")
    assert judge(doc(row(date="2026-12-10")), both).signal.details["business_days_to_file"] == 3
    # a stamp at midnight UTC only carries a date and already names the day
    date_only = ctx(filed_date=None, accepted_at="2026-12-15T00:00:00Z")
    assert judge(doc(row(date="2026-12-10")), date_only).signal.details["business_days_to_file"] == 3


@pytest.mark.parametrize(
    ("traded", "filed", "accepted"),
    [
        ("2026-12-09", None, None),
        (None, "2026-12-10", ACCEPTED),
        ("2026-12-09", None, "not a time"),
        ("2026-12-09", "", ""),
    ],
)
def test_timeliness_is_unknown_when_a_date_is_missing(traded, filed, accepted) -> None:
    signal = judge(doc(row(date=traded)), ctx(filed_date=filed, accepted_at=accepted)).signal
    assert signal is not None
    assert signal.details["business_days_to_file"] is None
    assert signal.details["late"] is None
    assert signal.event_time == traded


# --- footnote flags ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The price reported in Column 4 is a weighted average price.", True),
        ("Weighted-average purchase price.", True),
        ("Purchased in multiple transactions at prices ranging from $24.90 to $25.40.", True),
        ("The shares were purchased at prices between $24.90 and $25.40.", True),
        ("The purchase price was $25.40 per share.", False),
        ("Represents the average price paid.", True),
        ("The range of prices was $24.90 to $25.40.", True),
        # each wording on its own
        ("The price shown is a weighted average.", True),
        ("Prices ranged from $24.90 to $25.40.", True),
        ("Purchased at various prices.", True),
        ("Purchased in multiple transactions.", True),
        ("Shares are held by a family trust.", False),
        ("", False),
    ],
)
def test_price_range_wording(text: str, expected: bool) -> None:
    assert says_price_range(text) is expected
    assert ("price_range" in flags(judge(noted(text)))) is expected


def test_price_range_is_read_from_purchases_only() -> None:
    note = {"F1": "The price reported is a weighted average sale price."}
    ev = judge(doc(row("S", acquired="D", notes=("F1",)), row(), notes=note))
    assert flags(ev) == []


def test_indirect_flag_needs_a_kept_indirect_row() -> None:
    assert flags(judge(doc(row(ownership="I", nature="By Trust")))) == ["indirect"]
    killed_indirect = doc(row("A", ownership="I", nature="By Trust", price=0.0), row())
    assert flags(judge(killed_indirect)) == []


def test_sibling_killed_as_plan_or_offering_purchase_flags_the_survivor() -> None:
    plan = {"F1": "The purchase was made pursuant to a Rule 10b5-1 trading plan."}
    ev = judge(doc(row(notes=("F1",)), row(date="2026-12-10"), notes=plan))
    assert reasons(ev) == ["f4_plan_10b5_1", None]
    assert flags(ev) == ["plan_hint"]
    placement = {"F1": "The shares were acquired in a private placement."}
    ev = judge(doc(row(notes=("F1",)), row(date="2026-12-10"), notes=placement))
    assert reasons(ev) == ["f4_not_open_market", None]
    assert flags(ev) == ["offering_hint"]


def test_flags_are_sorted_unique_and_shared_by_filing_and_signal() -> None:
    notes = {
        "F1": "The price reported is a weighted average price.",
        "F2": "This purchase was not made pursuant to a Rule 10b5-1 trading plan.",
        "F3": "PIPE transaction.",
        "F4": "No 10b5-1 plan was in effect.",
    }
    document = doc(
        row(ownership="I", nature="By Trust", notes=("F3", "F2", "F1")),
        row(ownership="I", nature="By Trust", date="2026-12-10", notes=("F1", "F4", "F3")),
        notes=notes,
    )
    ev = judge(document)
    assert flags(ev) == ["indirect", "offering_hint", "plan_hint", "price_range"]
    assert ev.signal is not None and ev.signal.details["footnote_flags"] == flags(ev)


def test_security_titles_and_equity_swaps_of_kept_rows_are_carried() -> None:
    ev = judge(doc(row(title="Series A Preferred Stock"), row(date="2026-12-10", swap=True)))
    assert ev.signal is not None
    assert ev.signal.details["security_titles"] == ["Common Stock", "Series A Preferred Stock"]
    assert ev.signal.details["equity_swap"] is True
    plain = judge(doc(row())).signal
    assert plain is not None
    assert (plain.details["security_titles"], plain.details["equity_swap"]) == (["Common Stock"], False)


def test_rows_sharing_a_long_footnote_are_read_once(monkeypatch) -> None:
    # Joint filers attach the same footnote to every row; reading it again for each row made a
    # 20-row filing take seconds.
    footnote = "The reporting person purchased the shares in the offering " * 300
    calls: list[int] = []
    sentences = form4_rules._sentences

    def counted(text: str) -> list[str]:
        calls.append(len(text))
        return sentences(text)

    monkeypatch.setattr(form4_rules, "_sentences", counted)
    work = []
    for rows in (1, 20):
        calls.clear()
        document = doc(*[row(notes=("F1",)) for _ in range(rows)], notes={"F1": footnote})
        assert reasons(judge(document)) == ["f4_not_open_market"] * rows
        work.append(sum(calls))
    assert work[0] == work[1]


def test_clean_purchase_has_no_flags() -> None:
    ev = judge(load("ceo_single_purchase.xml"))
    assert flags(ev) == []
    assert ev.signal is not None and ev.signal.details["footnote_flags"] == []


# --- downstream: the store, CONVERGENCE and the brief -----------------------------------------------
def scored(ev: Evaluation, store, settings) -> tuple[dict, object]:
    """Save a kept evaluation the way the bot does and score it with the evidence in the store."""
    assert ev.signal is not None
    filing_id, created = store.save_filing(ev.filing)
    assert created
    ev.signal.filing_ids = [filing_id]
    signal_id, created = store.upsert_signal(ev.signal)
    assert created
    stored = store.get_signal(signal_id)
    score = scoring.score_signal(stored, gather(stored, store, settings), scoring.load_rubric())
    return stored, score


def component(score, code: str):
    return next((c for c in score.components if c.code == code), None)


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.name)
def test_every_fixture_flows_through_the_store_scoring_and_the_brief(path, store, settings) -> None:
    document = parse_form4(path.read_bytes())
    ev = judge(document, ctx(form_type=document.document_type, sic="3569"))
    filing_id, created = store.save_filing(ev.filing)
    assert created
    saved = store.get_filing(filing_id)
    assert (saved["disposition"], saved["kill_reason"]) == (ev.filing.disposition, ev.filing.kill_reason)
    assert (saved["n_rows"], saved["n_kept"]) == (len(document.rows), len(ev.filing.kept_transactions()))
    stored_rows = store.filing_rows(filing_id)
    assert [(r["seq"], r["tx_code"], r["disposition"], r["kill_reason"]) for r in stored_rows] == [
        (t.seq, t.tx_code, t.disposition, t.kill_reason) for t in ev.filing.transactions
    ]
    assert all(r["issuer_cik"] == document.issuer_cik for r in stored_rows)
    if ev.signal is None:
        assert ev.filing.disposition == KILLED and ev.filing.kill_reason in KILL_REASONS
        return

    ev.signal.filing_ids = [filing_id]
    signal_id, created = store.upsert_signal(ev.signal)
    assert created
    stored = store.get_signal(signal_id)
    assert stored["details"] == ev.signal.details  # survives the JSON round trip unchanged
    assert stored["filing_ids"] == [filing_id]

    rubric = scoring.load_rubric()
    bare = scoring.score_signal(stored, Evidence(), rubric)
    assert component(bare, "cluster") is None
    evidence = gather(stored, store, settings)
    assert [(m.actor_id, m.usd) for m in evidence.cluster] == [
        (ev.signal.details["owners"][0]["cik"], ev.signal.amount_usd)
    ]
    score = scoring.score_signal(stored, evidence, rubric)
    assert 0 <= score.total <= 100
    assert component(score, "role").points == rubric.insider_buy["role"][ev.signal.details["role_class"]]
    assert component(score, "role").reason == f"buyer is {ev.signal.actor_role}"

    brief = briefing.build_brief({**stored, "score": score.total, "score_detail": score.to_dict()})
    lines = brief.splitlines()
    assert len(lines) == 5
    assert lines[0].startswith(f"**INSIDER BUY · {ev.signal.subject}**")
    assert lines[4] == f"FILING: {briefing._link(INDEX_URL)}"


def test_scoring_reads_the_details_the_rules_emit(store, settings) -> None:
    stored, score = scored(judge(load("ceo_single_purchase.xml")), store, settings)
    assert component(score, "timely") is not None and component(score, "late") is None
    assert component(score, "entity_owner") is None and component(score, "footnote_caution") is None
    brief = briefing.build_brief({**stored, "score": score.total, "score_detail": score.to_dict()})
    assert "WHO: QUILLFEATHER MARTA J (President and Chief Executive Officer)" in brief
    assert "holding +10%" in brief
    assert "(1 business day after)" in brief


def test_scoring_penalises_a_late_filing(store, settings) -> None:
    ev = judge(load("ceo_single_purchase.xml"), ctx(filed_date="2026-12-16"))
    _, score = scored(ev, store, settings)
    assert component(score, "timely") is None
    assert component(score, "late").reason == "filed late (5 business days after the trade; 2 allowed)"


def test_a_late_earlier_purchase_is_scored_and_briefed_as_late(store, settings) -> None:
    document = doc(row(date="2026-11-30"), row(date="2026-12-10"))
    ev = judge(document, ctx(filed_date="2026-12-11", accepted_at="2026-12-11T21:31:00Z"))
    stored, score = scored(ev, store, settings)
    assert component(score, "timely") is None
    assert component(score, "late").reason == (
        "filed late (9 business days after the purchase of 2026-11-30; 2 allowed)"
    )
    brief = briefing.build_brief({**stored, "score": score.total, "score_detail": score.to_dict()})
    assert brief.splitlines()[3].endswith(
        "| traded 2026-11-30 to 2026-12-10, filed 2026-12-11 16:31 ET (9 business days after the first trade)"
    )


def test_a_late_earlier_purchase_can_keep_a_signal_under_the_threshold(store, settings) -> None:
    """$600K on 2026-11-30 and $600K on 2026-12-10, one Form 4 on 12-11: judged from the newest
    purchase alone it scored 85 as "timely" and briefed; the 11-30 purchase makes it 70."""
    rows = (
        row(date="2026-11-30", shares=24_000.0, after=1_000_000.0),
        row(date="2026-12-10", shares=24_000.0, after=1_024_000.0),
    )
    ev = judge(doc(*rows), ctx(filed_date="2026-12-11", accepted_at="2026-12-11T21:31:00Z"))
    _, score = scored(ev, store, settings)
    assert (score.total, score.passed) == (70.0, False)


def test_a_purchase_reported_early_is_not_judged_for_lateness(store, settings) -> None:
    """$7,500 bought 2026-10-15 and marked E by the filer (reported early: Rule 16a-6 lets a small
    acquisition wait until later ones take the total over $10,000), reported with a $1M purchase of
    2026-12-09 on 2026-12-10. Judged with the other, it made the filing 38 business days late."""
    small = dataclasses.replace(row(date="2026-10-15", shares=300.0, after=10_300.0), timeliness="E")
    big = row(date="2026-12-09", shares=40_000.0, after=50_300.0)
    ev = judge(doc(small, big), ctx(filed_date="2026-12-10"))
    assert tuple(ev.signal.details[key] for key in TIMING) == (1, "2026-12-09", False)
    stored, score = scored(ev, store, settings)
    assert component(score, "late") is None and component(score, "timely") is not None
    brief = briefing.build_brief({**stored, "score": score.total, "score_detail": score.to_dict()})
    assert brief.splitlines()[3].endswith(
        "| traded 2026-10-15 to 2026-12-09, filed 2026-12-10 16:05 ET"
        " (1 business day after the purchase of 2026-12-09)"
    )


def test_a_late_purchase_behind_one_reported_early_is_the_one_named_late(store, settings) -> None:
    early = dataclasses.replace(row(date="2026-10-15", shares=300.0, after=10_300.0), timeliness="E")
    ev = judge(doc(early, row(date="2026-12-01"), row(date="2026-12-09")), ctx(filed_date="2026-12-10"))
    assert tuple(ev.signal.details[key] for key in TIMING) == (7, "2026-12-01", True)
    stored, score = scored(ev, store, settings)
    late = component(score, "late").reason
    assert late == "filed late (7 business days after the purchase of 2026-12-01; 2 allowed)"
    brief = briefing.build_brief({**stored, "score": score.total, "score_detail": score.to_dict()})
    assert brief.splitlines()[3].endswith("(7 business days after the purchase of 2026-12-01)")


def test_business_days_are_counted_once_per_filing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lag of the earliest purchase is the longest: one count decides. Counted row by row, 30
    rows with a mistyped year (0001) took about 0.4 s each; such a year is no longer counted from
    (see the next test), but 30 purchases from nine years back are still counted once."""
    starts = []

    def counting(start, end):
        starts.append(start)
        return business_days_between(start, end)

    monkeypatch.setattr(form4_rules, "business_days_between", counting)
    rows = [row(date="2017-12-11", shares=100.0) for _ in range(30)] + [row(date="2026-12-09")]
    ev = judge(doc(*rows), ctx(filed_date="2026-12-10"))
    assert [day.isoformat() for day in starts] == ["2017-12-11"]
    assert ev.signal.details["counted_from"] == "2017-12-11" and ev.signal.details["late"] is True
    assert ev.signal.details["date_problems"] == []


@pytest.mark.parametrize(
    ("dates", "timing", "problems", "tail"),
    [
        # A lone purchase dated after the filing day: nothing to count from, and the brief says so.
        (
            ("9999-12-30",),
            (None, None, None),
            ["9999-12-30"],
            "| traded 9999-12-30, filed 2026-12-10 16:05 ET; date as filed cannot be right: 9999-12-30",
        ),
        # Counted from the year-1 typo, this on-time filing was 508,275 business days late (-10) and
        # killed; now the real purchase decides. Not every purchase is dated right: no timely either.
        (
            ("0001-01-05", "2026-12-09"),
            (1, "2026-12-09", None),
            ["0001-01-05"],
            "| traded 0001-01-05 to 2026-12-09, filed 2026-12-10 16:05 ET"
            " (1 business day after the purchase of 2026-12-09); date as filed cannot be right: 0001-01-05",
        ),
        # More than ten years before the filing day is taken for a typo too; ten years to the day is not.
        (("2016-12-09", "2026-12-09"), (1, "2026-12-09", None), ["2016-12-09"], None),
        (("2016-12-10", "2026-12-09"), (2503, "2016-12-10", True), [], None),
    ],
)
def test_a_purchase_date_that_cannot_be_right_is_named_and_not_counted_from(
    dates, timing, problems, tail, store, settings
) -> None:
    """R3F review: once a mistyped year no longer stopped the pass, the date was scored as filed."""
    ev = judge(doc(*(row(date=day, shares=20_000.0) for day in dates)), ctx(filed_date="2026-12-10"))
    assert tuple(ev.signal.details[key] for key in TIMING) == timing
    assert ev.signal.details["date_problems"] == problems
    stored, score = scored(ev, store, settings)
    if timing[2] is None:
        assert component(score, "late") is None and component(score, "timely") is None
    if tail is not None:
        brief = briefing.build_brief({**stored, "score": score.total, "score_detail": score.to_dict()})
        assert brief.splitlines()[3].endswith(tail)


def test_scoring_sees_cautions_entities_and_new_positions(store, settings) -> None:
    _, hinted = scored(
        judge(load("purchase_footnote_negates_10b5_1.xml"), ctx(accession="0000999006-26-000001")),
        store,
        settings,
    )
    assert component(hinted, "footnote_caution") is not None
    _, fund = scored(
        judge(load("joint_filers_entities.xml"), ctx(accession="0000999002-26-000001")), store, settings
    )
    assert component(fund, "entity_owner") is not None
    stored, fresh = scored(
        judge(load("ticker_none.xml"), ctx(accession="0000999008-26-000001", issuer_tickers=("EXHC",))),
        store,
        settings,
    )
    assert component(fresh, "conviction").reason == "first reported holding: a new position"
    brief = briefing.build_brief({**stored, "score": fresh.total, "score_detail": fresh.to_dict()})
    assert "**INSIDER BUY · EXHC**" in brief and "new position" in brief


def test_cluster_evidence_counts_small_buyers_but_not_plan_purchases(store, settings) -> None:
    small = judge(
        doc(row(shares=2_000.0, date="2026-12-08", after=5_000.0), owners=(DIRECTOR,)),
        ctx(accession="0000999001-26-000050"),
    )
    assert small.filing.kill_reason == "f4_below_threshold" and small.has_valid_purchase
    store.save_filing(small.filing)
    planned = judge(
        doc(row(date="2026-12-08"), owners=(OFFICER,), box=True), ctx(accession="0000999001-26-000051")
    )
    assert planned.filing.kill_reason == "f4_plan_10b5_1"
    store.save_filing(planned.filing)

    stored, score = scored(judge(load("ceo_single_purchase.xml")), store, settings)
    evidence = gather(stored, store, settings)
    assert [(m.actor_id, m.name, m.usd) for m in evidence.cluster] == [
        ("0000999101", "QUILLFEATHER MARTA J", 255_000.0),
        (DIRECTOR.cik, "ROE RICHARD", 50_000.0),
    ]
    assert component(score, "cluster") is not None


def test_one_purchase_reported_by_two_related_filers_counts_once(store, settings) -> None:
    fund = judge(doc(row(), owners=(FUND,)), ctx(accession="0000999001-26-000060"))
    store.save_filing(fund.filing)
    stored, _ = scored(
        judge(doc(row(), owners=(DIRECTOR,)), ctx(accession="0000999001-26-000061")), store, settings
    )
    assert len(gather(stored, store, settings).cluster) == 1


def test_known_purchases_can_be_rebuilt_from_stored_rows(store) -> None:
    original = judge(load("ceo_single_purchase.xml"))
    filing_id, _ = store.save_filing(original.filing)
    purchases = [r for r in store.filing_rows(filing_id) if r["tx_code"] == "P" and r["direction"] == DIR_BUY]
    known = frozenset(purchase_signature(r["actor_id"], r) for r in purchases)
    assert known == frozenset(original.purchase_signatures)
    amendment = judge(
        load("amendment_repeats_purchase.xml"),
        ctx(accession="0000999001-26-000043", form_type="4/A", known_purchases=known),
    )
    assert reasons(amendment) == ["f4_amendment_duplicate"]
    amended_id, created = store.save_filing(amendment.filing)
    assert created and store.get_filing(amended_id)["kill_reason"] == "f4_amendment_duplicate"
