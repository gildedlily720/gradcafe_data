"""Tests for the roster of Congress (insiderdesk.sources.legislators) and its committee map.

Everything runs offline from ``tests/fixtures/legislators`` (the four files of the
unitedstates/congress-legislators data set as fetched on 2026-12-13, legislator records slimmed;
see its MANIFEST.md) and from the House and Senate fixtures of the other sources, except the one
test marked ``live``. Clocks are pinned; nothing reads the real time.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
import zipfile
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from helpers import FIXTURES, no_sleep, run
from insiderdesk.config import Settings
from insiderdesk.http import Http
from insiderdesk.models import SRC_HOUSE, SRC_SENATE
from insiderdesk.sectors import SECTORS
from insiderdesk.sources import legislators as L
from insiderdesk.sources.legislators import (
    CHAMBER_HOUSE,
    CHAMBER_SENATE,
    LEVEL_BROAD,
    LEVEL_SPECIFIC,
    MATCH_AMBIGUOUS,
    MATCH_FORMER,
    MATCH_SITTING,
    MATCH_UNKNOWN,
    CommitteeMapError,
    LegislatorsError,
    Member,
    MemberMatch,
    Roster,
    Seat,
    Term,
)
from insiderdesk.sources.ptr import ReportRef
from insiderdesk.store import Store

LEGISLATORS = FIXTURES / "legislators"
EXPECTED = LEGISLATORS / "expected"
TODAY = datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc)
AS_OF = "2026-12-13T06:01:41Z"
CUTOFF = "2023-01-03"  # historical legislators kept in the fixture: last term ended on or after


# --- fixture data ----------------------------------------------------------------------------
@cache
def _text(name: str) -> str:
    return (LEGISLATORS / name).read_text(encoding="utf-8")


def upstream() -> dict[str, Any]:
    """Fresh, mutable copies of the four files, keyed by file name."""
    return {name: json.loads(_text(name)) for name in L.SOURCE_FILES}


def at(moment: datetime) -> Callable[[], datetime]:
    return lambda: moment


def build(files: dict[str, Any] | None = None, *, now: datetime = TODAY, **kw: Any) -> Roster:
    files = files if files is not None else upstream()
    return Roster.from_upstream(
        files[L.FILE_CURRENT],
        files[L.FILE_HISTORICAL],
        files[L.FILE_COMMITTEES],
        files[L.FILE_MEMBERSHIP],
        as_of=AS_OF,
        clock=at(now),
        **kw,
    )


@cache
def today() -> Roster:
    """The roster of 2026-12-13 (shared: tests must not change it)."""
    return build()


def house(last: str, first: str, seat: str | None, filed: str | None) -> ReportRef:
    """A House reference as the House source builds it from an index row."""
    return ReportRef(
        source=SRC_HOUSE,
        report_id="test",
        url="",
        filer_name=f"{first} {last}".strip(),
        filing_date=filed,
        first_name=first,
        last_name=last,
        state_district=seat,
    )


def senate(first: str, last: str, filed: str | None, office: str | None = None) -> ReportRef:
    """A Senate reference as the Senate source builds it from a search row."""
    return ReportRef(
        source=SRC_SENATE,
        report_id="test",
        url="",
        filer_name=f"{first} {last}".strip(),
        filing_date=filed,
        first_name=first,
        last_name=last,
        extra={"office": office} if office else {},
    )


def house_index_refs() -> list[ReportRef]:
    """Every PTR row (FilingType P) of the two House index fixtures, turned into references the
    way the House source does: First/Last as printed, StateDst, FilingDate as an ISO date."""
    refs = []
    for year in ("2025", "2026"):
        with zipfile.ZipFile(FIXTURES / "house" / "index" / f"{year}FD.zip") as archive:
            text = archive.read(f"{year}FD.txt").decode("utf-8-sig")
        lines = [line for line in text.split("\r\n") if line]
        header = lines[0].split("\t")
        for line in lines[1:]:
            row = dict(zip(header, line.split("\t"), strict=True))
            if row["FilingType"] != "P":
                continue
            month, day, year_filed = row["FilingDate"].split("/")
            filed = f"{year_filed}-{int(month):02d}-{int(day):02d}"
            ref = house(row["Last"], row["First"], row["StateDst"] or None, filed)
            refs.append(replace(ref, report_id=row["DocID"]))
    return refs


def senate_search_refs() -> list[ReportRef]:
    """Every distinct reference of the Senate search fixtures, as the Senate source produced them."""
    seen: dict[str, dict[str, Any]] = {}
    for path in sorted((FIXTURES / "senate" / "expected").glob("search_*.json")):
        for ref in json.loads(path.read_text(encoding="utf-8")).get("refs", []):
            seen.setdefault(ref["report_id"], ref)
    return [ReportRef(**seen[key]) for key in sorted(seen)]


def category(match: MemberMatch) -> str:
    if match.status != MATCH_SITTING:
        return match.status
    if L.RULE_ALIAS in match.rules:
        return "sitting_alias"
    return "sitting_rule" if match.rules else "sitting_exact"


# --- the fixtures themselves -----------------------------------------------------------------
def test_manifest_lists_every_fixture_file_with_its_sha256_and_size():
    manifest = (LEGISLATORS / "MANIFEST.md").read_text(encoding="utf-8")
    files = sorted(path for path in LEGISLATORS.rglob("*") if path.is_file() and path.name != "MANIFEST.md")
    assert len(files) == 6
    for path in files:
        data = path.read_bytes()
        name = path.relative_to(LEGISLATORS).as_posix()
        line = next((line for line in manifest.splitlines() if f"`{name}`" in line), None)
        assert line is not None, f"{name} is not in MANIFEST.md"
        assert hashlib.sha256(data).hexdigest() in line, name
        assert f"{len(data):,}" in line, name


def test_slimmed_legislator_files_keep_only_what_the_module_reads():
    files = upstream()
    for name in (L.FILE_CURRENT, L.FILE_HISTORICAL):
        for record in files[name]:
            assert L.slim_legislator(record) == record
    assert len(files[L.FILE_CURRENT]) == 539
    assert len(files[L.FILE_HISTORICAL]) == 175
    assert min(max(term["end"] for term in record["terms"]) for record in files[L.FILE_HISTORICAL]) >= CUTOFF


def test_fixtures_carry_no_email_addresses_or_credentials():
    for path in LEGISLATORS.rglob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text), path.name
        assert not re.search(r"(?i)cookie|csrf|token|password", text), path.name


# --- proof: every PTR row of the House index fixtures ----------------------------------------
def test_every_house_ptr_row_matches_the_hand_checked_golden():
    golden = json.loads((EXPECTED / "house_index_matches.json").read_text(encoding="utf-8"))
    refs = house_index_refs()
    assert len(refs) == len(golden["rows"]) == 1027
    counts: Counter[str] = Counter()
    for ref in refs:
        match = today().match(ref)
        expected = golden["rows"][ref.report_id]
        got = match.member.bioguide if match.member else None
        assert (match.status, got, list(match.rules)) == (
            expected["status"],
            expected["bioguide"],
            expected.get("rules", []),
        ), f"{ref.report_id} {ref.last_name}, {ref.first_name} {ref.state_district}: {match.how}"
        assert match.provisional is expected.get("provisional", False)
        counts[category(match)] += 1
    assert dict(counts) == {key: value for key, value in golden["counts"].items() if value}
    assert golden["counts"] == {
        "sitting_exact": 997,
        "sitting_rule": 27,
        "sitting_alias": 0,
        "former": 3,
        "unknown": 0,
        "ambiguous": 0,
    }


def test_every_non_exact_house_match_carries_its_hand_check():
    golden = json.loads((EXPECTED / "house_index_matches.json").read_text(encoding="utf-8"))
    odd = {
        key: row for key, row in golden["rows"].items() if row.get("rules") or row["status"] != MATCH_SITTING
    }
    assert len(odd) == 30
    assert all(row.get("note", "").startswith("Checked by hand") for row in odd.values())
    assert Counter(row["bioguide"] for row in odd.values()) == {
        "M001232": 19,  # April McClain Delaney: double surname split across Last and First
        "M001218": 8,  # Rich McCormick: the Clerk prints the former district GA-6
        "M001135": 2,  # Kathy Manning: filed after the term ended
        "W000823": 1,  # Michael Waltz: filed after resigning
    }


# --- proof: every reference of the Senate search fixtures ------------------------------------
def test_every_senate_search_ref_matches_the_hand_checked_golden():
    golden = json.loads((EXPECTED / "senate_search_matches.json").read_text(encoding="utf-8"))
    refs = senate_search_refs()
    assert len(refs) == len(golden["rows"]) == 156
    counts: Counter[str] = Counter()
    for ref in refs:
        match = today().match(ref)
        expected = golden["rows"][ref.report_id]
        got = match.member.bioguide if match.member else None
        assert (match.status, got, list(match.rules)) == (
            expected["status"],
            expected["bioguide"],
            expected.get("rules", []),
        ), f"{ref.report_id} {ref.first_name} {ref.last_name}: {match.how}"
        counts[category(match)] += 1
    assert dict(counts) == {"sitting_exact": 149, "sitting_rule": 7}
    ruled = {row["bioguide"]: row["rules"] for row in golden["rows"].values() if row.get("rules")}
    assert ruled == {"B001299": ["given_nickname"], "M000355": ["given_prefix"]}


# --- matching: names as the sources print them -------------------------------------------------
@pytest.mark.parametrize(
    ("last", "first", "seat", "bioguide"),
    [
        ("Sanchez", "Linda", "CA38", "S001156"),  # accent dropped: Linda Sánchez
        ("SÁNCHEZ", "LINDA", "CA38", "S001156"),  # upper case with the accent
        ("Velazquez", "Nydia M.", "NY07", "V000081"),  # Velázquez, with a middle initial
        ("Ocasio-Cortez", "Alexandria", "NY14", "O000172"),  # hyphen as published
        ("Ocasio Cortez", "Alexandria", "NY14", "O000172"),  # hyphen printed as a space
        ("Wasserman Schultz", "Debbie", "FL25", "W000797"),  # two-word surname
        ("WassermanSchultz", "Debbie", "FL25", "W000797"),  # two-word surname written together
        ("De La Cruz", "Monica", "TX15", "D000594"),  # three-word surname, accent dropped from Mónica
        ("Bishop", "Sanford D. Jr.", "GA02", "B000490"),  # suffix in the First field
        ("Bishop Jr.", "Sanford", "GA02", "B000490"),  # suffix in the Last field
        ("Begich", "Nicholas J. III", "AK00", "B001323"),  # at-large seat printed as district 00
        ("Johnson", "Hank", "GA04", "J000288"),  # published nickname "Hank" of Henry Johnson Jr.
        ("Johnson", "Henry C.", "GA04", "J000288"),
    ],
)
def test_house_names_are_compared_without_case_accents_hyphens_or_suffixes(last, first, seat, bioguide):
    match = today().match(house(last, first, seat, "2026-06-01"))
    assert match.status == MATCH_SITTING, match.how
    assert match.member is not None and match.member.bioguide == bioguide
    assert match.rules == ()


@pytest.mark.parametrize("last", ["D'Esposito", "D’Esposito", "DEsposito", "D Esposito"])
def test_apostrophes_in_surnames_do_not_matter(last):
    # Anthony D'Esposito held NY-4 from 2023-01-03 to 2025-01-03 (historical file).
    sitting = today().match(house(last, "Anthony", "NY04", "2024-06-03"))
    assert (sitting.status, sitting.member.bioguide, sitting.rules) == (MATCH_SITTING, "D000632", ())
    former = today().match(house(last, "Anthony", "NY04", "2025-02-14"))
    assert former.status == MATCH_FORMER and former.member.bioguide == "D000632"
    assert former.provisional is False
    assert "ended on 2025-01-03" in former.how


def test_a_double_surname_split_across_the_fields_is_matched_and_labelled():
    match = today().match(house("Delaney", "April McClain", "MD06", "2026-09-09"))
    assert (match.status, match.member.bioguide) == (MATCH_SITTING, "M001232")
    assert match.rules == (L.RULE_DOUBLE_SURNAME,)
    assert "splits the double surname" in match.how


def test_a_first_name_that_differs_from_the_published_one_does_not_block_the_seat_holder():
    # The Clerk prints legal names; the data set publishes the names members go by.
    for last, first, seat, bioguide in [
        ("Khanna", "Rohit", "CA17", "K000389"),  # "Ro": a two-letter short form
        ("Fletcher", "Elizabeth", "TX07", "F000468"),  # "Lizzie": a pair of the nickname table
        ("Craig", "Angela Dawn", "MN02", "C001119"),  # "Angie": same first three letters
        ("Pou", "Nelida", "NJ09", "P000621"),  # "Nellie"
        ("Evans", "Timothy Gabriel Joseph", "CO08", "E000300"),  # "Gabe"
        ("Correa", "Lou", "CA46", "C001110"),  # "J. Luis": Lou is a diminutive of Luis
    ]:
        match = today().match(house(last, first, seat, "2026-05-01"))
        assert (match.status, match.member.bioguide, match.rules) == (MATCH_SITTING, bioguide, ()), match.how
        assert "the first name" in match.how


def test_the_alias_table_is_used_and_named():
    # The Clerk's 2025 index prints Jake Ellzey's TX06 filings as "Ellzey, John Kevin, Sr".
    match = today().match(house("Ellzey", "John Kevin", "TX06", "2026-04-07"))
    assert (match.status, match.member.bioguide, match.rules) == (MATCH_SITTING, "E000071", (L.RULE_ALIAS,))
    assert "alias table" in match.how


def test_a_surname_printed_at_the_end_of_the_first_field_matches_only_the_seat_holder():
    # The Clerk prints "Arenholz, Ashley Hinson" for IA02.
    match = today().match(house("Arenholz", "Ashley Hinson", "IA02", "2026-04-27"))
    assert (match.status, match.member.bioguide) == (MATCH_SITTING, "H001091")
    assert match.rules == (L.RULE_SURNAME_IN_FIRST,)
    elsewhere = today().match(house("Arenholz", "Ashley Hinson", "IA03", "2026-04-27"))
    assert elsewhere.status == MATCH_UNKNOWN and elsewhere.member is None


def test_all_printed_words_being_published_names_matches_only_the_seat_holder():
    # The Clerk prints "Amata, Aumua" for AS00, held by Aumua Amata Coleman Radewagen.
    match = today().match(house("Amata", "Aumua", "AS00", "2026-05-05"))
    assert (match.status, match.member.bioguide) == (MATCH_SITTING, "R000600")
    assert match.rules == (L.RULE_NAME_WORDS,)
    assert match.member.role == "Del. AS-AL (R)"
    assert today().match(house("Amata", "Aumua", "GU00", "2026-05-05")).status == MATCH_UNKNOWN


def test_a_contradicting_first_name_is_never_overruled_by_the_seat():
    match = today().match(house("Khanna", "Robert", "CA17", "2026-05-01"))
    assert match.status == MATCH_SITTING  # "Ro" is a two-letter start of "Robert": not a contradiction
    match = today().match(house("Khanna", "William", "CA17", "2026-05-01"))
    assert match.status == MATCH_UNKNOWN and match.member is None
    assert "does not fit 'William'" in match.how


def test_a_stale_district_is_matched_by_name_within_the_state():
    # Rich McCormick held GA-6 until 2025-01-03 and sits for GA-7; the Clerk still prints GA06.
    match = today().match(house("McCormick", "Richard Dean Dr", "GA06", "2026-10-14"))
    assert (match.status, match.member.bioguide) == (MATCH_SITTING, "M001218")
    assert match.rules == (L.RULE_SEAT_MISMATCH,)
    assert match.member.role == "Rep. GA-7 (R)"
    assert "by Lucy McBath" in match.how and "held GA-6 until 2025-01-03" in match.how


def test_reports_filed_after_leaving_match_the_former_member_with_their_last_seat():
    waltz = today().match(house("Waltz", "Michael", "FL06", "2025-01-23"))
    assert (waltz.status, waltz.member.bioguide, waltz.provisional) == (MATCH_FORMER, "W000823", False)
    assert waltz.member.role == "Rep. FL-6 (R)" and waltz.member.seats == ()
    assert "ended on 2025-01-20" in waltz.how
    manning = today().match(house("Manning", "Kathy", "NC06", "2025-04-21"))
    assert (manning.status, manning.member.bioguide) == (MATCH_FORMER, "M001135")


def test_the_same_seat_and_surname_are_told_apart_by_first_name():
    # Raúl Grijalva held AZ-7 until 2025-03-13; Adelita Grijalva holds it from 2025-11-12.
    raul = today().match(house("Grijalva", "Raul", "AZ07", "2025-12-01"))
    assert (raul.status, raul.member.bioguide) == (MATCH_FORMER, "G000551")
    adelita = today().match(house("Grijalva", "Adelita", "AZ07", "2025-12-01"))
    assert (adelita.status, adelita.member.bioguide, adelita.rules) == (MATCH_SITTING, "G000606", ())
    nobody_yet = today().match(house("Grijalva", "Adelita", "AZ07", "2025-11-01"))
    assert nobody_yet.status == MATCH_FORMER and "only started on 2025-11-12" in nobody_yet.how
    blank = today().match(house("Grijalva", "", "AZ07", "2025-12-01"))
    assert blank.status == MATCH_AMBIGUOUS and blank.member is None
    assert "Raúl M. Grijalva" in blank.how


def test_a_hand_over_day_and_a_move_to_the_senate():
    # Kevin Hern left OK-1 for the Senate on 2026-11-30, the day Mark Tedford took the seat.
    same_day = today().match(house("Hern", "Kevin", "OK01", "2026-11-30"))
    assert (same_day.status, same_day.member.role) == (MATCH_SITTING, "Rep. OK-1 (R)")
    later = today().match(house("Hern", "Kevin", "OK01", "2026-12-05"))
    assert (later.status, later.member.bioguide) == (MATCH_SITTING, "H001082")
    assert later.member.role == "Sen. OK (R)"
    assert later.rules == (L.RULE_SEAT_MISMATCH, L.RULE_OTHER_CHAMBER)
    tedford = today().match(house("Tedford", "Mark", "OK01", "2026-11-30"))
    assert (tedford.status, tedford.member.bioguide) == (MATCH_SITTING, "T000493")


def test_house_reports_without_a_seat_or_a_name():
    no_seat = today().match(house("Pelosi", "Nancy", None, "2026-06-01"))
    assert (no_seat.status, no_seat.member.bioguide) == (MATCH_SITTING, "P000197")
    assert no_seat.rules == (L.RULE_NO_SEAT,)
    nameless = today().match(house("", "Nancy", "CA11", "2026-06-01"))
    assert nameless.status == MATCH_UNKNOWN and "no last name" in nameless.how
    stranger = today().match(house("Nobodyson", "Pat", "CA11", "2026-06-01"))
    assert stranger.status == MATCH_UNKNOWN and stranger.member is None
    other = ReportRef(
        source="sec", report_id="x", url="", filer_name="Nancy Pelosi", filing_date="2026-06-01"
    )
    assert today().match(other).status == MATCH_UNKNOWN


def test_without_a_filing_date_the_match_is_judged_today_in_washington():
    late_evening = datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc)  # still 2026-12-13 in Washington
    roster = build(now=late_evening)
    match = roster.match(house("Pelosi", "Nancy", "CA11", None))
    assert match.status == MATCH_SITTING and "on 2026-12-13" in match.how


# --- matching: the Senate --------------------------------------------------------------------
def test_senators_with_the_same_surname_are_told_apart_by_first_name():
    rick = today().match(senate("Rick", "Scott", "2026-11-02"))
    tim = today().match(senate("Tim", "Scott", "2026-11-02"))
    assert (rick.member.bioguide, rick.member.role) == ("S001217", "Sen. FL (R)")
    assert (tim.member.bioguide, tim.member.role) == ("S001184", "Sen. SC (R)")
    bare = today().match(senate("", "Scott", "2026-11-02"))
    assert bare.status == MATCH_AMBIGUOUS and bare.member is None
    assert "Rick Scott" in bare.how and "Tim Scott" in bare.how
    initial = today().match(senate("R.", "Scott", "2026-11-02"))
    assert initial.status == MATCH_UNKNOWN and initial.member is None


def test_a_surname_that_is_part_of_another_senators_double_surname():
    tina = today().match(senate("Tina", "Smith", "2026-11-02"))
    cindy = today().match(senate("Cindy", "Hyde-Smith", "2026-11-02"))
    assert (tina.member.bioguide, tina.rules) == ("S001203", ())
    assert (cindy.member.bioguide, cindy.rules) == ("H001079", ())


def test_a_senate_seat_handed_to_somebody_with_the_same_surname():
    # Lindsey Graham left on 2026-07-11; Darline Graham (published surname "Graham Nordone")
    # sits from 2026-07-14.
    lindsey = today().match(senate("Lindsey", "Graham", "2026-08-03"))
    assert (lindsey.status, lindsey.member.bioguide) == (MATCH_FORMER, "G000359")
    darline = today().match(senate("Darline", "Graham", "2026-08-03"))
    assert (darline.status, darline.member.bioguide) == (MATCH_SITTING, "G000608")
    assert darline.rules == (L.RULE_ALTERNATE_SURNAME,)
    before = today().match(senate("Lindsey", "Graham", "2026-05-01"))
    assert (before.status, before.member.bioguide) == (MATCH_SITTING, "G000359")


def test_senate_diminutives_short_forms_and_the_office_column():
    banks = today().match(senate("James", "Banks", "2026-06-07", "Banks, James E. (Senator)"))
    assert (banks.member.bioguide, banks.rules) == ("B001299", (L.RULE_GIVEN_NICKNAME,))
    mcconnell = today().match(senate("A. Mitchell", "McConnell, Jr.", "2026-09-21"))
    assert (mcconnell.member.bioguide, mcconnell.rules) == ("M000355", (L.RULE_GIVEN_PREFIX,))
    from_office = today().match(senate("", "Tuberville", "2026-09-21", "Tuberville, Tommy (Senator)"))
    assert from_office.status == MATCH_SITTING and from_office.member.bioguide == "T000278"


def test_senate_reports_need_a_first_name_and_never_reach_house_members():
    alone = today().match(senate("", "Ossoff", "2026-06-01"))
    assert alone.status == MATCH_UNKNOWN and "surname alone" in alone.how
    representative = today().match(senate("Nancy", "Pelosi", "2026-06-01"))
    assert representative.status == MATCH_UNKNOWN
    assert "House members are not searched" in representative.how


# --- members: roles, details, office ---------------------------------------------------------
def test_member_roles_for_each_kind_of_seat():
    roster = today()
    assert roster.get("P000197").role == "Rep. CA-11 (D)"
    assert roster.get("B001323").role == "Rep. AK-AL (R)"
    assert roster.get("N000147").role == "Del. DC-AL (D)"
    assert roster.get("H001103").role == "Res. Comm. PR-AL (D)"
    assert roster.get("O000174").role == "Sen. GA (D)"
    assert Member("X1", "Pat Example", "Pat", "Example", CHAMBER_HOUSE, "TX").role == "Rep. TX"


def test_member_details_and_committee_codes():
    pelosi = today().get("P000197")
    assert pelosi.to_detail() == {
        "name": "Nancy Pelosi",
        "party": "D",
        "state": "CA",
        "district": "11",
        "chamber": CHAMBER_HOUSE,
    }
    assert pelosi.seats == () and pelosi.committee_codes() == []
    rogers = today().get("R000575")  # Mike Rogers, chair of House Armed Services
    assert rogers.committee_codes()[0] == "HSAS"
    assert rogers.seats[0] == Seat("HSAS", "House Committee on Armed Services", None, "Chair", "majority", 1)
    assert today().get("G000359") is None  # departed
    assert today().get("nobody") is None


def test_leadership_is_the_post_held_that_day():
    roster = today()
    assert roster.get("J000299").leadership == "Speaker of the House"
    assert roster.get("T000250").leadership == "Senate Majority Leader"
    assert roster.get("P000197").leadership is None  # Speaker until 2023-01-03 only
    assert roster.get("S001184").leadership is None  # a conference post, not chamber leadership


def test_in_office_counts_the_first_and_last_day_of_a_term():
    roster = today()
    assert roster.in_office("G000606", "2025-11-12") is True  # first day
    assert roster.in_office("G000606", "2025-11-11") is False  # the day before
    assert roster.in_office("W000823", date(2025, 1, 20)) is True  # last day
    assert roster.in_office("W000823", "2025-01-21") is False  # the day after
    assert roster.in_office("H001082", "2026-11-30") is True  # hand-over day between chambers
    assert roster.in_office("H001104", "2026-12-15") is True
    assert roster.in_office("H001104", "2026-12-16") is False  # no term published after the special election
    assert roster.in_office("nobody", "2026-06-01") is False
    with pytest.raises(ValueError):
        roster.in_office("P000197", "June 1st")


def test_members_lists_everyone_serving_with_their_seat():
    members = today().members()
    assert len(members) == 539
    assert Counter(member.chamber for member in members) == {CHAMBER_HOUSE: 439, CHAMBER_SENATE: 100}
    hern = next(member for member in members if member.bioguide == "H001082")
    assert hern.chamber == CHAMBER_SENATE and hern.seats == ()  # the House seats are no longer Hern's


# --- the committee map -------------------------------------------------------------------------
def test_the_shipped_map_covers_every_committee_of_the_fixture_exactly_once():
    committee_map = L.load_committee_map()
    known = L._committees(upstream()[L.FILE_COMMITTEES])
    listed = set(committee_map.entries) | set(committee_map.unmapped)
    assert listed <= set(known), sorted(listed - set(known))
    full_committees = {code for code, committee in known.items() if committee.parent is None}
    assert full_committees <= listed, sorted(full_committees - listed)
    for code, entry in committee_map.entries.items():
        assert entry.name == known[code].name, code
        assert set(entry.sectors) <= set(SECTORS), code
        assert entry.source in committee_map.documents
    assert all(doc["read"] == "2026-12-13" for doc in committee_map.documents.values())
    levels = Counter(entry.level for entry in committee_map.entries.values())
    assert levels == {LEVEL_SPECIFIC: 53, LEVEL_BROAD: 9}
    assert len(committee_map.unmapped) == 26


def test_the_map_stays_conservative_where_the_task_says_so():
    committee_map = L.load_committee_map()
    economy_wide = {code for code, entry in committee_map.entries.items() if entry.economy_wide}
    assert economy_wide == {"HSAP", "HSBU", "HSGO", "HSRU", "HSWM", "SSAP", "SSBU", "SSFI", "SSGA"}
    for code in ("HSJU", "SSJU", "HSVR", "SSVA", "HSHM", "HSSM", "SSSB", "HLIG", "SLIN", "JSTX"):
        assert code in committee_map.unmapped, code
    assert committee_map.get("HSAS").covers("defense") is not None
    assert committee_map.get("HSAS").covers("technology") is None
    assert committee_map.get("HSIF14").covers("healthcare") is not None
    # Rule X names communications, not technology.
    assert committee_map.get("HSIF").covers("technology") is None
    assert committee_map.get("HSPW05").covers("defense", "3721") is not None  # aircraft
    assert committee_map.get("HSPW05").covers("defense", "3812") is None  # guidance systems
    assert committee_map.get("HSPW05").covers("defense") is None  # a limited link needs the SIC code


@pytest.mark.parametrize(
    ("code", "sector", "covered", "not_covered"),
    [
        # The Defense Department buying software, and research policy, are not jurisdiction over
        # the software industry (IDN-2, IDN-7); neither is "highway safety" over car makers.
        ("HSAS35", "technology", (), ("7372", "7370", None)),
        ("SSAS21", "technology", (), ("7372", "7370", None)),
        ("SSCM", "technology", (), ("3674", "7372", None)),
        ("SSCM", "autos", (), ("3711", None)),
        # Housing is not every kind of real estate: REITs (6798) and office landlords stay out.
        ("HSBA", "real_estate", ("6513", "6515"), ("6798", "6512", "6531", None)),
        ("SSBK", "real_estate", ("6513",), ("6798", None)),
        ("HSAP20", "real_estate", ("6514",), ("6798", None)),
        ("SSAP24", "real_estate", ("6513",), ("6798", None)),
        # Communications are the services, not newspapers, films or equipment.
        ("HSIF", "telecom_media", ("4813", "4841", "4833"), ("2711", "7812", "3663", None)),
        ("HSAP23", "telecom_media", ("4812",), ("2711", "3663")),
        ("HSIF16", "telecom_media", ("4899",), ("7812",)),
        ("SSCM", "telecom_media", ("4813",), ("2711", "3663")),
        ("SSCM34", "telecom_media", ("4841",), ("7812",)),
        # Water, waste and nuclear texts are not gas distribution; power texts are not refuse.
        ("SSEV", "utilities", ("4941", "4952", "4953"), ("4924", "4911", "4931", None)),
        ("HSIF", "utilities", ("4911", "4924", "4931", "4991"), ("4941", "4953")),
        ("HSIF03", "utilities", ("4911", "4931"), ("4953",)),
        ("HSAP10", "utilities", ("4911", "4931"), ("4924", "4953")),
        ("SSEG", "utilities", ("4911", "4924"), ("4941", "4953")),
        ("SSAP22", "utilities", ("4911",), ("4953",)),
        # The one pipeline Natural Resources names is not the pipeline industry.
        ("HSII", "energy", ("1311", "1221"), ("4922", "4612", "2911")),
        # Transportation is the carriers, not travel agencies.
        ("HSPW", "transportation", ("4011", "4213", "4412", "4512"), ("4724", "4700", "4731", None)),
        ("SSCM", "transportation", ("4011", "4512"), ("4724", "4700")),
        ("HSAP20", "transportation", ("4512",), ("4724",)),
        ("SSAP24", "transportation", ("4011",), ("4700",)),
        # Space vehicle makers share SIC 3760-3769 with missile makers; civil aviation R&D is
        # aircraft (IDN-5, IDN-9).
        ("HSSY", "defense", ("3721", "3724"), ("3761", "3764", "3812")),
        ("SSCM33", "defense", ("3721",), ("3761",)),
        # Commodity exchanges: not commodity trusts and pools (6221), not the mixed 6200 (IDN-6).
        ("HSAG", "financials", ("6231",), ("6221", "6200", "6211")),
        ("HSAP01", "financials", ("6231",), ("6221", "6200")),
        # Urban mass transit is in the Senate Banking Committee's text (IDN-9).
        ("SSBK", "transportation", ("4111",), ("4011", "4121", "4512")),
    ],
)
def test_a_link_stops_where_its_text_stops(
    code: str, sector: str, covered: tuple[str, ...], not_covered: tuple[str | None, ...]
):
    entry = L.load_committee_map().get(code)
    assert [sic for sic in covered if entry.covers(sector, sic) is None] == []
    assert [sic for sic in not_covered if entry.covers(sector, sic) is not None] == []


def test_a_subcommittee_that_lost_its_only_link_is_listed_as_unmapped_with_the_reason():
    committee_map = L.load_committee_map()
    assert committee_map.get("HSAP19") is None
    assert "SIC 3760-3769 joins them with guided missile makers" in committee_map.unmapped["HSAP19"]


def _map_text(**changes: Any) -> str:
    entry = {
        "code": "HSAS",
        "name": "House Committee on Armed Services",
        "level": "specific",
        "source": "rule",
    }
    entry["sectors"] = {"defense": "Rule X gives it the common defense."}
    data: dict[str, Any] = {
        "version": 1,
        "documents": {
            "rule": {"title": "House Rule X", "url": "https://example.org/rules", "read": "2026-12-13"}
        },
        "committees": [entry],
        "unmapped": {"HSSO": "Ethics has no industry."},
    }
    for key, value in changes.items():
        if key.startswith("entry_"):
            if value is None:
                entry.pop(key[6:], None)
            else:
                entry[key[6:]] = value
        else:
            data[key] = value
    return json.dumps(data)


def test_the_map_loader_accepts_a_minimal_map():
    parsed = L.parse_committee_map(_map_text())
    assert parsed.get("HSAS").covers("defense") == "Rule X gives it the common defense."
    assert parsed.unmapped == {"HSSO": "Ethics has no industry."}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"extra": 1}, "unknown key"),
        ({"version": 2}, "not supported"),
        ({"entry_colour": "red"}, "unknown key"),
        ({"entry_sectors": {"crypto": "No such sector."}}, "unknown sector"),
        ({"entry_sectors": None}, "needs at least one sector"),
        ({"entry_why": "A sentence."}, "only for an entry without sectors"),
        ({"entry_source": "elsewhere"}, "not one of the documents"),
        ({"entry_level": "medium"}, "level must be"),
        ({"entry_sectors": {"defense": {"why": "Aircraft.", "sic": ["37x0"]}}}, "is not NNNN"),
        ({"entry_sectors": {"defense": {"why": "Aircraft.", "sic": ["3729-3720"]}}}, "runs backwards"),
        ({"entry_sectors": {"defense": {"why": "Aircraft.", "colour": "red"}}}, "unknown key"),
        ({"entry_sectors": {"defense": "  "}}, "a sentence is required"),
        ({"unmapped": {"HSAS": "Mapped and unmapped."}}, "mapped and as unmapped"),
        (
            {"documents": {"rule": {"title": "Rule X", "url": "https://example.org", "read": "soon"}}},
            "'read' must be a date",
        ),
    ],
)
def test_the_map_loader_rejects_malformed_maps(changes, message):
    with pytest.raises(CommitteeMapError, match=message):
        L.parse_committee_map(_map_text(**changes))


def test_the_map_loader_rejects_duplicate_codes_and_duplicate_keys():
    data = json.loads(_map_text())
    data["committees"].append(dict(data["committees"][0]))
    with pytest.raises(CommitteeMapError, match="listed twice"):
        L.parse_committee_map(json.dumps(data))
    twice = "version: 1\nversion: 1\n"
    with pytest.raises(CommitteeMapError, match="duplicate key 'version'"):
        L.parse_committee_map(twice)
    with pytest.raises(CommitteeMapError, match="not valid YAML"):
        L.parse_committee_map("committees: [")


# --- committee_match -------------------------------------------------------------------------
def _member(*seats: Seat, chamber: str = CHAMBER_HOUSE) -> Member:
    district = "7" if chamber == CHAMBER_HOUSE else None
    return Member("X000001", "Pat Example", "Pat", "Example", chamber, "TX", district, "R", seats)


HSAP = Seat("HSAP", "House Committee on Appropriations")
HSAS = Seat("HSAS", "House Committee on Armed Services")
HSAS25 = Seat(
    "HSAS25", "House Committee on Armed Services, Subcommittee on Tactical Air and Land Forces", "HSAS"
)
HSSY = Seat("HSSY", "House Committee on Science, Space, and Technology")


def _committee_match(member: Member, sector: str | None, sic: str | None = None, **kw: Any) -> dict[str, Any]:
    roster = Roster.from_members([member], clock=at(TODAY), **kw)
    return roster.committee_match(member, sector=sector, sic=sic)


def test_specific_beats_broad_whatever_the_order():
    block = _committee_match(_member(HSAP, HSAS), "defense")
    assert (block["level"], block["committee"]) == (LEVEL_SPECIFIC, "HSAS")
    assert block["committee_name"] == "House Committee on Armed Services"
    assert block["sector"] == SECTORS["defense"]
    assert block["why"].startswith("Rule X clause 1(c)")
    broad = _committee_match(_member(HSAP, HSAS), "consumer")
    assert (broad["level"], broad["committee"]) == (LEVEL_BROAD, "HSAP")
    assert broad["why"].startswith("Rule X clause 1(b)")


def test_chair_or_ranking_beats_a_subcommittee_and_a_subcommittee_beats_its_committee():
    plain = _committee_match(_member(HSAS, HSAS25), "defense")
    assert plain["committee"] == "HSAS25"  # the subcommittee before its own full committee
    ranking = replace(HSAS, title="Ranking Member", side="minority", rank=1)
    led = _committee_match(_member(ranking, HSAS25), "defense")
    assert (led["committee"], led["chair_or_ranking"], led["title"]) == ("HSAS", True, "Ranking Member")
    chair = replace(HSAS25, title="Chairman", side="majority", rank=1)
    sub_led = _committee_match(_member(HSAS, chair), "defense")
    assert (sub_led["committee"], sub_led["chair_or_ranking"]) == ("HSAS25", True)


def test_vice_chairs_and_ex_officio_seats_are_not_chair_or_ranking():
    for title in ("Vice Chair", "Vice Chairman", "Ex Officio", "Vice Ranking Member"):
        block = _committee_match(_member(replace(HSAS, title=title)), "defense")
        assert block["chair_or_ranking"] is False and block["title"] == title
    for title in ("Chair", "Chairman", "Chairwoman", "Cochairman", "Ranking Member"):
        assert _committee_match(_member(replace(HSAS, title=title)), "defense")["chair_or_ranking"] is True


def test_roster_order_decides_between_equal_seats():
    first = _committee_match(_member(HSSY, HSAS), "defense", "3721")
    assert first["committee"] == "HSSY"
    second = _committee_match(_member(HSAS, HSSY), "defense", "3721")
    assert second["committee"] == "HSAS"
    # Science covers only aircraft makers (civil aviation research, SIC 3720-3729): for a guided
    # missile or space vehicle maker only Armed Services does.
    assert _committee_match(_member(HSSY, HSAS), "defense", "3761")["committee"] == "HSAS"


def test_a_chair_of_a_subcommittee_the_map_does_not_list_is_named_but_not_counted():
    hsba = Seat("HSBA", "House Committee on Financial Services")
    unlisted = Seat(
        "HSBA20",
        "House Committee on Financial Services, Subcommittee on Financial Institutions",
        parent="HSBA",
        title="Chairman",
    )
    block = _committee_match(_member(hsba, unlisted), "financials", "6021")
    assert (block["committee"], block["chair_or_ranking"], block["title"]) == ("HSBA", False, None)
    sentence = L.load_committee_map().get("HSBA").sectors["financials"].why
    assert block["why"] == (
        f"{sentence} Pat Example is also Chairman of House Committee on Financial Services, Subcommittee on "
        "Financial Institutions, which this map does not list, so that title is not counted."
    )
    # A chair of the full committee is counted, and nothing else is said.
    led = _committee_match(_member(replace(hsba, title="Chairman"), unlisted), "financials", "6021")
    assert (led["chair_or_ranking"], led["why"]) == (True, sentence)
    # A plain seat on an unlisted subcommittee, or a title in another committee, is not mentioned.
    plain = _committee_match(_member(hsba, replace(unlisted, title=None)), "financials", "6021")
    elsewhere = _committee_match(_member(hsba, replace(HSAS, title="Chairman")), "financials", "6021")
    assert plain["why"] == elsewhere["why"] == sentence
    # On the real assignments of 2026-12-13.
    roster = today()
    barr = roster.committee_match(roster.get("B001282"), sector="financials", sic="6021")
    assert (barr["committee"], barr["chair_or_ranking"]) == ("HSBA", False)
    assert barr["why"].endswith(
        "Andy Barr is also Chairman of House Committee on Financial Services, Subcommittee on Financial "
        "Institutions, which this map does not list, so that title is not counted."
    )


def test_no_match_says_why_in_plain_words():
    member = _member(HSAS)
    assert _committee_match(member, None)["why"].startswith("The issuer's sector is not known")
    assert "not one of the sectors" in _committee_match(member, "crypto")["why"]
    none = _committee_match(member, "healthcare")
    assert none["level"] is None and none["committee"] is None and none["chair_or_ranking"] is False
    healthcare = SECTORS["healthcare"]
    assert none["why"] == f"None of Pat Example's 1 committee seats has jurisdiction over {healthcare}."
    seatless = _committee_match(_member(), "defense")
    assert seatless["why"] == "The roster lists no committee seats for Pat Example."
    unpublished = _committee_match(member, "defense", has_committees=False)
    assert unpublished["level"] is None and "are not published yet" in unpublished["why"]


def test_committee_match_on_real_assignments():
    roster = today()
    buchanan = roster.get("B001260")  # Ways and Means, its Health and Trade subcommittees
    assert roster.committee_match(buchanan, sector="healthcare")["committee"] == "HSWM02"
    assert roster.committee_match(buchanan, sector="energy")["level"] == LEVEL_BROAD
    # Transportation and Infrastructure, with its Aviation and Railroads subcommittees.
    carson = roster.get("C001072")
    assert roster.committee_match(carson, sector="transportation", sic="4512")["committee"] == "HSPW05"
    assert roster.committee_match(carson, sector="transportation", sic="4011")["committee"] == "HSPW14"
    assert roster.committee_match(carson, sector="transportation", sic="4213")["committee"] == "HSPW"
    assert roster.committee_match(carson, sector="defense", sic="3721")["committee"] == "HSPW05"
    assert roster.committee_match(carson, sector="defense", sic="3812")["level"] is None
    rogers = roster.get("R000575")
    block = roster.committee_match(rogers, sector="defense", sic="3812")
    assert block == {
        "level": LEVEL_SPECIFIC,
        "committee": "HSAS",
        "committee_name": "House Committee on Armed Services",
        "sector": SECTORS["defense"],
        "why": L.load_committee_map().get("HSAS").sectors["defense"].why,
        "chair_or_ranking": True,
        "title": "Chair",
    }


# --- the start of the 120th Congress (2027-01-03) ----------------------------------------------
NEWCOMER = "X000001"  # fictional: a test record, not a real legislator
NEWCOMER_SEAT = {"name": "Quinn Example", "party": "minority", "rank": 30, "bioguide": NEWCOMER}
JAN_2 = datetime(2027, 1, 2, 20, 0, tzinfo=timezone.utc)
JAN_4 = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)
FEB_15 = datetime(2027, 2, 15, 15, 0, tzinfo=timezone.utc)


def january(files: dict[str, Any], departing: tuple[str, ...] = ("P000197", "S001203")) -> dict[str, Any]:
    """The data set as it might read once the 120th Congress's terms are published, built by
    editing copies of the fixture: everybody whose term ended on 2027-01-03 has a next term, the
    ``departing`` move to the historical file, and a fictional newcomer takes CA-11."""
    current: list[dict[str, Any]] = []
    historical = list(files[L.FILE_HISTORICAL])
    for record in files[L.FILE_CURRENT]:
        if record["id"]["bioguide"] in departing:
            historical.append(record)
            continue
        last = record["terms"][-1]
        if last["end"] == "2027-01-03":
            record = copy.deepcopy(record)
            years = 2 if last["type"] == "rep" else 6
            record["terms"].append({**last, "start": "2027-01-03", "end": f"{2027 + years}-01-03"})
        current.append(record)
    newcomer_term = {"type": "rep", "start": "2027-01-03", "end": "2029-01-03", "state": "CA", "district": 11}
    current.append(
        {
            "id": {"bioguide": NEWCOMER},
            "name": {"first": "Quinn", "last": "Example"},
            "terms": [{**newcomer_term, "party": "Democrat"}],
        }
    )
    return {**files, L.FILE_CURRENT: current, L.FILE_HISTORICAL: historical}


def without(membership: dict[str, list[dict[str, Any]]], gone: set[str]) -> dict[str, list[dict[str, Any]]]:
    return {code: [row for row in rows if row["bioguide"] not in gone] for code, rows in membership.items()}


def test_on_2027_01_02_the_119th_congress_is_still_in_session():
    roster = build(now=JAN_2)
    facts = roster.describe()
    assert (roster.congress, roster.has_committees) == (119, True)
    assert (facts["calendar_congress"], facts["stale"]) == (119, False)
    assert roster.match(house("Pelosi", "Nancy", "CA11", "2027-01-02")).status == MATCH_SITTING
    assert roster.committee_match(roster.get("R000575"), sector="defense")["level"] == LEVEL_SPECIFIC


def test_on_2027_01_04_before_the_data_set_publishes_the_new_terms():
    roster = build(now=JAN_4)
    facts = roster.describe()
    assert (roster.congress, roster.has_committees) == (119, False)
    assert (facts["calendar_congress"], facts["stale"]) == (120, True)
    assert any("120th began on 2027-01-03" in note for note in facts["notes"])
    block = roster.committee_match(roster.get("R000575"), sector="defense")
    assert block["level"] is None
    assert block["why"] == (
        "Committee assignments for the 120th Congress are not published yet: "
        "the roster still describes the 119th Congress."
    )
    pelosi = roster.match(house("Pelosi", "Nancy", "CA11", "2027-01-04"))
    assert (pelosi.status, pelosi.member.bioguide) == (MATCH_FORMER, "P000197")
    assert (pelosi.provisional, pelosi.rules) == (True, ())
    assert "has not published a term that covers 2027-01-04" in pelosi.how
    assert roster.in_office("P000197", "2027-01-03") is True
    assert roster.in_office("P000197", "2027-01-04") is False
    assert len(roster.members()) == 539  # still listed, each with their last seat


def test_on_2027_01_04_with_the_new_terms_published_and_no_assignments_yet():
    files = january(upstream())
    files[L.FILE_MEMBERSHIP] = {}
    roster = build(files, now=JAN_4)
    facts = roster.describe()
    assert (roster.congress, facts["stale"], roster.has_committees) == (120, False, False)
    rogers = roster.match(house("Rogers", "Mike", "AL03", "2027-01-04"))
    assert (rogers.status, rogers.member.bioguide) == (MATCH_SITTING, "R000575")
    block = roster.committee_match(rogers.member, sector="defense")
    assert block["level"] is None
    assert block["why"] == (
        "Committee assignments for the 120th Congress are not published yet: "
        "the roster's committee file seats nobody in the House."
    )
    newcomer = roster.match(house("Example", "Quinn", "CA11", "2027-01-04"))
    assert (newcomer.status, newcomer.member.bioguide) == (MATCH_SITTING, NEWCOMER)
    assert newcomer.member.role == "Rep. CA-11 (D)"
    pelosi = roster.match(house("Pelosi", "Nancy", "CA11", "2027-01-04"))
    assert (pelosi.status, pelosi.provisional) == (MATCH_FORMER, False)
    smith = roster.match(senate("Tina", "Smith", "2027-01-05"))
    assert (smith.status, smith.member.bioguide, smith.provisional) == (MATCH_FORMER, "S001203", False)
    husted = roster.match(senate("Jon", "Husted", "2027-01-05"))  # listed, but no term after 2026-12-15
    assert (husted.status, husted.provisional) == (MATCH_FORMER, True)


def test_old_assignments_left_over_from_the_previous_congress_are_not_used():
    files = january(upstream())
    jan = datetime(2027, 1, 10, 15, 0, tzinfo=timezone.utc)
    # The committee file has not changed since it was first seen in December.
    seen = build(files, now=jan, committees_seen="2026-12-13T06:01:41Z")
    assert seen.has_committees is False
    assert seen.committee_match(seen.get("R000575"), sector="defense")["why"] == (
        "Committee assignments for the 120th Congress are not published yet: the roster's committee file "
        "has not changed since 2026-12-13, before the 120th Congress convened on 2027-01-03."
    )
    # Without that history, many seated members who left betray the old file.
    house_seats = [rows for code, rows in files[L.FILE_MEMBERSHIP].items() if code.startswith("HS")]
    seated = sorted({row["bioguide"] for rows in house_seats for row in rows})
    departing = tuple(seated[:30])
    crowd = build(january(upstream(), departing), now=jan)
    assert crowd.has_committees is False
    assert "no longer sit there" in crowd.committee_match(crowd.get("R000575"), sector="defense")["why"]


def test_on_2027_02_15_the_new_assignments_are_used():
    files = january(upstream())
    membership = without(files[L.FILE_MEMBERSHIP], {"P000197", "S001203"})
    membership["HSAS"].append(dict(NEWCOMER_SEAT))
    files[L.FILE_MEMBERSHIP] = membership
    roster = build(files, now=FEB_15, committees_seen="2027-02-10T12:00:00Z")
    assert (roster.congress, roster.has_committees) == (120, True)
    newcomer = roster.get(NEWCOMER)
    assert newcomer.committee_codes() == ["HSAS"]
    block = roster.committee_match(newcomer, sector="defense")
    assert (block["level"], block["committee"], block["chair_or_ranking"]) == (LEVEL_SPECIFIC, "HSAS", False)


def test_describe_reports_counts_source_and_age():
    facts = today().describe()
    assert {
        key: facts[key] for key in ("congress", "members", "house", "senate", "departed", "has_committees")
    } == {
        "congress": 119,
        "members": 539,
        "house": 439,
        "senate": 100,
        "departed": 175,
        "has_committees": True,
    }
    assert facts["as_of"] == AS_OF and facts["source"] == L.BASE_URL
    assert facts["age_hours"] == pytest.approx(10.97, abs=0.01)
    assert facts["committees"] == 49 + 181
    assert 0 < facts["with_committees"] < 539
    assert (facts["notes"], facts["skipped"]) == ([], [])


QUINN = {"first": "Quinn", "last": "Example"}  # fictional: test records, not real legislators
QUINN_TERM: dict[str, Any] = {
    "type": "rep",
    "start": "2025-01-03",
    "end": "2027-01-03",
    "state": "CA",
    "district": 11,
}


@pytest.mark.parametrize(
    ("record", "why"),
    [
        ("X000010", "legislators-current.json: a legislator is not an object"),
        (
            {"id": "X000010", "name": QUINN, "terms": [QUINN_TERM]},
            "legislators-current.json: a legislator has no id.bioguide",
        ),
        (
            {"id": {"bioguide": "X000010"}, "name": "Quinn Example", "terms": [QUINN_TERM]},
            "X000010: no name.first or name.last",
        ),
        (
            {"id": {"bioguide": "X000010"}, "name": QUINN, "terms": QUINN_TERM},
            "X000010: terms is not a list of objects",
        ),
        (
            {"id": {"bioguide": "X000010"}, "name": QUINN, "terms": ["rep"]},
            "X000010: terms is not a list of objects",
        ),
        ({"id": {"bioguide": "X000010"}, "name": QUINN, "terms": []}, "X000010: no terms"),
        (
            {"id": {"bioguide": "X000010"}, "name": QUINN, "terms": [{**QUINN_TERM, "district": "11"}]},
            "X000010: a House term has no district number",
        ),
        (
            {"id": {"bioguide": "X000010"}, "name": QUINN, "terms": [{**QUINN_TERM, "end": None}]},
            "X000010: None is not a date",
        ),
        (
            {"id": {"bioguide": "X000010"}, "name": QUINN, "terms": [QUINN_TERM], "other_names": "Q"},
            "X000010: other_names is not a list of objects",
        ),
        (
            {
                "id": {"bioguide": "X000010"},
                "name": QUINN,
                "terms": [QUINN_TERM],
                "leadership_roles": [{"title": "Whip"}],
            },
            "X000010: None is not a date",
        ),
    ],
)
def test_a_legislator_record_that_cannot_be_read_is_left_out_and_named(record: Any, why: str):
    files = upstream()
    files[L.FILE_CURRENT].append(L.slim_legislator(record))  # slimming keeps what it cannot read
    roster = build(files)
    (found,) = roster.skipped[L.FILE_CURRENT]
    assert found.endswith(why) and found.startswith(L.FILE_CURRENT)
    assert len(roster.members()) == 539 and roster.get("P000197") is not None
    facts = roster.describe()
    assert facts["skipped"] == [found]
    assert facts["notes"] == [
        f"The data set has 1 legislator record that cannot be read and is left out of the roster ({found})."
    ]
    sitting = roster.match(house("Pelosi", "Nancy", "CA11", "2026-12-01"))
    assert (sitting.status, sitting.member.bioguide) == (MATCH_SITTING, "P000197")
    assert "cannot be read" not in sitting.how
    unknown = roster.match(house("Example", "Quinn", "CA11", "2026-12-01"))
    assert unknown.status == MATCH_UNKNOWN
    assert unknown.how.endswith(
        f"The data set has 1 legislator record that cannot be read and is left out of the roster ({found}): "
        "the filer may be among them."
    )


def test_records_built_roster_for_tests_and_callers_with_their_own_data():
    lindqvist = Member("L000001", "Erik Lindqvist", "Erik", "Lindqvist", CHAMBER_HOUSE, "MN", "4", "D")
    term = Term(CHAMBER_HOUSE, "MN", date(2025, 1, 3), date(2026, 11, 15), 4, "Democrat")
    roster = Roster.from_members([lindqvist], terms={"L000001": [term]}, clock=at(TODAY))
    assert roster.in_office("L000001", "2026-11-15") and not roster.in_office("L000001", "2026-11-16")
    match = roster.match(house("Lindqvist", "Erik", "MN04", "2026-12-01"))
    assert (match.status, match.member.role) == (MATCH_FORMER, "Rep. MN-4 (D)")
    assert Roster.from_members([], congress=119, clock=at(TODAY)).congress == 119
    assert Roster(clock=at(TODAY)).congress == 119  # no records: the Congress in session
    empty = Roster(clock=at(TODAY))
    assert empty.match(house("Pelosi", "Nancy", "CA11", "2026-06-01")).status == MATCH_UNKNOWN


@pytest.mark.parametrize("district", ["²", "1²", "٤", "9" * 5000])
def test_a_district_that_is_not_ascii_digits_is_never_a_crash_nor_a_seat(district):
    """R3H-02: str.isdigit() passes '²', which int() refuses, and int() refuses 5000 digits."""
    odd = Member("O000001", "Pat Oddity", "Pat", "Oddity", CHAMBER_HOUSE, "MN", district, "D")
    roster = Roster.from_members([odd], clock=at(TODAY))
    assert roster.in_office("O000001", "2026-12-01")
    assert L._parse_seat(f"MN{district}") is None
    assert L._parse_seat("MN04") == ("MN", 4) and L._parse_seat("ak-0") == ("AK", 0)


# --- load_roster: downloads, the stored snapshot and its refreshes -----------------------------
RAW = "https://raw.githubusercontent.com/unitedstates/congress-legislators/main/"
LAST_MODIFIED = "Sun, 13 Dec 2026 06:01:41 GMT"
LATER = TODAY + timedelta(hours=25)


class FakeHost:
    """The data set's site as respx serves it: the four files with an ETag computed from their
    bytes and a 304 for a matching If-None-Match, as GitHub Pages answers. ``failing`` maps a file
    to the status it gets instead, ``moved`` maps a file to the Location of a 301, and a request
    for a file in ``cancelled`` is cut short by the task being cancelled (a shutdown)."""

    def __init__(self) -> None:
        self.bodies = {name: (LEGISLATORS / name).read_bytes() for name in L.SOURCE_FILES}
        self.failing: dict[str, int] = {}
        self.moved: dict[str, str] = {}
        self.cancelled: set[str] = set()
        self.routes = {
            name: respx.get(L.BASE_URL + name).mock(side_effect=self._answerer(name))
            for name in L.SOURCE_FILES
        }

    def put(self, name: str, data: Any) -> None:
        self.bodies[name] = json.dumps(data).encode()

    def etag(self, name: str) -> str:
        return '"' + hashlib.sha256(self.bodies[name]).hexdigest()[:20] + '"'

    def asked(self, name: str) -> list[httpx.Request]:
        return [call.request for call in self.routes[name].calls]

    def _answerer(self, name: str) -> Callable[[httpx.Request], httpx.Response]:
        def answer(request: httpx.Request) -> httpx.Response:
            if name in self.cancelled:
                raise asyncio.CancelledError
            if name in self.failing:
                return httpx.Response(self.failing[name], text="failing on purpose")
            if name in self.moved:
                return httpx.Response(301, headers={"Location": self.moved[name]})
            if request.headers.get("If-None-Match") == self.etag(name):
                return httpx.Response(304, headers={"ETag": self.etag(name)})
            headers = {"ETag": self.etag(name), "Last-Modified": LAST_MODIFIED}
            return httpx.Response(200, content=self.bodies[name], headers=headers)

        return answer


def load(settings: Settings, store: Store, now: datetime, **options: Any) -> Roster:
    async def go() -> Roster:
        async with Http(settings, store, sleep=no_sleep) as http:
            return await L.load_roster(http, store, now=at(now), **options)

    return run(go())


def warnings_in(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


@respx.mock
def test_first_load_downloads_the_four_files_and_stores_one_snapshot(settings: Settings, store: Store):
    host = FakeHost()
    for name in L.SOURCE_FILES:  # validators left by a snapshot that is gone must not be sent
        store.cache_store(L.BASE_URL + name, '"lost"', None, changed=True)
    roster = load(settings, store, TODAY)
    for name in L.SOURCE_FILES:
        (request,) = host.asked(name)
        assert "If-None-Match" not in request.headers
        assert request.headers["User-Agent"] == settings.user_agent
        assert store.cache_validators(L.BASE_URL + name)["etag"] == host.etag(name)
    assert roster.as_of == "2026-12-13T17:00:00Z"
    expected = [member.to_detail() for member in today().members()]
    assert [member.to_detail() for member in roster.members()] == expected
    snapshot, meta = store.kv_get(L.KV_SNAPSHOT), store.kv_get(L.KV_META)
    assert {name: snapshot["files"][name]["sha256"] for name in L.SOURCE_FILES} == {
        name: hashlib.sha256(host.bodies[name]).hexdigest() for name in L.SOURCE_FILES
    }
    assert snapshot["fetched_at"] == snapshot["membership_seen"] == roster.as_of
    assert meta["fetched_at"] == meta["checked_at"] == roster.as_of
    assert (meta["snapshot"], meta["congress"], meta["has_committees"], meta["source"]) == (
        snapshot["id"],
        119,
        True,
        L.BASE_URL,
    )
    assert meta["counts"] == {
        "members": 539,
        "house": 439,
        "senate": 100,
        "departed": 175,
        "with_committees": today().describe()["with_committees"],
    }
    assert len(store.all_members()) == 539
    row = store.get_member("R000575")
    assert (row["name"], row["chamber"], row["state"], row["district"], row["party"]) == (
        "Mike Rogers",
        CHAMBER_HOUSE,
        "AL",
        "3",
        "R",
    )
    assert row["committees"] == today().get("R000575").committee_codes()
    assert row["details"]["role"] == "Rep. AL-3 (R)"


@respx.mock
def test_a_fresh_snapshot_is_used_without_asking(settings: Settings, store: Store):
    host = FakeHost()
    first = load(settings, store, TODAY)
    again = load(settings, store, TODAY + timedelta(hours=23))
    assert [len(host.asked(name)) for name in L.SOURCE_FILES] == [1, 1, 1, 1]
    assert (again.as_of, len(again.members())) == (first.as_of, 539)
    assert again.describe()["age_hours"] == pytest.approx(23.0)


@respx.mock
def test_an_old_snapshot_is_checked_with_conditional_requests(settings: Settings, store: Store):
    host = FakeHost()
    load(settings, store, TODAY)
    snapshot = store.kv_get(L.KV_SNAPSHOT)
    roster = load(settings, store, LATER)
    for name in L.SOURCE_FILES:
        assert host.asked(name)[-1].headers["If-None-Match"] == host.etag(name)
    meta = store.kv_get(L.KV_META)
    assert store.kv_get(L.KV_SNAPSHOT) == snapshot  # all four answered 304: nothing rewritten
    assert (meta["fetched_at"], meta["checked_at"], roster.as_of) == (
        "2026-12-13T17:00:00Z",
        "2026-12-14T18:00:00Z",
        "2026-12-14T18:00:00Z",
    )
    assert len(store.all_members()) == 539


@respx.mock
def test_a_changed_file_is_downloaded_again_and_replaces_the_snapshot(settings: Settings, store: Store):
    host = FakeHost()
    load(settings, store, TODAY)
    before = store.kv_get(L.KV_SNAPSHOT)
    membership = json.loads(host.bodies[L.FILE_MEMBERSHIP])
    membership["HSAS"] = [row for row in membership["HSAS"] if row["bioguide"] != "R000575"]
    host.put(L.FILE_MEMBERSHIP, membership)
    roster = load(settings, store, LATER)
    after, meta = store.kv_get(L.KV_SNAPSHOT), store.kv_get(L.KV_META)
    assert after["id"] != before["id"] and meta["snapshot"] == after["id"]
    assert after["current"] == before["current"]
    assert after["files"][L.FILE_CURRENT] == before["files"][L.FILE_CURRENT]
    assert after["fetched_at"] == after["membership_seen"] == meta["checked_at"] == "2026-12-14T18:00:00Z"
    assert "HSAS" not in roster.get("R000575").committee_codes()
    assert "HSAS" not in store.get_member("R000575")["committees"]


@respx.mock
def test_a_failed_refresh_keeps_the_stored_snapshot_and_warns_once(
    settings: Settings, store: Store, caplog: pytest.LogCaptureFixture
):
    host = FakeHost()
    load(settings, store, TODAY)
    kept = store.kv_get(L.KV_SNAPSHOT), store.kv_get(L.KV_META)
    host.failing[L.FILE_MEMBERSHIP] = 404
    with caplog.at_level(logging.WARNING):
        roster = load(settings, store, LATER)
    (warning,) = warnings_in(caplog)
    assert warning.startswith(f"roster refresh from {L.BASE_URL} failed (HTTP 404")
    assert warning.endswith("using the snapshot of 2026-12-13T17:00:00Z")
    assert (roster.as_of, len(roster.members()), roster.has_committees) == ("2026-12-13T17:00:00Z", 539, True)
    assert (store.kv_get(L.KV_SNAPSHOT), store.kv_get(L.KV_META)) == kept


@respx.mock
def test_a_partial_failure_never_leaves_a_mixed_snapshot(
    settings: Settings, store: Store, caplog: pytest.LogCaptureFixture
):
    host = FakeHost()
    load(settings, store, TODAY)
    kept = store.kv_get(L.KV_SNAPSHOT)
    first_etag = host.etag(L.FILE_CURRENT)
    records = json.loads(host.bodies[L.FILE_CURRENT])
    host.put(L.FILE_CURRENT, [record for record in records if record["id"]["bioguide"] != "P000197"])
    host.failing[L.FILE_MEMBERSHIP] = 500  # Http retries a 500 three times, then gives up
    with caplog.at_level(logging.WARNING):
        roster = load(settings, store, LATER)
    assert len(warnings_in(caplog)) == 1 and len(host.asked(L.FILE_MEMBERSHIP)) == 1 + 4
    assert host.asked(L.FILE_CURRENT)[-1].headers["If-None-Match"] == first_etag
    assert store.kv_get(L.KV_SNAPSHOT) == kept
    assert roster.match(house("Pelosi", "Nancy", "CA11", "2026-12-01")).status == MATCH_SITTING
    # The changed file came back in full but was not kept: Http recorded its new validators, which
    # are not the stored snapshot's, so the next refresh downloads it again instead of trusting a
    # 304 for content never stored. The unchanged files are still asked for with theirs.
    assert store.cache_validators(L.BASE_URL + L.FILE_CURRENT)["etag"] == host.etag(L.FILE_CURRENT)
    assert store.kv_get(L.KV_SNAPSHOT)["files"][L.FILE_CURRENT]["etag"] == first_etag
    del host.failing[L.FILE_MEMBERSHIP]
    recovered = load(settings, store, LATER + timedelta(hours=1))
    assert "If-None-Match" not in host.asked(L.FILE_CURRENT)[-1].headers
    assert host.asked(L.FILE_HISTORICAL)[-1].headers["If-None-Match"] == host.etag(L.FILE_HISTORICAL)
    snapshot = store.kv_get(L.KV_SNAPSHOT)
    assert len(snapshot["current"]) == 538
    assert "P000197" in {record["id"]["bioguide"] for record in snapshot["departed"]}  # nobody vanishes
    assert len(recovered.members()) == 538


@respx.mock
@pytest.mark.parametrize("cut_short", ["cancelled", "killed"])
def test_a_refresh_cut_short_by_a_shutdown_or_a_kill_never_leaves_a_mixed_snapshot(
    settings: Settings, store: Store, cut_short: str
):
    host = FakeHost()
    load(settings, store, TODAY)
    kept = store.kv_get(L.KV_SNAPSHOT)
    records = json.loads(host.bodies[L.FILE_CURRENT])
    host.put(L.FILE_CURRENT, [record for record in records if record["id"]["bioguide"] != "P000197"])
    if cut_short == "cancelled":
        # The bot's task is cancelled at shutdown while the next file is in flight: the changed
        # file has come back in full and Http has recorded its validators; nothing else runs.
        host.cancelled.add(L.FILE_HISTORICAL)
        with pytest.raises(asyncio.CancelledError):
            load(settings, store, LATER)
        host.cancelled.clear()
    else:
        # The process is killed right after the changed file came back: Http has recorded its
        # validators, as it does for every full answer, and no code of this module ran after it.
        store.cache_store(L.BASE_URL + L.FILE_CURRENT, host.etag(L.FILE_CURRENT), LAST_MODIFIED, changed=True)
    assert store.kv_get(L.KV_SNAPSHOT) == kept
    roster = load(settings, store, LATER + timedelta(hours=1))
    assert "If-None-Match" not in host.asked(L.FILE_CURRENT)[-1].headers
    snapshot = store.kv_get(L.KV_SNAPSHOT)
    assert (
        snapshot["files"][L.FILE_CURRENT]["sha256"] == hashlib.sha256(host.bodies[L.FILE_CURRENT]).hexdigest()
    )
    assert "P000197" not in {record["id"]["bioguide"] for record in snapshot["current"]}
    assert roster.get("P000197") is None and len(roster.members()) == 538


@respx.mock
def test_a_file_sent_again_with_new_validators_but_the_same_records_is_trusted_next_time(
    settings: Settings, store: Store
):
    host = FakeHost()
    load(settings, store, TODAY)
    kept = store.kv_get(L.KV_SNAPSHOT)
    host.put(L.FILE_CURRENT, json.loads(host.bodies[L.FILE_CURRENT]))  # new bytes, same records
    load(settings, store, LATER)
    snapshot = store.kv_get(L.KV_SNAPSHOT)
    assert (snapshot["id"], snapshot["fetched_at"]) == (kept["id"], kept["fetched_at"])
    assert snapshot["files"][L.FILE_CURRENT]["etag"] == host.etag(L.FILE_CURRENT)
    load(settings, store, LATER + timedelta(hours=25))
    (last,) = host.routes[L.FILE_CURRENT].calls[-1:]
    assert last.request.headers["If-None-Match"] == host.etag(L.FILE_CURRENT)
    assert last.response.status_code == 304


def broken(records: list[dict[str, Any]], bioguide: str, **term: Any) -> None:
    """Change the last term of one record of a legislator file, in place."""
    record = next(record for record in records if record["id"]["bioguide"] == bioguide)
    record["terms"][-1].update(term)
    record["terms"][-1] = {key: value for key, value in record["terms"][-1].items() if value is not None}


@respx.mock
def test_a_few_unreadable_records_are_left_out_and_reported_and_the_rest_is_used(
    settings: Settings, store: Store, caplog: pytest.LogCaptureFixture
):
    host = FakeHost()
    load(settings, store, TODAY)
    records = json.loads(host.bodies[L.FILE_CURRENT])
    broken(records, "A000055", district="4")  # a district number printed as text
    broken(records, "B001230", end=None)  # a term without its end
    records.append({"id": {"bioguide": "X000010"}, "name": QUINN, "terms": []})  # a record without terms
    host.put(L.FILE_CURRENT, records)
    with caplog.at_level(logging.WARNING):
        roster = load(settings, store, LATER)
    expected = [
        "legislators-current.json A000055: a House term has no district number",
        "legislators-current.json B001230: None is not a date",
        "legislators-current.json X000010: no terms",
    ]
    assert roster.as_of == "2026-12-14T18:00:00Z"  # the refresh was taken, not refused
    assert roster.skipped == {L.FILE_CURRENT: tuple(expected)}
    assert (len(roster.members()), roster.get("A000055"), roster.get("B001230")) == (537, None, None)
    (warning,) = warnings_in(caplog)
    assert warning == (
        f"3 legislator records of {L.BASE_URL} cannot be read and are left out of the roster: "
        + "; ".join(expected)
    )
    meta = store.kv_get(L.KV_META)
    assert (meta["skipped"], meta["counts"]["members"], len(store.all_members())) == (expected, 537, 537)
    assert roster.describe()["skipped"] == expected
    rebuilt = load(settings, store, LATER + timedelta(hours=1))  # from the stored snapshot, not asked
    assert [len(host.asked(name)) for name in L.SOURCE_FILES] == [2, 2, 2, 2]
    assert rebuilt.skipped == roster.skipped
    match = rebuilt.match(house("Aderholt", "Robert", "AL04", "2026-12-14"))
    assert match.status == MATCH_UNKNOWN and "A000055: a House term has no district number" in match.how


@respx.mock
def test_files_with_too_many_unreadable_records_are_refused_whole(
    settings: Settings, store: Store, caplog: pytest.LogCaptureFixture
):
    host = FakeHost()
    load(settings, store, TODAY)
    kept = store.kv_get(L.KV_SNAPSHOT)
    records = json.loads(host.bodies[L.FILE_CURRENT])
    house_members = [record["id"]["bioguide"] for record in records if record["terms"][-1]["type"] == "rep"]
    for bioguide in house_members[:11]:  # 11 of 539 is more than 2 percent
        broken(records, bioguide, district="1")
    host.put(L.FILE_CURRENT, records)
    with caplog.at_level(logging.WARNING):
        roster = load(settings, store, LATER)
    (warning,) = warnings_in(caplog)
    assert (
        "11 of the 539 legislator records of legislators-current.json cannot be read; more than 2% is refused "
        f"(the first: legislators-current.json {house_members[0]}: a House term has no district number)"
    ) in warning
    assert store.kv_get(L.KV_SNAPSHOT) == kept and roster.as_of == "2026-12-13T17:00:00Z"
    assert roster.skipped == {} and len(roster.members()) == 539
    for bioguide in house_members[10:11]:
        broken(records, bioguide, district=1)
    host.put(L.FILE_CURRENT, records)  # ten unreadable records are within the share
    assert len(load(settings, store, LATER + timedelta(hours=1)).skipped[L.FILE_CURRENT]) == 10


@respx.mock
def test_with_nothing_stored_a_failure_raises(settings: Settings, store: Store):
    host = FakeHost()
    host.failing[L.FILE_HISTORICAL] = 404
    with pytest.raises(LegislatorsError) as caught:
        load(settings, store, TODAY)
    message = str(caught.value)
    assert message.startswith(
        f"The roster of Congress could not be loaded from {L.BASE_URL} and no earlier copy"
    )
    assert "HTTP 404" in message
    assert (store.kv_get(L.KV_SNAPSHOT), store.kv_get(L.KV_META), store.all_members()) == (None, None, [])
    # The current file came back in full and Http recorded its validators; with nothing stored
    # they are not sent, so the next attempt downloads every file again.
    assert store.cache_validators(L.BASE_URL + L.FILE_CURRENT)["etag"] == host.etag(L.FILE_CURRENT)
    del host.failing[L.FILE_HISTORICAL]
    assert len(load(settings, store, TODAY).members()) == 539
    assert ["If-None-Match" in host.asked(name)[-1].headers for name in L.SOURCE_FILES] == [False] * 4


@respx.mock
def test_a_304_with_nothing_stored_is_refused(settings: Settings, store: Store):
    respx.get(L.BASE_URL + L.FILE_CURRENT).mock(return_value=httpx.Response(304))
    with pytest.raises(LegislatorsError, match="answered 304 Not Modified although no copy is stored with"):
        load(settings, store, TODAY)


@respx.mock
def test_a_redirect_to_the_raw_files_host_is_followed(settings: Settings, store: Store):
    host = FakeHost()
    host.moved[L.FILE_CURRENT] = RAW + L.FILE_CURRENT
    raw = respx.get(RAW + L.FILE_CURRENT).mock(
        return_value=httpx.Response(200, content=host.bodies[L.FILE_CURRENT])
    )
    roster = load(settings, store, TODAY)
    assert (raw.call_count, len(roster.members())) == (1, 539)


@respx.mock
@pytest.mark.parametrize(
    ("location", "refused"),
    [
        ("https://example.com/legislators-current.json", "example.com"),
        ("//mirror.example.net/legislators-current.json", "mirror.example.net"),
        (
            "http://raw.githubusercontent.com/unitedstates/congress-legislators/main/x.json",
            "raw.githubusercontent.com",
        ),
    ],
)
def test_a_redirect_anywhere_else_is_refused(settings: Settings, store: Store, location: str, refused: str):
    host = FakeHost()
    host.moved[L.FILE_CURRENT] = location
    with pytest.raises(LegislatorsError, match=f"redirects to {re.escape(refused)}, which is not followed"):
        load(settings, store, TODAY)


@respx.mock
def test_a_redirect_loop_is_cut_short(settings: Settings, store: Store):
    host = FakeHost()
    host.moved[L.FILE_CURRENT] = RAW + L.FILE_CURRENT
    loop = httpx.Response(302, headers={"Location": RAW + L.FILE_CURRENT})
    respx.get(RAW + L.FILE_CURRENT).mock(return_value=loop)
    with pytest.raises(LegislatorsError, match=f"redirects more than {L.MAX_REDIRECTS} times"):
        load(settings, store, TODAY)


@respx.mock
@pytest.mark.parametrize(
    ("name", "body", "message"),
    [
        (L.FILE_CURRENT, b"<html>moved</html>", "legislators-current.json did not send JSON"),
        (L.FILE_CURRENT, b"[" * 100_000, "legislators-current.json did not send JSON"),  # RecursionError
        (L.FILE_CURRENT, b'{"legislators": []}', "legislators-current.json: not a list"),
        (L.FILE_CURRENT, b"[]", "lists 0 legislators; fewer than 400 is refused"),
        (L.FILE_MEMBERSHIP, b"[]", "committee-membership-current.json: not an object"),
        (L.FILE_COMMITTEES, b"[1, 2]", "could not be read: AttributeError"),
    ],
)
def test_files_that_cannot_be_used_are_refused_and_nothing_is_kept(
    settings: Settings, store: Store, name: str, body: bytes, message: str
):
    host = FakeHost()
    host.bodies[name] = body
    with pytest.raises(LegislatorsError, match=re.escape(message)):
        load(settings, store, TODAY)
    assert store.kv_get(L.KV_SNAPSHOT) is None
    # Once the file is fixed every file is downloaded again: the validators Http recorded for the
    # files that came back are not sent while no snapshot holds their content.
    host.bodies[name] = (LEGISLATORS / name).read_bytes()
    assert len(load(settings, store, TODAY).members()) == 539
    assert ["If-None-Match" in host.asked(each)[-1].headers for each in L.SOURCE_FILES] == [False] * 4


@respx.mock
def test_the_new_congress_arrives_through_load_roster(settings: Settings, store: Store):
    host = FakeHost()
    load(settings, store, TODAY)
    files = january(upstream())
    host.put(L.FILE_CURRENT, files[L.FILE_CURRENT])
    host.put(L.FILE_HISTORICAL, files[L.FILE_HISTORICAL])
    jan = load(settings, store, JAN_4)
    assert (jan.congress, jan.has_committees) == (120, False)
    assert store.kv_get(L.KV_SNAPSHOT)["membership_seen"] == "2026-12-13T17:00:00Z"
    why = jan.committee_match(jan.get("R000575"), sector="defense")["why"]
    assert "has not changed since 2026-12-13" in why
    assert store.kv_get(L.KV_META)["has_committees"] is False
    membership = without(files[L.FILE_MEMBERSHIP], {"P000197", "S001203"})
    membership["HSAS"].append(dict(NEWCOMER_SEAT))
    host.put(L.FILE_MEMBERSHIP, membership)
    feb = load(settings, store, FEB_15)
    assert (feb.congress, feb.has_committees) == (120, True)
    assert feb.committee_match(feb.get(NEWCOMER), sector="defense")["committee"] == "HSAS"
    assert store.kv_get(L.KV_META)["has_committees"] is True
    assert store.get_member(NEWCOMER)["committees"] == ["HSAS"]


# --- live: the real files, shapes only ------------------------------------------------------------
# Live runs identify themselves as development traffic and keep to one request per second.
LIVE_USER_AGENT = "insiderdesk-dev/0.1 (public filings research tool)"


def assert_shapes(current: Any, historical: Any, committees: Any, membership: Any) -> None:
    """The fields this module reads are where it reads them; no value is compared."""
    assert isinstance(current, list) and isinstance(historical, list) and isinstance(committees, list)
    for record in (current[0], current[-1], historical[-1]):
        assert isinstance(record["id"]["bioguide"], str)
        assert isinstance(record["name"]["first"], str) and isinstance(record["name"]["last"], str)
        term = record["terms"][-1]
        assert term["type"] in ("rep", "sen") and isinstance(term["state"], str)
        assert date.fromisoformat(term["start"]) < date.fromisoformat(term["end"])
    assert {"type", "name", "thomas_id"} <= set(committees[0])
    assert all({"name", "thomas_id"} <= set(sub) for sub in committees[0].get("subcommittees", []))
    assert isinstance(membership, dict)
    code, rows = next(iter(membership.items()))
    assert isinstance(code, str) and {"bioguide", "party", "rank"} <= set(rows[0])


def test_the_fixture_files_have_the_shapes_the_live_test_checks():
    files = upstream()
    assert_shapes(*(files[name] for name in L.SOURCE_FILES))


@pytest.mark.live
def test_live_the_four_files_have_the_shapes_this_module_reads(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "live.db", price_provider="none", user_agent=LIVE_USER_AGENT)
    store = Store(settings.db_path)

    async def go() -> list[Any]:
        bodies = []
        async with Http(settings, store, retries=0) as http:
            for index, name in enumerate(L.SOURCE_FILES):
                if index:
                    await asyncio.sleep(1.0)
                response = await http.get(L.BASE_URL + name)
                bodies.append(json.loads(response.content))
        return bodies

    try:
        files = run(go())
    finally:
        store.close()
    assert_shapes(*files)
    assert len(files[0]) >= L.MIN_PLAUSIBLE_LEGISLATORS
