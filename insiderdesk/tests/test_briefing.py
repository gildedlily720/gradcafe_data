"""The five-line brief: exact size, entry price, the official link, and nothing that can ping or
break a Discord channel."""

from __future__ import annotations

import functools
import re
import sys
import unicodedata
from pathlib import Path

import pytest

from factories import ARMED_SERVICES_MATCH, as_row, congress_signal, insider_signal, wallet, whale_signal
from insiderdesk.briefing import (
    MAX_BRIEF,
    MAX_LINE,
    UNSAFE_CHARS,
    amount_range,
    build_brief,
    duration,
    esc,
    plain,
    short_address,
)
from insiderdesk.config import STATIC_DIR
from insiderdesk.models import DIR_BUY, DIR_SELL
from insiderdesk.scoring import load_rubric, score_signal
from insiderdesk.scoring.evidence import ClusterMember, Evidence


def scored(signal, evidence: Evidence | None = None, **overrides):
    rubric = load_rubric()
    row = as_row(signal, **overrides)
    score = score_signal(row, evidence or Evidence(), rubric)
    detail = score.to_dict()
    if evidence is not None:
        detail["evidence"] = {
            "cluster": [m.to_dict() for m in evidence.cluster],
            "cluster_window_days": evidence.cluster_window_days,
        }
    row.update(score=score.total, score_detail=detail)
    return row


def test_insider_brief_is_five_lines_with_size_price_and_filing_link():
    lines = build_brief(scored(insider_signal(amount=1_234_500, shares=15_000))).split("\n")
    assert len(lines) == 5
    assert lines[0] == "**INSIDER BUY · ACME** - Acme Robotics Inc · score **85**/100"
    assert lines[1] == "WHO: Vance Eleanor R. (CEO)"
    assert lines[2] == "SIZE: $1,234,500 - 15,000 sh @ $82.30 avg (open market, code P)"
    assert lines[3].startswith(
        "WHY: +25 buyer is CEO; +20 $1.23M paid ($1.00M+ tier); +5 filed within the 2 business days allowed"
    )
    assert lines[3].endswith("| traded 2026-12-09, filed 2026-12-10 16:05 ET (1 business day after)")
    assert (
        lines[4]
        == "FILING: <https://www.sec.gov/Archives/edgar/data/999001/000099900126000010/0000999001-26-000010-index.htm>"
    )


def test_insider_brief_shows_the_first_and_last_trade_when_they_differ():
    signal = insider_signal(
        rows=2,
        first_tx_date="2026-11-30",
        event_time="2026-12-10",
        published_at="2026-12-11T21:31:00Z",
        late=True,
        business_days_to_file=9,
    )
    lines = build_brief(scored(signal)).split("\n")
    assert "-10 filed late (9 business days after the purchase of 2026-11-30; 2 allowed)" in lines[3]
    assert lines[3].endswith(
        "| traded 2026-11-30 to 2026-12-10, filed 2026-12-11 16:31 ET (9 business days after the first trade)"
    )


def test_insider_brief_mentions_the_cluster_and_the_stake():
    evidence = Evidence(
        cluster=[
            ClusterMember(f"000170000{i}", f"Insider {i}", "Director", 300_000.0, "2026-12-09", "2026-12-09")
            for i in range(3)
        ],
        cluster_window_days=14,
    )
    lines = build_brief(scored(insider_signal(holding_increase_pct=42.4), evidence)).split("\n")
    assert lines[1].endswith("one of 3 insiders buying within 14 days")
    assert lines[2].endswith("; holding +42%")
    new = build_brief(scored(insider_signal(new_position=True))).split("\n")
    assert new[2].endswith("; new position")


def test_congress_brief_says_what_a_ptr_does_not_disclose():
    lines = build_brief(scored(congress_signal(committee_match=ARMED_SERVICES_MATCH))).split("\n")
    assert len(lines) == 5
    assert lines[0] == "**CONGRESS BUY · ACME** - Acme Robotics Inc · score **80**/100"
    assert (
        lines[1]
        == "WHO: Hon. Dana Whitfield (Rep. TX-07 (R)) - House Armed Services, jurisdiction over defense; owner: self"
    )
    assert lines[2] == "SIZE: $100,001 - $250,000 (range as disclosed); entry price not disclosed in PTRs"
    assert lines[3].endswith("| traded 2026-12-03, disclosed 2026-12-08 (5 days after)")
    assert lines[4] == "FILING: <https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20039001.pdf>"


def test_congress_brief_with_reference_price_and_sale():
    ref = {"date": "2026-12-03", "close": 100.0, "last": 104.5, "source": "yahoo"}
    lines = build_brief(
        scored(congress_signal(direction=DIR_SELL, ref_price=ref, asset_type="option"))
    ).split("\n")
    assert lines[0].startswith("**CONGRESS SELL · ACME**")
    assert "entry ref $100.00 close on 2026-12-03, last $104.50 (+4.5%)" in lines[2]
    assert lines[2].endswith("; option")


@pytest.mark.parametrize(
    ("direction", "tx_type", "kind", "title", "size_end"),
    [
        (DIR_SELL, "purchase", "put", "**CONGRESS BUY PUTS · ACME**", "; put option, a bet on a fall"),
        (DIR_BUY, "sale_full", "put", "**CONGRESS SELL PUTS · ACME**", "; put option, a bet against a fall"),
        (DIR_BUY, "purchase", "call", "**CONGRESS BUY CALLS · ACME**", "; call option"),
        (DIR_SELL, "sale_partial", "call", "**CONGRESS SELL CALLS · ACME**", "; call option"),
    ],
)
def test_congress_brief_says_what_was_done_with_an_option_not_only_its_side(
    direction, tx_type, kind, title, size_end
):
    # A put bought takes the sell side of the stock; the brief still says it was bought.
    signal = congress_signal(direction=direction, tx_type=tx_type, asset_type="option", option_kind=kind)
    lines = build_brief(scored(signal)).split("\n")
    assert lines[0].startswith(title)
    assert lines[2].endswith(size_end)


def test_a_record_without_a_transaction_type_is_read_from_its_direction_swapped_back_for_a_put():
    signal = congress_signal(direction=DIR_SELL, asset_type="option", option_kind="put")
    del signal.details["tx_type"]
    assert build_brief(scored(signal)).split("\n")[0].startswith("**CONGRESS BUY PUTS · ACME**")


def test_congress_brief_labels_a_row_the_house_marks_amended():
    lines = build_brief(scored(congress_signal(filing_status="Amended"))).split("\n")
    assert lines[3].endswith("| traded 2026-12-03, disclosed 2026-12-08 (row marked Amended) (5 days after)")


def test_insider_brief_says_what_was_bought_when_it_is_not_plainly_the_common_stock():
    titles = ["Common Stock", "Series A Preferred Stock"]
    lines = build_brief(scored(insider_signal(security_titles=titles, equity_swap=True))).split("\n")
    assert lines[2].endswith(
        "(open market, code P); bought: Common Stock; Series A Preferred Stock; an equity swap was involved"
    )
    plain_common = build_brief(scored(insider_signal(security_titles=["Class A Common Stock"]))).split("\n")
    assert plain_common[2].endswith("(open market, code P)")


def test_congress_brief_repeats_impossible_dates_as_written_instead_of_a_lag():
    signal = congress_signal(
        event_time="2026-12-20",
        lag_days=None,
        date_problem="the trade date is after the filing date",
        amendment=1,
    )
    signal.actor_role = "former Rep. TX-07 (R)"
    lines = build_brief(scored(signal)).split("\n")
    assert lines[1].startswith("WHO: Hon. Dana Whitfield (former Rep. TX-07 (R))")
    assert lines[3].endswith(
        "| traded 2026-12-20, disclosed 2026-12-08 in an amended report "
        "(dates as written; the trade date is after the filing date)"
    )
    assert "days after" not in lines[3]


def test_congress_brief_counts_one_day_in_the_singular():
    lines = build_brief(scored(congress_signal(lag_days=1))).split("\n")
    assert lines[3].endswith("disclosed 2026-12-08 (1 day after)")


def test_whale_brief_lists_wallets_by_rank_and_links_the_chain():
    wallets = [wallet(14, 35_000), wallet(3, 40_000, name="Theo4"), wallet(22, 30_000), wallet(41, 15_000)]
    lines = build_brief(scored(whale_signal(wallets=wallets))).split("\n")
    assert len(lines) == 5
    assert lines[0] == "**WHALE CLUSTER · BUY Yes** - Will the Fed cut rates in January? · score **86**/100"
    # By rank and address only: a profile name is never shown, even if one reached the record.
    assert (
        lines[1] == "WHO: 4 of the 50 tracked wallets in 4m 00s: "
        "#3 0x0000...0003, #14 0x0000...000e, #22 0x0000...0016, #41 0x0000...0029"
    )
    assert "Theo4" not in "\n".join(lines)
    assert lines[2] == "SIZE: $120,000 net buying - 218,181.82 shares @ 0.550 avg; now 0.550 bid / 0.560 ask"
    assert "first fill 2026-12-12 15:00:00 UTC, last 2026-12-12 15:04:00 UTC" in lines[3]
    assert lines[4].startswith("VERIFY: <https://polygonscan.com/tx/0x")
    assert "> (fills confirmed on chain) · market <" in lines[4]
    assert lines[4].endswith("· market <https://polymarket.com/event/will-the-fed-cut-in-january>")


def test_whale_brief_says_when_the_chain_did_not_confirm_the_fills():
    for verdict in (None, "yes"):  # only a literal True counts as confirmed
        line = build_brief(scored(whale_signal(onchain_verified=verdict))).split("\n")[4]
        assert "(fills not confirmed on chain)" in line


def test_whale_brief_says_when_the_chain_contradicts_the_fills():
    line = build_brief(scored(whale_signal(onchain_verified=False))).split("\n")[4]
    assert "(the chain contradicts these fills)" in line and "confirmed" not in line


def test_whale_brief_times_match_the_span_it_states():
    # The cluster completed at 15:02 but its last fill came at 15:04: the WHY line names the last
    # fill, the same moment the WHO span ends on.
    signal = whale_signal(published_at="2026-12-12T15:02:00Z")
    signal.details["last_trade_at"] = "2026-12-12T15:04:00Z"
    lines = build_brief(scored(signal)).split("\n")
    assert "in 4m 00s" in lines[1]
    assert lines[3].endswith("first fill 2026-12-12 15:00:00 UTC, last 2026-12-12 15:04:00 UTC")
    # A record without last_trade_at says what published_at is: the fill that completed the cluster.
    del signal.details["last_trade_at"]
    line = build_brief(scored(signal)).split("\n")[3]
    assert line.endswith("first fill 2026-12-12 15:00:00 UTC, completed 2026-12-12 15:02:00 UTC")


def test_whale_brief_names_the_wallets_that_went_the_other_way():
    line = build_brief(scored(whale_signal(opposing=2))).split("\n")[1]
    assert line.endswith("| 2 other tracked wallets went the other way ($10,000)")
    line = build_brief(scored(whale_signal(opposing=1))).split("\n")[1]
    assert line.endswith("| 1 other tracked wallet went the other way ($5,000)")
    assert "other way" not in build_brief(scored(whale_signal())).split("\n")[1]


def test_whale_brief_truncates_a_long_roster():
    wallets = [wallet(i, 20_000) for i in range(1, 9)]
    line = build_brief(scored(whale_signal(wallets=wallets))).split("\n")[1]
    assert line.startswith("WHO: 8 of the 50 tracked wallets") and line.endswith("+3 more")
    line = build_brief(scored(whale_signal(wallets=wallets, tracked_count=None))).split("\n")[1]
    assert line.startswith("WHO: 8 tracked wallets in ")


def test_outside_text_cannot_ping_or_format():
    hostile = whale_signal()
    hostile.subject_name = "Will @everyone **panic** by [Friday](https://evil.example)?\nSecond line"
    hostile.details["outcome"] = "`Yes` <@&123456>"
    hostile.details["wallets"][0]["name"] = "<@&999> ~~whale~~"
    text = build_brief(scored(hostile))
    assert "999" not in text and "whale~~" not in text  # wallet names are not part of a brief at all
    assert len(text.split("\n")) == 5
    assert "@everyone" not in text and "@\u200beveryone" in text
    assert "\\*\\*panic\\*\\*" in text and "\\[Friday\\]" in text and "\\`Yes\\`" in text
    assert (
        "<@&123456>" not in text and "\\<@\u200b&123456>" in text
    )  # a role mention is shown as text, not resolved
    assert "https://evil.example" not in text  # outside text cannot plant a clickable link
    assert "Will @everyone **panic** by [Friday](https://evil.example)? Second line" in plain(text)


def test_brief_and_line_lengths_are_capped():
    long = insider_signal()
    long.subject_name = "A" * 900
    long.actor = "B" * 900
    text = build_brief(scored(long))
    assert len(text) <= MAX_BRIEF
    assert all(len(line) <= MAX_LINE for line in text.split("\n"))
    assert text.split("\n")[0].endswith("...")


def test_plain_strips_markup_only():
    text = build_brief(scored(insider_signal()))
    out = plain(text)
    assert "**" not in out and "<https" not in out
    assert "FILING: https://www.sec.gov/Archives/" in out


def test_unknown_kind_has_no_brief():
    with pytest.raises(ValueError, match="no brief format"):
        build_brief({"kind": "ufo_sighting"})


@pytest.mark.parametrize(
    "low, high, text",
    [
        (None, None, "amount not disclosed"),
        (1_001, 15_000, "$1,001 - $15,000"),
        (50_000_001, None, "over $50,000,000"),
        (1, None, "$1+"),
    ],
)
def test_amount_range(low, high, text):
    assert amount_range(low, high) == text


def test_small_helpers():
    assert esc(None) == "" and esc("a_b") == "a\\_b" and esc("x >= 1") == "x >= 1"
    assert esc("<t:1700000000> <#123> <:kek:1>") == "\\<t:1700000000> \\<#123> \\<:kek:1>"
    assert plain(esc("see <https://x.example/a>")) == "see <https://x.example/a>"
    assert duration(None) == "n/a" and duration(59.6) == "1m 00s" and duration(42) == "42s"
    assert short_address(None) == "?" and short_address("0xabc") == "0xabc"
    assert short_address("0x" + "ab" * 20) == "0xabab...abab"


def test_outside_text_cannot_reverse_the_line_or_reach_the_terminal():
    """A right-to-left override in a market title would show the amount after it reversed."""
    hostile = "Will it rain\u202e?\u2066 \x1b[31mred\x1b[0m\nsecond line\x85\x00"
    cleaned = esc(hostile)
    assert not any(ch in cleaned for ch in "\u202e\u2066\x1b\n\x85\x00")
    assert "Will it rain" in cleaned and "red" in cleaned and "second line" in cleaned
    assert "\n" not in cleaned  # one brief line stays one line


@pytest.mark.parametrize("mark", ["\u200f", "\u061c", "\u070f", "\u200e"])
def test_an_invisible_direction_mark_cannot_reorder_the_figures_after_it(mark):
    """S09: a right-to-left mark (U+200F), an Arabic letter mark (U+061C) or a Syriac abbreviation mark
    (U+070F, R3X-01) is invisible, yet at the end of an officer title it made the WHY line after it
    display "+20 $1.25M paid" as "$1.25 20+ ;M paid" (headless Chromium). The left-to-right mark goes
    with them."""
    assert esc(f"Chief Executive Officer{mark}") == "Chief Executive Officer"
    brief = build_brief(scored(insider_signal(role=f"Chief Executive Officer{mark}")))
    assert mark not in brief and "WHY: +25 buyer is Chief Executive Officer" in brief


# Bidi classes with which a character steers the direction of the text around it: right-to-left, and
# the embedding, override and isolate controls with the two that end them.
STEERING = {"R", "AL", "LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"}


@functools.cache
def direction_formats() -> tuple[str, ...]:
    """Every format character (category Cf) with a steering bidi class, from the Unicode data of the
    Python that runs the tests: each is invisible, and each reorders or reverses the text around it."""
    return tuple(
        ch
        for ch in map(chr, range(sys.maxunicode + 1))
        if unicodedata.category(ch) == "Cf" and unicodedata.bidirectional(ch) in STEERING
    )


def _matched(pattern: re.Pattern[str]) -> set[str]:
    """The characters of the Basic Multilingual Plane that ``pattern`` matches."""
    return {ch for ch in map(chr, range(0x10000)) if pattern.match(ch)}


def test_no_invisible_character_that_steers_the_direction_survives_in_a_brief():
    """R3X-01: U+070F was left out, though it has the strong right-to-left class of an Arabic letter.
    The characters come from the Unicode data, so one that a later version adds is caught here too."""
    marks = direction_formats()
    assert {"\u061c", "\u070f", "\u200f", "\u202e", "\u2067"} <= set(marks)
    kept = [f"U+{ord(ch):04X}" for ch in marks if ch in esc(f"Officer{ch} +20 $1.25M paid")]
    assert not kept, f"esc() keeps {', '.join(kept)}"


def test_the_terminal_and_its_browser_check_drop_what_the_brief_drops():
    """dom.js takes these characters out of every string that enters the page, and the browser check
    looks for them on the page: both classes must be the brief's, so the lists cannot drift apart."""
    controls = {chr(cp) for cp in (*range(0x20), *range(0x7F, 0xA0))}
    in_brief = _matched(UNSAFE_CHARS) - controls
    assert set(direction_formats()) <= in_brief
    for path in (STATIC_DIR / "js" / "dom.js", Path(__file__).parent / "e2e" / "terminal.mjs"):
        found = re.search(r"const BIDI_CONTROLS = /(\[[^\]]+\])/", path.read_text(encoding="utf-8"))
        assert found is not None, f"{path.name} has no BIDI_CONTROLS class"
        assert _matched(re.compile(found.group(1))) == in_brief, f"{path.name} drops other characters"


def test_a_sub_cent_share_price_is_never_shown_as_zero():
    # An OTC purchase at $0.0045 a share: "@ $0.00 avg" and "paid $0.00 a share" would be false.
    lines = build_brief(scored(insider_signal(amount=270_000, shares=60_000_000, price=0.0045))).split("\n")
    assert lines[2] == "SIZE: $270,000 - 60,000,000 sh @ $0.0045 avg (open market, code P)"
    assert "-10 paid $0.0045 a share (under $1)" in lines[3]
    # Half a cent is not a cent: rounding to two decimals would double the price.
    half_cent = build_brief(scored(insider_signal(amount=50_000, shares=10_000_000, price=0.005)))
    assert "@ $0.005 avg" in half_cent and "$0.01" not in half_cent
    ref = {"date": "2026-12-03", "close": 0.0072, "last": 0.0081, "source": "yahoo"}
    line = build_brief(scored(congress_signal(ref_price=ref))).split("\n")[2]
    assert "entry ref $0.0072 close on 2026-12-03, last $0.0081 (+12.5%)" in line


def test_a_broken_number_reads_as_missing_and_never_stops_the_brief():
    # A feed served a size of 1E+999, which is float infinity: the brief says n/a, never "$inf",
    # and BRIEF does not fail on it.
    inf, nan = float("inf"), float("nan")
    whale = whale_signal()
    whale.amount_usd, whale.quantity = inf, inf
    lines = build_brief(scored(whale)).split("\n")
    assert lines[2] == "SIZE: n/a net buying - n/a shares @ 0.550 avg; now 0.550 bid / 0.560 ask"
    assert "n/a net buying combined" in lines[3]
    insider = insider_signal(holding_increase_pct=inf)
    insider.amount_usd, insider.quantity, insider.entry_price = nan, inf, nan
    size = build_brief(scored(insider)).split("\n")[2]
    assert size == "SIZE: n/a - n/a sh @ n/a avg (open market, code P)"
    whale = whale_signal(price=nan, price_now={"best_bid": inf, "best_ask": nan})
    text = build_brief(scored(whale)) + "\n" + build_brief(scored(insider))
    assert not re.search(r"\b(?:inf|nan)\b", text, re.IGNORECASE), text


def test_share_prices_round_as_the_terminal_does():
    """The terminal formats with Intl.NumberFormat, which rounds the shortest decimal form half away
    from zero; a brief must print the same figure for the same price."""
    from insiderdesk.briefing import share_price

    cases = {1.005: "$1.01", 2.675: "$2.68", 1.125: "$1.13", 0.00125: "$0.0013", 0.45675: "$0.4568",
             1234567.895: "$1,234,567.90", 0.99995: "$1.00", 0.0045: "$0.0045"}  # fmt: skip
    assert {value: share_price(value) for value in cases} == cases
