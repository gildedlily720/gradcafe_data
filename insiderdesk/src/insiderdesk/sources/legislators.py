"""Who sits in Congress, on which committees, and which industries those committees oversee.

CONGRESS RADAR needs three answers about the filer of a periodic transaction report:

1. *Is this a sitting member, and which one?*  ->  :meth:`Roster.match`
2. *What do we call them in a brief?*          ->  :attr:`Member.role`, :meth:`Member.to_detail`
3. *Does one of their committees oversee the industry of the company they traded?*
                                               ->  :meth:`Roster.committee_match`

The public names and signatures in this module are a contract between the roster code and the
bot: both sides are written against them.

Where the facts come from
-------------------------
The roster is the public ``unitedstates/congress-legislators`` data set, read as four JSON files
from its GitHub Pages site (:data:`BASE_URL`): who is in office, who left, the committees and who
sits on them. Their layout was verified on 2026-12-13 and is written down, with the checks that
were run, in ``docs/sources/legislators.md``. Committee jurisdictions come from
``data/committee_sectors.yaml`` (:func:`load_committee_map`), which cites the rule clause or the
committee page each line rests on.

What is copied and what is a judgement
--------------------------------------
* Names, seats, parties, term dates, committee seats and titles are copied from the data set.
* Whether somebody was in office on a day is computed from their published terms, counting the
  first and the last day of a term (:meth:`Roster.in_office`).
* Matching a report to a legislator compares the seat and the names printed by the source with
  those records (:meth:`Roster.match`). Every rule beyond plain equality is named in
  :attr:`MemberMatch.rules` and explained in :attr:`MemberMatch.how`; when the records cannot
  decide, the answer is ``unknown`` or ``ambiguous``, never the likeliest candidate.
* Which committee oversees which industry is a judgement, made once, in the YAML file, with the
  official text it rests on. This module only looks the answer up.
* A legislator record that cannot be read (a part missing or out of shape) is left out of the
  roster and reported (:attr:`Roster.skipped`, :meth:`Roster.describe`, and the ``how`` of an
  ``unknown`` match); a file is refused as a whole only when too few of its records can be read.
* Four thresholds are judgements of this module and are named constants:
  :data:`STALE_SEAT_SHARE`, :data:`MIN_PLAUSIBLE_LEGISLATORS`, :data:`MAX_UNREADABLE_SHARE` and
  the previous-Congress cut-off used by :func:`departed_cutoff`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import yaml

from ..config import DATA_DIR
from ..http import Http, HTTPError
from ..models import SRC_HOUSE, SRC_SENATE
from ..sectors import SECTORS
from ..store import Store
from ..timeutil import iso, parse_date, parse_iso, to_eastern, utcnow
from .ptr import PtrReport, ReportRef

log = logging.getLogger("insiderdesk.legislators")

CHAMBER_HOUSE, CHAMBER_SENATE = "house", "senate"

# Outcomes of matching a report's filer against the roster.
MATCH_SITTING = "sitting"  # exactly one legislator fits and was in office on the filing date
MATCH_FORMER = "former"  # a known legislator, but not in office on the filing date
MATCH_UNKNOWN = "unknown"  # nobody in the roster fits
MATCH_AMBIGUOUS = "ambiguous"  # more than one legislator fits and the report cannot tell them apart
MATCH_STATUSES = (MATCH_SITTING, MATCH_FORMER, MATCH_UNKNOWN, MATCH_AMBIGUOUS)

# Levels of a committee match (the scorer reads ``level``).
LEVEL_SPECIFIC = "specific"  # the committee has direct jurisdiction over the issuer's sector
LEVEL_BROAD = "broad"  # the committee's jurisdiction is economy-wide (tax, spending, rules)

# Rules a match can rest on beyond plain equality (values of :attr:`MemberMatch.rules`).
RULE_ALTERNATE_SURNAME = "alternate_surname"  # the surname of the official full name or a former name
RULE_DOUBLE_SURNAME = "double_surname"  # a double surname split across the Last and First fields
RULE_PARTIAL_SURNAME = "partial_surname"  # one part of a double surname, confirmed by the rest
RULE_GIVEN_PREFIX = "given_prefix"  # "Mitch" for "Mitchell": one given name starts the other
RULE_GIVEN_NICKNAME = "given_nickname"  # "Jim" for "James": a pair of the diminutive table
RULE_GIVEN_SIMILAR = "given_similar"  # "Angela" for "Angie": same first three letters, or "Ro" for "Rohit"
RULE_ALIAS = "alias"  # a given name from the alias table (_GIVEN_ALIASES), each entry with its record
RULE_SURNAME_IN_FIRST = "surname_in_first"  # the seat holder's surname ends the First field ("Ashley Hinson")
RULE_NAME_WORDS = "name_words"  # every printed word is one of the seat holder's published names
RULE_SEAT_MISMATCH = "seat_mismatch"  # the printed seat belongs to somebody else; matched by name
RULE_NO_SEAT = "no_seat"  # a House report without a usable state and district; matched by name
RULE_OTHER_CHAMBER = "other_chamber"  # in office that day, but in the other chamber

# --- the data source -------------------------------------------------------------------------
BASE_URL = "https://unitedstates.github.io/congress-legislators/"
FILE_CURRENT = "legislators-current.json"
FILE_HISTORICAL = "legislators-historical.json"
FILE_COMMITTEES = "committees-current.json"
FILE_MEMBERSHIP = "committee-membership-current.json"
SOURCE_FILES = (FILE_CURRENT, FILE_HISTORICAL, FILE_COMMITTEES, FILE_MEMBERSHIP)
# A redirect is followed only to these hosts: the Pages site and the repository's raw files.
ALLOWED_HOSTS = ("unitedstates.github.io", "raw.githubusercontent.com")
MAX_REDIRECTS = 2

KV_SNAPSHOT = "legislators:snapshot"  # everything needed to rebuild the roster, in one value
KV_META = "legislators:meta"  # small summary: times, validators, counts
SNAPSHOT_VERSION = 1

COMMITTEE_MAP_PATH = DATA_DIR / "committee_sectors.yaml"

# A current file with fewer legislators than this is refused as truncated. Congress has 541
# seats (435 Representatives, 6 non-voting House members, 100 Senators) and the file of
# 2026-12-13 listed 539; the threshold is a judgement, far below any count vacancies explain.
MIN_PLAUSIBLE_LEGISLATORS = 400
# A legislator file in which more than this share of the records cannot be read is refused as a
# whole (the stored snapshot stays in use): a few such records are slips in a data set kept by
# hand, and are left out with a note, while many mean the layout has changed. The files of
# 2026-12-13 had none. The share is a judgement: 2 percent is ten records of the current file.
MAX_UNREADABLE_SHARE = 0.02
# The committee file is taken to describe the previous Congress when more than this share of
# the people it seats in a chamber do not hold a seat in that chamber. On 2026-12-13 the share
# was 1 of 432 in the House and 0 of 99 in the Senate. The threshold is a judgement: well above
# the share seen in the middle of a Congress, well below the change an election brings.
STALE_SEAT_SHARE = 0.05

_PARTY_LETTERS = {"Democrat": "D", "Republican": "R", "Independent": "I"}
# Non-voting House members: Delegates (House Rule III) and the Resident Commissioner of Puerto Rico.
_DELEGATE_STATES = frozenset({"AS", "DC", "GU", "MP", "VI"})
_RESIDENT_COMMISSIONER_STATES = frozenset({"PR"})
_TERM_CHAMBER = {"rep": CHAMBER_HOUSE, "sen": CHAMBER_SENATE}
_NAME_KEYS = ("first", "middle", "last", "suffix", "nickname", "official_full")
_TERM_KEYS = ("type", "start", "end", "state", "district", "party")
_ROLE_KEYS = ("title", "chamber", "start", "end")
# docs/SCORING.md counts the Speaker, the floor leaders and the whips as chamber leadership.
# Every other published post (conference chairs, policy committees, the President pro tempore,
# assistant leaders) is left out on purpose.
_LEADERSHIP_TITLE = re.compile(r"^(Speaker of the House|(House|Senate) (Majority|Minority) (Leader|Whip))$")


class LegislatorsError(RuntimeError):
    """The roster could not be loaded, or the data source sent something this module refuses."""


class CommitteeMapError(ValueError):
    """``committee_sectors.yaml`` is malformed (unknown key, duplicate code, unknown sector...)."""


# --- Congress arithmetic ---------------------------------------------------------------------
def congress_start(number: int) -> date:
    """The day the ``number``-th Congress convenes: January 3 of an odd year (20th Amendment;
    true from the 74th Congress of 1935 on, which is all this tool handles)."""
    return date(1787 + 2 * number, 1, 3)


def congress_for(day: date) -> int:
    """The Congress whose two years contain ``day`` (the 119th runs 2025-01-03 to 2027-01-02)."""
    year = day.year if day.year % 2 else day.year - 1
    if day.year % 2 and (day.month, day.day) < (1, 3):
        year -= 2
    return (year - 1787) // 2


def departed_cutoff(day: date) -> date:
    """Legislators whose last term ended before this day are not kept: the start of the Congress
    before the one in session on ``day``. Former members file reports for months after leaving,
    never for years; two to four years of departures is a judgement with a wide margin."""
    return congress_start(congress_for(day) - 1)


def _ordinal(number: int) -> str:
    if 10 <= number % 100 <= 20:
        return f"{number}th"
    return f"{number}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(number % 10, 'th') }"


# --- records ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class Seat:
    """One committee or subcommittee assignment of a member."""

    code: str  # the committee's id in the roster data: "HSAS" (committee), "HSAS28" (subcommittee)
    name: str  # full display name, e.g. "House Committee on Armed Services"
    parent: str | None = None  # the full committee's code when this is a subcommittee
    title: str | None = None  # "Chair", "Ranking Member", "Vice Chair", ... exactly as published
    side: str | None = None  # "majority" | "minority"
    rank: int | None = None  # seniority rank on that side, as published


@dataclass(frozen=True)
class Member:
    """A legislator, with the seat they held on the date that was asked about."""

    bioguide: str
    name: str  # official full name
    first: str
    last: str
    chamber: str  # CHAMBER_HOUSE | CHAMBER_SENATE
    state: str  # two-letter code, also for territories: "CA", "DC", "PR"
    district: str | None = None  # House: "11"; at-large seats and delegates: "AL"; Senate: None
    party: str | None = None  # "D", "R", "I"
    seats: tuple[Seat, ...] = ()
    leadership: str | None = None  # current chamber leadership title ("Speaker of the House"), else None

    @property
    def role(self) -> str:
        """``Rep. CA-11 (D)``, ``Rep. AK-AL (R)``, ``Sen. GA (R)``: a signal's ``actor_role``.
        The non-voting House members carry their own titles: ``Del. DC-AL (D)`` for the
        Delegates (AS, DC, GU, MP, VI) and ``Res. Comm. PR-AL (R)`` for Puerto Rico."""
        party = f" ({self.party})" if self.party else ""
        if self.chamber == CHAMBER_SENATE:
            return f"Sen. {self.state}{party}"
        district = f"-{self.district}" if self.district else ""
        title = "Rep."
        if self.state in _DELEGATE_STATES:
            title = "Del."
        elif self.state in _RESIDENT_COMMISSIONER_STATES:
            title = "Res. Comm."
        return f"{title} {self.state}{district}{party}"

    def committee_codes(self) -> list[str]:
        """Codes of every committee and subcommittee the member sits on, in roster order."""
        return [seat.code for seat in self.seats]

    def committee_names(self) -> dict[str, str]:
        """The display name of each of those committees, by code, as the roster's committee file
        gives it. A code that file does not name is left out (its seat's name is the code)."""
        return {seat.code: seat.name for seat in self.seats if seat.name and seat.name != seat.code}

    def to_detail(self) -> dict[str, Any]:
        """The ``details["member"]`` block of a ``congress_trade`` signal."""
        return {
            "name": self.name,
            "party": self.party,
            "state": self.state,
            "district": self.district,
            "chamber": self.chamber,
        }


@dataclass(frozen=True)
class MemberMatch:
    """The result of :meth:`Roster.match`.

    All five fields are part of the contract with CONGRESS RADAR (``bots/congress.py``): it stores
    ``status``, ``how``, ``rules`` and ``provisional`` with the filing, uses ``member`` for every
    status but ``unknown`` and ``ambiguous``, and holds a report whose answer is ``unknown``,
    ``ambiguous`` or ``provisional`` open, asking again each time the roster is refreshed and for
    as long as the answer stays undecided, instead of recording its rows as "not a member"."""

    status: str  # one of MATCH_STATUSES
    member: Member | None  # set for MATCH_SITTING and MATCH_FORMER
    how: str  # plain words: what was compared and what decided it (stored with the filing)
    rules: tuple[str, ...] = ()  # RULE_* names the match rests on; empty for a plain, exact match
    # True when the legislator is still listed as serving by the data set but none of their
    # published terms covers the filing date (a new Congress or a new term is not published
    # yet): "former" then means "not confirmed", and the report should be looked at again later.
    provisional: bool = False


@dataclass(frozen=True)
class Term:
    """One published term of office. Both ``start`` and ``end`` are days in office."""

    chamber: str  # CHAMBER_HOUSE | CHAMBER_SENATE
    state: str
    start: date
    end: date
    district: int | None = None  # House: the district number, 0 for at-large seats and delegates
    party: str | None = None  # the party name as published ("Democrat", "Republican", ...)

    def covers(self, day: date) -> bool:
        return self.start <= day <= self.end


@dataclass(frozen=True)
class _Role:
    title: str
    chamber: str
    start: date
    end: date | None


@dataclass(frozen=True)
class _Person:
    """One legislator of the data set with the name forms the matcher compares."""

    bioguide: str
    first: str
    last: str
    name: str
    terms: tuple[Term, ...]
    listed: bool  # True when the data set lists them as currently serving
    surnames: tuple[tuple[str, ...], ...]  # [0] is the published surname, the rest are alternates
    given: frozenset[str]  # first, middle and nicknames, folded; one-letter entries are initials
    roles: tuple[_Role, ...] = ()
    aliases: frozenset[str] = frozenset()  # given names from _GIVEN_ALIASES, folded

    def term_on(self, day: date, prefer: str | None = None) -> Term | None:
        """The term covering ``day``. On a hand-over day two terms touch: the one in the
        ``prefer`` chamber wins, then the one that started last."""
        covering = [term for term in self.terms if term.covers(day)]
        if not covering:
            return None
        return max(covering, key=lambda term: (term.chamber == prefer, term.start))

    def last_term(self, day: date | None = None) -> Term:
        """The last term that had started by ``day`` (the first one when none had); the last
        term of all when ``day`` is None."""
        if day is not None:
            begun = [term for term in self.terms if term.start <= day]
            if not begun:
                return min(self.terms, key=lambda term: term.start)
            return max(begun, key=lambda term: (term.end, term.start))
        return max(self.terms, key=lambda term: (term.end, term.start))


@dataclass(frozen=True)
class _Committee:
    code: str
    name: str  # display name: "House Committee on Armed Services, Subcommittee on Readiness"
    kind: str  # "house" | "senate" | "joint"
    parent: str | None = None


# --- name comparison -------------------------------------------------------------------------
_APOSTROPHES = dict.fromkeys(map(ord, "'’‘`ʼ"))
_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})
# Courtesy titles and credentials the sources put into name fields ("Neal Patrick MD, Facs").
_TITLES = frozenset({"mr", "mrs", "ms", "miss", "dr", "hon", "honorable", "md", "facs", "phd", "dds", "dvm"})
_TITLES |= frozenset({"esq", "rep", "sen", "senator", "representative", "the"})

# Standard English diminutives that are not a prefix of the full name (the prefix rule handles
# "Rich"/"Richard" or "Dan"/"Daniel"). A pair only ever confirms a legislator whose surname
# already fits; a match that needed it is labelled RULE_GIVEN_NICKNAME.
_NICKNAMES: tuple[frozenset[str], ...] = tuple(
    frozenset(group.split())
    for group in (
        "james jim jimmy",  # the Senate search shows "James" for Jim Banks
        "william bill billy",
        "robert bob bobby",
        "richard rick dick",
        "thomas tom tommy",  # the Senate report heading prints "Thomas" for Tommy Tuberville
        "charles chuck charlie",
        "michael mike",
        "joseph joe",
        "edward ed ted",
        "theodore ted",
        "john jack",
        "elizabeth liz lizzie beth betsy",  # the House index prints "Elizabeth" for Lizzie Fletcher
        "katherine catherine kathryn kathy cathy kate katie",
        "margaret maggie peggy",
        "anthony tony",
        "andrew andy drew",
        "stephen steven steve",
        "lawrence larry",
        "susan sue",
        "deborah debbie",
        "rebecca becky",
        "cynthia cindy",
        "gerald jerry",
        "henry hank",
        "david dave",
        "daniel danny",
        "eugene gene",
        "bernard bernardo bernie",  # the Senate search shows "Bernie" beside "Moreno, Bernardo"
        "randall randolph randy",
        "francis frank",
        "louis luis lou louie",  # the House index prints "Lou" for J. Luis Correa
    )
)

# Given names a legislator files under that no rule above can derive. Last resort only: each
# entry rests on an official record that prints the name for that legislator's own seat, and a
# match that needed one is labelled RULE_ALIAS.
_GIVEN_ALIASES: dict[str, frozenset[str]] = {
    # Jake Ellzey (TX-6): the Clerk's 2025 disclosure index prints the TX06 filings as
    # "Hon. Ellzey, John Kevin, Sr" (tests/fixtures/house/index/2025FD.zip, documents 10075218
    # and 30026875); the data set publishes the first name "Jake".
    "E000071": frozenset({"john"}),
}


def _fold(text: str | None) -> str:
    """Lower case, no accents, no apostrophes; every other non-alphanumeric becomes a space."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    plain = plain.translate(_APOSTROPHES).casefold()
    return re.sub(r"[^a-z0-9]+", " ", plain).strip()


def _name_tokens(text: str | None) -> tuple[str, ...]:
    """The folded words of a name field without suffixes ("Jr.") and courtesy titles."""
    return tuple(tok for tok in _fold(text).split() if tok not in _SUFFIXES and tok not in _TITLES)


def _same_surname(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """Equal word for word, or equal once written together ("De La Cruz" / "DeLaCruz")."""
    return bool(a) and (a == b or "".join(a) == "".join(b))


def _better(kind: str | None, other: str | None) -> str | None:
    return kind if _GIVEN_ORDER[kind] <= _GIVEN_ORDER[other] else other


def _given_kind(
    shown: Iterable[str], known: frozenset[str], aliases: frozenset[str] = frozenset()
) -> str | None:
    """How a report's given names fit a legislator's, the best of: "equal"; "prefix" (one name
    of three letters or more starts the other: "Rich" / "Richard"); "nickname" (a pair of
    :data:`_NICKNAMES`); "alias" (:data:`_GIVEN_ALIASES`); "similar" (a two-letter short form,
    "Ro" / "Rohit", or the same first three letters, "Angela" / "Angie"); None when nothing fits.
    "similar" is weak evidence: it stops a contradiction, and only confirms a candidate who is
    the only one with that surname. Initials never count here (:func:`_initials_fit`)."""
    best: str | None = None
    for token in shown:
        if len(token) < 2:
            continue
        if token in aliases:
            best = _better(best, "alias")
        for name in known:
            if len(name) < 2:
                continue
            if token == name:
                return "equal"
            shorter = min(len(token), len(name))
            starts = token.startswith(name) or name.startswith(token)
            if shorter >= 3 and starts:
                best = _better(best, "prefix")
            elif any(token in group and name in group for group in _NICKNAMES):
                best = _better(best, "nickname")
            elif starts or (shorter >= 3 and token[:3] == name[:3]):
                best = _better(best, "similar")
    return best


def _initials_fit(shown: Iterable[str], known: frozenset[str]) -> bool:
    """True when an initial on one side agrees with a name on the other ("J." / "James")."""
    return any(token[0] == name[0] for token in shown for name in known if len(token) == 1 or len(name) == 1)


@dataclass(frozen=True)
class _Filer:
    """What a report says about who filed it, folded for comparison."""

    surname: tuple[str, ...]
    given: tuple[str, ...]
    shown: str  # the name as the source prints it, for the explanation


@dataclass(frozen=True)
class _Fit:
    person: _Person
    surname: str  # "exact" | "alternate" | "split" | "partial"
    given: str | None  # "equal" | "prefix" | "nickname" | "alias" | "similar" | None (see _given_kind)
    contradicted: bool  # the report shows a given name and none of it fits

    @property
    def rules(self) -> tuple[str, ...]:
        surname = {
            "alternate": RULE_ALTERNATE_SURNAME,
            "split": RULE_DOUBLE_SURNAME,
            "partial": RULE_PARTIAL_SURNAME,
        }.get(self.surname)
        given = {
            "prefix": RULE_GIVEN_PREFIX,
            "nickname": RULE_GIVEN_NICKNAME,
            "alias": RULE_ALIAS,
            "similar": RULE_GIVEN_SIMILAR,
        }.get(self.given or "")
        return tuple(rule for rule in (surname, given) if rule)


_SURNAME_ORDER = {"exact": 0, "alternate": 1, "split": 2, "partial": 3}
_GIVEN_ORDER = {"equal": 0, "prefix": 1, "nickname": 2, "alias": 3, "similar": 4, None: 5}


def _fit(filer: _Filer, person: _Person) -> _Fit | None:
    """Compare a report's names with one legislator. None when the surname does not fit at all."""
    shown = filer.surname
    main = person.surnames[0]
    lead: tuple[str, ...] = ()
    if _same_surname(shown, main):
        tier = "exact"
    elif any(_same_surname(shown, form) for form in person.surnames[1:]):
        tier = "alternate"
    elif len(main) > len(shown) and main[-len(shown) :] == shown:
        # "Delaney" for "McClain Delaney": exact once the First field ends with "McClain".
        lead = main[: -len(shown)]
        tier = "split" if filer.given[-len(lead) :] == lead else "partial"
    elif len(main) > len(shown) and main[: len(shown)] == shown:
        tier = "partial"
    elif len(shown) > len(main) and (shown[-len(main) :] == main or shown[: len(main)] == main):
        tier = "partial"
    else:
        return None
    given = filer.given[: -len(lead)] if tier == "split" else filer.given
    kind = _given_kind(given, person.given, person.aliases)
    contradicted = bool(given) and kind is None and not _initials_fit(given, person.given)
    return _Fit(person, tier, kind, contradicted)


def _narrow(fits: list[_Fit]) -> list[_Fit]:
    """Keep the best-fitting candidates: the best surname tier first, then the best given name."""
    if len(fits) < 2:
        return fits
    best = min(_SURNAME_ORDER[fit.surname] for fit in fits)
    fits = [fit for fit in fits if _SURNAME_ORDER[fit.surname] == best]
    best = min(_GIVEN_ORDER[fit.given] for fit in fits)
    return [fit for fit in fits if _GIVEN_ORDER[fit.given] == best]


def _confirmed(fits: list[_Fit]) -> list[_Fit]:
    """The candidates a search by name accepts among ``fits`` (everybody whose surname fits):
    those whose first name fits as equal, short form, diminutive or alias, narrowed to the best;
    a merely "similar" first name only when that candidate is the only one with the surname."""
    strong = _narrow([fit for fit in fits if fit.given not in (None, "similar")])
    if strong:
        return strong
    if len(fits) == 1 and fits[0].given == "similar":
        return fits
    return []


def _quote(tokens: Iterable[str]) -> str:
    return " ".join(tokens).title()


def _house_filer(ref: ReportRef, report: PtrReport | None) -> _Filer:
    surname = _name_tokens(ref.last_name)
    given = list(_name_tokens(ref.first_name))
    if report is not None:
        # The name printed on the report itself can add a given name; its surname words are dropped.
        given += [tok for tok in _name_tokens(report.filer_name) if tok not in surname and tok not in given]
    shown = ", ".join(part.strip() for part in (ref.last_name or "", ref.first_name or "") if part.strip())
    return _Filer(surname, tuple(given), shown or ref.filer_name)


def _senate_filer(ref: ReportRef, report: PtrReport | None) -> _Filer:
    surname = _name_tokens(ref.last_name)
    texts = [ref.first_name or ""]
    # The office column reads "Tuberville, Tommy (Senator)": the part after the comma is a name.
    office = str(ref.extra.get("office") or "").split("(")[0]
    if "," in office:
        texts.append(office.split(",", 1)[1])
    if report is not None:
        listed = str(report.extra.get("filer_last_first") or "")
        if "," in listed:
            texts.append(listed.split(",", 1)[1])
        texts.append(report.filer_name or "")
    given: list[str] = []
    for text in texts:
        given += [tok for tok in _name_tokens(text) if tok not in surname and tok not in given]
    shown = " ".join(part.strip() for part in (ref.first_name or "", ref.last_name or "") if part.strip())
    return _Filer(surname, tuple(given), shown or ref.filer_name)


def _parse_seat(state_district: str | None) -> tuple[str, int] | None:
    """``"CA11"`` -> ``("CA", 11)``; at-large seats and delegates are district 0 (``"AK00"``). ASCII
    digits only: the text is the source's, and ``\\d`` would also take other scripts' digits."""
    found = re.fullmatch(r"\s*([A-Za-z]{2})\s*-?\s*([0-9]{1,2})\s*", state_district or "")
    return (found.group(1).upper(), int(found.group(2))) if found else None


def _seat_text(term: Term) -> str:
    if term.chamber == CHAMBER_SENATE:
        return f"Senate seat for {term.state}"
    return f"House seat {term.state}-{_district_text(term.district)}"


def _district_text(district: int | None) -> str:
    return "AL" if not district else str(district)


# --- reading the data set's records ----------------------------------------------------------
def slim_legislator(record: Any) -> Any:
    """One legislator of the data set reduced to the fields this module reads, in the data
    set's own layout: ``id.bioguide``, the name parts, ``other_names``, each term's type, dates,
    state, district and party, and the leadership roles. Used for the stored snapshot and for
    the test fixtures (a slimmed file is still a valid input).

    A record, or a part of one, that is not laid out that way (not an object, a list that is not a
    list) is kept as it is: the roster then leaves that record out and says why
    (:attr:`Roster.skipped`) instead of the whole file failing."""
    if not isinstance(record, Mapping):
        return record
    ident, name = record.get("id"), record.get("name")
    slim: dict[str, Any] = {
        "id": {"bioguide": ident.get("bioguide")} if isinstance(ident, Mapping) else ident,
        "name": {key: name[key] for key in _NAME_KEYS if name.get(key)}
        if isinstance(name, Mapping)
        else name,
        "terms": _slim_parts(record.get("terms"), _TERM_KEYS, keep_falsy=True),
    }
    others = _slim_parts(record.get("other_names"), ("first", "middle", "last"), drop_empty=True)
    if others:
        slim["other_names"] = others
    roles = _slim_parts(record.get("leadership_roles"), _ROLE_KEYS)
    if roles:
        slim["leadership_roles"] = roles
    return slim


def _slim_parts(
    parts: Any, keys: tuple[str, ...], *, keep_falsy: bool = False, drop_empty: bool = False
) -> Any:
    """Each object of a list of a legislator record reduced to ``keys``: only the values that are
    set, or with ``keep_falsy`` every key present (a term's district 0 is an at-large seat), and
    with ``drop_empty`` without the objects left empty. Anything that is not an object, and a
    value that is not a list, is kept as it is (see :func:`slim_legislator`)."""
    if not parts:
        return []
    if not isinstance(parts, list):
        return parts
    slimmed: list[Any] = []
    for part in parts:
        if not isinstance(part, Mapping):
            slimmed.append(part)
            continue
        kept = {key: part[key] for key in keys if (key in part if keep_falsy else part.get(key))}
        if kept or not drop_empty:
            slimmed.append(kept)
    return slimmed


def _slim_committee(record: Mapping[str, Any]) -> dict[str, Any]:
    slim = {key: record.get(key) for key in ("type", "name", "thomas_id")}
    subs = [{key: sub.get(key) for key in ("name", "thomas_id")} for sub in record.get("subcommittees") or []]
    if subs:
        slim["subcommittees"] = subs
    return slim


def _slim_membership(membership: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    keys = ("bioguide", "party", "rank", "title")
    return {
        code: [{key: row[key] for key in keys if row.get(key) is not None} for row in rows]
        for code, rows in membership.items()
    }


def _day(value: Any, what: str) -> date:
    parsed = parse_date(value) if isinstance(value, str) else None
    if parsed is None:
        raise LegislatorsError(f"{what}: {value!r} is not a date")
    return parsed


def _bioguide_of(record: Any) -> Any:
    """The ``id.bioguide`` of a legislator record, or None when it cannot be read."""
    ident = record.get("id") if isinstance(record, Mapping) else None
    return ident.get("bioguide") if isinstance(ident, Mapping) else None


def _objects(record: Mapping[str, Any], key: str, what: str) -> list[Mapping[str, Any]]:
    """A list of objects of a legislator record (absent: empty), or LegislatorsError."""
    value = record.get(key) or []
    if not isinstance(value, list) or not all(isinstance(part, Mapping) for part in value):
        raise LegislatorsError(f"{what}: {key} is not a list of objects")
    return value


def _words(value: Any) -> str | None:
    """A name part as text; anything that is not text counts as absent."""
    return value if isinstance(value, str) else None


def _person(record: Any, *, listed: bool, what: str) -> _Person:
    """One record of ``legislators-current`` / ``-historical``. A record with a part missing or out
    of shape is refused with :class:`LegislatorsError`, whose message names the file, the record
    and the part; :meth:`Roster.from_upstream` leaves such a record out and reports it."""
    if not isinstance(record, Mapping):
        raise LegislatorsError(f"{what}: a legislator is not an object")
    bioguide = _bioguide_of(record)
    if not (isinstance(bioguide, str) and bioguide):
        raise LegislatorsError(f"{what}: a legislator has no id.bioguide")
    what = f"{what} {bioguide}"
    name = record.get("name") if isinstance(record.get("name"), Mapping) else {}
    first, last = name.get("first"), name.get("last")
    if not (isinstance(first, str) and isinstance(last, str)):
        raise LegislatorsError(f"{what}: no name.first or name.last")
    terms = []
    for raw in _objects(record, "terms", what):
        chamber = _TERM_CHAMBER.get(raw.get("type"))
        state = raw.get("state")
        if chamber is None or not isinstance(state, str):
            raise LegislatorsError(f"{what}: a term has no usable type or state")
        district = raw.get("district")
        if chamber == CHAMBER_HOUSE and not isinstance(district, int):
            raise LegislatorsError(f"{what}: a House term has no district number")
        terms.append(
            Term(
                chamber=chamber,
                state=state,
                start=_day(raw.get("start"), what),
                end=_day(raw.get("end"), what),
                district=district if chamber == CHAMBER_HOUSE else None,
                party=raw.get("party") if isinstance(raw.get("party"), str) else None,
            )
        )
    if not terms:
        raise LegislatorsError(f"{what}: no terms")
    roles = tuple(
        _Role(
            title=str(raw.get("title") or ""),
            chamber=str(raw.get("chamber") or ""),
            start=_day(raw.get("start"), what),
            end=_day(raw["end"], what) if raw.get("end") else None,
        )
        for raw in _objects(record, "leadership_roles", what)
    )
    others = _objects(record, "other_names", what)
    full = _words(name.get("official_full"))
    surname = _name_tokens(last)
    alternates: list[tuple[str, ...]] = []
    full_tokens = _name_tokens(full)
    if full_tokens and full_tokens[-len(surname) :] != surname:
        # "Darline Graham" is published with the surname "Graham Nordone": the official full
        # name ends differently, so its last word is a surname the sources may print.
        alternates.append(full_tokens[-1:])
    for other in others:
        form = _name_tokens(_words(other.get("last")))
        if form and form != surname and form not in alternates:
            alternates.append(form)
    surname_words = set(surname).union(*alternates) if alternates else set(surname)
    given = (
        set(_name_tokens(first))
        | set(_name_tokens(_words(name.get("middle"))))
        | set(_name_tokens(_words(name.get("nickname"))))
    )
    given |= {tok for tok in full_tokens if tok not in surname_words}
    for other in others:
        given |= set(_name_tokens(_words(other.get("first"))))
    display = full or " ".join(part for part in (first, last, _words(name.get("suffix"))) if part)
    return _Person(
        bioguide=bioguide,
        first=first,
        last=last,
        name=display,
        terms=tuple(terms),
        listed=listed,
        surnames=(surname, *alternates),
        given=frozenset(given),
        roles=roles,
        aliases=_GIVEN_ALIASES.get(bioguide, frozenset()),
    )


def _committees(records: Any) -> dict[str, _Committee]:
    """``committees-current``: code -> committee, subcommittees keyed by parent code + their id."""
    if not isinstance(records, Sequence) or isinstance(records, (str, bytes)):
        raise LegislatorsError(f"{FILE_COMMITTEES}: not a list")
    out: dict[str, _Committee] = {}
    for record in records:
        if not isinstance(record, Mapping):
            raise LegislatorsError(f"{FILE_COMMITTEES}: a committee is not an object")
        code, name, kind = record.get("thomas_id"), record.get("name"), record.get("type")
        if not (isinstance(code, str) and code and isinstance(name, str) and isinstance(kind, str)):
            raise LegislatorsError(f"{FILE_COMMITTEES}: a committee has no thomas_id, name or type")
        out[code] = _Committee(code, name, kind)
        for sub in record.get("subcommittees") or []:
            sub_id, sub_name = sub.get("thomas_id"), sub.get("name")
            if not (isinstance(sub_id, str) and isinstance(sub_name, str)):
                raise LegislatorsError(
                    f"{FILE_COMMITTEES}: a subcommittee of {code} has no thomas_id or name"
                )
            label = sub_name if "subcommittee" in sub_name.lower() else f"Subcommittee on {sub_name}"
            out[code + sub_id] = _Committee(code + sub_id, f"{name}, {label}", kind, parent=code)
    return out


def _seats(membership: Any, committees: Mapping[str, _Committee]) -> dict[str, list[Seat]]:
    """``committee-membership-current``: bioguide -> seats, in the file's order."""
    if not isinstance(membership, Mapping):
        raise LegislatorsError(f"{FILE_MEMBERSHIP}: not an object")
    out: dict[str, list[Seat]] = {}
    for code, rows in membership.items():
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            raise LegislatorsError(f"{FILE_MEMBERSHIP}: {code} is not a list")
        known = committees.get(code)
        for row in rows:
            bioguide = row.get("bioguide") if isinstance(row, Mapping) else None
            if not isinstance(bioguide, str):
                raise LegislatorsError(f"{FILE_MEMBERSHIP}: a row of {code} has no bioguide")
            rank = row.get("rank")
            out.setdefault(bioguide, []).append(
                Seat(
                    code=code,
                    name=known.name if known else code,
                    parent=known.parent if known else None,
                    title=row.get("title") if isinstance(row.get("title"), str) else None,
                    side=row.get("party") if isinstance(row.get("party"), str) else None,
                    rank=rank if isinstance(rank, int) else None,
                )
            )
    return out


def _seat_chamber(code: str, committees: Mapping[str, _Committee]) -> str:
    """Which chamber's members a committee seats: from the committee file, else from the code."""
    known = committees.get(code)
    if known is not None:
        return known.kind
    return {"H": CHAMBER_HOUSE, "S": CHAMBER_SENATE}.get(code[:1], "joint")


# --- the committee -> sector map -------------------------------------------------------------
@dataclass(frozen=True)
class SectorCoverage:
    """Why a committee covers a sector, and for which issuers."""

    why: str  # one sentence resting on the official text
    sic: tuple[tuple[int, int], ...] = ()  # SIC ranges it is limited to; empty: the whole sector

    def includes(self, sic: str | int | None) -> bool:
        if not self.sic:
            return True
        try:
            code = int(str(sic).strip())
        except (TypeError, ValueError):
            return False
        return any(low <= code <= high for low, high in self.sic)


@dataclass(frozen=True)
class CommitteeEntry:
    """One committee or subcommittee of ``committee_sectors.yaml``."""

    code: str
    name: str
    level: str  # LEVEL_SPECIFIC | LEVEL_BROAD
    source: str  # key of CommitteeMap.documents: the text that was read
    sectors: Mapping[str, SectorCoverage] = field(default_factory=dict)
    why: str | None = None  # economy-wide committees: the one sentence used for every sector
    clause: str | None = None  # where in the document

    @property
    def economy_wide(self) -> bool:
        """Broad with no sector list: spending, tax, budget, rules, oversight of everything."""
        return self.level == LEVEL_BROAD and not self.sectors

    def covers(self, sector: str, sic: str | int | None = None) -> str | None:
        """The justification when this committee covers ``sector`` (for that SIC code), else None."""
        if self.economy_wide:
            return self.why
        coverage = self.sectors.get(sector)
        return coverage.why if coverage is not None and coverage.includes(sic) else None


@dataclass(frozen=True)
class CommitteeMap:
    """``committee_sectors.yaml`` after validation."""

    entries: Mapping[str, CommitteeEntry]
    unmapped: Mapping[str, str]  # code -> why it is deliberately left without a sector
    documents: Mapping[str, Mapping[str, Any]]  # key -> {title, url, read}

    def get(self, code: str) -> CommitteeEntry | None:
        return self.entries.get(code)


class _UniqueKeyLoader(yaml.SafeLoader):
    """A YAML loader that refuses a mapping with the same key twice (PyYAML keeps the last)."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _value in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise CommitteeMapError(f"duplicate key {key!r} (line {key_node.start_mark.line + 1})")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _only_keys(found: Mapping[str, Any], allowed: Iterable[str], where: str) -> None:
    unknown = sorted(set(found) - set(allowed))
    if unknown:
        raise CommitteeMapError(f"{where}: unknown key(s) {', '.join(map(str, unknown))}")


def _sentence(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CommitteeMapError(f"{where}: a sentence is required")
    return " ".join(value.split())


def _coverage(value: Any, where: str) -> SectorCoverage:
    if isinstance(value, str):
        return SectorCoverage(_sentence(value, where))
    if not isinstance(value, Mapping):
        raise CommitteeMapError(f"{where}: expected a sentence or a mapping with 'why' and 'sic'")
    _only_keys(value, ("why", "sic"), where)
    ranges = []
    for item in value.get("sic") or []:
        found = re.fullmatch(r"(\d{4})(?:-(\d{4}))?", str(item).strip())
        if not found:
            raise CommitteeMapError(f"{where}: SIC range {item!r} is not NNNN or NNNN-NNNN")
        low, high = int(found.group(1)), int(found.group(2) or found.group(1))
        if low > high:
            raise CommitteeMapError(f"{where}: SIC range {item!r} runs backwards")
        ranges.append((low, high))
    if not ranges:
        raise CommitteeMapError(f"{where}: 'sic' must list at least one range")
    return SectorCoverage(_sentence(value.get("why"), where), tuple(ranges))


def parse_committee_map(text: str) -> CommitteeMap:
    """Validate the YAML text of a committee map. Raises :class:`CommitteeMapError` on an unknown
    key, a duplicate code, a sector that is not in :data:`insiderdesk.sectors.SECTORS`, an entry
    without the sentence that justifies it, or a source that is not among the documents."""
    try:
        raw = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as exc:
        raise CommitteeMapError(f"not valid YAML: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise CommitteeMapError("the top level must be a mapping")
    _only_keys(raw, ("version", "documents", "committees", "unmapped"), "top level")
    if raw.get("version") != 1:
        raise CommitteeMapError(f"version {raw.get('version')!r} is not supported")

    documents: dict[str, dict[str, Any]] = {}
    for key, doc in (raw.get("documents") or {}).items():
        where = f"documents.{key}"
        if not isinstance(doc, Mapping):
            raise CommitteeMapError(f"{where}: expected a mapping")
        _only_keys(doc, ("title", "url", "read", "note"), where)
        read = doc.get("read")
        if read is not None and parse_date(str(read)) is None:
            raise CommitteeMapError(f"{where}: 'read' must be a date or null")
        documents[str(key)] = {
            "title": _sentence(doc.get("title"), where),
            "url": _sentence(doc.get("url"), where),
            "read": None if read is None else str(read)[:10],
        }

    entries: dict[str, CommitteeEntry] = {}
    listed = raw.get("committees") or []
    if not isinstance(listed, list):
        raise CommitteeMapError("committees: expected a list")
    for position, item in enumerate(listed, start=1):
        if not isinstance(item, Mapping):
            raise CommitteeMapError(f"committees[{position}]: expected a mapping")
        code = item.get("code")
        where = f"committees[{position}] {code}"
        _only_keys(item, ("code", "name", "level", "source", "clause", "sectors", "why"), where)
        if not isinstance(code, str) or not code:
            raise CommitteeMapError(f"{where}: 'code' is required")
        if code in entries:
            raise CommitteeMapError(f"{where}: the code is listed twice")
        level = item.get("level")
        if level not in (LEVEL_SPECIFIC, LEVEL_BROAD):
            raise CommitteeMapError(f"{where}: level must be '{LEVEL_SPECIFIC}' or '{LEVEL_BROAD}'")
        source = item.get("source")
        if source not in documents:
            raise CommitteeMapError(f"{where}: source {source!r} is not one of the documents")
        sectors_raw = item.get("sectors") or {}
        if not isinstance(sectors_raw, Mapping):
            raise CommitteeMapError(f"{where}: sectors must be a mapping")
        unknown = sorted(set(sectors_raw) - set(SECTORS))
        if unknown:
            raise CommitteeMapError(f"{where}: unknown sector(s) {', '.join(map(str, unknown))}")
        sectors = {str(key): _coverage(value, f"{where} {key}") for key, value in sectors_raw.items()}
        why = item.get("why")
        if sectors and why is not None:
            raise CommitteeMapError(f"{where}: 'why' is only for an entry without sectors")
        if not sectors and level == LEVEL_SPECIFIC:
            raise CommitteeMapError(f"{where}: a specific entry needs at least one sector")
        entries[code] = CommitteeEntry(
            code=code,
            name=_sentence(item.get("name"), where),
            level=level,
            source=source,
            sectors=sectors,
            why=None if sectors else _sentence(why, where),
            clause=None if item.get("clause") is None else _sentence(item.get("clause"), where),
        )

    unmapped_raw = raw.get("unmapped") or {}
    if not isinstance(unmapped_raw, Mapping):
        raise CommitteeMapError("unmapped: expected a mapping of code to reason")
    unmapped = {str(code): _sentence(reason, f"unmapped.{code}") for code, reason in unmapped_raw.items()}
    both = sorted(set(unmapped) & set(entries))
    if both:
        raise CommitteeMapError(f"listed as mapped and as unmapped: {', '.join(both)}")
    return CommitteeMap(entries=entries, unmapped=unmapped, documents=documents)


@lru_cache(maxsize=4)
def load_committee_map(path: Path | None = None) -> CommitteeMap:
    """The committee -> sector map shipped with the package (or the file at ``path``)."""
    source = path or COMMITTEE_MAP_PATH
    try:
        return parse_committee_map(source.read_text(encoding="utf-8"))
    except CommitteeMapError as exc:
        raise CommitteeMapError(f"{source.name}: {exc}") from exc


def _chair_or_ranking(title: str | None) -> bool:
    """True for the chair and the ranking member, read from the published title. Vice chairs,
    vice ranking members and ex-officio seats are not."""
    text = (title or "").strip().lower()
    if not text or text.startswith("vice"):
        return False
    return text.startswith(("chair", "cochair", "co-chair")) or text.startswith("ranking")


# --- the roster ------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Status:
    """What a roster can say on one day (Washington time): computed, never copied."""

    day: date
    calendar: int  # the Congress in session that day (congress_for)
    data_congress: int | None  # the latest Congress in which a term of a listed legislator began
    stale: bool  # the data set has published no term of the Congress in session yet
    gaps: Mapping[str, str]  # chamber -> why its committee seats cannot be used; usable chambers absent


class Roster:
    """A snapshot of Congress. Built by :func:`load_roster`; tests may build one from records
    with :meth:`from_upstream` (the data set's layout) or :meth:`from_members` (plain records).

    ``as_of`` is when the data source last confirmed the snapshot. ``congress`` and
    ``has_committees`` are judged on the day they are read (``clock``, Washington time), so a
    roster kept across January 3 of an odd year notices the new Congress."""

    as_of: str | None  # UTC ISO: when the data source last confirmed the snapshot

    def __init__(
        self,
        people: Iterable[_Person] = (),
        *,
        seats: Mapping[str, Sequence[Seat]] | None = None,
        committees: Mapping[str, _Committee] | None = None,
        congress: int | None = None,
        as_of: str | None = None,
        clock: Callable[[], datetime] = utcnow,
        committee_map: CommitteeMap | None = None,
        source: str | None = None,
        fetched_at: str | None = None,
        committees_published: bool | None = None,
        committees_seen: str | None = None,
        skipped: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        """Internal: use :meth:`from_upstream`, :meth:`from_members` or :func:`load_roster`.
        ``Roster()`` is an empty roster in which nobody matches. ``committees_published``
        overrides the checks on the committee file (records given by the caller);
        ``committees_seen`` is when the committee file's current content was first seen (UTC ISO),
        which tells a file left over from the previous Congress; ``skipped``: see
        :attr:`skipped`."""
        self._skipped = {name: tuple(found) for name, found in (skipped or {}).items() if found}
        self._people: dict[str, _Person] = {}
        for person in people:
            self._people.setdefault(person.bioguide, person)
        self._committees = dict(committees or {})
        self._seats = {bioguide: tuple(found) for bioguide, found in (seats or {}).items()}
        self._clock = clock
        self._map = committee_map
        self._source = source
        self._fetched_at = fetched_at
        self.as_of = as_of
        self._congress = congress
        self._published = committees_published
        seen = parse_iso(committees_seen)
        self._committees_seen = None if seen is None else to_eastern(seen).date()
        self._cached: _Status | None = None

        self._by_seat: dict[tuple[str, int], list[tuple[_Person, Term]]] = {}
        for person in self._people.values():
            for term in person.terms:
                if term.chamber == CHAMBER_HOUSE and term.district is not None:
                    self._by_seat.setdefault((term.state, term.district), []).append((person, term))

    @property
    def congress(self) -> int:
        """The Congress the roster describes, e.g. 119: the number given by the caller, else the
        latest Congress in which a term of a listed legislator began, else (no terms at all) the
        Congress in session today. On 2027-01-04 a data set that has not published the new terms
        yet still says 119; :meth:`describe` then reports ``stale``."""
        if self._congress is not None:
            return self._congress
        status = self._status()
        return status.data_congress if status.data_congress is not None else status.calendar

    @property
    def skipped(self) -> dict[str, tuple[str, ...]]:
        """The legislator records of the data set that could not be read and are left out of the
        roster, by file name: one sentence each, naming the record and the part that is missing
        or out of shape. Empty when every record was read."""
        return dict(self._skipped)

    @property
    def has_committees(self) -> bool:
        """False while committee seats cannot be used for a chamber that has members: the committee
        file seats nobody there, or it still describes the previous Congress."""
        return not self._status().gaps

    def _status(self) -> _Status:
        """The day's status, computed once per Washington day."""
        day = to_eastern(self._clock()).date()
        if self._cached is not None and self._cached.day == day:
            return self._cached
        begun = [
            term.start
            for person in self._people.values()
            if person.listed
            for term in person.terms
            if term.start <= day
        ]
        data_congress = congress_for(max(begun)) if begun else None
        calendar = congress_for(day)
        # The data set is behind the calendar when no listed term began in the Congress in session.
        stale = data_congress is not None and data_congress < calendar
        gaps = self._committee_gaps(day, calendar, data_congress, stale)
        self._cached = _Status(day, calendar, data_congress, stale, gaps)
        return self._cached

    @property
    def _day(self) -> date:
        return self._status().day

    # -- construction ----------------------------------------------------------------------------
    @classmethod
    def from_upstream(
        cls,
        current: Sequence[Mapping[str, Any]],
        historical: Sequence[Mapping[str, Any]] = (),
        committees: Sequence[Mapping[str, Any]] = (),
        membership: Mapping[str, Any] | None = None,
        *,
        as_of: str | None = None,
        clock: Callable[[], datetime] = utcnow,
        committee_map: CommitteeMap | None = None,
        source: str | None = BASE_URL,
        fetched_at: str | None = None,
        committees_seen: str | None = None,
    ) -> Roster:
        """A roster from records laid out like the four files of the data set (whole or slimmed
        with :func:`slim_legislator`). ``historical`` is taken as given: :func:`load_roster`
        passes only the legislators who left after :func:`departed_cutoff`. ``committees_seen``:
        see :class:`Roster`. A legislator record that cannot be read is left out and listed in
        :attr:`skipped`; a file that is not a list, and the committee files, are refused whole
        with :class:`LegislatorsError`."""
        people: list[_Person] = []
        skipped: dict[str, list[str]] = {}
        for records, listed, what in ((current, True, FILE_CURRENT), (historical, False, FILE_HISTORICAL)):
            for record in _as_list(records, what):
                try:
                    people.append(_person(record, listed=listed, what=what))
                except LegislatorsError as exc:
                    skipped.setdefault(what, []).append(str(exc))
        known = _committees(committees)
        return cls(
            people,
            seats=_seats(membership or {}, known),
            committees=known,
            as_of=as_of,
            clock=clock,
            committee_map=committee_map,
            source=source,
            fetched_at=fetched_at,
            committees_seen=committees_seen,
            skipped=skipped,
        )

    @classmethod
    def from_members(
        cls,
        members: Iterable[Member],
        *,
        terms: Mapping[str, Sequence[Term]] | None = None,
        congress: int | None = None,
        as_of: str | None = None,
        has_committees: bool = True,
        clock: Callable[[], datetime] = utcnow,
        committee_map: CommitteeMap | None = None,
    ) -> Roster:
        """A roster from plain :class:`Member` records, for tests and callers that hold their
        own data. Each member is in office in the seat given, with no start or end, unless
        ``terms`` lists their terms by bioguide id (which is how a former member is modelled).
        Committee seats are taken from ``Member.seats`` as they are."""
        people = []
        seats: dict[str, tuple[Seat, ...]] = {}
        for member in members:
            own = tuple((terms or {}).get(member.bioguide) or ())
            if not own:
                district = None
                if member.chamber == CHAMBER_HOUSE:  # ASCII digits only: isdigit() also passes '²'
                    text = member.district or ""
                    district = int(text) if re.fullmatch(r"[0-9]{1,3}", text) else 0
                party = {letter: name for name, letter in _PARTY_LETTERS.items()}.get(
                    member.party or "", member.party
                )
                own = (Term(member.chamber, member.state, date.min, date.max, district, party),)
            surname = _name_tokens(member.last)
            given = set(_name_tokens(member.first)) | {
                tok for tok in _name_tokens(member.name) if tok not in surname
            }
            people.append(
                _Person(
                    bioguide=member.bioguide,
                    first=member.first,
                    last=member.last,
                    name=member.name,
                    terms=own,
                    listed=True,
                    surnames=(surname,),
                    given=frozenset(given),
                    roles=(_Role(member.leadership, member.chamber, date.min, None),)
                    if member.leadership
                    else (),
                    aliases=_GIVEN_ALIASES.get(member.bioguide, frozenset()),
                )
            )
            seats[member.bioguide] = member.seats
        return cls(
            people,
            seats=seats,
            congress=congress,
            as_of=as_of,
            clock=clock,
            committee_map=committee_map,
            source="records",
            committees_published=has_committees,
        )

    # -- lookups ---------------------------------------------------------------------------------
    def get(self, bioguide: str) -> Member | None:
        """The member with this id as of the snapshot, or ``None`` (also for somebody who left)."""
        person = self._people.get(bioguide)
        if person is None or not person.listed:
            return None
        return self._member(person, self._reference_term(person), self._day)

    def members(self) -> list[Member]:
        """Everyone in office as of the snapshot: the people the data set lists as serving, each
        with the seat they hold that day (their last seat while a new term is not published)."""
        return [
            self._member(person, self._reference_term(person), self._day)
            for person in self._people.values()
            if person.listed
        ]

    def in_office(self, bioguide: str, day: date | str) -> bool:
        """True when that legislator held a seat in either chamber on that day, by the terms the
        data set publishes (the first and the last day of a term both count). False for an id
        the roster does not know. Raises ValueError when ``day`` is not a date."""
        when = day if isinstance(day, date) else parse_date(day)
        if when is None:
            raise ValueError(f"not a date: {day!r}")
        person = self._people.get(bioguide)
        return person is not None and person.term_on(when) is not None

    # -- who filed this report -------------------------------------------------------------------
    def match(self, ref: ReportRef, report: PtrReport | None = None) -> MemberMatch:
        """Who filed this report. Uses the chamber (``ref.source``), the names and, for the House,
        the state and district printed by the source, as of ``ref.filing_date`` (today, in
        Washington, when the reference has no date).

        House: the seat first. The legislator holding the printed state and district that day
        is the filer when the surname fits and the first name does not contradict it. When the
        seat belongs to somebody else, the House members of that state in office that day are
        searched by surname and first name; then everybody who ever sat in the House.

        Senate: the search shows no state, so a surname alone is never enough. The senators in
        office that day are searched by surname and first name (the search row, the office
        column and, when given, the report itself); then everybody who ever sat in the Senate.
        House members are not searched: without a state a namesake could not be told apart.

        ``sitting`` and ``former`` are decided by the published terms on the filing date. An
        ``unknown`` answer also names the records left out as unreadable (:attr:`skipped`), as the
        filer may be one of them.
        """
        day = parse_date(ref.filing_date) or to_eastern(self._clock()).date()
        if ref.source == SRC_HOUSE:
            found = self._match_house(_house_filer(ref, report), _parse_seat(ref.state_district), ref, day)
        elif ref.source == SRC_SENATE:
            found = self._match_senate(_senate_filer(ref, report), day)
        else:
            return MemberMatch(
                MATCH_UNKNOWN, None, f"reports from source '{ref.source}' are not matched to legislators"
            )
        left_out = self._left_out()
        if found.status == MATCH_UNKNOWN and left_out:
            found = replace(found, how=f"{found.how} {left_out}: the filer may be among them.")
        return found

    def _left_out(self) -> str:
        """One sentence on the records left out as unreadable, or "" when there are none."""
        records = [message for found in self._skipped.values() for message in found]
        if not records:
            return ""
        shown = "; ".join(records[:3]) + ("; ..." if len(records) > 3 else "")
        many = len(records) != 1
        return (
            f"The data set has {len(records)} legislator record{'s' if many else ''} that cannot be read "
            f"and {'are' if many else 'is'} left out of the roster ({shown})"
        )

    def _match_house(
        self, filer: _Filer, seat: tuple[str, int] | None, ref: ReportRef, day: date
    ) -> MemberMatch:
        if not filer.surname:
            return MemberMatch(MATCH_UNKNOWN, None, "the report reference carries no last name")
        rules: tuple[str, ...] = ()
        lead = ""
        if seat is None:
            rules = (RULE_NO_SEAT,)
            lead = f"The report prints no usable state and district ({ref.state_district!r}). "
        else:
            label = f"{seat[0]}-{_district_text(seat[1])}"
            holders = [person for person, term in self._by_seat.get(seat, ()) if term.covers(day)]
            fits = [fit for person in holders if (fit := _fit(filer, person)) is not None]
            agreeing = _narrow([fit for fit in fits if not fit.contradicted])
            if len(agreeing) == 1:
                fit = agreeing[0]
                rivals = self._seat_rivals(seat, fit, filer)
                if rivals:
                    names = ", ".join(rival.person.name for rival in rivals)
                    how = (
                        f"House seat {label} was held on {day} by {fit.person.name}, but {names} also held it "
                        f"and fits '{filer.shown}' at least as well; the report does not tell them apart."
                    )
                    return MemberMatch(MATCH_AMBIGUOUS, None, how)
                how = (
                    f"House seat {label} was held on {day} by {fit.person.name}; "
                    f"{_surname_words(fit, filer)}{_seat_given_words(fit, filer)}."
                )
                return self._found(fit.person, day, CHAMBER_HOUSE, how, _seat_rules(fit))
            if len(agreeing) > 1:
                names = " and ".join(fit.person.name for fit in agreeing)
                how = (
                    f"House seat {label} changed hands on {day}: {names} both held it that day "
                    f"and both fit '{filer.shown}'."
                )
                return MemberMatch(MATCH_AMBIGUOUS, None, how)
            if not holders:
                # Nobody holds the seat that day by the published terms. When its last holder is
                # still listed as serving, the data set has not published their next term yet (a
                # new Congress): the seat still identifies them, and _found marks it provisional.
                ended = [(person, term) for person, term in self._by_seat.get(seat, ()) if term.end < day]
                last_end = max((term.end for _person, term in ended), default=None)
                last = {
                    person.bioguide: person
                    for person, term in ended
                    if term.end == last_end and person.listed
                }
                waiting = [
                    fit
                    for person in last.values()
                    if (fit := _fit(filer, person)) is not None and not fit.contradicted
                ]
                if len(waiting) == 1 and not self._seat_rivals(seat, waiting[0], filer):
                    fit = waiting[0]
                    how = (
                        f"House seat {label} was last held, until {last_end}, by {fit.person.name}; "
                        f"{_surname_words(fit, filer)}{_seat_given_words(fit, filer)}."
                    )
                    return self._found(fit.person, day, CHAMBER_HOUSE, how, _seat_rules(fit))
            if not fits:
                named_otherwise = _seat_names(filer, holders)
                if len(named_otherwise) == 1:
                    person, rule, words = named_otherwise[0]
                    how = f"House seat {label} was held on {day} by {person.name}; {words}."
                    return self._found(person, day, CHAMBER_HOUSE, how, (rule,))
            rules = (RULE_SEAT_MISMATCH,)
            if fits:
                lead = (
                    f"House seat {label} was held on {day} by {fits[0].person.name}, whose surname fits "
                    f"but whose first name does not fit '{_quote(filer.given)}'. "
                )
            elif holders:
                lead = (
                    f"The report prints {label}, held on {day} by {holders[0].name}, "
                    f"whose surname does not fit '{_quote(filer.surname)}'. "
                )
            else:
                lead = f"The report prints {label}, which nobody held on {day}. "

        # By name among the House members in office that day (of the printed state, when printed).
        serving = [
            person
            for person in self._people.values()
            if any(
                term.chamber == CHAMBER_HOUSE and term.covers(day) and (seat is None or term.state == seat[0])
                for term in person.terms
            )
        ]
        named = _confirmed([fit for person in serving if (fit := _fit(filer, person)) is not None])
        if len(named) == 1:
            fit = named[0]
            term = fit.person.term_on(day, CHAMBER_HOUSE)
            how = (
                f"{lead}By name the filer is {fit.person.name} ({_given_words(fit, filer)}), "
                f"who held {_seat_text(term)} that day"
            )
            if seat is not None:
                past = [t for p, t in self._by_seat.get(seat, ()) if p is fit.person and t.end < day]
                if past:
                    how += f" and held {seat[0]}-{_district_text(seat[1])} until {max(t.end for t in past)}"
            return self._found(fit.person, day, CHAMBER_HOUSE, how + ".", rules + fit.rules)
        if len(named) > 1:
            names = ", ".join(fit.person.name for fit in named)
            return MemberMatch(
                MATCH_AMBIGUOUS, None, f"{lead}By name several House members fit '{filer.shown}': {names}."
            )

        # Everybody who ever sat in the House: former members, and members now in the Senate.
        # Having held the printed seat counts as much as a first name does; a merely similar first
        # name counts only together with the seat.
        ever: list[_Fit] = []
        for person in self._people.values():
            fit = _fit(filer, person)
            if fit is None or not any(term.chamber == CHAMBER_HOUSE for term in person.terms):
                continue
            held = seat is not None and any(p is person for p, _t in self._by_seat.get(seat, ()))
            same_state = seat is None or any(term.state == seat[0] for term in person.terms)
            if (held and not fit.contradicted) or (fit.given not in (None, "similar") and same_state):
                ever.append(fit)
        ever = _narrow(ever)
        if len(ever) == 1:
            fit = ever[0]
            how = (
                f"{lead}Among everybody who sat in the House, {fit.person.name} fits '{filer.shown}' "
                f"({_given_words(fit, filer)})"
            )
            return self._found(fit.person, day, CHAMBER_HOUSE, how + ".", rules + fit.rules)
        if len(ever) > 1:
            names = ", ".join(fit.person.name for fit in ever)
            how = f"{lead}Several legislators who sat in the House fit '{filer.shown}': {names}."
            return MemberMatch(MATCH_AMBIGUOUS, None, how)
        how = f"{lead}Nobody in the roster who sits or sat in the House fits '{filer.shown}' by surname and first name."
        return MemberMatch(MATCH_UNKNOWN, None, how)

    def _seat_rivals(self, seat: tuple[str, int], fit: _Fit, filer: _Filer) -> list[_Fit]:
        """Other legislators who held ``seat`` at any time and fit the report at least as well as
        its holder on the filing date: a parent and a child, or a spouse succeeding a late spouse,
        can share a seat and a surname, and a former member files reports after leaving."""
        rivals: list[_Fit] = []
        for person, _term in self._by_seat.get(seat, ()):
            if person is fit.person or any(rival.person is person for rival in rivals):
                continue
            other = _fit(filer, person)
            if (
                other is not None
                and not other.contradicted
                and _SURNAME_ORDER[other.surname] <= _SURNAME_ORDER[fit.surname]
                and _GIVEN_ORDER[other.given] <= _GIVEN_ORDER[fit.given]
            ):
                rivals.append(other)
        return rivals

    def _match_senate(self, filer: _Filer, day: date) -> MemberMatch:
        if not filer.surname:
            return MemberMatch(MATCH_UNKNOWN, None, "the report reference carries no last name")
        senators = [
            person
            for person in self._people.values()
            if any(term.chamber == CHAMBER_SENATE for term in person.terms)
        ]
        fits = [fit for person in senators if (fit := _fit(filer, person)) is not None]
        serving = [
            fit
            for fit in fits
            if any(t.chamber == CHAMBER_SENATE and t.covers(day) for t in fit.person.terms)
        ]
        if not filer.given:
            if len(serving) > 1:
                names = ", ".join(fit.person.name for fit in serving)
                how = (
                    f"The source shows no first name for '{filer.shown}' and several senators in office on "
                    f"{day} have that surname: {names}."
                )
                return MemberMatch(MATCH_AMBIGUOUS, None, how)
            how = (
                f"The source shows no first name for '{filer.shown}'; "
                "a surname alone is not accepted for the Senate."
            )
            return MemberMatch(MATCH_UNKNOWN, None, how)
        named = _confirmed(serving)
        if len(named) == 1:
            fit = named[0]
            how = (
                f"Among the senators in office on {day}, {fit.person.name} is the one whose surname and "
                f"first name fit '{filer.shown}' ({_given_words(fit, filer)})."
            )
            return self._found(fit.person, day, CHAMBER_SENATE, how, fit.rules)
        if len(named) > 1:
            names = ", ".join(fit.person.name for fit in named)
            how = (
                f"Several senators in office on {day} fit '{filer.shown}' "
                f"and the first name does not tell them apart: {names}."
            )
            return MemberMatch(MATCH_AMBIGUOUS, None, how)
        lead = ""
        if serving:
            names = ", ".join(fit.person.name for fit in serving)
            lead = (
                f"{names} sat in the Senate on {day} with that surname, but the first name "
                f"'{_quote(filer.given)}' does not confirm {'them' if len(serving) > 1 else 'it'}. "
            )
        others = _confirmed([fit for fit in fits if fit not in serving])
        if len(others) == 1:
            fit = others[0]
            how = (
                f"{lead}Among everybody who sat in the Senate, {fit.person.name} fits '{filer.shown}' "
                f"({_given_words(fit, filer)})"
            )
            return self._found(fit.person, day, CHAMBER_SENATE, how + ".", fit.rules)
        if len(others) > 1:
            names = ", ".join(fit.person.name for fit in others)
            return MemberMatch(
                MATCH_AMBIGUOUS, None, f"{lead}Several former senators fit '{filer.shown}': {names}."
            )
        how = (
            f"{lead}No senator in the roster, in office on {day} or departed, fits '{filer.shown}' by surname "
            "and first name. House members are not searched for a Senate report: it shows no state to confirm them."
        )
        return MemberMatch(MATCH_UNKNOWN, None, how)

    def _found(
        self, person: _Person, day: date, chamber: str, how: str, rules: tuple[str, ...]
    ) -> MemberMatch:
        """Turn an identified legislator into ``sitting`` or ``former`` by their terms on ``day``."""
        term = person.term_on(day, chamber)
        if term is not None:
            if term.chamber != chamber:
                how += f" On {day} they sat in the {term.chamber.title()} ({_seat_text(term)}, since {term.start})."
                rules += (RULE_OTHER_CHAMBER,)
            return MemberMatch(MATCH_SITTING, self._member(person, term, day), how, rules)
        last = person.last_term(day)
        member = self._member(person, last, day)
        if last.start > day:
            how += f" Their first term ({_seat_text(last)}) only started on {last.start}, after {day}."
            return MemberMatch(MATCH_FORMER, member, how, rules)
        how += f" Their last term ({_seat_text(last)}) ended on {last.end}; on {day} they held no seat in Congress"
        provisional = person.listed and all(term.end < day for term in person.terms)
        if provisional:
            how += (
                ". The data set still lists them as serving and has not published a term that covers "
                f"{day}, so this is not confirmed: look again once the roster is refreshed."
            )
        else:
            how += "."
        return MemberMatch(MATCH_FORMER, member, how, rules, provisional)

    # -- committees ------------------------------------------------------------------------------
    def committee_match(
        self, member: Member, *, sector: str | None, sic: str | None = None
    ) -> dict[str, Any]:
        """Whether one of the member's committees oversees ``sector`` (a key of
        :data:`insiderdesk.sectors.SECTORS`).

        Returns the ``committee_match`` block of a signal: ``{"level": "specific" | "broad" | None,
        "committee", "committee_name", "sector", "why", "chair_or_ranking", "title"}``. ``level`` is
        ``None`` (with ``why`` saying so) when the sector is unknown or nothing matches.

        ``sic`` is only used where the map limits a link to part of a sector (civil aircraft
        makers inside "defense and aerospace"); without it such a link does not count. Among the
        seats that cover the sector the answer is: specific before broad, chair or ranking
        member before plain member, a subcommittee before its own full committee, then the
        order of the roster. Which committee covers what is the map's judgement, not computed.

        ``chair_or_ranking`` and ``title`` are those of the chosen seat. A chair or ranking member
        of a subcommittee the map does not list is not counted as one, because the map does not say
        what that subcommittee covers; when the chosen seat is in the same committee and carries no
        such title, ``why`` names the uncounted title.
        """
        label = SECTORS.get(sector or "", sector or "")
        answer: dict[str, Any] = {
            "level": None,
            "committee": None,
            "committee_name": None,
            "sector": label or None,
            "why": "",
            "chair_or_ranking": False,
            "title": None,
        }
        if not sector:
            answer["why"] = (
                "The issuer's sector is not known, so there is nothing to compare committees with."
            )
            return answer
        if sector not in SECTORS:
            answer["why"] = f"'{sector}' is not one of the sectors this tool knows."
            return answer
        gap = self._status().gaps.get(member.chamber)
        if gap:
            answer["why"] = gap
            return answer
        if not member.seats:
            answer["why"] = f"The roster lists no committee seats for {member.name}."
            return answer
        families: dict[str, int] = {}
        found: list[tuple[tuple[int, int, int, int, int], Seat, CommitteeEntry, str]] = []
        committee_map = self._map if self._map is not None else load_committee_map()
        for position, seat in enumerate(member.seats):
            family = families.setdefault(seat.parent or seat.code, position)
            entry = committee_map.get(seat.code)
            why = entry.covers(sector, sic) if entry is not None else None
            if entry is None or why is None:
                continue
            order = (
                0 if entry.level == LEVEL_SPECIFIC else 1,
                0 if _chair_or_ranking(seat.title) else 1,
                family,
                0 if seat.parent else 1,
                position,
            )
            found.append((order, seat, entry, why))
        if not found:
            answer["why"] = (
                f"None of {member.name}'s {len(member.seats)} committee seats has jurisdiction over {label}."
            )
            return answer
        _order, seat, entry, why = min(found, key=lambda item: item[0])
        if not _chair_or_ranking(seat.title):
            # A chair or ranking title on a subcommittee the map does not list is not counted (the
            # map does not say what that subcommittee covers), but the answer names it.
            family = seat.parent or seat.code
            for other in member.seats:
                if (
                    other.parent == family
                    and _chair_or_ranking(other.title)
                    and committee_map.get(other.code) is None
                ):
                    why += (
                        f" {member.name} is also {other.title} of {other.name}, which this map does not list, "
                        "so that title is not counted."
                    )
        answer.update(
            level=entry.level,
            committee=seat.code,
            committee_name=seat.name if seat.name != seat.code else entry.name,
            why=why,
            chair_or_ranking=_chair_or_ranking(seat.title),
            title=seat.title,
        )
        return answer

    def _committee_gaps(
        self, day: date, calendar: int, data_congress: int | None, stale: bool
    ) -> dict[str, str]:
        """Per chamber, the sentence that says why no committee seat can be used on ``day``; a
        chamber with usable assignments, or with no members in the roster, is absent. The
        assignments are unusable when the committee file seats nobody of that chamber, or
        describes the previous Congress: the legislator files are behind the calendar, the
        committee file has not changed since before the Congress in session began, or more than
        :data:`STALE_SEAT_SHARE` of the people it seats do not sit in that chamber (a judgement;
        the share is 0 to 1 percent in the middle of a Congress)."""
        missing = f"Committee assignments for the {_ordinal(calendar)} Congress are not published yet"
        chambers = {
            (person.term_on(day) or person.last_term(day)).chamber
            for person in self._people.values()
            if person.listed
        }
        if self._published is not None:
            return {} if self._published else {chamber: f"{missing}." for chamber in sorted(chambers)}
        gaps: dict[str, str] = {}
        for chamber in (CHAMBER_HOUSE, CHAMBER_SENATE):
            if chamber not in chambers:
                continue
            seated = {
                bioguide
                for bioguide, seats in self._seats.items()
                if any(_seat_chamber(seat.code, self._committees) == chamber for seat in seats)
            }
            if not seated:
                gaps[chamber] = (
                    f"{missing}: the roster's committee file seats nobody in the {chamber.title()}."
                )
            elif stale:
                gaps[chamber] = (
                    f"{missing}: the roster still describes the {_ordinal(data_congress or 0)} Congress."
                )
            elif self._committees_seen is not None and self._committees_seen < congress_start(calendar):
                gaps[chamber] = (
                    f"{missing}: the roster's committee file has not changed since {self._committees_seen}, "
                    f"before the {_ordinal(calendar)} Congress convened on {congress_start(calendar)}."
                )
            else:
                gone = [
                    bioguide
                    for bioguide in seated
                    if (person := self._people.get(bioguide)) is None
                    or not person.listed
                    or (person.term_on(day) or person.last_term(day)).chamber != chamber
                ]
                if len(gone) > STALE_SEAT_SHARE * len(seated):
                    gaps[chamber] = (
                        f"{missing}: {len(gone)} of the {len(seated)} people the committee file seats in the "
                        f"{chamber.title()} no longer sit there, so it still describes the previous Congress."
                    )
        return gaps

    # -- members ---------------------------------------------------------------------------------
    def _reference_term(self, person: _Person) -> Term:
        return person.term_on(self._day) or person.last_term(self._day)

    def _member(self, person: _Person, term: Term, day: date) -> Member:
        """The legislator in the seat of ``term``. Committee seats are those of the snapshot, so
        they are attached only while the person still serves in that chamber; the data set keeps
        no history of committee assignments. Leadership is the post held on ``day``."""
        seats: tuple[Seat, ...] = ()
        if person.listed and self._reference_term(person).chamber == term.chamber:
            seats = tuple(
                seat
                for seat in self._seats.get(person.bioguide, ())
                if _seat_chamber(seat.code, self._committees) in (term.chamber, "joint")
            )
        leadership = next(
            (
                role.title
                for role in person.roles
                if role.chamber == term.chamber
                and _LEADERSHIP_TITLE.match(role.title)
                and role.start <= day
                and (role.end is None or day <= role.end)
            ),
            None,
        )
        return Member(
            bioguide=person.bioguide,
            name=person.name,
            first=person.first,
            last=person.last,
            chamber=term.chamber,
            state=term.state,
            district=_district_text(term.district) if term.chamber == CHAMBER_HOUSE else None,
            party=_PARTY_LETTERS.get(term.party or "", term.party),
            seats=seats,
            leadership=leadership,
        )

    # -- facts -----------------------------------------------------------------------------------
    def describe(self) -> dict[str, Any]:
        """Facts for the terminal and ``insiderdesk doctor``: congress, as_of, counts, source."""
        members = self.members()
        status = self._status()
        stamp = parse_iso(self.as_of)
        age = None if stamp is None else round((self._clock() - stamp).total_seconds() / 3600.0, 2)
        notes = sorted(set(status.gaps.values()))
        left_out = self._left_out()
        if left_out:
            notes.append(f"{left_out}.")
        if status.stale:
            notes.append(
                f"The data set's terms stop in the {_ordinal(status.data_congress or 0)} Congress; the "
                f"{_ordinal(status.calendar)} began on {congress_start(status.calendar)}. Members whose new "
                "term is not published yet match as former (provisional)."
            )
        return {
            "congress": self.congress,
            "calendar_congress": status.calendar,
            "stale": status.stale,
            "as_of": self.as_of,
            "fetched_at": self._fetched_at,
            "age_hours": age,
            "members": len(members),
            "house": sum(1 for member in members if member.chamber == CHAMBER_HOUSE),
            "senate": sum(1 for member in members if member.chamber == CHAMBER_SENATE),
            "departed": sum(1 for person in self._people.values() if not person.listed),
            "committees": len(self._committees),
            "with_committees": sum(1 for member in members if member.seats),
            "has_committees": self.has_committees,
            "source": self._source,
            "skipped": [message for found in self._skipped.values() for message in found],
            "notes": notes,
        }


def _as_list(value: Any, what: str) -> Sequence[Any]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise LegislatorsError(f"{what}: not a list")
    return value


def _surname_words(fit: _Fit, filer: _Filer) -> str:
    published = _quote(fit.person.surnames[0])
    if fit.surname == "exact":
        return "the surname on the report is the same"
    if fit.surname == "alternate":
        return (
            f"the report's surname '{_quote(filer.surname)}' is the one in their official full name "
            f"or a former name (published surname: '{published}')"
        )
    if fit.surname == "split":
        return f"the report splits the double surname '{published}' across its Last and First fields"
    return f"the report's surname '{_quote(filer.surname)}' is one part of the double surname '{published}'"


def _given_words(fit: _Fit, filer: _Filer) -> str:
    words = {
        "equal": "first name the same",
        "prefix": "first name is a short form",
        "nickname": "first name is a known diminutive",
        "alias": "first name from the alias table",
        "similar": "first name close to a published one",
    }.get(fit.given or "", "no first name to compare")
    surname = "" if fit.surname == "exact" else f"; {_surname_words(fit, filer)}"
    return f"'{_quote(filer.given)}': {words}{surname}"


def _seat_rules(fit: _Fit) -> tuple[str, ...]:
    """On the seat path the first name only has to not contradict, so a short form, diminutive or
    similar first name adds no rule; an alias is still named, because the table was needed."""
    weak = (RULE_GIVEN_PREFIX, RULE_GIVEN_NICKNAME, RULE_GIVEN_SIMILAR)
    return tuple(rule for rule in fit.rules if rule not in weak)


def _seat_given_words(fit: _Fit, filer: _Filer) -> str:
    """The clause of a seat match that says how the first name was checked, when not equal."""
    if fit.given == "equal" or not filer.given:
        return ""
    words = {
        "prefix": "a short form of one of their published given names",
        "nickname": "a known diminutive of one of their published given names",
        "alias": "in the alias table for them",
        "similar": "close to one of their published given names (it does not contradict them)",
    }.get(fit.given or "", "an initial that agrees with their published given names")
    return f"; the first name '{_quote(filer.given)}' is {words}"


def _seat_names(filer: _Filer, holders: Iterable[_Person]) -> list[tuple[_Person, str, str]]:
    """Holders of the printed seat whom the report names in a form the surname test misses: the
    First field ends with their surname and starts with their first name (the Last field then
    shows another name, such as a married name), or every word printed, at least two, is one of
    their published names ("Amata, Aumua" for Aumua Amata Coleman Radewagen). Only the holder of
    the printed seat on the filing date is ever accepted this way."""
    found: list[tuple[_Person, str, str]] = []
    for person in holders:
        for form in person.surnames:
            size = len(form)
            if size and len(filer.given) > size and filer.given[-size:] == form:
                if _given_kind(filer.given[:-size], person.given, person.aliases) not in (None, "similar"):
                    words = (
                        f"the report's First field '{_quote(filer.given)}' ends with their surname and starts with "
                        f"their first name; its Last field '{_quote(filer.surname)}' is not a published name of theirs"
                    )
                    found.append((person, RULE_SURNAME_IN_FIRST, words))
                    break
        else:
            printed = [tok for tok in (*filer.surname, *filer.given) if len(tok) > 1]
            known = person.given | {tok for form in person.surnames for tok in form}
            if len(printed) >= 2 and all(tok in known for tok in printed):
                words = (
                    f"every word of '{filer.shown}' is one of their published names "
                    f"('{person.name}'), printed in another order"
                )
                found.append((person, RULE_NAME_WORDS, words))
    return found


# --- loading and keeping the snapshot --------------------------------------------------------
def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _last_end(record: Any) -> str:
    """The latest term end printed in a legislator record, as text; "" when none can be read."""
    terms = record.get("terms") if isinstance(record, Mapping) else None
    if not isinstance(terms, list):
        return ""
    return max((str(term.get("end") or "") for term in terms if isinstance(term, Mapping)), default="")


def _check_readable(roster: Roster, current: Sequence[Any], departed: Sequence[Any]) -> None:
    """Refuse a refresh whose legislator files are implausible: fewer than
    :data:`MIN_PLAUSIBLE_LEGISLATORS` legislators in office can be read, or more than
    :data:`MAX_UNREADABLE_SHARE` of the records of either list cannot."""
    serving = len(roster.members())
    unreadable = roster.skipped
    if serving < MIN_PLAUSIBLE_LEGISLATORS:
        more = len(unreadable.get(FILE_CURRENT, ()))
        raise LegislatorsError(
            f"{FILE_CURRENT} lists {serving} legislators; fewer than {MIN_PLAUSIBLE_LEGISLATORS} is refused"
            + (f" ({more} more records cannot be read)" if more else "")
        )
    for name, records in ((FILE_CURRENT, current), (FILE_HISTORICAL, departed)):
        found = unreadable.get(name, ())
        if len(found) > MAX_UNREADABLE_SHARE * len(records):
            raise LegislatorsError(
                f"{len(found)} of the {len(records)} legislator records of {name} cannot be read; more than "
                f"{MAX_UNREADABLE_SHARE:.0%} is refused (the first: {found[0]})"
            )


def _roster_from_snapshot(
    snapshot: Mapping[str, Any], *, as_of: str | None, fetched_at: str | None, clock: Callable[[], datetime]
) -> Roster:
    return Roster.from_upstream(
        snapshot["current"],
        snapshot["departed"],
        snapshot["committees"],
        snapshot["membership"],
        as_of=as_of,
        clock=clock,
        fetched_at=fetched_at,
        committees_seen=snapshot.get("membership_seen"),
    )


def _stored(store: Store) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The stored snapshot and its summary, or None when there is none this version can read."""
    snapshot = store.kv_get(KV_SNAPSHOT)
    if not isinstance(snapshot, dict) or snapshot.get("v") != SNAPSHOT_VERSION:
        return None
    if not all(key in snapshot for key in ("current", "departed", "committees", "membership", "files")):
        return None
    meta = store.kv_get(KV_META)
    if not isinstance(meta, dict) or meta.get("snapshot") != snapshot.get("id"):
        # The summary is written after the snapshot; one from another snapshot is not trusted.
        meta = {"snapshot": snapshot.get("id"), "fetched_at": snapshot.get("fetched_at")}
    return snapshot, meta


async def _get(http: Http, url: str, *, conditional: bool) -> Any:
    """One file of the data set. Redirects are followed by hand, and only to ALLOWED_HOSTS."""
    target = url
    for _hop in range(MAX_REDIRECTS + 1):
        response = await http.get(target, conditional=conditional and target == url, follow_redirects=False)
        if response.not_modified or response.status == 200:
            return response
        location = response.headers.get("Location")
        if response.status not in (301, 302, 303, 307, 308) or not location:
            raise LegislatorsError(f"{url} answered HTTP {response.status}")
        target = urljoin(target, location)
        parts = urlsplit(target)
        if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS:
            raise LegislatorsError(f"{url} redirects to {parts.hostname or target}, which is not followed")
    raise LegislatorsError(f"{url} redirects more than {MAX_REDIRECTS} times")


def _same_validators(cached: Mapping[str, Any] | None, kept: Mapping[str, Any] | None) -> bool:
    """Whether the validators Http keeps for a file (``store.cache_validators``) are the ones the
    stored snapshot recorded with that file's content: the same ETag and the same Last-Modified.
    A file that was sent with neither has nothing to compare, and so never matches."""
    if not cached or not kept:
        return False
    pair = (cached.get("etag"), cached.get("last_modified"))
    return any(pair) and pair == (kept.get("etag"), kept.get("last_modified"))


async def _refresh(
    http: Http,
    store: Store,
    stored: tuple[dict[str, Any], dict[str, Any]] | None,
    stamp: datetime,
    clock: Callable[[], datetime],
) -> Roster:
    """Fetch the four files, build the new snapshot and store it. Nothing is written before all
    four files are in hand and the roster they describe has been built; any failure, including
    files that cannot be read, raises :class:`LegislatorsError` or :class:`HTTPError`.

    A 304 is trusted only for a file whose validators, as Http keeps them, are the ones the stored
    snapshot recorded with its content (:func:`_same_validators`). Http records the validators of a
    file as soon as it comes back in full, before the snapshot is written, so a refresh that stopped
    in between (an error, a task cancelled at shutdown, a killed process) leaves validators that the
    stored snapshot does not have. Such a file is asked for again without them, and a 304 can never
    pair the stored copy of one file with new copies of the others."""
    old = stored[0] if stored else None
    old_files = (old or {}).get("files") or {}
    parts: dict[str, Any] = {}
    files: dict[str, dict[str, Any]] = {}
    today = to_eastern(stamp).date()
    try:
        for name in SOURCE_FILES:
            url = BASE_URL + name
            kept = old_files.get(name) if old is not None else None
            if not _same_validators(store.cache_validators(url), kept):
                # Asking without validators still records the new ones with the download.
                store.cache_forget(url)
                kept = None
            response = await _get(http, url, conditional=True)
            if response.not_modified:
                if kept is None:
                    raise LegislatorsError(
                        f"{url} answered 304 Not Modified although no copy is stored with the validators sent"
                    )
                files[name] = dict(kept)
                continue
            try:
                parts[name] = json.loads(response.content)
            except (ValueError, RecursionError) as exc:  # RecursionError: nested too deeply
                raise LegislatorsError(f"{url} did not send JSON: {exc}") from exc
            files[name] = {
                "sha256": hashlib.sha256(response.content).hexdigest(),
                "bytes": len(response.content),
                "etag": response.headers.get("ETag"),
                "last_modified": response.headers.get("Last-Modified"),
            }

        cutoff = departed_cutoff(today).isoformat()
        if FILE_CURRENT in parts:
            current = [slim_legislator(record) for record in _as_list(parts[FILE_CURRENT], FILE_CURRENT)]
        else:
            current = old["current"]
        if FILE_HISTORICAL in parts:
            departed = [
                slim_legislator(record)
                for record in _as_list(parts[FILE_HISTORICAL], FILE_HISTORICAL)
                if isinstance(record, Mapping) and _last_end(record) >= cutoff
            ]
        else:
            departed = [record for record in old["departed"] if _last_end(record) >= cutoff]
        listed = {_bioguide_of(record) for record in current + departed}
        if old is not None:
            # Nobody vanishes: a legislator the new files no longer carry (the two lists are
            # published separately) stays as departed with the stored record.
            departed += [
                record
                for record in old["current"] + old["departed"]
                if _bioguide_of(record) not in listed and _last_end(record) >= cutoff
            ]
        if FILE_COMMITTEES in parts:
            committees = [
                _slim_committee(record) for record in _as_list(parts[FILE_COMMITTEES], FILE_COMMITTEES)
            ]
        else:
            committees = old["committees"]
        if FILE_MEMBERSHIP in parts:
            if not isinstance(parts[FILE_MEMBERSHIP], Mapping):
                raise LegislatorsError(f"{FILE_MEMBERSHIP}: not an object")
            membership = _slim_membership(parts[FILE_MEMBERSHIP])
        else:
            membership = old["membership"]
        content = {
            "current": current,
            "departed": departed,
            "committees": committees,
            "membership": membership,
        }
        identity = _digest(content)
        as_of = iso(stamp)
        changed = old is None or old.get("id") != identity
        fetched_at = as_of if changed else (stored[1].get("fetched_at") if stored else as_of)
        # When the committee file's content was first seen: a file unchanged since before the
        # Congress in session began describes the previous one (see Roster).
        seen = old.get("membership_seen") if old is not None and old["membership"] == membership else as_of
        snapshot = {
            "v": SNAPSHOT_VERSION,
            "id": identity,
            "fetched_at": fetched_at,
            "membership_seen": seen,
            "files": files,
            **content,
        }
        roster = _roster_from_snapshot(snapshot, as_of=as_of, fetched_at=fetched_at, clock=clock)
        _check_readable(roster, current, departed)
        facts = roster.describe()
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise LegislatorsError(
            f"the files of {BASE_URL} could not be read: {type(exc).__name__}: {exc}"
        ) from exc

    if changed or files != old_files:
        # A file can come back in full with content that slims to the stored records (a field this
        # module does not keep changed): its new validators are stored with the snapshot, or the
        # next refresh could not trust a 304 for it and would download it again.
        store.kv_set(KV_SNAPSHOT, snapshot)
    if changed or (stored is not None and stored[1].get("published") != identity):
        store.replace_members([_member_row(member) for member in roster.members()])
    store.kv_set(
        KV_META,
        {
            "v": SNAPSHOT_VERSION,
            "snapshot": identity,
            "published": identity,
            "fetched_at": fetched_at,
            "checked_at": as_of,
            "source": BASE_URL,
            "congress": roster.congress,
            "has_committees": roster.has_committees,
            "files": files,
            "counts": {
                key: facts[key] for key in ("members", "house", "senate", "departed", "with_committees")
            },
            "skipped": facts["skipped"],
        },
    )
    if facts["skipped"]:
        log.warning(
            "%d legislator records of %s cannot be read and are left out of the roster: %s",
            len(facts["skipped"]),
            BASE_URL,
            "; ".join(facts["skipped"]),
        )
    return roster


def _member_row(member: Member) -> dict[str, Any]:
    """One row of the ``members`` table (a view for the terminal; the roster is rebuilt from kv)."""
    return {
        "bioguide": member.bioguide,
        "name": member.name,
        "chamber": member.chamber,
        "state": member.state,
        "district": member.district,
        "party": member.party,
        "committees": member.committee_codes(),
        "details": {
            "first": member.first,
            "last": member.last,
            "role": member.role,
            "leadership": member.leadership,
            "seats": [
                {
                    "code": seat.code,
                    "name": seat.name,
                    "title": seat.title,
                    "side": seat.side,
                    "rank": seat.rank,
                }
                for seat in member.seats
            ],
        },
    }


async def load_roster(
    http: Http,
    store: Store,
    *,
    now: Callable[[], datetime] = utcnow,
    max_age_hours: float = 24.0,
) -> Roster:
    """The current roster: refreshed from the data source when the stored snapshot is older than
    ``max_age_hours``, otherwise (or when the refresh fails) rebuilt from the stored snapshot.

    A refresh asks for the four files with conditional requests and replaces the snapshot only
    when all four are in hand; a failure of any of them leaves the stored snapshot untouched,
    logs one warning and returns that snapshot. With nothing stored, a failure raises
    :class:`LegislatorsError`. ``Roster.as_of`` is the last time the source confirmed the
    content (a download or a 304), so an old ``as_of`` means refreshes are failing.

    A legislator record that cannot be read does not fail the refresh: it is left out of the
    roster, named in ``Roster.skipped`` and ``describe()``, and logged as a warning; the files are
    refused only when they are implausible as a whole (:func:`_check_readable`).
    """
    stamp = now()
    stored = _stored(store)
    if stored is not None:
        snapshot, meta = stored
        checked = parse_iso(meta.get("checked_at"))
        if checked is not None and timedelta(0) <= stamp - checked <= timedelta(hours=max_age_hours):
            return _roster_from_snapshot(
                snapshot, as_of=meta.get("checked_at"), fetched_at=meta.get("fetched_at"), clock=now
            )
    try:
        return await _refresh(http, store, stored, stamp, now)
    except (HTTPError, LegislatorsError) as exc:
        if stored is None:
            raise LegislatorsError(
                f"The roster of Congress could not be loaded from {BASE_URL} and no earlier copy is stored: {exc}"
            ) from exc
        snapshot, meta = stored
        as_of = meta.get("checked_at") or meta.get("fetched_at")
        log.warning("roster refresh from %s failed (%s); using the snapshot of %s", BASE_URL, exc, as_of)
        return _roster_from_snapshot(snapshot, as_of=as_of, fetched_at=meta.get("fetched_at"), clock=now)
