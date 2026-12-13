"""Evidence gathering: what counts as a cluster, and what does not."""

from __future__ import annotations

from factories import ISSUER_CIK, congress_signal, form4_filing, house_filing, insider_signal
from insiderdesk.models import DIR_BUY, DIR_SELL, KILLED
from insiderdesk.scoring.evidence import congress_members, gather, insider_cluster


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


def test_gather_for_a_whale_cluster_needs_no_store_evidence(store, settings):
    from factories import whale_signal

    signal_id, _ = store.upsert_signal(whale_signal())
    evidence = gather(store.get_signal(signal_id), store, settings)
    assert evidence.cluster == [] and evidence.overlap == []
