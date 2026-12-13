"""FORM 4 WATCH's hard filter: which rows of a Form 4 are open-market insider purchases.

``evaluate`` turns a parsed ownership document into the records the rest of the desk works with:
a :class:`~insiderdesk.models.Filing` whose every row carries a disposition and, when a row dies, a
reason from ``models.KILL_REASONS``; plus an ``insider_buy`` :class:`~insiderdesk.models.Signal`
when at least one row survives. It is pure: no I/O, no clock, no network.

Row verdicts, first match wins (the table in docs/ARCHITECTURE.md):

==  =========================================================  ==========================
a   row of the derivative table, whatever its code              ``f4_derivative``
b   code A / S / M, X, C, O / F / G / anything else but P       ``f4_grant_award`` ...
c   code P reported as disposed (D)                             ``f4_disposition``
d   code P made under a Rule 10b5-1 plan                        ``f4_plan_10b5_1``
e   code P whose footnotes state it was not an open-market buy  ``f4_not_open_market``
f   code P without a usable share count or price                ``f4_no_price``
g   a 4/A repeating a purchase that is already stored           ``f4_amendment_duplicate``
h   what is left is a valid purchase: kept when the filing's valid purchases total at least
    ``min_usd``, otherwise ``f4_below_threshold``
==  =========================================================  ==========================

What is verified and what is not: the transaction codes and the meaning of the 10b5-1 box are
written from the Form 4 general instructions; the wording filers use in footnotes is not
standardised, so rules d and e read free text with the patterns collected under "Text patterns"
below. Those patterns are judgement calls. They were written against invented sentences in the
style of real footnotes and then run over the footnotes and remarks of the 18 real EDGAR ownership
documents under tests/fixtures/sec/real (none was misread); that is a spot check, not a corpus.
Every number this module produces is copied from the document or computed from it.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from .models import (
    BOT_FORM4,
    DIR_BUY,
    DIR_OTHER,
    DIR_SELL,
    KEPT,
    KILLED,
    KIND_INSIDER_BUY,
    SRC_FORM4,
    Filing,
    Signal,
    Transaction,
)
from .sectors import sector_for_sic
from .sources.form4_xml import (
    TABLE_NON_DERIVATIVE,
    Form4Doc,
    Form4Error,
    Form4Row,
    ReportingOwner,
    best_role,
    footnote_text,
    is_entity_name,
    role_title,
)
from .timeutil import business_days_between, parse_date, parse_iso, to_eastern

__all__ = [
    "Evaluation",
    "Form4Context",
    "TextFinding",
    "evaluate",
    "not_open_market",
    "plan_10b5_1",
    "purchase_signature",
    "says_open_market",
    "says_price_range",
]

# --- kill reasons (labels live in models.KILL_REASONS) ----------------------------------------------
F4_DERIVATIVE = "f4_derivative"
F4_GRANT_AWARD = "f4_grant_award"
F4_SALE = "f4_sale"
F4_OPTION_EXERCISE = "f4_option_exercise"
F4_TAX_WITHHOLDING = "f4_tax_withholding"
F4_GIFT = "f4_gift"
F4_OTHER_CODE = "f4_other_code"
F4_DISPOSITION = "f4_disposition"
F4_PLAN_10B5_1 = "f4_plan_10b5_1"
F4_NOT_OPEN_MARKET = "f4_not_open_market"
F4_NO_PRICE = "f4_no_price"
F4_AMENDMENT_DUPLICATE = "f4_amendment_duplicate"
F4_BELOW_THRESHOLD = "f4_below_threshold"
F4_NO_TRANSACTIONS = "f4_no_transactions"

CODE_REASONS: dict[str, str] = {
    "A": F4_GRANT_AWARD,
    "S": F4_SALE,
    "M": F4_OPTION_EXERCISE,
    "X": F4_OPTION_EXERCISE,
    "C": F4_OPTION_EXERCISE,
    "O": F4_OPTION_EXERCISE,
    "F": F4_TAX_WITHHOLDING,
    "G": F4_GIFT,
}
# When no row is kept and the filing had a code-P row, the filing's reason is the one that
# explains what happened to the purchase, in this order.
PURCHASE_REASON_PRIORITY: tuple[str, ...] = (
    F4_BELOW_THRESHOLD,
    F4_PLAN_10B5_1,
    F4_NOT_OPEN_MARKET,
    F4_NO_PRICE,
    F4_AMENDMENT_DUPLICATE,
    F4_DISPOSITION,
)

FLAG_OFFERING_HINT = "offering_hint"
FLAG_PLAN_HINT = "plan_hint"
FLAG_PRICE_RANGE = "price_range"
FLAG_INDIRECT = "indirect"

LATE_AFTER_BUSINESS_DAYS = 2  # Section 16(a): due before the end of the second business day
FORM_TYPES = ("4", "4/A")

PurchaseSignature = tuple[str, "str | None", int, float]


# --- inputs and outputs -----------------------------------------------------------------------------
@dataclass(frozen=True)
class Form4Context:
    """What the feed knows about a filing that the ownership document itself does not say."""

    accession: str
    index_url: str
    accepted_at: str | None  # EDGAR acceptance time, UTC ISO
    filed_date: str | None  # YYYY-MM-DD, EDGAR's filing date
    form_type: str  # "4" | "4/A"
    is_backfill: bool = False
    sic: str | None = None
    sector: str | None = None
    # Signatures of purchases already stored for this issuer; only used to recognise an amendment
    # that repeats them.
    known_purchases: frozenset[PurchaseSignature] = frozenset()


@dataclass
class Evaluation:
    filing: Filing
    signal: Signal | None
    # At least one row is a genuine open-market purchase (kept, or only below the threshold):
    # cluster evidence for the issuer changed and earlier signals deserve a re-score.
    has_valid_purchase: bool
    purchase_signatures: list[PurchaseSignature]


def purchase_signature(owner_cik: str, row: Form4Row | Mapping[str, Any]) -> PurchaseSignature:
    """``(owner CIK, transaction date, round(shares), round(price, 4))``: identifies a purchase
    across an original filing and its amendments.

    ``row`` is a parsed :class:`Form4Row` or a stored transaction row (anything indexable by
    ``tx_date``, ``shares`` and ``price``), so the same function builds
    ``Form4Context.known_purchases`` from the store and checks an amendment against it.
    """
    if isinstance(row, Form4Row):
        tx_date, shares, price = row.tx_date, row.shares, row.price
    else:
        tx_date, shares, price = row["tx_date"], row["shares"], row["price"]
    return (owner_cik, tx_date, int(round(float(shares or 0.0))), round(float(price or 0.0), 4))


# ====================================================================================================
# Text patterns. Everything rules d and e read out of footnotes and remarks is defined here.
#
# Texts are lower-cased, dashes and quotes are unified, and each text is cut into sentences (at
# ". ", ";", "!", "?" and between footnotes). A sentence is a STATEMENT about the purchase only
# when an action word is tied to the 10b5-1 plan, or to a venue that is not the open market, by a
# linking word, and nothing negates it or moves it to another time or person. Every other use of
# the vocabulary is a MENTION. A statement kills the row; a mention only raises a caution flag
# (``plan_hint`` / ``offering_hint``), which costs points in CONVERGENCE.
#
#   Rule d, statement (kills)                               | mention (plan_hint)
#   --------------------------------------------------------|------------------------------------------
#   The purchases reported in this Form 4 were effected     | This purchase was not made pursuant to a
#     pursuant to a Rule 10b5-1 trading plan adopted ...    |   Rule 10b5-1 trading plan.
#   Purchased under 10b5-1 plan.                            | No 10b5-1 plan was in effect.
#   Purchases were made pursuant to a written plan intended | The reporting person adopted a Rule 10b5-1
#     to satisfy ... Rule 10b5-1(c).                        |   plan on March 1 covering future sales.
#   Pursuant to a 10b5-1 plan, the broker purchased ...     | The sales reported above were effected
#   ... a 10b5-1 plan under which the shares were purchased |   pursuant to a 10b5-1 plan. (about sales)
#   10b5-1 plan purchase.                                   | ... a plan not intended to qualify under
#                                                           |   Rule 10b5-1.
#                                                           | Includes shares purchased under a 10b5-1
#                                                           |   plan. (describes the holding)
#   Spellings read as the rule: 10b5-1, 10b5-1(c), 10b-5-1, 10b5 1, 10(b)5-1, with any dash.
#   "Rule 10b-5" on its own is the anti-fraud rule and is not matched.
#
#   Rule e, statement (kills)                               | mention (offering_hint)
#   --------------------------------------------------------|------------------------------------------
#   Purchased in the Issuer's underwritten public offering. | Following the issuer's public offering in
#   Acquired in a private placement.                        |   March, the reporting person purchased
#   The transaction was a private placement.                |   these shares in the open market.
#   Acquired pursuant to a Securities Purchase Agreement.   | The reporting person previously acquired
#   Shares purchased directly from the Issuer.              |   shares in the issuer's IPO.
#   Purchased from the underwriters in the IPO.             | PIPE transaction. (no action word)
#   Acquired through the dividend reinvestment plan.        | This purchase was not part of the
#   Purchased under the Employee Stock Purchase Plan.       |   Issuer's concurrent offering.
#   Purchased through the reporting person's 401(k) plan.   | Includes 250 shares acquired under the
#   Purchased through the directed share program.           |   ESPP. (describes the holding)
#   Acquired upon conversion of Series A Preferred Stock.   | The purchase price equals the public
#   Acquired in a privately negotiated transaction.         |   offering price. (a price, not a venue)
#   Purchased in the Issuer's at-the-market offering.       | Purchased in the open market following
#                                                           |   the Issuer's at-the-market offering.
#
# What blocks a statement (the sentence is then only a mention):
#   * a negation anywhere before the plan or venue: not, no, never, neither, nor, none, non-,
#     without, except, other than, rather than, outside, ...;
#   * a word before the action that moves it to another time or person: previously, prior, had,
#     will be, may be, to be, intends, expects, future, if, who, ...;
#   * a word that makes the sentence a description of a holding: includes, including, excludes,
#     consists of, of which;
#   * for rule d, a sentence that is about sales: "the sales were made pursuant to ...";
#   * for rule e, anything between the action and the venue that starts another clause (but,
#     while, ", and"), names a market (market, exchange, Nasdaq, NYSE) or is about how the purchase
#     was paid for (with, using, loan, borrowed, proceeds); and a venue word that is really a
#     price or a date ("offering price", "exercise price", "conversion date"). An "offering
#     circular" or "offering memorandum" is not excluded: a purchase made pursuant to one is a
#     purchase in that offering.
#
# Three further guards on rule e:
#   * A row whose footnotes (or the remarks) say "open market" without negating it is never killed
#     by rule e; contradictory wording is left to the flag.
#   * Only footnotes attached to the transaction side of the row (title, date, code, shares, price)
#     can kill. A footnote attached to the amount-owned or ownership-form column describes the
#     holding: a statement there only flags, a mention there is ignored.
#   * The remarks and the footnotes no row refers to are document-level text. They kill for rule d
#     (the contract names the remarks) but only flag for rule e, because a remark does not say
#     which row it means.
# ====================================================================================================
MAX_TEXT_CHARS = 20_000  # longer text is cut: bounds the work done on an oversized footnote

_UNIFY = str.maketrans(
    {
        **dict.fromkeys("‐‑‒–—―−", "-"),
        "‘": "'",
        "’": "'",
        "“": '"',
        "”": '"',
        " ": " ",
    }
)
# Sentence ends: a newline (footnote boundary), or . ; ! ? followed by a space, except after a
# common abbreviation or a single letter ("Inc.", "No.", "U.S.", "John A. Doe").
_SENTENCE_BREAK = re.compile(
    r"\n|(?:(?<!\binc)(?<!\bcorp)(?<!\bco)(?<!\bltd)(?<!\bno)(?<!\bnos)(?<!\bmr)(?<!\bms)(?<!\bmrs)"
    r"(?<!\bdr)(?<!\bjr)(?<!\bsr)(?<!\bst)(?<!\b[a-z])\.|[;!?])\s+"
)
_NEGATION = re.compile(
    r"\b(?:not|never|neither|nor|none|non|without|except|excluding|outside|unrelated|other than|rather than|"
    r"instead of|apart from|independent(?:ly)? of)\b|\bno\b(?!\.\s*\d)|n't\b"
)
_OTHER_CONTEXT = re.compile(
    r"\b(?:prior|previous(?:ly)?|former(?:ly)?|earlier|originally|historical(?:ly)?|had|future|to be|would|"
    r"might|could|shall|intends?|intended|expects?|expected|anticipates?|if|whether|who|whom)\b"
    r"|\b(?:may|will) (?:be|have|not|also|purchase|acquire|buy|make|elect|choose)\b"
)
_COMPOSITION = re.compile(r"\b(?:includes?|including|excludes?|excluding|consists? of|of which)\b")
_CLAUSE_BREAK = re.compile(r"\b(?:but|while|whereas|although|though|because)\b|,\s*and\b")
_MARKET_WORDS = re.compile(r"\b(?:nasdaq|nyse|exchange|market)\b")
_MEANS = re.compile(r"\b(?:with|using|funded|financed|loans?|borrowed|proceeds)\b")
WORDS_BEFORE_VERB = 3  # how far back "may be purchased", "had been acquired" are looked for

# -- rule d: Rule 10b5-1 --
_RULE_10B5_1 = re.compile(r"\b10\s*\(?\s*b\s*\)?\s*-?\s*5\s*(?:-|\s|\()?\s*1\)?(?!\d)")
_PLAN_ACTION = re.compile(
    r"\b(?:purchased|purchases?|acquired|acquisitions?|bought|buys?|transactions?|trades?|traded|made|"
    r"effected|effectuated|executed|conducted|completed|shares|orders?)\b"
)
_PLAN_LINK = re.compile(
    r"\b(?:pursuant to|under|in accordance with|in compliance with|in reliance (?:up)?on|according to|"
    r"as part of|by means of|through|per|in connection with)\b"
)
_PLAN_DONE = re.compile(  # "Pursuant to a 10b5-1 plan, the broker purchased ..."
    r"\b(?:purchased|acquired|bought|(?:was|were) (?:made|effected|executed|purchased|acquired))\b"
)
_PLAN_UNDER_WHICH = re.compile(r"\b(?:pursuant to|under|in accordance with|through) which\b")
_PLAN_LABEL = re.compile(  # "10b5-1 plan purchase", "Rule 10b5-1(c) trading plan transaction"
    r"(?:\(c\)(?:\(1\))?)?[\s,]*(?:(?:trading|purchase|stock|share)\s+)?(?:plan|program|arrangement)?\s*"
    r"(?:purchases?|transactions?|trades?|acquisitions?|buys?)\b"
    r"(?!\s+(?:plan|program|arrangement|agreement|will|may|would|can|could|to be)\b)"
)
_SALE_OR_BUY = re.compile(
    r"\b(?:(?P<sale>sales?|sold|sell|selling|dispos\w+)|purchas\w+|acqui\w+|bought|buy\w*)\b"
)
PLAN_LINK_REACH = 220  # characters between the linking word and "10b5-1"
PLAN_ACTION_REACH = 120  # characters between the action word and the linking word

# -- rule e: not an open-market purchase --
_ACQUIRE = re.compile(
    r"\b(?:purchased|acquired|bought|subscribed|"
    r"(?:purchases?|acquisitions?|buys?|transactions?)(?!\s+(?:prices?|plans?|agreements?|programs?)\b))\b"
)
_IN_OR_THROUGH = r"in connection with|pursuant to|as (?:a )?part of|by way of|in|through|via|under|from"
_IS_A = r"was|were|is|are|represents?|constitutes?|being"
# Words that may not sit between the linking word and the venue: they start something else.
_NOT_FILLER = (
    "after|before|following|since|until|prior|subsequent|when|while|where|who|whom|which|that|than|but|and|"
    "or|nor|not|no|never|without|except|was|were|is|are|be|been|has|had|have|market|exchange|purchased|"
    "acquired|bought|sold|addition|to|at|by|for|as|if|because|although|though|outside|versus|other|rather|"
    "instead"
)
_NOT_A_VENUE = re.compile(r"\s+(?:prices?|period|dates?)\b")  # "offering price", "exercise date"
VENUE_LINK_REACH = 160  # characters between the linking word and the venue
VENUE_ACTION_REACH = 200  # characters between the action word and the linking word


class _Venue(NamedTuple):
    """A way of acquiring shares that is not an open-market purchase."""

    words: re.Pattern[str]  # the venue itself
    links: re.Pattern[str]  # words that tie an acquisition to it
    filler: re.Pattern[str]  # what may sit between the link and the venue ("in [the issuer's] offering")
    hints: bool  # whether a bare mention raises ``offering_hint``


def _venue(words: str, links: str, max_filler: int, hints: bool) -> _Venue:
    return _Venue(
        re.compile(rf"\b(?:{words})(?![a-z0-9])"),
        re.compile(rf"(?:^|(?<=[\s(,]))(?:{links})(?=\s)"),
        re.compile(rf"\s+(?:(?!(?:{_NOT_FILLER})\b)[^\s,;:()]+\s+){{0,{max_filler}}}"),
        hints,
    )


_VENUES: tuple[_Venue, ...] = (
    # underwritten / registered / public / follow-on / rights / at-the-market offerings, IPOs,
    # placements, PIPEs. "at-the-market" is matched as part of the venue so that its "market" is not
    # read as the open market. Here and below, plurals read like the singular ("PIPE transactions").
    _venue(
        r"at[- ]the[- ]market (?:offerings?|programs?)|atm (?:offerings?|programs?)|"
        r"offerings?|ipos?|private placements?|pipe (?:transactions?|financings?|investments?|offerings?)|"
        r"private investment in public equity|registered direct|directed share (?:programs?|offerings?)|"
        r"reserved share programs?|tender offers?",
        f"{_IN_OR_THROUGH}|{_IS_A}",
        8,
        True,
    ),
    _venue(r"underwriters?(?!')", "from|through|via", 3, True),
    # "purchased directly from the Issuer" (but not "from the Issuer's former CEO")
    _venue(r"the (?:issuer|company|registrant|corporation)(?!')", "directly from|from", 0, False),
    _venue(
        r"(?:securities|stock|share|unit|note|investment|equity|common stock) purchase agreements?|"
        r"subscription agreements?",
        "pursuant to|under|in accordance with|by way of|through|in connection with|as contemplated by|per",
        8,
        True,
    ),
    _venue(r"purchase agreements?", "pursuant to|under|in accordance with|as contemplated by", 8, False),
    _venue(
        r"(?:privately[- ]negotiated|private) (?:transactions?|purchases?|sales?|acquisitions?)",
        f"{_IN_OR_THROUGH}|{_IS_A}",
        4,
        True,
    ),
    # dividend reinvestment, employee and retirement plans
    _venue(
        r"dividend reinvestment|reinvest(?:ed|ment of) dividends?|drip|"
        r"employee (?:stock|share) purchase plans?|espp|(?:stock|share) purchase plans?|401\s*\(?k\)?|"
        r"esop|employee stock ownership plans?|profit[- ]sharing plans?|savings plans?|"
        r"deferred compensation plans?|(?:company|employer) stock funds?",
        f"{_IN_OR_THROUGH}|by|with|for",
        8,
        True,
    ),
    # "acquired upon conversion of ...", "purchased upon exercise of ..."
    _venue(
        r"conversions?|exercises?",
        "upon|on|through|by|pursuant to|in connection with|as a result of",
        4,
        False,
    ),
)

_OPEN_MARKET = re.compile(r"\bopen[- ]?market\b")
_PRICE_RANGE = re.compile(
    r"\bweighted[- ]average\b|\baverage (?:purchase |sale |execution )?price\b|\brange of prices\b|"
    r"\bprices? rang(?:ing|ed|es?)\b|\bat prices (?:ranging|between|from)\b|\bvarious prices\b|"
    r"\bmultiple (?:transactions|trades|purchases|executions)\b"
)


class TextFinding(NamedTuple):
    stated: bool  # the text says this purchase happened that way
    mentioned: bool  # the vocabulary appears at all (always True when ``stated``)


def _sentences(text: str) -> list[str]:
    unified = text[:MAX_TEXT_CHARS].lower().translate(_UNIFY)
    lines = (" ".join(line.split()) for line in unified.split("\n"))
    return [s for s in _SENTENCE_BREAK.split("\n".join(lines)) if s]


def _last(pattern: re.Pattern[str], text: str, start: int, end: int) -> re.Match[str] | None:
    matches = list(pattern.finditer(text, max(0, start), end))
    return matches[-1] if matches else None


def _affirmed(sentence: str, action_start: int, target_start: int) -> bool:
    """True when nothing before the target negates the sentence and nothing before the action
    word moves it to another time or person."""
    return not _NEGATION.search(sentence, 0, target_start) and not _OTHER_CONTEXT.search(
        sentence, 0, action_start
    )


def _done(sentence: str, verb: re.Match[str]) -> bool:
    """True for a past-tense verb that is not negated and not hedged ("may be purchased")."""
    before = " ".join(sentence[: verb.start()].split()[-WORDS_BEFORE_VERB:])
    return not _NEGATION.search(sentence, 0, verb.end()) and not _OTHER_CONTEXT.search(before)


def _about_sales(text: str) -> bool:
    """True when the last buy-or-sell word in ``text`` is a sale word."""
    last = _last(_SALE_OR_BUY, text, 0, len(text))
    return last is not None and last.group("sale") is not None


def _plan_statement(sentence: str) -> bool:
    words = list(_SALE_OR_BUY.finditer(sentence))
    if _COMPOSITION.search(sentence) or (words and all(w.group("sale") for w in words)):
        return False
    for rule in _RULE_10B5_1.finditer(sentence):
        link = _last(_PLAN_LINK, sentence, rule.start() - PLAN_LINK_REACH, rule.start())
        if link is not None:
            action = _last(_PLAN_ACTION, sentence, 0, link.start())
            if action is None:  # "<Pursuant to> a 10b5-1 plan, the broker <purchased> ..."
                verb = _PLAN_DONE.search(sentence, rule.end())
                if verb and _done(sentence, verb) and not _about_sales(sentence[rule.end() : verb.start()]):
                    return True
            elif (  # "<purchases> were made <pursuant to> a Rule 10b5-1 plan"
                link.start() - action.end() <= PLAN_ACTION_REACH
                and not _about_sales(sentence[: link.start()])
                and _affirmed(sentence, action.start(), rule.start())
                and not _CLAUSE_BREAK.search(sentence, action.end(), rule.start())
            ):
                return True
        which = _PLAN_UNDER_WHICH.search(sentence, rule.end(), rule.end() + PLAN_ACTION_REACH)
        if which is not None:  # "a 10b5-1 plan <under which> the shares were <purchased>"
            verb = _PLAN_DONE.search(sentence, which.end())
            if verb and _done(sentence, verb) and not _about_sales(sentence[which.end() : verb.start()]):
                return True
        if _PLAN_LABEL.match(sentence, rule.end()) and _affirmed(sentence, rule.start(), rule.start()):
            return True  # "10b5-1 plan purchase"
    return False


def plan_10b5_1(text: str) -> TextFinding:
    """Does ``text`` say the purchase was made under a Rule 10b5-1 plan, or just mention the rule?"""
    stated = mentioned = False
    for sentence in _sentences(text):
        if _RULE_10B5_1.search(sentence):
            mentioned = True
            stated = stated or _plan_statement(sentence)
    return TextFinding(stated, mentioned)


def _venue_statement(sentence: str, venue: _Venue, found: re.Match[str]) -> bool:
    if _NOT_A_VENUE.match(sentence, found.end()):
        return False
    link = None
    for candidate in venue.links.finditer(sentence, max(0, found.start() - VENUE_LINK_REACH), found.start()):
        if venue.filler.fullmatch(sentence, candidate.end(), found.start()):
            link = candidate  # the one nearest the venue wins
    if link is None:
        return False
    action = _last(_ACQUIRE, sentence, link.start() - VENUE_ACTION_REACH, link.start())
    if action is None or not _affirmed(sentence, action.start(), found.start()):
        return False
    if _MEANS.search(sentence, action.end(), link.start()):
        return False
    return not any(p.search(sentence, action.end(), found.start()) for p in (_CLAUSE_BREAK, _MARKET_WORDS))


def not_open_market(text: str) -> TextFinding:
    """Does ``text`` say the shares were bought some other way than on the open market (an
    offering, a placement, from the issuer, through a plan, on conversion), or just mention one?"""
    stated = mentioned = False
    for sentence in _sentences(text):
        composition = bool(_COMPOSITION.search(sentence))
        for venue in _VENUES:
            for found in venue.words.finditer(sentence):
                mentioned = mentioned or venue.hints
                if not composition and _venue_statement(sentence, venue, found):
                    stated = mentioned = True
    return TextFinding(stated, mentioned)


def says_open_market(text: str) -> bool:
    """True when ``text`` says "open market" and the words just before do not negate it."""
    for sentence in _sentences(text):
        for found in _OPEN_MARKET.finditer(sentence):
            before = " ".join(sentence[: found.start()].split()[-4:])
            if not _NEGATION.search(before):
                return True
    return False


def says_price_range(text: str) -> bool:
    """True for weighted-average and range-of-prices wording."""
    return any(_PRICE_RANGE.search(sentence) for sentence in _sentences(text))


# --- rows -------------------------------------------------------------------------------------------
def _notes(doc: Form4Doc, ids: Iterable[str]) -> str:
    return "\n".join(doc.footnotes[i] for i in ids if doc.footnotes.get(i))


def _document_text(doc: Form4Doc) -> str:
    """The remarks plus the footnotes that no row or holding refers to."""
    used = {i for row in doc.rows for i in row.footnote_ids} | {
        i for h in doc.holdings for i in h.footnote_ids
    }
    return "\n".join([doc.remarks, *(text for note_id, text in doc.footnotes.items() if note_id not in used)])


def _usable(value: float | None) -> bool:
    return value is not None and value > 0


def _value(row: Form4Row) -> float | None:
    """Dollars, to the cent: shares x price when the document gives both."""
    if row.shares is None or row.price is None:
        return None
    return round(row.shares * row.price, 2)


def _screen(
    doc: Form4Doc,
    row: Form4Row,
    *,
    amendment: bool,
    known: frozenset[PurchaseSignature],
    doc_text: str,
    doc_plan: TextFinding,
    doc_venue: TextFinding,
) -> tuple[str | None, set[str]]:
    """Rules a to g for one row: ``(kill reason, or None for a valid purchase; caution flags)``."""
    if row.table != TABLE_NON_DERIVATIVE:
        return F4_DERIVATIVE, set()
    if row.code != "P":
        return CODE_REASONS.get(row.code, F4_OTHER_CODE), set()
    if row.acquired_disposed == "D":
        return F4_DISPOSITION, set()

    flags: set[str] = set()
    own = footnote_text(doc, row)
    plan = plan_10b5_1(own)
    if doc.aff10b5_one is True or plan.stated or doc_plan.stated:
        return F4_PLAN_10B5_1, flags
    if plan.mentioned or doc_plan.mentioned:
        flags.add(FLAG_PLAN_HINT)

    on_transaction = not_open_market(_notes(doc, row.tx_footnote_ids))
    on_holding = not_open_market(_notes(doc, (i for i in row.footnote_ids if i not in row.tx_footnote_ids)))
    if on_transaction.stated and not says_open_market(own + "\n" + doc_text):
        return F4_NOT_OPEN_MARKET, flags
    if on_transaction.mentioned or on_holding.stated or doc_venue.mentioned:
        flags.add(FLAG_OFFERING_HINT)

    if not _usable(row.shares) or not _usable(row.price):
        return F4_NO_PRICE, flags
    if amendment and any(purchase_signature(owner.cik, row) in known for owner in doc.owners):
        return F4_AMENDMENT_DUPLICATE, flags
    return None, flags


def _direction(row: Form4Row) -> str:
    if row.code == "P" and row.acquired_disposed != "D":
        return DIR_BUY
    return DIR_SELL if row.code == "S" else DIR_OTHER


def _filing_reason(reasons: list[str]) -> str:
    if not reasons:
        return F4_NO_TRANSACTIONS
    for code in PURCHASE_REASON_PRIORITY:
        if code in reasons:
            return code
    counts = Counter(reasons)
    most = max(counts.values())
    return next(reason for reason in reasons if counts[reason] == most)


# --- signal facts -----------------------------------------------------------------------------------
def _name(owner: ReportingOwner) -> str:
    return owner.name or f"CIK {owner.cik}"


def _owner_facts(owners: Iterable[ReportingOwner]) -> list[dict[str, Any]]:
    return [
        {
            "cik": o.cik,
            "name": _name(o),
            "is_officer": o.is_officer,
            "is_director": o.is_director,
            "is_ten_percent_owner": o.is_ten_percent_owner,
            "officer_title": o.officer_title,
        }
        for o in owners
    ]


def _line(row: Form4Row) -> tuple[str, str | None, str]:
    """The ownership line a row belongs to: the security, direct or indirect, and how it is held."""
    nature = " ".join((row.nature_of_ownership or "").lower().split()) if row.ownership != "D" else ""
    return (" ".join(row.security_title.lower().split()), row.ownership, nature)


def _net_change(rows: Iterable[Form4Row], kept_seqs: set[int]) -> float | None:
    """Shares the rows added (acquired, +) or removed (disposed, -); None when a row lacks its share
    count or its side. A kept purchase without an acquired/disposed code counts as acquired, as it
    does for ``direction``."""
    total = 0.0
    for row in rows:
        side = row.acquired_disposed or ("A" if row.seq in kept_seqs else None)
        if row.shares is None or side is None:
            return None
        total += row.shares if side == "A" else -row.shares
    return total


def _holding_change(doc: Form4Doc, kept: list[Form4Row]) -> tuple[float | None, float | None, bool]:
    """``(shares_after, holding_increase_pct, new_position)`` for the ownership line that carries
    the most purchased dollars.

    ``before`` is what the line held before its first kept row: that row's amount owned afterwards
    minus its shares. Some filers print the closing balance on every row instead of a running
    balance (a running balance never repeats across rows that move shares); when every transaction
    row of the line shows the same amount, ``before`` is that amount with every change from the
    first kept row on undone, sales and grants included (for a single row both readings agree). The
    percentage is the shares bought on the line over ``before``. With nothing held before, it is a
    new position only when the document shows no other non-derivative shares (no holding line, no
    other transaction line with shares left). A missing amount, or a repeated balance that cannot
    be undone because a row lacks its share count or side, means unknown: no percentage and no
    new-position claim.
    """
    lines: dict[tuple[str, str | None, str], list[Form4Row]] = {}
    for row in kept:
        lines.setdefault(_line(row), []).append(row)
    key, rows = max(lines.items(), key=lambda item: sum(_value(r) or 0.0 for r in item[1]))
    first, after = rows[0], rows[-1].shares_after
    if first.shares_after is None or after is None:
        return after, None, False
    bought = sum(r.shares or 0.0 for r in rows)
    on_line = [r for r in doc.rows if r.table == TABLE_NON_DERIVATIVE and _line(r) == key]
    if all(r.shares_after == after for r in on_line):
        start = next(i for i, r in enumerate(on_line) if r.seq == first.seq)
        changed = _net_change(on_line[start:], {r.seq for r in kept})
        if changed is None:
            return after, None, False
        before = after - changed
    else:
        before = first.shares_after - (first.shares or 0.0)
    if before > 1e-6:
        return after, bought * 100.0 / before, False
    for holding in doc.holdings:
        if holding.table == TABLE_NON_DERIVATIVE and not (holding.shares == 0 and not holding.value):
            return after, None, False
    for row in doc.rows:
        if row.table == TABLE_NON_DERIVATIVE and _line(row) != key:
            if (row.shares_after or 0.0) > 0 or (row.value_after or 0.0) > 0:
                return after, None, False
    return after, None, True


def _business_days_to_file(last_tx_date: str | None, ctx: Form4Context) -> int | None:
    """Business days from the latest kept transaction to the filing date, or None when either
    date is unknown. The filing date is EDGAR's own when the feed gives it, else the US Eastern
    day of the acceptance time; a stamp at exactly midnight UTC is this project's way of saying
    "only the date is known" and already names the day (the store reads it the same way)."""
    traded = parse_date(last_tx_date)
    filed = parse_date(ctx.filed_date)
    if filed is None:
        accepted = parse_iso(ctx.accepted_at)
        if accepted is not None:
            date_only = (accepted.hour, accepted.minute, accepted.second) == (0, 0, 0)
            filed = accepted.date() if date_only else to_eastern(accepted).date()
    if traded is None or filed is None:
        return None
    return business_days_between(traded, filed)


def _form_type(doc: Form4Doc, ctx: Form4Context) -> str:
    """``4`` or ``4/A``. The document's own type decides whether it is a Form 4 at all; it is an
    amendment when either the document or the feed says so."""
    feed = (ctx.form_type or "").strip().upper()
    if doc.document_type not in FORM_TYPES:
        raise Form4Error(f"document type is {doc.document_type or 'missing'!r}, not a Form 4")
    if feed and feed not in FORM_TYPES:
        raise Form4Error(f"filing is listed as form {ctx.form_type!r}, not a Form 4")
    return "4/A" if "4/A" in (doc.document_type, feed) else "4"


# --- the filter -------------------------------------------------------------------------------------
def evaluate(doc: Form4Doc, ctx: Form4Context, *, min_usd: float) -> Evaluation:
    """Apply the kill rules to one parsed Form 4 (see the module docstring for the rule table).

    Raises :class:`Form4Error` when the document is not a Form 4 or 4/A. ``Signal.filing_ids`` is
    left empty: the caller fills it in once the filing has a store id.
    """
    form_type = _form_type(doc, ctx)
    role, lead = best_role(doc)
    title = role_title(lead, doc.remarks)
    doc_text = _document_text(doc)
    doc_plan, doc_venue = plan_10b5_1(doc_text), not_open_market(doc_text)

    reasons: dict[int, str | None] = {}
    flags: set[str] = set()
    for row in doc.rows:
        reasons[row.seq], row_flags = _screen(
            doc,
            row,
            amendment=form_type == "4/A",
            known=ctx.known_purchases,
            doc_text=doc_text,
            doc_plan=doc_plan,
            doc_venue=doc_venue,
        )
        flags |= row_flags
    valid = [row for row in doc.rows if reasons[row.seq] is None]
    total = round(sum(_value(row) or 0.0 for row in valid), 2)
    kept = valid if valid and total >= min_usd else []
    if not kept:
        for row in valid:
            reasons[row.seq] = F4_BELOW_THRESHOLD
    # A sibling purchase that died as a plan or offering purchase is a caution for the survivors.
    if F4_PLAN_10B5_1 in reasons.values():
        flags.add(FLAG_PLAN_HINT)
    if F4_NOT_OPEN_MARKET in reasons.values():
        flags.add(FLAG_OFFERING_HINT)
    if any(says_price_range(footnote_text(doc, row)) for row in valid):
        flags.add(FLAG_PRICE_RANGE)
    if any(row.ownership == "I" for row in kept):
        flags.add(FLAG_INDIRECT)
    footnote_flags = sorted(flags)

    filing = Filing(
        source=SRC_FORM4,
        ext_id=ctx.accession,
        url=ctx.index_url,
        actor="; ".join(_name(owner) for owner in doc.owners),
        disposition=KEPT if kept else KILLED,
        kill_reason=None if kept else _filing_reason([r for r in reasons.values() if r is not None]),
        actor_id=doc.owners[0].cik,
        subject=doc.issuer_symbol,
        subject_name=doc.issuer_name,
        form_type=form_type,
        published_at=ctx.accepted_at,
        is_backfill=ctx.is_backfill,
        transactions=[
            Transaction(
                seq=row.seq,
                tx_code=row.code or "?",
                direction=_direction(row),
                disposition=KILLED if reasons[row.seq] else KEPT,
                kill_reason=reasons[row.seq],
                actor=_name(lead),
                actor_id=lead.cik,
                actor_role=title,
                ticker=doc.issuer_symbol,
                asset_name=row.security_title,
                asset_type=row.table,
                tx_date=row.tx_date,
                shares=row.shares,
                price=row.price,
                value=_value(row),
                owner=row.ownership,
                details={
                    "issuer_cik": doc.issuer_cik,
                    "nature": row.nature_of_ownership,
                    "shares_after": row.shares_after,
                    "footnote_ids": list(row.footnote_ids),
                },
            )
            for row in doc.rows
        ],
        payload={
            "schema": doc.schema_version,
            "period": doc.period_of_report,
            "aff10b5_one": doc.aff10b5_one,
            "owners": _owner_facts(doc.owners),
            "footnote_flags": footnote_flags,
        },
    )
    signatures = [purchase_signature(lead.cik, row) for row in valid]
    if not kept:
        return Evaluation(filing, None, bool(valid), signatures)

    quantity = sum(row.shares or 0.0 for row in kept)
    dates = sorted(row.tx_date for row in kept if row.tx_date)
    last_date = dates[-1] if dates else None
    shares_after, increase_pct, new_position = _holding_change(doc, kept)
    days_to_file = _business_days_to_file(last_date, ctx)
    others = len(doc.owners) - 1
    details: dict[str, Any] = {
        "issuer_cik": doc.issuer_cik,
        "accession": ctx.accession,
        "form_type": form_type,
        # The signal's own insider first: evidence gathering takes owners[0] as "this buyer".
        "owners": _owner_facts([lead, *(o for o in doc.owners if o is not lead)]),
        "role_class": role,
        "is_entity": all(is_entity_name(owner.name) for owner in doc.owners),
        "rows": len(kept),
        "first_tx_date": dates[0] if dates else None,
        "last_tx_date": last_date,
        "shares_after": shares_after,
        "holding_increase_pct": increase_pct,
        "new_position": new_position,
        "business_days_to_file": days_to_file,
        "late": None if days_to_file is None else days_to_file > LATE_AFTER_BUSINESS_DAYS,
        "footnote_flags": footnote_flags,
        "sic": ctx.sic,
        "sector": ctx.sector or sector_for_sic(ctx.sic),
    }
    if form_type == "4/A":
        details["amends"] = doc.date_of_original_submission
    signal = Signal(
        kind=KIND_INSIDER_BUY,
        key=ctx.accession,
        bot=BOT_FORM4,
        subject=doc.issuer_symbol or f"CIK{doc.issuer_cik}",
        subject_name=doc.issuer_name,
        actor=_name(lead) + (f" and {others} other{'s' if others > 1 else ''}" if others else ""),
        direction=DIR_BUY,
        official_url=ctx.index_url,
        actor_role=title,
        amount_usd=total,
        quantity=quantity,
        entry_price=round(total / quantity, 4),
        event_time=last_date,
        published_at=ctx.accepted_at,
        is_backfill=ctx.is_backfill,
        details=details,
    )
    return Evaluation(filing, signal, True, signatures)
