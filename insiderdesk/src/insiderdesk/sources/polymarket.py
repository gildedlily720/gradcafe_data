"""Polymarket client for WHALE TRACKER and the paper ledger (source key ``polymarket``).

Read-only: leaderboard, wallet fills, token lookup, market metadata, order book, settlement, links
and source health. It never places an order and never signs anything. Every request goes through
the shared :class:`~insiderdesk.http.Http` passed in (generic client name, pacing, retries);
:class:`~insiderdesk.http.HTTPError` and :class:`~insiderdesk.http.HostBlocked` propagate as they
are. Spec: ``docs/sources/polymarket.md`` (sections named below as "spec N.N"); fixtures: the raw
captures of 2026-12-13 in ``tests/fixtures/polymarket/`` and the hand-made cases in its
``synthetic/`` folder.

Public surface
--------------
* ``SOURCE = "polymarket"``; :class:`PolymarketError` - a response that is not what the spec
  describes. Nothing is guessed around it.
* Leaderboard: :class:`BoardRow` ``(rank, address, pnl, volume)``, :class:`BoardUnreadable`,
  :class:`BoardPage`; ``async leaderboard_page(http, *, period, limit, cursor=None, sort_by="PNL")
  -> BoardPage`` (rows, next cursor, unreadable rows, the answer's ``Date``);
  ``async leaderboard(http, *, period, depth, sort_by="PNL") -> list[BoardRow]``.
* Wallet fills: :class:`Fill`, :class:`Unreadable`, :class:`WalletFills`;
  ``async wallet_fills(http, wallet, *, start, limit=500) -> WalletFills``; the pure helpers
  ``read_fills(rows, *, typed=True) -> (fills, unreadable)``, ``position_system(token_id)``,
  ``outcome_index_of(token_id, served_index) -> (index, source)`` and ``cluster_key(fill)``.
* Tokens: :class:`TokenInfo`; ``async tokens(http, token_ids, *, store=None) -> dict[str, TokenInfo]``;
  ``with_outcomes(fills, infos) -> list[Fill]`` (pure).
* Market metadata (Gamma): :class:`Market`; ``async market(http, condition_id) -> Market | None``;
  ``parse_market(obj) -> Market`` and ``recurring_seconds_of(recurrence)`` (pure).
* Prices and settlement: ``async top_of_book(http, token_id) -> (best_bid, best_ask)`` (``Decimal``
  or ``None``); ``async ledger_token_top(http, token_id)`` (the same as floats, ``paper.TokenTop``);
  :class:`Resolution`; ``async resolutions(http, condition_ids) -> dict[str, Resolution]``;
  ``async ledger_settlement(http, condition_id, token_id) -> float | None`` (``paper.Settlement``).
* Links, health, errors: ``market_url(event_slug, market_slug)``, ``tx_url(tx_hash)``,
  ``async status(http) -> dict``, ``describe_error(exc) -> str``; the Data API's clock:
  ``answer_time(resp) -> int | None``, ``served_time(resp) -> int | None``.

Departures from the proposed surface, and why
* ``wallet_fills`` returns :class:`WalletFills`, not a bare list, and ``leaderboard_page`` a
  :class:`BoardPage`, not ``(rows, next_cursor)``: a row the parser does not understand must be
  reported and counted, never raised and never guessed (the service changes on 2026-12-14), so
  the result carries the unreadable rows next to the rows read.
* ``leaderboard`` and ``tokens`` take an optional ``sort_by`` / ``store``; :func:`read_fills`,
  :func:`resolutions`, :func:`parse_market` and :func:`describe_error` are extra, so that the bot
  and the tests can use the same parsers without a request.
* :class:`Fill` has two fields more than proposed: ``outcome_source`` (where the outcome index
  came from, or why there is none) and ``system`` (the position system of the token).
  :class:`Market` adds ``event_start``, ``closed_time``, ``resolution_status``, ``series_slug``,
  ``recurrence`` and ``gamma_id`` next to ``recurring_seconds``.

Verified, and by what
---------------------
* Data API envelope, cursor paging, error bodies, the 410 of the retired v1 API: spec 2.1-2.2 and
  the fixtures named in ``tests/test_polymarket.py``. Live on 2026-12-13 (09:55-09:57 UTC): one
  leaderboard page (``time_period=all&sort_by=PNL&limit=50``), the polling request for the rank 4
  wallet, a two-page walk with ``limit=2`` in which the cursor page re-sent every filter, a token
  lookup with one unknown id (absent from the answer), ``/v2/resolutions`` with a resolved, an
  active and a posed condition, ``/v2/status``. The seven live tests (one per route) passed at
  10:25 UTC.
* Fill rows: activity and trades fixtures (``dataapi_activity_*.json``, ``dataapi_trades_*.json``);
  the golden files ``expected/dataapi_trades_condition_negrisk_10.normalized.json`` and
  ``expected/cluster_key_cases.json`` are reproduced by the tests. Token classification and the
  low-byte rule: spec 7.3 and 10.2; in every fixture trade row the low byte of a V2 token equals
  the served ``outcome_index`` and the cleared token equals the served ``condition_id``.
* Combination positions: the five rows of ``dataapi_trades_condition_combo_5.json`` show every
  sign of spec 7.3 except ``is_combo`` (never served today).
* Gamma (``/markets/keyset?condition_ids=..&closed=any``): ``gamma_markets_keyset_*.json``, plus a
  live request on 2026-12-13 09:51 UTC for three "Bitcoin Up or Down" markets (5 minutes,
  15 minutes, 1 hour) and four other markets: see :func:`recurring_seconds_of`.
* CLOB book: ``clob_book_binary_yes.json``; live on 2026-12-13 a V2 book (``"version": "v2"``)
  and, for the token of a market that had closed and resolved seven minutes earlier, a 404 with
  the same body as for an unknown token (spec 16 item 19, observed once:
  ``clob_book_closed_v2_404_live.json``). Only that exact body means "no book"; any other 404 is a
  :class:`PolymarketError`.

Measured on 2026-12-13 only; re-measure after the NEX launch of 2026-12-14 (spec 14)
-------------------------------------------------------------------------------------
* One transaction carries one taker order and its maker orders; all rows of a transaction share
  one block timestamp, so the inclusive ``start`` returns whole transactions (spec 4.3, 6.3).
  NEX may settle several makers under one settlement and a fill may surface later than it was
  matched: the ordinal ``n`` of the fill key assumes that the rows of one transaction appear
  together and in ascending log order.
* A fill is visible about 3 seconds after its block; ``outcome_index`` 999 on rows 2 to 7 seconds
  old, healed within about 15 seconds (spec 4.5, 4.6). Nothing here assumes that a receipt exists
  when a row is visible: on-chain confirmation is ``sources/polygon.py``'s job.
* The served field sets of activity rows (21 names plus the documented ``is_combo``): a row with
  any other field is reported as unreadable (``unknown_field``) until the field is reviewed.

Judgements (not measured)
-------------------------
* The fill key uses the canonical decimal text of ``size`` and ``price`` (``987.0`` -> ``987``)
  so that a change in trailing zeros cannot change it; ``shares_text`` and ``price_text`` keep
  the served text.
* :func:`recurring_seconds_of` decodes ``<n>m`` and ``<n>h`` codes beyond the three verified ones
  as minutes and hours.
* ``Market.recurring_seconds`` (what rule E of the bot reads) is set only when the market's own
  window, ``endDate - eventStartTime``, equals its series period: exact for the three short-term
  markets measured live, false for every league market of the fixtures, whose series are served
  ``daily`` (the spec has no section on series; see :class:`Market`).
* No Polymarket cookie is ever sent back (Cloudflare sets ``__cf_bm``; the recon never sent one
  either, spec 11.4): the shared :class:`~insiderdesk.http.Http` never stores a cookie for the
  polymarket.com domains, and this module also clears any from the jar before each request.

Privacy: rows and boards carry public profile fields. They are never read, stored or logged; no
dataclass here has a field for them, and error messages name fields and positions, never values.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

from ..config import WHALE_PERIODS
from ..http import HostBlocked, Http, HTTPError, Response, scrub
from ..store import Store
from ..timeutil import iso

log = logging.getLogger(__name__)

SOURCE = "polymarket"

DATA_API = "https://data-api.polymarket.com/v2"
GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
SITE = "https://polymarket.com"
EXPLORER_TX = "https://polygonscan.com/tx/"

MAX_LIMIT = 1000  # spec 2.1: limit 0..1000 on the leaderboard, activity and trades
TOKENS_PER_CALL = 50  # spec 7.1 (OpenAPI: at most 50 distinct values)
RESOLUTIONS_PER_CALL = 20  # OpenAPI of /v2/resolutions: at most 20 distinct values
MAX_PAGES = 100  # a cursor walk longer than this is not what the spec describes
PLACEHOLDER_INDEX = 999  # spec 2.3: "not labelled (yet)", never an outcome
PAYOUT_DENOMINATOR = 1_000_000  # spec 7.5: payouts are parts per million per outcome index
TOKEN_CACHE_PREFIX = "pm:token:"
NO_ORDERBOOK = "No orderbook exists for the requested token id"  # spec 9: the CLOB 404 body
# What a fill can be (SEC-4). Shares and pUSD have 6 decimals (spec 8.5), so one base unit is the
# smallest amount; no fill moves a trillion shares or dollars; prices are rounded to 10 decimals
# (spec 2.3), so a price is at least 1e-10. A row with an amount outside these is unreadable.
MIN_FILL_AMOUNT = Decimal("0.000001")
MAX_FILL_AMOUNT = Decimal("1000000000000")
MIN_FILL_PRICE = Decimal("0.0000000001")
MAX_BOARD_AMOUNT = Decimal("1000000000000")  # a leaderboard profit or volume of a trillion is not real
# A block is served after it is made: in the 26 recon answers with rows and a Date header, the newest
# row was 2 s or more older than the Date. A row whose block time is later than the Data API's clock
# (that Date) by more than this is unreadable (bad_timestamp). Before, a row of year 9999 was read,
# and the whale bot raised at every later run (S13).
FUTURE_SLACK_SECONDS = 300
# The Data API's clock is read from its headers (TIME-3), and only from well-formed ones (R3W-03): a
# ``Date`` in the IMF-fixdate form of HTTP, and an ``Age`` of 1 to 6 ASCII digits and at most an hour
# (the 11 cache hits of the recon log were 3 to 291 s old). Any other value is ignored.
MAX_CACHE_AGE_SECONDS = 3600
_AGE_TEXT = re.compile(r"[0-9]{1,6}")
_HTTP_DATE = re.compile(r"[A-Z][a-z]{2}, [0-9]{2} [A-Z][a-z]{2} [0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} GMT")

SORT_BY = ("PNL", "VOLUME")  # spec 3.1
ACTIVITY_TYPES = frozenset(
    {
        "TRADE", "SPLIT", "MERGE", "REDEEM", "CONVERSION", "MIGRATION", "REWARD", "YIELD", "MAKER_REBATE",
        "TAKER_REBATE", "REFERRAL_REWARD", "DEPOSIT", "WITHDRAWAL", "DIRECTIONAL_SPLIT", "DIRECTIONAL_MERGE",
        "THRESHOLD_COMPOSE", "THRESHOLD_DECOMPOSE", "TIP",
    }
)  # fmt: skip
PROFILE_FIELDS = frozenset(
    {"name", "pseudonym", "bio", "profile_image", "profile_image_optimized", "user_name", "x_username"}
)
# Spec 4.1 and 4.2: every field an activity or trades row carried on 2026-12-13, plus the documented
# ``is_combo``. Profile fields are listed so that they are not "unknown"; they are never read.
KNOWN_ROW_FIELDS = frozenset(
    {
        "proxy_wallet", "timestamp", "condition_id", "type", "size", "usdc_size", "transaction_hash",
        "price", "token_id", "side", "outcome_index", "title", "slug", "icon", "event_slug", "outcome",
        "is_combo", "name", "pseudonym", "bio", "profile_image", "profile_image_optimized",
    }
)  # fmt: skip
# Fields of a row that never change once served (spec 6.7); the key of an unreadable row hashes them.
_STABLE_ROW_FIELDS = (
    "type", "proxy_wallet", "timestamp", "condition_id", "token_id", "side", "size", "price", "usdc_size",
    "transaction_hash",
)  # fmt: skip

_WALLET = re.compile(r"0x[0-9a-fA-F]{40}")
_TX_HASH = re.compile(r"0x[0-9a-fA-F]{64}")
_CONDITION = re.compile(r"0x[0-9a-fA-F]{62}(?:[0-9a-fA-F]{2})?")  # 62 digits only on combo rows
_TOKEN = re.compile(r"[1-9][0-9]{0,77}")  # canonical: no sign, no leading zero
_DECIMAL_TEXT = re.compile(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_GAMMA_TIME = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?(Z|[+-]\d{2}(?::?\d{2})?)"
)
_EPOCH_TEXT = re.compile(r"[0-9]{9,11}")


class PolymarketError(RuntimeError):
    """A Polymarket response that is not what the spec describes. The message never holds a
    profile value: it names the route, the field and the position."""


class _Served(str):
    """The exact text of a JSON number that has a fraction or an exponent, as served.

    Bodies are decoded with ``json.loads(content, parse_float=_Served)`` (never with
    :meth:`Response.json`, which goes through binary floats), so amounts keep their digits.
    """


# --- values ------------------------------------------------------------------------------------------
def _number(value: Any) -> tuple[Decimal, str] | None:
    """A served amount as ``(exact value, exact text)``; ``None`` when it is not a decimal number.

    Data API amounts are JSON numbers (spec 2.3); Gamma and the CLOB serve decimal strings. Both are
    accepted, and so is a finite ``Decimal`` (rows decoded with ``json.loads(text,
    parse_float=Decimal)``); ``NaN``/``Infinity``, booleans and anything else are not. Nor is a
    number a float cannot hold: the bot stores floats, and ``1E+999`` would become ``inf`` and
    ``1E-999`` would become ``0.0`` (SEC-4).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        parsed = Decimal(value), str(value)
    elif isinstance(value, Decimal) and value.is_finite():
        parsed = value, str(value)
    elif isinstance(value, str) and _DECIMAL_TEXT.fullmatch(value):
        try:
            parsed = Decimal(value), str(value)
        except InvalidOperation:
            return None
    else:
        return None
    as_float = float(parsed[0])
    if not math.isfinite(as_float) or (as_float == 0 and parsed[0] != 0):
        return None
    return parsed


def _decimal(value: Any) -> Decimal | None:
    parsed = _number(value)
    return parsed[0] if parsed else None


def _canon(value: Decimal) -> str:
    """Canonical decimal text, no exponent and no trailing zeros: ``Decimal("987.0")`` -> ``"987"``."""
    return format(value.normalize(), "f")


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _opt_text(value: Any) -> str | None:
    return str(value) if isinstance(value, str) else None


def _row_text(value: Any) -> str | None:
    """A row's enrichment string: missing or ``null`` reads as ``""`` (spec 2.3); a non-string is None."""
    if value is None:
        return ""
    return str(value) if isinstance(value, str) else None


def _shown(value: Any, limit: int = 40) -> str:
    """A short, printable rendering of a served value for an error detail (never a profile field)."""
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _utc_from_epoch(seconds: int) -> str | None:
    try:
        return iso(datetime.fromtimestamp(seconds, timezone.utc))
    except (OverflowError, OSError, ValueError):
        return None


def _utc_moment(value: Any) -> datetime | None:
    """A served date-time as an aware UTC ``datetime``; ``None`` when absent or not a served shape.

    Shapes seen on 2026-12-13 (spec 10.4): ``2026-12-13T09:50:00Z``, fractions of 3, 5 or 6 digits
    (``2026-07-30T00:37:27.93058Z``, which Python 3.10's ``fromisoformat`` cannot read), and
    ``2026-12-05 22:19:46.856426+00`` (space, short offset). Fractions are dropped. Gamma's
    ``umaEndDate`` (``...+00:00:00``) does not match and is never read.
    """
    if not isinstance(value, str):
        return None
    match = _GAMMA_TIME.fullmatch(value.strip())
    if match is None:
        return None
    year, month, day, hour, minute, second, offset = match.groups()
    try:
        moment = datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second), tzinfo=timezone.utc
        )
    except ValueError:
        return None
    if offset != "Z":
        digits = offset[1:].replace(":", "")
        shift = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0))
        moment = moment - shift if offset[0] == "+" else moment + shift
    return moment


def _utc_text(value: Any) -> str | None:
    """A served date-time -> ``YYYY-MM-DDTHH:MM:SSZ`` (shapes: :func:`_utc_moment`); ``None`` when
    absent or not a served shape."""
    moment = _utc_moment(value)
    return iso(moment) if moment is not None else None


def _token_int(token_id: Any) -> int | None:
    """A token id as an integer: canonical decimal text (no sign, no leading zero) below 2**256."""
    if not isinstance(token_id, str) or not _TOKEN.fullmatch(token_id):
        return None
    value = int(token_id)
    return value if value < 1 << 256 else None


_V2_MODULES = {1: "v2_binary", 2: "v2_neg_risk", 3: "combo"}
_RESERVED_MASK = 0xFFFFFFFFFFFFFFFF  # bits 40..103 of a V2 position id are zero (spec 10.2)


def position_system(token_id: str) -> str | None:
    """Which position system a token id belongs to (spec 7.3), from the id alone.

    ``"v2_binary"``, ``"v2_neg_risk"`` or ``"combo"`` for a Protocol V2 position id (top byte 1, 2
    or 3 and bits 40..103 all zero), ``"ctf"`` for any other token id, ``None`` for anything that
    is not a token id (``""`` on non-trade rows). Never decided from the condition id.
    """
    value = _token_int(token_id)
    if value is None:
        return None
    top = value >> 248
    if top in _V2_MODULES and (value >> 40) & _RESERVED_MASK == 0:
        return _V2_MODULES[top]
    return "ctf"


def outcome_index_of(token_id: str, served_index: Any) -> tuple[int | None, str | None]:
    """The real outcome index of a row and where it comes from (spec 7.3 step 4, spec 4.6).

    Sources: ``"row"`` (the served index), ``"token_low_byte"`` (V2 token served with the 999
    placeholder), ``None`` (CTF token served with 999: resolve it with :func:`tokens` and
    :func:`with_outcomes`), ``"not_applicable"`` (combination position, or no token id),
    ``"conflict"`` (V2 token whose low byte disagrees with the served index; never seen in the
    fixtures) and ``"unreadable"`` (the served index is not an integer from 0 to 255 or 999).
    999 itself is never returned.
    """
    system = position_system(token_id)
    if system is None or system == "combo":
        return None, "not_applicable"
    served = _int(served_index)
    if served is None or not (0 <= served <= 255 or served == PLACEHOLDER_INDEX):
        return None, "unreadable"
    low_byte = int(token_id) & 0xFF if system != "ctf" else None
    if served == PLACEHOLDER_INDEX:
        return (low_byte, "token_low_byte") if low_byte is not None else (None, None)
    if low_byte is not None and low_byte != served:
        return None, "conflict"
    return served, "row"


# --- requests ----------------------------------------------------------------------------------------
def _forget_cookies(http: Http) -> None:
    """Drop Polymarket cookies from the shared jar so that none is sent back (spec 11.4)."""
    jar = http.cookies.jar
    for cookie in list(jar):
        domain = cookie.domain.lstrip(".")
        if domain == "polymarket.com" or domain.endswith(".polymarket.com"):
            jar.clear(cookie.domain, cookie.path, cookie.name)


async def _get(http: Http, url: str, params: dict[str, str], *, ok: tuple[int, ...] = ()) -> Response:
    _forget_cookies(http)
    return await http.get(url, params=params, ok_statuses=ok)


def _decode(resp: Response, route: str) -> Any:
    """The body as JSON with every fractional number kept as its exact text (:class:`_Served`). A
    body nested deeper than the parser follows (``RecursionError``) is refused like any other body
    that is not JSON (R4W-04: it failed the whole run of the bot that asked)."""
    try:
        return json.loads(resp.content, parse_float=_Served)
    except (ValueError, RecursionError) as exc:
        raise PolymarketError(f"{route}: the body is not JSON (HTTP {resp.status})") from exc


def _page(body: Any, route: str) -> tuple[list[Any], str | None]:
    """A Data API list page (spec 2.1) -> ``(data, next_cursor)``; the cursor is None on the last page."""
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise PolymarketError(f"{route}: no 'data' array")
    pagination = body.get("pagination")
    if not isinstance(pagination, dict) or not isinstance(pagination.get("has_more"), bool):
        raise PolymarketError(f"{route}: no 'pagination.has_more'")
    if not pagination["has_more"]:
        return body["data"], None
    cursor = pagination.get("next_cursor")
    if not isinstance(cursor, str) or not cursor:
        raise PolymarketError(f"{route}: has_more is true but there is no next_cursor")
    return body["data"], cursor


def _wallet(wallet: str) -> str:
    if not isinstance(wallet, str) or not _WALLET.fullmatch(wallet):
        raise ValueError(f"not a wallet address: {_shown(wallet)}")
    return wallet.lower()


def _condition(condition_id: str) -> str:
    if not isinstance(condition_id, str) or not _CONDITION.fullmatch(condition_id):
        raise ValueError(f"not a condition id: {_shown(condition_id)}")
    return condition_id.lower()


def _token(token_id: str) -> str:
    if _token_int(token_id) is None:
        raise ValueError(f"not a token id: {_shown(token_id)}")
    return token_id


# --- leaderboard -------------------------------------------------------------------------------------
@dataclass(frozen=True)
class BoardRow:
    """One leaderboard row: the wallet and its standing, nothing else (profile fields are dropped).

    ``pnl`` is dollars: realized lifetime profit on the ``all`` board, the change of marked equity
    on ``day``/``week``/``month`` (spec 3.2). ``volume`` is outcome **shares**, never dollars. Both
    are the served numbers, exact. ``rank`` is a competition rank (ties share one, spec 3.2). A row
    with ``volume == 0`` is a split/redeem ledger artefact (spec 3.4, 31 of the ``month`` top 50):
    it is kept here, and the bot filters it.
    """

    rank: int
    address: str
    pnl: Decimal
    volume: Decimal


@dataclass(frozen=True)
class BoardUnreadable:
    """A leaderboard row the parser does not understand: its position in the page (0-based) and the
    reason, one of ``not_an_object``, ``bad_rank`` (no positive integer ``rank``), ``bad_address``
    (``user_id`` is not a wallet address) and ``bad_numbers`` (``pnl`` not a number, or ``volume``
    not a non-negative number, or either a trillion or more, or a ``volume`` above 0 but below
    0.000001, one base unit: no trade moves less, and profit divided by it can be too large for a
    float). No value of the row is kept: rows carry profile fields."""

    position: int
    reason: str


@dataclass(frozen=True)
class BoardPage:
    """One leaderboard page: the rows read, in served order, the cursor of the next page (``None``
    on the last) and the rows that could not be read, reported instead of raised or guessed (the
    service changes on 2026-12-14). Ranks are served per row, so a row left out shifts no other.
    ``answered_at``: the Data API's clock as it answered (:func:`answer_time`), ``None`` without a
    readable ``Date``."""

    rows: tuple[BoardRow, ...]
    next_cursor: str | None
    unreadable: tuple[BoardUnreadable, ...]
    answered_at: int | None = None


def _board_row(row: Any, position: int) -> BoardRow | BoardUnreadable:
    """One served row -> :class:`BoardRow`, or :class:`BoardUnreadable` naming why it is not read."""
    if not isinstance(row, dict):
        return BoardUnreadable(position, "not_an_object")
    rank, address = _int(row.get("rank")), row.get("user_id")
    pnl, volume = _decimal(row.get("pnl")), _decimal(row.get("volume"))
    if rank is None or rank < 1:
        return BoardUnreadable(position, "bad_rank")
    if not isinstance(address, str) or not _WALLET.fullmatch(address):
        return BoardUnreadable(position, "bad_address")
    if pnl is None or volume is None or volume < 0 or max(abs(pnl), volume) >= MAX_BOARD_AMOUNT:
        return BoardUnreadable(position, "bad_numbers")
    if 0 < volume < MIN_FILL_AMOUNT:  # below one base unit: pnl / volume could overflow a float
        return BoardUnreadable(position, "bad_numbers")
    return BoardRow(rank=rank, address=address.lower(), pnl=pnl, volume=volume)


async def leaderboard_page(
    http: Http, *, period: str, limit: int, cursor: str | None = None, sort_by: str = "PNL"
) -> BoardPage:
    """One page of ``GET /v2/leaderboard`` (spec 3.1) -> :class:`BoardPage`.

    Without a cursor the request is ``time_period=<period>&sort_by=<sort_by>&limit=<limit>``
    (category ``overall``, the default). With a cursor only ``cursor`` is sent: it stores the
    whole board selection, and restating a different board next to it is a 400 (spec 3.1), so
    ``period``, ``limit`` and ``sort_by`` are not sent then. ``next_cursor`` is ``None`` on the last
    page. An empty first page is a :class:`PolymarketError`: the board ranks millions of wallets,
    and the API answers 200 with an empty page for selections it does not know (spec 2.2). A row
    the parser does not understand is reported in ``unreadable``, never raised: no fixture holds
    one, the shapes read are those of the captures of 2026-12-13.
    """
    if period not in WHALE_PERIODS:
        raise ValueError(f"period must be one of {', '.join(WHALE_PERIODS)}")
    if sort_by not in SORT_BY:
        raise ValueError("sort_by must be PNL or VOLUME")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    route = "data-api /v2/leaderboard"
    if cursor:
        params = {"cursor": cursor}
    else:
        params = {"time_period": period, "sort_by": sort_by, "limit": str(limit)}
    response = await _get(http, DATA_API + "/leaderboard", params)
    data, next_cursor = _page(_decode(response, route), route)
    if not data and not cursor:
        raise PolymarketError(f"{route}: empty first page for time_period={period} sort_by={sort_by}")
    read = [_board_row(row, i) for i, row in enumerate(data)]
    return BoardPage(
        rows=tuple(item for item in read if isinstance(item, BoardRow)),
        next_cursor=next_cursor,
        unreadable=tuple(item for item in read if isinstance(item, BoardUnreadable)),
        answered_at=answer_time(response),
    )


async def leaderboard(http: Http, *, period: str, depth: int, sort_by: str = "PNL") -> list[BoardRow]:
    """The first ``depth`` rows of a board, in rank order.

    One request for up to 1000 rows (``limit=min(depth, 1000)``), then cursor pages until ``depth``
    rows or the end of the board. Spec 3.2: boards are offset walks that "can skip or repeat rows"
    across an hourly republication, so a wallet that a later page repeats is kept once, at its
    first (better) rank. ``depth`` counts rows, not ranks. A cursor served twice, or an empty page
    that says ``has_more``, is a :class:`PolymarketError` instead of a loop. Rows the parser does not
    understand are left out and their number is logged (as :func:`tokens` does); a caller that must
    report them reads :func:`leaderboard_page`.
    """
    if not isinstance(depth, int) or isinstance(depth, bool) or depth < 1:
        raise ValueError("depth must be a positive integer")
    rows: list[BoardRow] = []
    seen: set[str] = set()
    cursors: set[str] = set()
    cursor: str | None = None
    unreadable = 0
    try:
        for _ in range(MAX_PAGES):
            page = await leaderboard_page(
                http, period=period, limit=min(depth, MAX_LIMIT), cursor=cursor, sort_by=sort_by
            )
            cursor = page.next_cursor
            unreadable += len(page.unreadable)
            for row in page.rows:
                if row.address not in seen:
                    seen.add(row.address)
                    rows.append(row)
            if len(rows) >= depth or cursor is None:
                return rows[:depth]
            if not (page.rows or page.unreadable) or cursor in cursors:
                raise PolymarketError("data-api /v2/leaderboard: the cursor walk does not end")
            cursors.add(cursor)
        raise PolymarketError(f"data-api /v2/leaderboard: no end after {MAX_PAGES} pages")
    finally:
        if unreadable:
            log.warning("data-api /v2/leaderboard: %d unreadable leaderboard row(s) left out", unreadable)


# --- wallet fills ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Fill:
    """One trade row, normalized (spec 4.3). Values are copied from the row or computed from it.

    * ``ext_id`` = ``<transaction_hash>:<proxy_wallet>:<token_id>:<side>:<size>:<price>:<n>``
      (spec 6.7), from the canonical decimal text of size and price; ``n`` counts the rows of one
      transaction that agree on every other part, in served order, after all pages are merged. It
      does not depend on ``outcome_index``, ``event_slug`` or the page a row came on.
    * ``wallet`` is the row's own ``proxy_wallet`` (it may differ from the polled wallet for a
      multi-wallet account: OpenAPI, never observed, spec 16 item 13).
    * ``timestamp`` is the block time (epoch seconds), ``traded_at`` the same instant in UTC.
    * ``outcome_index`` is never 999: ``None`` while unknown (CTF token served with the placeholder;
      fill it with :func:`with_outcomes`) and for combination positions. ``outcome_source`` says
      where it came from (see :func:`outcome_index_of`; ``"token_lookup"`` after ``with_outcomes``).
    * ``side`` is ``"BUY"`` or ``"SELL"`` of the row's own token: buying NO is a BUY of the NO token.
    * ``shares`` and ``price`` (dollars per share, fee excluded) are exact; ``shares_text`` and
      ``price_text`` are the served text. ``usd`` = shares x price, computed exactly: no fee.
      ``cash`` is ``usdc_size`` as served (fee included: plus on a taker BUY, minus on a taker
      SELL); ``None`` on ``/v2/trades`` rows, which do not have it.
    * ``combo`` marks a combination position (token module 3, spec 7.3): never part of a cluster.
    * ``system``: ``"ctf"``, ``"v2_binary"``, ``"v2_neg_risk"`` or ``"combo"`` (:func:`position_system`).

    ``(ext_id, tx_hash, wallet, token_id, side, shares_text, price_text)`` is the 7-tuple that
    ``sources/polygon.py``'s ``confirm`` checks against the chain.
    """

    ext_id: str
    wallet: str
    timestamp: int
    traded_at: str
    condition_id: str
    token_id: str
    outcome_index: int | None
    outcome_source: str | None
    outcome: str
    side: str
    shares: Decimal
    price: Decimal
    usd: Decimal
    cash: Decimal | None
    tx_hash: str
    market_slug: str
    event_slug: str
    title: str
    combo: bool
    system: str
    shares_text: str
    price_text: str


@dataclass(frozen=True)
class Unreadable:
    """A row the parser did not understand: reported and counted, never guessed and never raised.

    ``key`` is stable for the same served row in every later poll (a digest of the fields that never
    change, plus an ordinal), so a caller can count it once. ``reason`` is one of
    ``not_an_object``, ``unknown_field``, ``not_a_trade`` (a known activity type other than TRADE:
    the ``type=TRADE`` filter was not honoured, an error of the request, not data),
    ``unknown_type``, ``no_transaction_hash``, ``bad_transaction_hash``, ``bad_wallet``,
    ``bad_side``, ``bad_token_id``, ``bad_condition_id``, ``bad_timestamp``, ``bad_size``,
    ``bad_price``, ``bad_usdc_size``, ``bad_outcome_index``, ``outcome_index_conflict``,
    ``combo_signs_disagree`` and ``bad_text``. ``bad_timestamp`` also covers a block time more than
    ``FUTURE_SLACK_SECONDS`` after the Data API's clock. ``wallet``, ``tx_hash`` and ``timestamp``
    are filled only when the served value is well formed: ``timestamp`` only for an integer above 0
    that is a date (a served 0 or -5 leaves it ``None``).
    """

    key: str
    reason: str
    detail: str
    row_type: str
    wallet: str
    tx_hash: str
    timestamp: int | None


@dataclass(frozen=True)
class WalletFills:
    """The result of one poll of one wallet.

    ``fills``: whole transactions, oldest first. ``rows``: rows served over ``pages`` pages. An
    empty result for a ``start`` at or below a timestamp already stored for this wallet is a red
    flag, not "no trades": the inclusive ``start`` must re-read that row (spec 2.2, 6.2).
    ``before_start``: how many served rows are older than ``start`` (the filter was not honoured);
    they are read like the others, so a fill keeps the key it had when it was first read.
    ``served_at``: when the Data API made the oldest page, on its own clock (:func:`served_time`);
    ``answered_at``: the Data API's clock as it sent the last page (:func:`answer_time`), what the
    caller compares its own clock with. ``None`` when no page said.
    """

    wallet: str
    start: int
    fills: tuple[Fill, ...]
    unreadable: tuple[Unreadable, ...]
    pages: int
    rows: int
    before_start: int = 0
    served_at: int | None = None
    answered_at: int | None = None


class _Bad(Exception):
    """Internal: one row cannot be read. Caught per row; never leaves :func:`read_fills`."""

    def __init__(self, reason: str, detail: str):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _combo_check(system: str, condition: str, served_index: Any, slug: str, is_combo: Any) -> None:
    """Spec 7.3 step 2: the token decides; any other sign that disagrees makes the row unreadable."""
    if is_combo is not None and not isinstance(is_combo, bool):
        raise _Bad("combo_signs_disagree", f"is_combo {_shown(is_combo)}")
    signs = []
    if len(condition) == 64:  # "0x" + 62 hex digits
        signs.append("a 62-digit condition_id")
    if served_index == PLACEHOLDER_INDEX and slug == "":
        signs.append("index 999 with an empty slug")
    if is_combo is True:
        signs.append("is_combo true")
    if system != "combo" and signs:
        raise _Bad("combo_signs_disagree", f"{system} token but {', '.join(signs)}")
    if system == "combo" and is_combo is False:
        raise _Bad("combo_signs_disagree", "combo token but is_combo false")


def _read_row(row: Any, typed: bool, clock: int | None = None) -> tuple[tuple[str, ...], dict[str, Any]]:
    """One row -> (the key parts without the ordinal, the other Fill fields). Raises :class:`_Bad`."""
    if not isinstance(row, dict):
        raise _Bad("not_an_object", f"a row is {type(row).__name__}, not an object")
    unknown = sorted(str(name) for name in row if name not in KNOWN_ROW_FIELDS)
    if unknown:
        raise _Bad(
            "unknown_field", "not in the 2026-12-13 schema: " + ", ".join(_shown(n, 30) for n in unknown[:5])
        )
    row_type = row.get("type")
    if (typed or "type" in row) and row_type != "TRADE":
        if isinstance(row_type, str) and row_type in ACTIVITY_TYPES:
            raise _Bad("not_a_trade", f"type {row_type} in a TRADE-only request")
        raise _Bad("unknown_type", f"type {_shown(row_type)}")
    tx = row.get("transaction_hash")
    if tx is None or tx == "":
        raise _Bad("no_transaction_hash", "transaction_hash missing or empty")
    if not isinstance(tx, str) or not _TX_HASH.fullmatch(tx):
        raise _Bad("bad_transaction_hash", f"transaction_hash {_shown(tx)}")
    wallet = row.get("proxy_wallet")
    if not isinstance(wallet, str) or not _WALLET.fullmatch(wallet):
        raise _Bad("bad_wallet", f"proxy_wallet {_shown(wallet)}")
    side = row.get("side")
    if side not in ("BUY", "SELL"):
        raise _Bad("bad_side", f"side {_shown(side)}")
    token = row.get("token_id")
    system = position_system(token)
    if system is None:
        raise _Bad("bad_token_id", f"token_id {_shown(token)}")
    condition = row.get("condition_id")
    if not isinstance(condition, str) or not _CONDITION.fullmatch(condition):
        raise _Bad("bad_condition_id", f"condition_id {_shown(condition)}")
    timestamp = _int(row.get("timestamp"))
    traded_at = _utc_from_epoch(timestamp) if timestamp is not None and timestamp > 0 else None
    if timestamp is None or traded_at is None:
        raise _Bad("bad_timestamp", f"timestamp {_shown(row.get('timestamp'))}")
    if clock is not None and timestamp > clock + FUTURE_SLACK_SECONDS:
        raise _Bad(
            "bad_timestamp", f"timestamp {timestamp} is {timestamp - clock} s after the Data API's clock"
        )
    size, price = _number(row.get("size")), _number(row.get("price"))
    if size is None or not MIN_FILL_AMOUNT <= size[0] < MAX_FILL_AMOUNT:
        raise _Bad(
            "bad_size", f"size {_shown(row.get('size'))} is not a number of shares from 0.000001 to 1e12"
        )
    if price is None or not MIN_FILL_PRICE <= price[0] <= 1:
        raise _Bad("bad_price", f"price {_shown(row.get('price'))} is not a price from 0.0000000001 to 1")
    cash: Decimal | None = None
    if row.get("usdc_size") is not None:
        served_cash = _number(row["usdc_size"])
        if served_cash is None or not (
            served_cash[0] == 0 or MIN_FILL_AMOUNT <= served_cash[0] < MAX_FILL_AMOUNT
        ):
            raise _Bad(
                "bad_usdc_size",
                f"usdc_size {_shown(row['usdc_size'])} is not 0 or dollars from 0.000001 to 1e12",
            )
        cash = served_cash[0]
    texts = {name: _row_text(row.get(name)) for name in ("title", "slug", "event_slug", "outcome")}
    not_text = [name for name, value in texts.items() if value is None]
    if not_text:
        raise _Bad("bad_text", f"{', '.join(not_text)} not a string")
    served_index = row.get("outcome_index")
    _combo_check(system, condition, served_index, texts["slug"] or "", row.get("is_combo"))
    index, source = outcome_index_of(token, served_index)
    if source == "unreadable":
        raise _Bad("bad_outcome_index", f"outcome_index {_shown(served_index)}")
    if source == "conflict":
        raise _Bad(
            "outcome_index_conflict", f"outcome_index {served_index} but token low byte {int(token) & 0xFF}"
        )
    with localcontext() as ctx:
        ctx.prec = 80  # exact: below 1e12 with 6 decimals, times at most 1 with 10 decimals
        usd = size[0] * price[0]
    tx, wallet, condition = tx.lower(), wallet.lower(), condition.lower()
    group = (tx, wallet, token, side, _canon(size[0]), _canon(price[0]))
    fields = {
        "wallet": wallet,
        "timestamp": timestamp,
        "traded_at": traded_at,
        "condition_id": condition,
        "token_id": token,
        "outcome_index": index,
        "outcome_source": source,
        "outcome": texts["outcome"],
        "side": side,
        "shares": size[0],
        "price": price[0],
        "usd": usd,
        "cash": cash,
        "tx_hash": tx,
        "market_slug": texts["slug"],
        "event_slug": texts["event_slug"],
        "title": texts["title"],
        "combo": system == "combo",
        "system": system,
        "shares_text": size[1],
        "price_text": price[1],
    }
    return group, fields


def _unreadable(row: Any, reason: str, detail: str, ordinal_of: dict[str, int]) -> Unreadable:
    stable = [row.get(name) for name in _STABLE_ROW_FIELDS] if isinstance(row, dict) else [row]
    digest = hashlib.sha256(json.dumps(stable, sort_keys=True, default=str).encode()).hexdigest()[:16]
    ordinal = ordinal_of.get(digest, 0)
    ordinal_of[digest] = ordinal + 1
    fields = row if isinstance(row, dict) else {}
    row_type, wallet, tx = fields.get("type"), fields.get("proxy_wallet"), fields.get("transaction_hash")
    stamp = _int(fields.get("timestamp"))  # a block time only when it is one: above 0 and a valid date
    return Unreadable(
        key=f"unreadable:{digest}:{ordinal}",
        reason=reason,
        detail=detail,
        row_type=row_type[:40] if isinstance(row_type, str) else "",
        wallet=wallet.lower() if isinstance(wallet, str) and _WALLET.fullmatch(wallet) else "",
        tx_hash=tx.lower() if isinstance(tx, str) and _TX_HASH.fullmatch(tx) else "",
        timestamp=stamp if stamp is not None and stamp > 0 and _utc_from_epoch(stamp) else None,
    )


def read_fills(
    rows: Sequence[Any], *, typed: bool = True, clock: int | None = None
) -> tuple[list[Fill], list[Unreadable]]:
    """Normalize served rows, in served order; pure. Never raises for a row.

    ``typed=True`` reads ``/v2/activity`` rows: every row must be ``type`` ``TRADE``. ``typed=False``
    reads ``/v2/trades`` rows, which have no ``type`` and no ``usdc_size`` (spec 4.2). Pass every
    row of one poll at once: the ordinal ``n`` of the fill key is counted over them. ``clock``, the
    Data API's clock as it answered (:func:`answer_time`), makes a row whose block time is more than
    ``FUTURE_SLACK_SECONDS`` after it unreadable; without it, block times are not bounded.
    """
    fills: list[Fill] = []
    unreadable: list[Unreadable] = []
    ordinal_of: dict[tuple[str, ...], int] = {}
    bad_ordinal_of: dict[str, int] = {}
    for row in rows:
        try:
            group, fields = _read_row(row, typed, clock)
        except _Bad as bad:
            unreadable.append(_unreadable(row, bad.reason, bad.detail, bad_ordinal_of))
            continue
        ordinal = ordinal_of.get(group, 0)
        ordinal_of[group] = ordinal + 1
        fills.append(Fill(ext_id=":".join((*group, str(ordinal))), **fields))
    return fills, unreadable


def cluster_key(fill: Fill) -> str | None:
    """``"<condition_id>:<outcome_index>"`` for a fill that counts as bought (spec 6.6, 7.3), else None.

    ``None`` for a SELL, a combination position, and while the outcome index is unknown. The signal
    key of ARCHITECTURE.md appends the unix time of the cluster's opening fill to it.
    """
    if fill.side != "BUY" or fill.combo or fill.outcome_index is None:
        return None
    return f"{fill.condition_id}:{fill.outcome_index}"


def _served_time(row: Any) -> int:
    value = _int(row.get("timestamp")) if isinstance(row, dict) else None
    return value if value is not None else 0


async def wallet_fills(http: Http, wallet: str, *, start: int, limit: int = 500) -> WalletFills:
    """Every TRADE row of ``wallet`` with a block time at or after ``start``, oldest first.

    The polling request of spec 6.2: ``GET /v2/activity?user=<wallet>&type=TRADE&sort_direction=ASC
    &start=<start>&limit=<limit>``, then ``&cursor=<next_cursor>`` with every filter re-sent (the
    feed's cursor holds no filter, spec 2.1) until ``has_more`` is false. Ordinals are counted after
    all pages are merged, so a fill gets the same ``ext_id`` whatever page it came on. A row that
    cannot be read lands in ``unreadable``, also one whose block time is more than
    ``FUTURE_SLACK_SECONDS`` after the last readable ``Date`` of the pages (none is bounded when no
    page had one). A row older than ``start`` (the filter was not honoured) is read like the others
    and counted in ``before_start``: the caller decides.
    """
    address = _wallet(wallet)
    if not isinstance(start, int) or isinstance(start, bool) or start < 0:
        raise ValueError("start must be epoch seconds")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    route = "data-api /v2/activity"
    base = {
        "user": address,
        "type": "TRADE",
        "sort_direction": "ASC",
        "start": str(start),
        "limit": str(limit),
    }
    rows: list[Any] = []
    cursors: set[str] = set()
    cursor: str | None = None
    pages = 0
    served: int | None = None
    answered: int | None = None
    while True:
        params = dict(base, cursor=cursor) if cursor else dict(base)
        resp = await _get(http, DATA_API + "/activity", params)
        data, cursor = _page(_decode(resp, route), route)
        made, clock = served_time(resp), answer_time(resp)
        if made is not None:
            served = made if served is None else min(served, made)
        if clock is not None:
            answered = clock
        pages += 1
        rows.extend(data)
        if cursor is None:
            break
        if cursor in cursors or pages >= MAX_PAGES:
            raise PolymarketError(f"{route}: the cursor walk does not end (page {pages})")
        cursors.add(cursor)
    # All rows of a transaction share one timestamp and every ordinal is counted within one
    # transaction, so a row older than start does not change the key of any other row.
    ordered = sorted(rows, key=_served_time)
    fills, unreadable = read_fills(ordered, typed=True, clock=answered)
    return WalletFills(
        wallet=address,
        start=start,
        fills=tuple(fills),
        unreadable=tuple(unreadable),
        pages=pages,
        rows=len(rows),
        before_start=sum(1 for row in ordered if 0 < _served_time(row) < start),
        served_at=served,
        answered_at=answered,
    )


@dataclass(frozen=True)
class NewestTrade:
    """The answer to a newest-trade probe (spec 3.4).

    ``traded_at`` is the block time of the wallet's newest TRADE row; ``None`` with ``failed`` empty
    means the wallet has no TRADE row at all; ``failed`` names why an answer could not be used.
    ``unreadable`` is the newest row when the parser cannot read it (``failed`` says so too), under
    the key that a poll of the same wallet gives the same row (:func:`wallet_fills`), so that a
    caller can record it once whichever request sees it first.
    """

    traded_at: str | None = None
    failed: str | None = None
    unreadable: Unreadable | None = None


async def newest_trade(http: Http, wallet: str, *, clock: int | None = None) -> NewestTrade:
    """The newest TRADE row of ``wallet``: ``GET /v2/activity?user=<wallet>&type=TRADE
    &sort_direction=DESC&limit=1`` (spec 3.4), one request.

    The row's block time may be at most ``FUTURE_SLACK_SECONDS`` after the answer's ``Date``, or,
    when the answer carries no ``Date`` in the form :func:`answer_time` reads, after ``clock`` (epoch
    seconds) when given: beyond that the row is unreadable (``bad_timestamp``), as in a poll
    (R4W-05: an RFC 850 ``Date`` let a year-9999 row through). Never raises for an answer it cannot
    read (``failed`` says why), a body nested deeper than the parser follows included; raises
    :class:`~insiderdesk.http.HostBlocked` on a refusal or cool-down and ``ValueError`` for an
    address that is not a wallet.
    """
    params = {"user": _wallet(wallet), "type": "TRADE", "sort_direction": "DESC", "limit": "1"}
    try:
        response = await _get(http, DATA_API + "/activity", params)
    except HostBlocked:
        raise
    except HTTPError as exc:
        return NewestTrade(failed=describe_error(exc))
    try:
        body = json.loads(response.content, parse_float=_Served)
    except (ValueError, RecursionError):
        return NewestTrade(failed="the answer is not JSON")
    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return NewestTrade(failed="the answer has no 'data' array")
    if not rows:
        return NewestTrade()
    answered = answer_time(response)
    fills, unreadable = read_fills(rows[:1], typed=True, clock=clock if answered is None else answered)
    if not fills:
        row = unreadable[0] if unreadable else None
        reason = row.reason if row is not None else "unreadable"
        return NewestTrade(failed=f"the newest row could not be read ({reason})", unreadable=row)
    return NewestTrade(traded_at=fills[0].traded_at)


# --- token lookup ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class TokenInfo:
    """One token as ``GET /v2/tokens`` describes it (spec 7.1).

    Reference fields, which "never change" (OpenAPI): ``token_id``, ``condition_id`` (the market's
    condition id as every other route serves it: the first half of the cluster key),
    ``outcome_index`` (the second half), ``module`` (``v1_ctf``, ``binary``, ``neg_risk``, ``combo``,
    ``directional``), ``structural_condition_id``, ``opposite_token_id``, ``market_slug``,
    ``event_slug``, ``event_id``, ``neg_risk``, ``question_index``. The others may lag by up to a
    minute (OpenAPI names ``closed``, ``resolved``, ``final_price`` and ``outcome``); with
    ``cached=True`` the entry came from the store and ``outcome``, ``title``, ``closed``,
    ``resolved`` and ``final_price`` are ``None``: they are never cached.
    """

    token_id: str
    condition_id: str
    outcome_index: int
    module: str
    market_slug: str
    event_slug: str
    neg_risk: bool | None
    opposite_token_id: str | None
    structural_condition_id: str | None
    event_id: int | None
    question_index: int | None
    outcome: str | None
    title: str | None
    closed: bool | None
    resolved: bool | None
    final_price: Decimal | None
    cached: bool = False


_CACHED_TOKEN_FIELDS = (
    "condition_id", "outcome_index", "module", "market_slug", "event_slug", "neg_risk", "opposite_token_id",
    "structural_condition_id", "event_id", "question_index",
)  # fmt: skip


def _reference(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """The reference fields of a token row (served or cached), checked; None when one is malformed."""
    condition, index, module = row.get("condition_id"), _int(row.get("outcome_index")), row.get("module")
    structural, opposite = row.get("structural_condition_id"), row.get("opposite_token_id")
    if (
        not isinstance(condition, str)
        or not _CONDITION.fullmatch(condition)
        or index is None
        or not 0 <= index <= 255
    ):
        return None
    if not isinstance(module, str) or not module:
        return None
    if structural is not None and (not isinstance(structural, str) or not _CONDITION.fullmatch(structural)):
        return None
    if opposite is not None and _token_int(opposite) is None:
        return None
    return {
        "condition_id": condition.lower(),
        "outcome_index": index,
        "module": module,
        "market_slug": _opt_text(row.get("market_slug")) or "",
        "event_slug": _opt_text(row.get("event_slug")) or "",
        "neg_risk": _flag(row.get("neg_risk")),
        "opposite_token_id": opposite,
        "structural_condition_id": structural.lower() if structural else None,
        "event_id": _int(row.get("event_id")),
        "question_index": _int(row.get("question_index")),
    }


def _token_info(row: Any, *, cached_for: str | None = None) -> TokenInfo | None:
    """A served token row (or, with ``cached_for``, a cached reference dict) -> TokenInfo; None if malformed.

    A V2 position id whose low byte disagrees with ``outcome_index`` is malformed: it contradicts
    the documented layout (spec 10.2).
    """
    if not isinstance(row, dict):
        return None
    token = cached_for if cached_for is not None else row.get("token_id")
    reference = _reference(row)
    if _token_int(token) is None or reference is None:
        return None
    if position_system(token) != "ctf" and int(token) & 0xFF != reference["outcome_index"]:
        return None
    if cached_for is not None:
        return TokenInfo(
            token_id=token, outcome=None, title=None, closed=None, resolved=None, final_price=None, cached=True,
            **reference,
        )  # fmt: skip
    return TokenInfo(
        token_id=token,
        outcome=_opt_text(row.get("outcome")),
        title=_opt_text(row.get("title")),
        closed=_flag(row.get("closed")),
        resolved=_flag(row.get("resolved")),
        final_price=_decimal(row.get("final_price")),
        **reference,
    )


async def tokens(http: Http, token_ids: Iterable[str], *, store: Store | None = None) -> dict[str, TokenInfo]:
    """``GET /v2/tokens?token_id=<up to 50, comma separated>`` for every id -> ``{token_id: TokenInfo}``.

    An unknown id is simply absent (spec 7.1; verified live with one unknown id): retry it later.
    With a ``store``, the reference fields are cached for ever under ``pm:token:<token id>`` and a
    cached id is not requested again; the changing fields are never cached. A served row that is
    malformed, contradicts the token layout or was not asked for is left out and logged (count only).
    """
    wanted = list(dict.fromkeys(_token(token) for token in token_ids))
    found: dict[str, TokenInfo] = {}
    if store is not None:
        for token in wanted:
            info = _token_info(store.kv_get(TOKEN_CACHE_PREFIX + token), cached_for=token)
            if info is not None:
                found[token] = info
    missing = [token for token in wanted if token not in found]
    route = "data-api /v2/tokens"
    for first in range(0, len(missing), TOKENS_PER_CALL):
        batch = missing[first : first + TOKENS_PER_CALL]
        body = _decode(await _get(http, DATA_API + "/tokens", {"token_id": ",".join(batch)}), route)
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            raise PolymarketError(f"{route}: no 'data' array")
        left_out = 0
        for row in body["data"]:
            info = _token_info(row)
            if info is None or info.token_id not in batch:
                left_out += 1
                continue
            found[info.token_id] = info
            if store is not None:
                store.kv_set(
                    TOKEN_CACHE_PREFIX + info.token_id, {k: getattr(info, k) for k in _CACHED_TOKEN_FIELDS}
                )
        if left_out:
            log.warning("%s: left out %d row(s) that were malformed or not asked for", route, left_out)
    return found


def with_outcomes(fills: Iterable[Fill], infos: Mapping[str, TokenInfo]) -> list[Fill]:
    """Fill the unknown outcome index and empty enrichment fields of ``fills`` from a token lookup; pure.

    Only when the lookup's ``condition_id`` equals the fill's: ``outcome_index`` (source
    ``"token_lookup"``) when it was unknown, and ``event_slug``, ``market_slug``, ``title``,
    ``outcome`` when they are empty (a fresh row has an empty ``event_slug``, spec 4.6). When the
    lookup disagrees with the fill (condition id, or a known outcome index) nothing is picked:
    ``outcome_index`` becomes ``None`` with source ``"conflict"``. Combination positions and fills
    without a lookup are returned unchanged.
    """
    result: list[Fill] = []
    for fill in fills:
        info = infos.get(fill.token_id)
        if fill.combo or info is None:
            result.append(fill)
            continue
        if info.condition_id != fill.condition_id or fill.outcome_index not in (None, info.outcome_index):
            result.append(replace(fill, outcome_index=None, outcome_source="conflict"))
            continue
        changes: dict[str, Any] = {}
        if fill.outcome_index is None:
            changes.update(outcome_index=info.outcome_index, outcome_source="token_lookup")
        for name in ("event_slug", "market_slug", "title", "outcome"):
            looked_up = getattr(info, name)
            if not getattr(fill, name) and looked_up:
                changes[name] = looked_up
        result.append(replace(fill, **changes) if changes else fill)
    return result


# --- market metadata (Gamma) -------------------------------------------------------------------------
@dataclass(frozen=True)
class Market:
    """One market as Gamma serves it (spec 7.2, 7.5). Dates are UTC ``YYYY-MM-DDTHH:MM:SSZ`` or None.

    * ``end_date`` (``endDate``) is the schedule, not the resolution time; ``closed_time``
      (``closedTime``) is when it closed. ``umaEndDate`` is malformed and never read.
    * ``closed``, ``accepting_orders`` decide whether it still trades; a resolved market keeps
      ``active: true``, so ``active`` is not read. ``resolution_status`` is ``resolutionStatus``
      (v2) or ``umaResolutionStatus`` (v1). These are CDN snapshots up to 300 seconds old.
    * ``liquidity`` and ``volume`` are the served decimal strings, exact (float noise such as
      ``607156.24055799998`` included), ``None`` when absent: ``liquidity`` is absent on the closed
      markets of the fixtures, but a market closed minutes earlier served ``"0"`` (live,
      2026-12-13), and a market that never traded had no ``volume``.
    * ``start_date`` (``startDate``), ``created_at`` (``createdAt``) as served; ``event_start`` is
      ``eventStartTime``, or ``gameStartTime`` when that is absent (spec 7.2: two formats of the
      same instant).
    * ``series_slug``, ``recurrence`` come from the market's single event (``seriesSlug`` and the
      ``recurrence`` of its series), as served. ``recurring_seconds`` is the period with which the
      market itself recurs, and is known only when the market's own window says so: the series
      period (:func:`recurring_seconds_of`) when ``endDate - event_start`` is exactly that long,
      else ``None``. A series' recurrence is its posting cadence, not proof that its markets recur:
      league series are served ``daily`` while each of their markets is one match (fixtures:
      ``counter-strike`` with a 21,600 s match window, ``la-liga-2025`` and
      ``primera-divisin-argentina`` with 0 s, ``endDate`` being the kick-off). The three short-term
      crypto markets measured live on 2026-12-13 have windows of exactly 300, 900 and 3,600 s, their
      series periods; that test is the judgement, re-measure it after 2026-12-14. A daily market
      whose window is shorter than a day (Munich weather: 46,800 s) is not known to recur either.
    """

    condition_id: str
    question: str
    market_slug: str
    event_slug: str
    end_date: str | None
    closed: bool | None
    accepting_orders: bool | None
    liquidity: Decimal | None
    volume: Decimal | None
    neg_risk: bool | None
    version: str | None
    start_date: str | None
    created_at: str | None
    event_start: str | None
    closed_time: str | None
    resolution_status: str | None
    series_slug: str | None
    recurrence: str | None
    recurring_seconds: int | None
    gamma_id: str | None


_RECURRENCE_SECONDS = {"5m": 300, "15m": 900, "hourly": 3600, "daily": 86_400, "weekly": 604_800}
_RECURRENCE_CODE = re.compile(r"([1-9][0-9]{0,3})([mh])")


def recurring_seconds_of(recurrence: str | None) -> int | None:
    """The period in seconds of a Gamma series ``recurrence`` code; ``None`` when there is none.

    The served field: ``events[0].series[].recurrence`` of a market from ``/markets/keyset`` (the
    market object itself has no recurrence). Verified on 2026-12-13 (live, 09:51 UTC):
    ``btc-updown-5m-1797155100`` (series ``btc-up-or-down-5m``) has ``"5m"``,
    ``btc-updown-15m-1797155100`` ``"15m"``, ``btc-updown-1h-1797152400`` ``"hourly"``, and for each
    of the three ``endDate - eventStartTime`` is exactly 300, 900 and 3600 seconds. Other markets of
    the same request: ``"daily"`` (Munich weather), ``"weekly"`` (BTC multi strikes, Elon tweets),
    ``"monthly"`` (best AI company); in the fixtures ``"daily"`` (three football and esports
    leagues) and ``"monthly"`` (FOMC). The first 50 series of ``GET /series`` held ``daily``,
    ``weekly``, ``monthly``, ``annual`` and no recurrence at all. So a series period alone does not
    say that a market recurs: :func:`parse_market` keeps it as ``Market.recurring_seconds`` only
    when the market's own window is exactly that long (see :class:`Market`).

    Decoded: ``5m``, ``15m``, ``hourly``, ``daily`` (86,400), ``weekly`` (604,800); any other
    ``<n>m`` / ``<n>h`` as n minutes / hours (judgement: the grammar of ``5m`` and ``15m``). ``monthly``
    and ``annual`` have no fixed length and give ``None``, as does an unknown code or no series.
    """
    if not isinstance(recurrence, str):
        return None
    if recurrence in _RECURRENCE_SECONDS:
        return _RECURRENCE_SECONDS[recurrence]
    match = _RECURRENCE_CODE.fullmatch(recurrence)
    if match is None:
        return None
    return int(match.group(1)) * (60 if match.group(2) == "m" else 3600)


def _single_event(obj: Mapping[str, Any]) -> Mapping[str, Any] | None:
    events = obj.get("events")
    if isinstance(events, list) and len(events) == 1 and isinstance(events[0], dict):
        return events[0]
    return None


def _series(event: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    """``(series slug, recurrence)`` of an event; the recurrence only when all its series agree."""
    if event is None:
        return None, None
    series = event.get("series")
    listed = [item for item in series if isinstance(item, dict)] if isinstance(series, list) else []
    recurrences = {_opt_text(item.get("recurrence")) for item in listed}
    recurrence = recurrences.pop() if len(recurrences) == 1 else None
    slug = _opt_text(event.get("seriesSlug"))
    if slug is None and len(listed) == 1:
        slug = _opt_text(listed[0].get("slug"))
    return slug, recurrence


def _own_period(recurrence: str | None, start: datetime | None, end: datetime | None) -> int | None:
    """The period with which a market itself recurs: its series period when the market's own window
    ``[start, end]`` is exactly that long, else ``None`` (the rule and its evidence: :class:`Market`)."""
    period = recurring_seconds_of(recurrence)
    if period is None or start is None or end is None:
        return None
    return period if int((end - start).total_seconds()) == period else None


def parse_market(obj: Any) -> Market:
    """One Gamma market object -> :class:`Market`; pure. Raises :class:`PolymarketError` without a
    well-formed ``conditionId``. ``events`` is present on ``/markets/keyset`` and ``/markets/slug``
    answers, absent on ``/markets/<id>`` (then the event and series fields are empty)."""
    if not isinstance(obj, dict):
        raise PolymarketError("gamma market: not an object")
    condition = obj.get("conditionId")
    if not isinstance(condition, str) or not _CONDITION.fullmatch(condition):
        raise PolymarketError("gamma market: no well-formed 'conditionId'")
    event = _single_event(obj)
    series_slug, recurrence = _series(event)
    status = obj.get("resolutionStatus")
    if status is None:
        status = obj.get("umaResolutionStatus")
    gamma_id = obj.get("id")
    start = _utc_moment(obj.get("eventStartTime")) or _utc_moment(obj.get("gameStartTime"))
    end = _utc_moment(obj.get("endDate"))
    return Market(
        condition_id=condition.lower(),
        question=_opt_text(obj.get("question")) or "",
        market_slug=_opt_text(obj.get("slug")) or "",
        event_slug=(_opt_text(event.get("slug")) or "") if event is not None else "",
        end_date=iso(end) if end is not None else None,
        closed=_flag(obj.get("closed")),
        accepting_orders=_flag(obj.get("acceptingOrders")),
        liquidity=_decimal(obj.get("liquidity")),
        volume=_decimal(obj.get("volume")),
        neg_risk=_flag(obj.get("negRisk")),
        version=_opt_text(obj.get("version")),
        start_date=_utc_text(obj.get("startDate")),
        created_at=_utc_text(obj.get("createdAt")),
        event_start=iso(start) if start is not None else None,
        closed_time=_utc_text(obj.get("closedTime")),
        resolution_status=_opt_text(status),
        series_slug=series_slug,
        recurrence=recurrence,
        recurring_seconds=_own_period(recurrence, start, end),
        gamma_id=str(gamma_id) if isinstance(gamma_id, str) or _int(gamma_id) is not None else None,
    )


async def market(http: Http, condition_id: str) -> Market | None:
    """``GET gamma-api /markets/keyset?condition_ids=<id>&closed=any`` -> the market, or ``None``.

    ``closed=any`` because closed markets are hidden by default (spec 7.2). ``None`` when Gamma does
    not know the condition id (a combo condition, a market not listed yet).
    """
    cid = _condition(condition_id)
    route = "gamma /markets/keyset"
    body = _decode(
        await _get(http, GAMMA_API + "/markets/keyset", {"condition_ids": cid, "closed": "any"}), route
    )
    if not isinstance(body, dict) or not isinstance(body.get("markets"), list):
        raise PolymarketError(f"{route}: no 'markets' array")
    found = [
        m
        for m in body["markets"]
        if isinstance(m, dict) and isinstance(m.get("conditionId"), str) and m["conditionId"].lower() == cid
    ]
    if len(found) > 1:
        raise PolymarketError(f"{route}: {len(found)} markets for one condition id")
    return parse_market(found[0]) if found else None


# --- prices and settlement ---------------------------------------------------------------------------
def _book_top(body: Any, token_id: str) -> tuple[Decimal | None, Decimal | None]:
    """Best bid and best ask of a CLOB book object (spec 9): the highest bid and the lowest ask.

    Bids are served ascending and asks descending (best = last element); taking the maximum and the
    minimum gives the same answer without relying on the order. Levels of size 0 are ignored.
    """
    route = "clob /book"
    if not isinstance(body, dict):
        raise PolymarketError(f"{route}: not an object")
    if body.get("asset_id") != token_id:
        raise PolymarketError(f"{route}: the book is not for the token asked for")
    best: list[Decimal | None] = []
    for side, pick in (("bids", max), ("asks", min)):
        levels = body.get(side)
        if not isinstance(levels, list):
            raise PolymarketError(f"{route}: no '{side}' array")
        quoted: list[Decimal] = []
        for position, level in enumerate(levels):
            price = _decimal(level.get("price")) if isinstance(level, dict) else None
            size = _decimal(level.get("size")) if isinstance(level, dict) else None
            if price is None or size is None or not 0 < price < 1 or size < 0:
                raise PolymarketError(f"{route}: {side}[{position}] is not a price level")
            if size > 0:
                quoted.append(price)
        best.append(pick(quoted) if quoted else None)
    return best[0], best[1]


async def top_of_book(http: Http, token_id: str) -> tuple[Decimal | None, Decimal | None]:
    """``GET clob /book?token_id=<id>`` -> ``(best_bid, best_ask)``, exact; ``None`` for an empty side.

    A 404 with the documented body (``{"error": "No orderbook exists for the requested token id"}``)
    means no live price and gives ``(None, None)``: served for an unknown token (spec 9,
    ``clob_price_unknown_token_404.json``, captured on ``/price``) and, live on 2026-12-13 on
    ``/book``, for the token of a V2 market seven minutes after it closed and resolved
    (``clob_book_closed_v2_404_live.json``). A 404 with any other body is a
    :class:`PolymarketError`: a moved route must not read as "no price".
    """
    tid = _token(token_id)
    route = "clob /book"
    resp = await _get(http, CLOB_API + "/book", {"token_id": tid}, ok=(404,))
    body = _decode(resp, route)
    if resp.status == 404:
        if isinstance(body, dict) and body.get("error") == NO_ORDERBOOK:
            return None, None
        raise PolymarketError(f"{route}: a 404 without the documented error body")
    return _book_top(body, tid)


async def ledger_token_top(http: Http, token_id: str) -> tuple[float | None, float | None]:
    """The paper ledger's price hook (``paper.TokenTop``): :func:`top_of_book` as floats."""
    bid, ask = await top_of_book(http, token_id)
    return (float(bid) if bid is not None else None, float(ask) if ask is not None else None)


@dataclass(frozen=True)
class Resolution:
    """One row of ``GET /v2/resolutions`` (spec 7.5): the resolution state of a condition.

    ``status`` as served (``active``, ``posed``, ``resolved``). ``payouts`` (parts per million per
    outcome index, e.g. ``(1000000, 0)``) is served on resolved rows only. ``updated_at`` is
    ``last_update_timestamp``, served either as ISO text (``"2026-12-12T14:18:34Z"``) or as a string
    of epoch seconds (``"1764011193"``); both are read, anything else is ``None``.
    """

    condition_id: str
    status: str
    payouts: tuple[int, ...] | None
    resolved_at: str | None
    resolved_block: int | None
    updated_at: str | None

    def payout(self, outcome_index: int) -> Decimal | None:
        """Dollars paid per share of ``outcome_index`` (0 to 1), exact; ``None`` unless the condition
        is resolved and its payouts are non-negative integers that sum to 1,000,000."""
        payouts = self.payouts
        if self.status != "resolved" or not payouts or not 0 <= outcome_index < len(payouts):
            return None
        if sum(payouts) != PAYOUT_DENOMINATOR:
            return None
        return Decimal(payouts[outcome_index]) / PAYOUT_DENOMINATOR


def _updated_at(value: Any) -> str | None:
    if isinstance(value, str) and _EPOCH_TEXT.fullmatch(value):
        return _utc_from_epoch(int(value))
    return _utc_text(value)


def _resolution(row: Any) -> Resolution | None:
    if not isinstance(row, dict):
        return None
    condition, status, payouts = row.get("condition_id"), row.get("status"), row.get("payouts")
    if not isinstance(condition, str) or not _CONDITION.fullmatch(condition) or not isinstance(status, str):
        return None
    readable = (
        isinstance(payouts, list) and bool(payouts) and all(_int(p) is not None and p >= 0 for p in payouts)
    )
    return Resolution(
        condition_id=condition.lower(),
        status=status,
        payouts=tuple(payouts) if readable else None,
        resolved_at=_utc_text(row.get("resolved_at")),
        resolved_block=_int(row.get("resolved_block")),
        updated_at=_updated_at(row.get("last_update_timestamp")),
    )


async def resolutions(http: Http, condition_ids: Iterable[str]) -> dict[str, Resolution]:
    """``GET /v2/resolutions?condition=<up to 20, comma separated>`` -> ``{condition_id: Resolution}``.

    A condition the route does not know is absent. Two rows for one condition are a
    :class:`PolymarketError` (OpenAPI: condition-grain rows). The route is cached for 5 seconds.
    """
    wanted = list(dict.fromkeys(_condition(cid) for cid in condition_ids))
    route = "data-api /v2/resolutions"
    found: dict[str, Resolution] = {}
    for first in range(0, len(wanted), RESOLUTIONS_PER_CALL):
        batch = wanted[first : first + RESOLUTIONS_PER_CALL]
        body = _decode(await _get(http, DATA_API + "/resolutions", {"condition": ",".join(batch)}), route)
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            raise PolymarketError(f"{route}: no 'data' array")
        for row in body["data"]:
            resolution = _resolution(row)
            if resolution is None or resolution.condition_id not in batch:
                log.warning("%s: left out a row that was malformed or not asked for", route)
                continue
            if resolution.condition_id in found:
                raise PolymarketError(f"{route}: two rows for {resolution.condition_id}")
            found[resolution.condition_id] = resolution
    return found


async def _outcome_index_for(http: Http, condition_id: str, token_id: str) -> int:
    """The outcome index of ``token_id`` in ``condition_id``: the low byte of a native V2 token,
    else the token lookup (which must agree on the condition)."""
    value = int(token_id)
    if (
        position_system(token_id) in ("v2_binary", "v2_neg_risk")
        and f"0x{value & ~0xFF:064x}" == condition_id
    ):
        return value & 0xFF
    info = (await tokens(http, [token_id])).get(token_id)
    if info is None or info.condition_id != condition_id:
        raise PolymarketError(f"data-api /v2/tokens: token {token_id} is not an outcome of {condition_id}")
    return info.outcome_index


async def ledger_settlement(http: Http, condition_id: str, token_id: str) -> float | None:
    """The paper ledger's settlement hook (``paper.Settlement``): the payout per share of
    ``token_id`` (0.0 to 1.0) once ``condition_id`` has resolved, else ``None``.

    From ``/v2/resolutions`` (payouts in parts per million, spec 7.5); the outcome index of the
    token from its low byte (native V2) or from ``/v2/tokens``. Live on 2026-12-13: the BTC 5-minute
    market of 09:45-09:50 UTC was ``resolved`` with ``payouts`` ``[1000000, 0]`` at 09:50:23, and
    its "Up" token had ``final_price`` 1.0. Gamma's ``umaEndDate`` is not used (malformed offset).
    A resolved row without readable payouts is a :class:`PolymarketError`, never a guessed price.
    """
    settled = await ledger_resolution(http, condition_id, token_id)
    return settled[0] if settled is not None else None


async def ledger_resolution(http: Http, condition_id: str, token_id: str) -> tuple[float, str | None] | None:
    """:func:`ledger_settlement` with the moment the condition resolved: ``(payout, resolved_at)``,
    ``resolved_at`` as the route serves it (``None`` when it serves none), so that the ledger stamps
    the exit when the market resolved rather than when it noticed."""
    cid, tid = _condition(condition_id), _token(token_id)
    resolution = (await resolutions(http, [cid])).get(cid)
    if resolution is None or resolution.status != "resolved":
        return None
    payout = resolution.payout(await _outcome_index_for(http, cid, tid))
    if payout is None:
        raise PolymarketError(f"data-api /v2/resolutions: {cid} is resolved without readable payouts")
    return float(payout), resolution.resolved_at


# --- links, health, errors ---------------------------------------------------------------------------
def market_url(event_slug: str, market_slug: str) -> str:
    """The page of a market, for an alert (spec 7.4).

    ``https://polymarket.com/event/<event_slug>/<market_slug>``: observed 200, it opens the event
    with the market selected. With an empty event slug (a fresh row, spec 4.6) the fallback is
    ``https://polymarket.com/market/<market_slug>`` (observed: a 307 to the two-segment page); with
    an empty market slug ``https://polymarket.com/event/<event_slug>`` (observed 200). Both empty
    is a ``ValueError``: there is no page to link. Slugs are percent-encoded.
    """
    event = quote(event_slug or "", safe="")
    slug = quote(market_slug or "", safe="")
    if event and slug:
        return f"{SITE}/event/{event}/{slug}"
    if slug:
        return f"{SITE}/market/{slug}"
    if event:
        return f"{SITE}/event/{event}"
    raise ValueError("a market link needs an event slug or a market slug")


def tx_url(tx_hash: str) -> str:
    """``https://polygonscan.com/tx/<tx_hash>`` (the same pattern as ``web/app.py``).

    Not verified: the vendor docs use this host for addresses, and polygonscan answered the recon
    client with a 403 challenge, so the spec could not fetch a transaction page (spec 7.4, 16 item
    21). A link for people only; nothing here fetches it.
    """
    if not isinstance(tx_hash, str) or not _TX_HASH.fullmatch(tx_hash):
        raise ValueError(f"not a transaction hash: {_shown(tx_hash)}")
    return EXPLORER_TX + tx_hash.lower()


async def status(http: Http) -> dict[str, Any]:
    """``GET /v2/status`` (spec 6.8): how far behind the chain the Data API is serving.

    Keys: ``lag_seconds`` (``serving.lag_seconds``, the worst age across the serving projections;
    3 in the fixture, 2 live on 2026-12-13 09:55 UTC), ``worst``, ``computed_at`` (UTC),
    ``age_seconds`` (age of that snapshot), ``max_synced_block``, ``min_synced_block``,
    ``cursors`` (211 ingestion cursors on both readings) and ``answered_at``, the Data API's clock as
    it answered (:func:`answer_time`, else ``computed_at`` plus ``age_seconds``, which equal the
    ``Date`` header in the fixture). Only ``lag_seconds`` is required; the others are ``None`` when
    absent. Before its first refresh the route answers 503 ("not measured yet" is not
    "no lag", OpenAPI), which propagates as :class:`~insiderdesk.http.HTTPError`.
    """
    route = "data-api /v2/status"
    resp = await _get(http, DATA_API + "/status", {})
    body = _decode(resp, route)
    data = body.get("data") if isinstance(body, dict) else None
    serving = data.get("serving") if isinstance(data, dict) else None
    lag = _int(serving.get("lag_seconds")) if isinstance(serving, dict) else None
    if not isinstance(data, dict) or not isinstance(serving, dict) or lag is None or lag < 0:
        raise PolymarketError(f"{route}: no 'data.serving.lag_seconds'")
    ingestion = data.get("ingestion") if isinstance(data.get("ingestion"), dict) else {}
    computed_at, age = _utc_moment(data.get("computed_at")), _int(data.get("age_seconds"))
    answered_at = answer_time(resp)
    if answered_at is None and computed_at is not None:
        answered_at = int(computed_at.timestamp()) + (age or 0)
    return {
        "lag_seconds": lag,
        "worst": _opt_text(serving.get("worst")),
        "computed_at": _utc_text(data.get("computed_at")),
        "age_seconds": age,
        "max_synced_block": _int(ingestion.get("max_synced_block")),
        "min_synced_block": _int(ingestion.get("min_synced_block")),
        "cursors": _int(ingestion.get("cursors")),
        "answered_at": answered_at,
    }


def answer_time(resp: Response) -> int | None:
    """The Data API's clock as it answered, in epoch seconds: the ``Date`` header, which on
    data-api.polymarket.com carries the current time also on a CDN cache hit
    (tests/fixtures/polymarket/MANIFEST.md). ``None`` without a ``Date`` in the one form HTTP
    prescribes (``Sun, 13 Dec 2026 04:58:01 GMT``, as all 319 answers of the recon log carried it):
    no other text is parsed. The bot compares its own clock with this one (TIME-3), and bounds what
    the comparison can move (bots/whales.py, ``MAX_LEAD_SECONDS``)."""
    text = resp.headers.get("date", "").strip()
    if not _HTTP_DATE.fullmatch(text):
        return None
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if moment is None or moment.tzinfo is None:
        return None
    return int(moment.timestamp())


def served_time(resp: Response) -> int | None:
    """When a Data API answer was made, on the Data API's clock: :func:`answer_time` less the
    ``Age`` of a cached copy (its rows are ``age`` seconds older than the ``Date``). The bot anchors
    its polls on this moment, not on the machine's clock (TIME-3). An ``Age`` is read only as 1 to 6
    ASCII digits of at most ``MAX_CACHE_AGE_SECONDS``; any other value is ignored (R3W-04: ``²`` or
    5,000 digits made ``int()`` raise, and ``10**10`` sent the next polls back to 1970)."""
    answered = answer_time(resp)
    if answered is None:
        return None
    age = resp.headers.get("age", "").strip()
    seconds = int(age) if _AGE_TEXT.fullmatch(age) else 0
    return answered - (seconds if seconds <= MAX_CACHE_AGE_SECONDS else 0)


def _plain(text: str, limit: int = 200) -> str:
    cleaned = "".join(ch if ch.isprintable() else " " for ch in text).strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 3] + "..."


def describe_error(exc: HTTPError) -> str:
    """A short description of a failed Polymarket request, safe to log and to store.

    Reads the documented error bodies: the Data API's ``{"error", "code", "parameter",
    "retryable", "trace_id"}`` (spec 2.2; ``retryable: false`` must not be retried), the 410 of
    the retired v1 Data API and of ``lb-api`` (``{"error": "... has been retired ..."}``), Gamma's
    ``{"type", "error"}`` and the CLOB's ``{"error"}``. Any other body gives ``HTTP <status>``. A
    request that got no HTTP answer at all (status 0: no connection, a timeout, a TLS failure) gives
    ``no answer: <exception type>: <message>``, never a bare ``HTTP 0``.
    """
    if exc.status == 0:
        reason = _plain(scrub(exc.body or ""))  # remembered secrets blanked, as in str(exc)
        return f"no answer: {reason}" if reason else "no answer"
    head = f"HTTP {exc.status}"
    try:
        body = json.loads(exc.body) if exc.body else None
    except (ValueError, RecursionError):  # a body nested deeper than the parser follows: no error object
        body = None
    if not isinstance(body, dict):
        return head
    code, message = body.get("code"), body.get("error")
    if isinstance(code, str):
        head += f" {_plain(code, 40)}"
    if isinstance(message, str):
        head += f": {_plain(message)}"
    notes = []
    if isinstance(body.get("parameter"), str):
        notes.append(f"parameter {_plain(body['parameter'], 40)}")
    if isinstance(body.get("retryable"), bool):
        notes.append(f"retryable {'true' if body['retryable'] else 'false'}")
    if isinstance(body.get("trace_id"), str):
        notes.append(f"trace {_plain(body['trace_id'], 40)}")
    return head + (f" ({'; '.join(notes)})" if notes else "")
