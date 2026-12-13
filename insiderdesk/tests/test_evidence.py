"""Evidence gathering: what counts as a cluster, and what does not."""

from __future__ import annotations

import pytest

from factories import ISSUER_CIK, congress_signal, form4_filing, house_filing, insider_signal
from insiderdesk.models import DIR_BUY, DIR_SELL, KILLED
from insiderdesk.scoring import load_rubric, score_signal
from insiderdesk.scoring.evidence import congress_members, gather, insider_cluster, mark_overlap_rescore


def cluster(store, **kw):
    args = dict(issuer_cik=ISSUER_CIK, ticker="ACME", event_date="2026-12-09", window_days=14, min_usd=25_000.0,
                own_actor_id="0001700001")  # fmt: skip
    args.update(kw)
    return insider_cluster(store, **args)


def test_distinct_insiders_inside_the_window_form_a_cluster(store):
    store.save_filing(form4_filing())
    store.save_filing(form4_filing(accession="0000999001-26-000011", owner="Okafor James", owner_cik="0001700002",
                                   role="CFO", tx_date="2026-12-01", shares=4_000))  # fmt: skip
    store.save_filing(
        form4_filing(
            accession="0000999001-26-000012",
            owner="Lindqvist Mara",
            owner_cik="0001700003",
            role="Director",
            tx_date="2026-11-20",
            shares=3_000,
        )
    )  # 19 days before: outside
    found = cluster(store)
    assert [m.name for m in found] == ["Vance Eleanor R.", "Okafor James"]
    assert found[0].usd == 1_000_000.0 and found[1].usd == 400_000.0


def test_same_insider_filing_twice_counts_once_and_sums(store):
    store.save_filing(form4_filing())
    store.save_filing(
        form4_filing(accession="0000999001-26-000013", tx_date="2026-12-10", shares=5_000, price=101.0)
    )
    found = cluster(store)
    assert len(found) == 1
    assert found[0].usd == 1_000_000.0 + 505_000.0
    assert (found[0].first_date, found[0].last_date) == ("2026-12-09", "2026-12-10")


def test_below_threshold_purchases_count_but_other_kills_do_not(store):
    store.save_filing(form4_filing())
    store.save_filing(
        form4_filing(
            accession="0000999001-26-000014",
            owner="Okafor James",
            owner_cik="0001700002",
            shares=500,
            disposition=KILLED,
            kill_reason="f4_below_threshold",
        )
    )  # $50K
    store.save_filing(form4_filing(accession="0000999001-26-000015", owner="Plan Buyer", owner_cik="0001700004",
                                   disposition=KILLED, kill_reason="f4_plan_10b5_1"))  # fmt: skip
    store.save_filing(form4_filing(accession="0000999001-26-000016", owner="Seller Sam", owner_cik="0001700005",
                                   tx_code="S", disposition=KILLED, kill_reason="f4_sale"))  # fmt: skip
    store.save_filing(
        form4_filing(
            accession="0000999001-26-000017",
            owner="Tiny Tim",
            owner_cik="0001700006",
            shares=100,
            disposition=KILLED,
            kill_reason="f4_below_threshold",
        )
    )  # $10K < min
    assert {m.name for m in cluster(store)} == {"Vance Eleanor R.", "Okafor James"}


def test_the_signals_own_insider_is_a_member_even_when_small(store):
    store.save_filing(form4_filing(shares=100, disposition=KILLED, kill_reason="f4_below_threshold"))  # $10K
    assert [m.name for m in cluster(store)] == ["Vance Eleanor R."]
    assert cluster(store, own_actor_id="0001799999") == []


def test_one_purchase_reported_by_two_related_owners_is_one_member(store):
    # A director and a fund the director controls each file a Form 4 for the same 10,000 shares at $100.
    store.save_filing(form4_filing())
    store.save_filing(form4_filing(accession="0000999001-26-000018", owner="Vance Family Partners LP",
                                   owner_cik="0001700009", role="10% Owner"))  # fmt: skip
    store.save_filing(form4_filing(accession="0000999001-26-000019", owner="Okafor James", owner_cik="0001700002",
                                   tx_date="2026-12-08", shares=3_000))  # fmt: skip
    found = cluster(store)
    assert len(found) == 2
    merged = next(m for m in found if m.actor_id == "0001700001")
    assert merged.usd == 1_000_000.0  # counted once, not doubled


def test_cluster_matches_on_cik_when_the_issuer_has_no_ticker(store):
    store.save_filing(form4_filing(ticker=None))
    store.save_filing(form4_filing(accession="0000999001-26-000020", owner="Okafor James", owner_cik="0001700002",
                                   ticker=None, shares=2_500))  # fmt: skip
    assert len(cluster(store, ticker=None)) == 2
    assert cluster(store, ticker=None, issuer_cik=None) == []
    assert cluster(store, event_date=None) == []


def test_other_issuers_never_leak_into_a_cluster(store):
    store.save_filing(form4_filing())
    store.save_filing(form4_filing(accession="0000888001-26-000001", owner="Okafor James", owner_cik="0001700002",
                                   ticker="OTHR", issuer_cik="0000888001"))  # fmt: skip
    assert len(cluster(store)) == 1


def test_congress_members_collapses_rows_per_member(store):
    store.save_filing(house_filing())
    store.save_filing(
        house_filing(
            doc_id="20039002", owner="spouse", amount_min=15_001, amount_max=50_000, tx_date="2026-12-05"
        )
    )
    store.save_filing(house_filing(doc_id="20039003", member="Hon. Luis Ortega", bioguide="O000902",
                                   amount_min=1_000_001, amount_max=None))  # fmt: skip
    rows = store.kept_rows(source="house_ptr", ticker="ACME", direction=DIR_BUY)
    people = congress_members(rows)
    assert [m.name for m in people] == ["Hon. Luis Ortega", "Hon. Dana Whitfield"]
    assert people[0].amount_max is None  # open-ended range stays open-ended
    assert (people[1].amount_min, people[1].amount_max) == (115_002.0, 300_000.0)
    assert (people[1].first_date, people[1].last_date) == ("2026-12-03", "2026-12-05")


def test_gather_for_an_insider_buy_finds_cluster_and_congress_overlap(store, settings):
    store.save_filing(form4_filing())
    store.save_filing(form4_filing(accession="0000999001-26-000011", owner="Okafor James", owner_cik="0001700002",
                                   tx_date="2026-12-01", shares=4_000))  # fmt: skip
    store.save_filing(house_filing(committee_level="specific"))
    store.save_filing(
        house_filing(doc_id="20039004", member="Hon. Old News", bioguide="N000903", tx_date="2026-10-01")
    )
    store.save_filing(
        house_filing(doc_id="20039005", member="Hon. Seller", bioguide="S000904", tx_code="sale_full")
    )
    signal_id, _ = store.upsert_signal(insider_signal())
    evidence = gather(store.get_signal(signal_id), store, settings)
    assert evidence.cluster_size == 2 and evidence.cluster_window_days == settings.form4_cluster_days
    assert [m.name for m in evidence.overlap] == [
        "Hon. Dana Whitfield"
    ]  # the October buy and the sale are ignored
    assert evidence.overlap_committee_match is True


def test_gather_for_a_congress_trade_finds_members_and_insider_overlap(store, settings):
    store.save_filing(house_filing())
    store.save_filing(
        house_filing(doc_id="20039006", member="Hon. Luis Ortega", bioguide="O000902", tx_date="2026-11-20")
    )
    store.save_filing(
        house_filing(doc_id="20039007", member="Hon. Seller", bioguide="S000904", tx_code="sale_full")
    )
    store.save_filing(form4_filing(tx_date="2026-11-25"))
    signal_id, _ = store.upsert_signal(congress_signal())
    evidence = gather(store.get_signal(signal_id), store, settings)
    assert {m.name for m in evidence.cluster} == {"Hon. Dana Whitfield", "Hon. Luis Ortega"}
    assert [m.name for m in evidence.overlap] == ["Vance Eleanor R."] and evidence.overlap[
        0
    ].usd == 1_000_000.0

    sale_id, _ = store.upsert_signal(congress_signal(doc_id="20039007", direction="sell"))
    sale = gather(store.get_signal(sale_id), store, settings)
    assert [m.name for m in sale.cluster] == ["Hon. Seller"] and sale.overlap == []


def test_gather_says_when_a_congress_cluster_includes_a_put(store, settings):
    store.save_filing(
        house_filing(doc_id="20039007", member="Hon. Seller", bioguide="S000904", tx_code="sale_full")
    )
    put = house_filing(doc_id="20039008", member="Hon. Luis Ortega", bioguide="O000902")
    put.transactions[0].direction = DIR_SELL  # a put bought takes the sell side of the stock
    put.transactions[0].details["option_kind"] = "put"
    store.save_filing(put)
    store.save_filing(house_filing())
    sale_id, _ = store.upsert_signal(congress_signal(doc_id="20039007", direction=DIR_SELL))
    sale = gather(store.get_signal(sale_id), store, settings)
    assert {m.name for m in sale.cluster} == {"Hon. Seller", "Hon. Luis Ortega"} and sale.cluster_has_puts
    buy_id, _ = store.upsert_signal(congress_signal())
    buy = gather(store.get_signal(buy_id), store, settings)
    assert [m.name for m in buy.cluster] == ["Hon. Dana Whitfield"] and not buy.cluster_has_puts


def overlap(store, settings, signal_id: int) -> list[str]:
    return [m.name for m in gather(store.get_signal(signal_id), store, settings).overlap]


def test_a_form4_purchase_flags_the_congressional_buys_whose_overlap_it_joins(store, settings):
    """A purchase on 2026-12-09 corroborates the congressional buys traded 2026-11-09 to 2027-01-08:
    exactly those are flagged, not a sale, not the insider buys."""
    cases = [("2026-11-08", DIR_BUY), ("2026-11-09", DIR_BUY), ("2027-01-08", DIR_BUY), ("2027-01-09", DIR_BUY),
             ("2026-12-09", DIR_SELL)]  # fmt: skip
    ids = {
        case: store.upsert_signal(
            congress_signal(doc_id=f"2003900{n}", event_time=case[0], direction=case[1])
        )[0]
        for n, case in enumerate(cases)
    }
    insider, _ = store.upsert_signal(insider_signal())
    before = {case: overlap(store, settings, i) for case, i in ids.items()}

    filing = form4_filing()  # ACME, bought 2026-12-09
    store.save_filing(filing)
    assert mark_overlap_rescore(store, filing) == 2
    changed = {case for case, i in ids.items() if overlap(store, settings, i) != before[case]}
    flagged = {case for case, i in ids.items() if store.get_signal(i)["rescore"]}
    assert changed == flagged == {("2026-11-09", DIR_BUY), ("2027-01-08", DIR_BUY)}
    assert store.get_signal(insider)["rescore"] == 0


def test_a_ptr_purchase_flags_the_insider_buys_whose_overlap_it_joins(store, settings):
    """A member's purchase on 2026-12-03 corroborates the insider buys made up to 45 days after it
    and published on or after it: exactly those are flagged. A sale flags nothing."""
    cases = [("2026-12-09", "2026-12-10T21:05:00Z"), ("2027-01-17", "2027-01-19T21:05:00Z"),
             ("2027-01-18", "2027-01-19T21:05:00Z"), ("2026-12-01", "2026-12-02T21:05:00Z"),
             ("2026-12-01", "2026-12-03T14:00:00Z")]  # fmt: skip
    ids = {
        case: store.upsert_signal(
            insider_signal(accession=f"0000999001-26-00010{n}", event_time=case[0], published_at=case[1])
        )[0]
        for n, case in enumerate(cases)
    }
    before = {case: overlap(store, settings, i) for case, i in ids.items()}

    filing = house_filing()  # ACME, bought 2026-12-03
    store.save_filing(filing)
    mark_overlap_rescore(store, filing)
    changed = {case for case, i in ids.items() if overlap(store, settings, i) != before[case]}
    flagged = {case for case, i in ids.items() if store.get_signal(i)["rescore"]}
    assert changed == flagged == {cases[0], cases[1], cases[4]}

    sale = house_filing(doc_id="20039009", member="Hon. Seller", bioguide="S000904", tx_code="sale_full")
    store.save_filing(sale)
    assert mark_overlap_rescore(store, sale) == 0


@pytest.mark.parametrize("day", ["0001-01-05", "9999-12-30"])
def test_a_mistyped_year_at_the_edge_of_the_calendar_breaks_no_window(store, settings, day):
    """A purchase dated in year 1 or 9999 (a typo): the windows around it stop at the calendar's
    edge instead of overflowing, for the flags a stored filing sets and for the evidence alike."""
    congress_id, _ = store.upsert_signal(congress_signal(event_time=day))
    filing = form4_filing(tx_date=day)
    store.save_filing(filing)
    assert mark_overlap_rescore(store, filing) == 1 and store.get_signal(congress_id)["rescore"]
    assert overlap(store, settings, congress_id) == ["Vance Eleanor R."]
    insider_id, _ = store.upsert_signal(insider_signal(event_time=day))
    cluster = gather(store.get_signal(insider_id), store, settings).cluster
    assert [m.name for m in cluster] == ["Vance Eleanor R."]


def test_gather_for_a_whale_cluster_needs_no_store_evidence(store, settings):
    from factories import whale_signal

    signal_id, _ = store.upsert_signal(whale_signal())
    evidence = gather(store.get_signal(signal_id), store, settings)
    assert evidence.cluster == [] and evidence.overlap == []


# --- dates, sides and spellings where the two sources meet -------------------------------------------
def test_the_congress_overlap_of_an_insider_buy_ends_on_the_eastern_day_of_its_filing(store, settings):
    """Accepted at 20:30 in Washington on 2026-12-10, which is 01:30 UTC on 2026-12-11: a member's
    purchase traded on 2026-12-10 counts, one traded on 2026-12-11 came after the filing and does
    not. A stamp that is only a date already names the Eastern day."""
    store.save_filing(house_filing(tx_date="2026-12-10"))
    store.save_filing(
        house_filing(doc_id="20039010", member="Hon. Luis Ortega", bioguide="O000902", tx_date="2026-12-11")
    )
    evening, _ = store.upsert_signal(insider_signal(published_at="2026-12-11T01:30:00Z"))
    assert overlap(store, settings, evening) == ["Hon. Dana Whitfield"]
    dated, _ = store.upsert_signal(
        insider_signal(
            accession="0000999001-26-000030", published_at="2026-12-11T00:00:00Z", published_precision="date"
        )
    )
    assert sorted(overlap(store, settings, dated)) == ["Hon. Dana Whitfield", "Hon. Luis Ortega"]


def test_the_congress_overlap_goes_by_trade_date_not_by_when_the_member_disclosed_it(store, settings):
    """docs/SCORING.md: traded between 45 days before the insider's purchase (2026-12-09) and the
    day the Form 4 was filed. A trade 70 days back disclosed 25 days back does not count; a trade
    made after the purchase but before the filing does, whenever the member discloses it."""
    store.save_filing(house_filing(tx_date="2026-09-30", published_at="2026-11-14T00:00:00Z"))
    signal_id, _ = store.upsert_signal(insider_signal())  # bought 2026-12-09, filed 2026-12-10
    assert overlap(store, settings, signal_id) == []
    store.save_filing(
        house_filing(
            doc_id="20039012",
            member="Hon. Luis Ortega",
            bioguide="O000902",
            tx_date="2026-12-10",
            published_at="2027-01-05T00:00:00Z",
        )
    )
    assert overlap(store, settings, signal_id) == ["Hon. Luis Ortega"]


def test_the_insider_cluster_counts_purchases_on_both_sides_of_the_event(store):
    """FORM4_CLUSTER_DAYS is a window either side of the purchase, not a look-back: a co-buyer 14 days
    later counts toward the earlier signal's cluster once it is on file, 15 days later does not."""
    store.save_filing(form4_filing())  # 2026-12-09
    store.save_filing(form4_filing(accession="0000999001-26-000040", owner="Okafor James", owner_cik="0001700002",
                                   tx_date="2026-12-23", shares=4_000))  # fmt: skip
    store.save_filing(form4_filing(accession="0000999001-26-000041", owner="Lindqvist Mara",
                                   owner_cik="0001700003", tx_date="2026-12-24", shares=4_000))  # fmt: skip
    assert [m.name for m in cluster(store)] == ["Vance Eleanor R.", "Okafor James"]


def put_sold(doc_id: str = "20039011"):
    """A member's report of a put sold on ACME: the buy side of the stock, as CONGRESS RADAR files it."""
    put = house_filing(doc_id=doc_id, member="Hon. Luis Ortega", bioguide="O000902", tx_code="sale_full")
    row = put.transactions[0]
    row.direction, row.asset_type = DIR_BUY, "OP"
    row.details["option_kind"] = "put"
    return put


def test_a_put_sold_is_no_member_buying_for_an_insider_buy(store, settings):
    """The rubric says the member "also disclosed buying" the ticker. A put sold takes the buy side of
    the stock, and a congressional cluster says so in words, but it is not a purchase: it adds no
    overlap to an insider buy, and its report flags none for re-scoring."""
    put = put_sold()
    store.save_filing(put)
    signal_id, _ = store.upsert_signal(insider_signal())
    assert overlap(store, settings, signal_id) == []
    assert mark_overlap_rescore(store, put) == 0
    signal = store.get_signal(signal_id)
    reasons = [
        c.reason for c in score_signal(signal, gather(signal, store, settings), load_rubric()).components
    ]
    assert not any("disclosed buying" in reason for reason in reasons)

    store.save_filing(house_filing())  # a purchase still counts
    assert overlap(store, settings, signal_id) == ["Hon. Dana Whitfield"]


@pytest.mark.parametrize(
    "insider, member",
    [("BRK/B", "BRK.B"), ("BRK-B", "BRK.B"), ("BRK.B", "BRK/B"), ("BF-B", "BF.B")],
)
def test_share_classes_meet_across_sources_whatever_separator_each_one_prints(
    store, settings, insider: str, member: str
):
    """A Form 4 keeps the symbol as its filer typed it and a PTR as the report prints it; overlap,
    clusters and re-scoring compare the share class, and the stored tickers stay as written."""
    report = house_filing(ticker=member)
    store.save_filing(report)
    store.save_filing(house_filing(doc_id="20039013", member="Hon. Luis Ortega", bioguide="O000902",
                                   ticker=insider, tx_date="2026-12-05"))  # fmt: skip
    insider_id, _ = store.upsert_signal(insider_signal(ticker=insider))
    assert sorted(overlap(store, settings, insider_id)) == ["Hon. Dana Whitfield", "Hon. Luis Ortega"]
    assert mark_overlap_rescore(store, report) == 1

    form4 = form4_filing(accession="0000999001-26-000050", ticker=insider, tx_date="2026-11-25")
    store.save_filing(form4)
    congress_id, _ = store.upsert_signal(congress_signal(ticker=member))
    evidence = gather(store.get_signal(congress_id), store, settings)
    assert [m.name for m in evidence.overlap] == ["Vance Eleanor R."]
    assert {m.name for m in evidence.cluster} == {"Hon. Dana Whitfield", "Hon. Luis Ortega"}
    assert mark_overlap_rescore(store, form4) == 1
    assert store.get_signal(congress_id)["rescore"] == 1

    other = form4_filing(accession="0000999001-26-000051", owner="Okafor James", owner_cik="0001700002",
                         ticker=member, issuer_cik="0000999002", tx_date="2026-12-01", shares=4_000)  # fmt: skip
    store.save_filing(other)  # the same class typed the other way, filed under another CIK
    assert [m.name for m in cluster(store, ticker=insider)] == ["Vance Eleanor R.", "Okafor James"]
    assert {r["ticker"] for r in store.kept_rows(direction=DIR_BUY)} == {insider, member}


def test_tickers_that_only_look_alike_stay_apart(store, settings):
    store.save_filing(house_filing(ticker="BRK.A"))
    store.save_filing(house_filing(doc_id="20039014", member="Hon. Luis Ortega", bioguide="O000902",
                                   ticker="BRKB"))  # fmt: skip
    signal_id, _ = store.upsert_signal(insider_signal(ticker="BRK.B"))
    assert overlap(store, settings, signal_id) == []
