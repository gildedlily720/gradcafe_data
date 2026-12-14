"""On-chain confirmation of Polymarket fills on Polygon PoS (chain id 137).

Before WHALE TRACKER reports a cluster it checks every fill of the cluster against the chain: the
transaction exists and succeeded, and one of Polymarket's exchange contracts emitted an
``OrderFilled`` log whose maker is the wallet, for the same token, side, shares and price. Spec:
``docs/sources/polymarket.md`` sections 6.5, 6.7 and 8; fixtures and golden files are in
``tests/fixtures/polymarket/``. The module only reads (``eth_blockNumber``,
``eth_getTransactionReceipt``); it never signs or sends a transaction.

Public surface
--------------
* ``DEFAULT_RPC_URL``, :func:`rpc_url` - the endpoint to use; ``None`` when confirmation is off.
* :func:`rpc` - one JSON-RPC batch POST through the shared :class:`~insiderdesk.http.Http`
  (at most ``MAX_BATCH`` calls), results in call order, answers matched by ``id``.
* :func:`block_number` - the chain head, a cheap reachability check for ``doctor``.
* :func:`receipts` - ``eth_getTransactionReceipt`` in batches of ``MAX_BATCH``; ``None`` for a
  transaction the node does not have (yet).
* :func:`decode_fills` (a receipt) and :func:`decode_logs` (an ``eth_getLogs`` result) - every
  ``OrderFilled`` log of the known exchange contracts as a :class:`ChainFill`.
* :func:`confirm` - offline: :class:`ExpectedFill` rows + receipts -> :class:`Confirmation`.
* :func:`confirm_fills` - ``rpc_url`` + ``receipts`` + ``confirm``. Never raises for a network or
  RPC failure: confirmation is a check, not a dependency.
* :class:`RpcError` - every failure above. Its message names the method and the host, never the
  address: a custom ``POLYGON_RPC_URL`` usually carries an API key, so the text a custom endpoint
  sends back (an error message, a malformed answer) is never quoted, only its JSON-RPC error code.

Verified, and by what
---------------------
* Contract addresses: spec 8.3 (the vendor's contracts page); each is ``tx.to`` and emitter in the
  receipt fixtures named next to the constants below.
* ``topics[0]`` of ``OrderFilled(bytes32,address,address,uint8,uint256,uint256,uint256,uint256,
  bytes32,bytes32)``: spec 8.4, recomputed for this module with an independent Keccak-256 and
  equal to ``topics[0]`` of all 107 ``OrderFilled`` logs in the ``rpc_*.json`` fixtures.
* Layout (spec 8.4): 4 topics (signature, order hash, maker, taker), 7 data words (side, token id,
  maker amount, taker amount, fee, builder, metadata); side 0 = BUY, 1 = SELL; 6 decimals for pUSD
  and shares. All 107 fixture logs fit it, and so did the 718 ``OrderFilled`` logs of the three
  exchanges in 21 blocks read live on 2026-12-13 (blocks 98,967,434 to 98,967,454).
  ``tests/test_polygon.py`` reproduces the six ``expected/rpc_receipt_*.decoded.json`` files and
  ``expected/rpc_getlogs_orderfilled_one_wallet_100_blocks.decoded.json``.
* The 35 Data API rows named in those golden files, read from the raw feed fixtures, agree with
  their logs: ``proxy_wallet`` = maker, same token and side, ``size`` equal to the on-chain shares
  exactly, ``price`` within 0.34e-10 of the exact on-chain ratio usd / shares.

Measured on 2026-12-13 only: re-measure after the NEX launch of 2026-12-14 (spec section 14)
--------------------------------------------------------------------------------------------
* One Data API trade row is one ``OrderFilled`` log of the row's transaction; the taker order's
  own log carries the taker row's total size and average price.
* Inside one transaction the feed's ascending order is ascending ``logIndex`` (spec 6.7).
* Fills are emitted by the three exchange contracts below and nothing else (the pre-2026
  exchanges were silent, spec 8.3). NEX may settle "several makers under one settlement ID" and
  a fill may surface later than it was matched; nobody could observe that yet.
* The exchanges emit ``OrderFilled``, ``OrdersMatched`` and ``FeeCharged`` (spec 8.4) - and, not in
  the spec, ExchangeV3 emits a fourth event, ``topics[0]`` ``0x487a6267...``: log 67 of
  ``rpc_receipt_exchange_v3_combo_sell.json`` and 4 of the 1,236 exchange logs of the live sample
  above. In all five it follows ``OrdersMatched``; ``topics[2]`` is the taker order's hash and the
  data holds the maker orders' hashes. Every log other than ``OrderFilled`` is ignored.
* The keyless node answered batches of up to 8 calls, JSON-RPC errors inside HTTP 200, ``null`` for
  an unknown transaction, and put ``blockTimestamp`` into each log (a node extension:
  :attr:`ChainFill.block_timestamp` is ``None`` without it). It still served the six fixture
  receipts, about 13,300 blocks old, unchanged. A fill was visible in the Data API about 3 seconds
  after its block; this module never assumes the receipt is there yet.

Judgements (not measured)
-------------------------
* Price tolerance: :data:`PRICE_TOLERANCE`, one unit of the 10th decimal (see there).
* Verdicts: ``False`` only when a receipt is present, readable and in the measured format (it
  holds ``OrderFilled`` logs of the known exchanges) and contradicts the fill, or when the
  transaction failed. A receipt without any such log is "could not be checked": after NEX it may
  come from a settlement contract this module does not know, and calling that a contradiction
  would be a guess.
* Finality is not checked: a receipt is taken as the node serves it (the ``finalized`` tag was 2
  blocks behind the head on 2026-12-13, spec 8.1).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, NamedTuple

import httpx

from ..config import Settings
from ..http import HostBlocked, Http, HTTPError, hide_urls_of, host_of, redact_url, scrub

log = logging.getLogger("insiderdesk.sources.polygon")

# Keyless public endpoint of spec 8.1 (anonymous access: response header `x-pn-authorization: none`).
DEFAULT_RPC_URL = "https://polygon-bor-rpc.publicnode.com/"
# Largest JSON-RPC batch sent. Batches of 4, 6 and 8 calls were tested (spec 8.1); larger were not.
MAX_BATCH = 8

# Exchange contracts that emit OrderFilled (spec 8.3), lower case; addresses are compared lower-cased.
# `tx.to` and emitter in rpc_receipt_ctf_exchange_taker_fill.json and rpc_receipt_ctf_exchange_maker_fill.json.
CTF_EXCHANGE = "0xe111180000d2663c0091e4f400237545b87b996b"
# `tx.to` and emitter in rpc_receipt_negrisk_exchange_three_fills.json.
NEG_RISK_CTF_EXCHANGE = "0xe2222d279d744050d28e00520010520000310f59"
# Polymarket Protocol V2. `tx.to` and emitter in rpc_receipt_exchange_v3_taker_fill.json,
# rpc_receipt_exchange_v3_combo_sell.json and rpc_receipt_exchange_v3_negrisk_sell.json.
EXCHANGE_V3 = "0xe3333700ca9d93003f00f0f71f8515005f6c00aa"
EXCHANGES: dict[str, str] = {
    CTF_EXCHANGE: "CTF Exchange",
    NEG_RISK_CTF_EXCHANGE: "Neg Risk CTF Exchange",
    EXCHANGE_V3: "ExchangeV3",
}
# keccak256("OrderFilled(bytes32,address,address,uint8,uint256,uint256,uint256,uint256,bytes32,bytes32)"),
# spec 8.4; topics[0] of the 13 OrderFilled logs of the six rpc_receipt_*.json fixtures (unfiltered receipts).
ORDER_FILLED_TOPIC = "0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"
_DATA_WORDS = 7  # side, tokenId, makerAmountFilled, takerAmountFilled, fee, builder, metadata
_SIDES = {0: "BUY", 1: "SELL"}
# pUSD (`decimals()` = 6, read on chain, spec 8.3) and outcome shares both have 6 decimals.
_UNITS = 10**6
# The Data API serves `price` = usd / shares rounded to 10 decimals (spec 2.3 and 8.5): a correctly
# rounded value is within 0.5e-10 of the exact ratio (the 35 rows of the golden files: at most
# 0.34e-10). The comparison allows one full unit of the 10th decimal so that a change of rounding
# mode at the API (truncation instead of rounding) is not reported as a contradiction. Shares are
# compared exactly; with the shares fixed, two dollar amounts that both pass for one price are at
# most 2e-10 x shares apart, which is less than one base unit (1e-6 dollars) for a fill under 5,000
# shares: there the test admits exactly one amount. A real difference of price is far larger.
PRICE_TOLERANCE = Fraction(1, 10**10)

_HASH = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_QUANTITY = re.compile(r"0x[0-9a-fA-F]{1,64}")
_DIGITS = re.compile(r"[0-9]{1,78}")
_URL = re.compile(r"https?://[^\s\"'<>]+")
_OFF_REASON = "confirmation is switched off"


def _safe(text: str) -> str:
    """``text`` with every URL reduced by :func:`~insiderdesk.http.redact_url` (on the host of a
    custom endpoint only the origin is left), then without any remembered secret."""
    return scrub(_URL.sub(lambda match: redact_url(match.group(0)), text))


class RpcError(RuntimeError):
    """A JSON-RPC call failed, or an answer or receipt could not be read.

    The message names the method and the host at most, never the address: a node may echo its own
    address, key included, so URLs in the message are reduced to their origin and remembered
    secrets are blanked (:func:`~insiderdesk.http.redact_url`, :func:`~insiderdesk.http.scrub`).
    ``method`` and ``code`` (the JSON-RPC error code) are set when known; ``retry_in`` is set when
    the host refused us or is cooling down after a refusal (:class:`~insiderdesk.http.HostBlocked`):
    "could not check", not something to retry in a loop.
    """

    def __init__(
        self,
        message: str,
        *,
        method: str | None = None,
        code: int | None = None,
        retry_in: float | None = None,
    ):
        super().__init__(_safe(message))
        self.method = method
        self.code = code
        self.retry_in = retry_in


@dataclass(frozen=True)
class ChainFill:
    """One ``OrderFilled`` log, decoded by the rules of spec 8.4 (amounts exact, from the integers).

    ``maker`` is the wallet whose order was filled, for the taker order too; ``taker`` is the
    emitting exchange itself when this is the taker order (``is_taker_order``), otherwise the taker
    order's wallet. ``side`` is from the maker's point of view. BUY: ``usd`` = maker amount and
    ``shares`` = taker amount; SELL: the other way round. ``fee`` (pUSD) is charged to ``maker``.
    ``price`` is usd / shares rounded half-even to 10 decimals, the precision the Data API serves
    (``None`` for a fill of zero shares, none of which was seen).
    """

    tx_hash: str
    log_index: int
    block_number: int
    block_timestamp: int | None
    exchange: str
    exchange_name: str
    order_hash: str
    maker: str
    taker: str
    is_taker_order: bool
    side: str
    token_id: str
    shares: Decimal
    usd: Decimal
    fee: Decimal
    price: Decimal | None

    @property
    def cash(self) -> Decimal:
        """Dollars that moved for ``maker``: usd plus the fee on a BUY, minus it on a SELL.

        This is the Data API's ``usdc_size`` (spec 8.4; e.g. 333.76 + 7.5096 = 341.2696 for log 513
        of ``rpc_receipt_ctf_exchange_taker_fill.json``).
        """
        return self.usd + self.fee if self.side == "BUY" else self.usd - self.fee


class ExpectedFill(NamedTuple):
    """One fill as the Data API described it, values as served (a plain 7-tuple works as well).

    ``shares`` and ``price`` should be the exact decimal text of the JSON (spec 6.7). A ``Decimal``
    or an ``int`` is taken as it is; a ``float`` is read through its shortest representation, which
    gives back the served text for every value of at most 15 significant digits.
    """

    ext_id: str
    tx_hash: str
    wallet: str
    token_id: str
    side: str
    shares: str
    price: str


@dataclass(frozen=True)
class FillCheck:
    """The verdict on one :class:`ExpectedFill`, in the order the fills were given.

    ``verdict``: ``True`` = an ``OrderFilled`` log matched; ``False`` = the chain contradicts the
    fill; ``None`` = not checked (``reason`` says why). ``unreadable`` marks a fill whose own values,
    or whose receipt, could not be read: it is counted, never guessed. For a matched fill the
    on-chain facts are copied from the log: amounts as exact decimal text, ``exchange`` by name.
    """

    ext_id: str
    tx_hash: str
    verdict: bool | None
    reason: str
    unreadable: bool = False
    log_index: int | None = None
    is_taker_order: bool | None = None
    shares: str | None = None
    usd: str | None = None
    fee: str | None = None
    price: str | None = None
    exchange: str | None = None
    block_number: int | None = None
    block_timestamp: int | None = None


@dataclass(frozen=True)
class Confirmation:
    """The verdict on a set of fills.

    ``verdict`` is ``False`` when the chain contradicts at least one fill, else ``None`` when at
    least one fill could not be checked, else ``True`` (every fill matched its own log). No fills
    at all is ``None``. ``unreadable`` counts the fills marked unreadable.
    """

    verdict: bool | None
    reason: str
    fills: tuple[FillCheck, ...]
    unreadable: int = 0


# --- transport --------------------------------------------------------------------------------------
def rpc_url(settings: Settings) -> str | None:
    """The JSON-RPC endpoint: ``None`` when ``POLYGON_RPC_URL`` switches confirmation off, the
    operator's address when it names one, else :data:`DEFAULT_RPC_URL`."""
    mode = settings.polygon_rpc_mode
    if mode == "off":
        return None
    if mode == "custom":
        return settings.polygon_rpc_url.strip()
    return DEFAULT_RPC_URL


def _show(value: Any) -> str:
    """A short, safe rendering of an untrusted value for an error message."""
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def _label(methods: Sequence[str]) -> str:
    names = sorted(set(methods))
    return names[0] if len(names) == 1 else "+".join(names)


async def rpc(http: Http, url: str, calls: Sequence[tuple[str, Sequence[Any]]]) -> list[Any]:
    """Send ``calls`` (``(method, params)`` pairs) as one JSON-RPC batch and return the results in
    call order.

    Answers are matched by ``id``, whatever order the node uses (the public node kept request
    order on 2026-12-13, spec 8.1). Raises :class:`RpcError` - with the method, the host and, for a
    JSON-RPC error object, its code (and its message from the keyless default endpoint only: a
    custom endpoint may echo its key) - for an error object, an HTTP failure, a refusal
    or cool-down (:class:`~insiderdesk.http.HostBlocked`), a body that is not JSON, or an answer
    that does not fit the request. The address itself never appears: an address other than
    :data:`DEFAULT_RPC_URL` is registered with :func:`~insiderdesk.http.hide_urls_of`, so the shared
    HTTP layer's own log lines name only its host. ``ValueError`` for more than :data:`MAX_BATCH`
    calls (a programming error, not a data problem).
    """
    if not calls:
        return []
    if len(calls) > MAX_BATCH:
        raise ValueError(f"at most {MAX_BATCH} calls per JSON-RPC batch, got {len(calls)}")
    quote = url == DEFAULT_RPC_URL  # the node's own text is quoted from the keyless default only
    if not quote:
        hide_urls_of(url)
    methods = [method for method, _ in calls]
    label, host = _label(methods), host_of(url) or "the RPC host"
    body = [
        {"jsonrpc": "2.0", "id": number, "method": method, "params": list(params)}
        for number, (method, params) in enumerate(calls, start=1)
    ]
    try:
        response = await http.post(url, json_body=body)
    except HostBlocked as exc:
        raise RpcError(
            f"{label} to {host}: the host refused the request or is cooling down after a refusal "
            f"(retry in {exc.retry_in:.0f}s)",
            method=label,
            retry_in=exc.retry_in,
        ) from None
    except HTTPError as exc:
        # Status 0 is a transport failure; only the exception's class name is kept (its text is not
        # guaranteed to be free of the address). An HTTP error body is not quoted for the same reason.
        what = f"transport error ({exc.body.partition(':')[0]})" if exc.status == 0 else f"HTTP {exc.status}"
        raise RpcError(f"{label} to {host}: {what}", method=label) from None
    except httpx.InvalidURL:
        raise RpcError(f"{label} to {host}: the RPC address is not a valid URL", method=label) from None
    try:
        answer = json.loads(response.content)
    except (ValueError, RecursionError):  # RecursionError: nested deeper than the parser goes
        raise RpcError(f"{label} to {host}: the answer is not JSON", method=label) from None
    if isinstance(answer, dict) and isinstance(answer.get("error"), dict):
        raise _error_object(label, host, answer["error"], quote=quote)
    if not isinstance(answer, list):
        raise RpcError(f"{label} to {host}: the answer is not a JSON-RPC batch response", method=label)
    by_id: dict[int, dict[str, Any]] = {}
    for item in answer:
        number = item.get("id") if isinstance(item, dict) else None
        if not isinstance(number, int) or isinstance(number, bool) or number in by_id:
            which = f"item {_show(item)}" if quote else "an item without a usable id"
            raise RpcError(f"{label} to {host}: the answer does not fit the request ({which})", method=label)
        by_id[number] = item
    if sorted(by_id) != list(range(1, len(calls) + 1)):
        raise RpcError(
            f"{label} to {host}: the answer does not fit the request "
            f"(answer ids {_show(sorted(by_id))} for call ids 1 to {len(calls)})",
            method=label,
        )
    results: list[Any] = []
    for number, method in enumerate(methods, start=1):
        item = by_id[number]
        if "error" in item:
            error = item["error"]
            raise _error_object(
                method, host, error if isinstance(error, dict) else {"message": error}, quote=quote
            )
        if "result" not in item:
            raise RpcError(f"{method} to {host}: an answer has neither a result nor an error", method=method)
        results.append(item["result"])
    return results


def _error_object(method: str, host: str, error: Mapping[str, Any], *, quote: bool) -> RpcError:
    """The error for a JSON-RPC error object: its code when it is a number, and, when ``quote``, the
    node's message (at most 200 characters; :class:`RpcError` reduces URLs and remembered secrets in
    it). The caller quotes only the keyless default endpoint: a custom endpoint may echo its key, and
    the HTTP layer does not remember every piece of an address (a key given as the user name, or one
    shorter than 12 characters: review finding F3), so its text is left out."""
    code = error.get("code")
    number = code if isinstance(code, int) and not isinstance(code, bool) else None
    if not quote:
        shown = number if number is not None else "without a numeric code"
        return RpcError(
            f"{method} to {host}: JSON-RPC error {shown} (the message of a custom endpoint is not shown)",
            method=method,
            code=number,
        )
    message = str(error.get("message", ""))[:200]
    shown = number if number is not None else _show(code)
    return RpcError(f"{method} to {host}: JSON-RPC error {shown}: {message}", method=method, code=number)


async def block_number(http: Http, url: str) -> int:
    """The number of the newest block the node knows (``eth_blockNumber``)."""
    (result,) = await rpc(http, url, [("eth_blockNumber", [])])
    if isinstance(result, str) and _QUANTITY.fullmatch(result):
        return int(result, 16)
    raise RpcError(
        f"eth_blockNumber to {host_of(url)}: the result is not a hex number", method="eth_blockNumber"
    )


async def receipts(http: Http, url: str, tx_hashes: Iterable[str]) -> dict[str, dict[str, Any] | None]:
    """Receipts by lower-case transaction hash, fetched in batches of at most :data:`MAX_BATCH`.

    ``None`` stands for a transaction the node does not have, which for a fresh fill can simply
    mean "not yet" (spec 4.5: rows appear about 3 seconds after the block; after NEX a fill may
    surface even later). Hashes that are not ``0x`` + 64 hex digits are not sent and are absent from
    the result; :func:`confirm` reports their fills as unreadable. Duplicates are fetched once.
    Raises :class:`RpcError` when a batch fails or the node answers with something that is not a
    receipt of the requested transaction.
    """
    wanted: list[str] = []
    for value in tx_hashes:
        if isinstance(value, str) and _HASH.fullmatch(value) and value.lower() not in wanted:
            wanted.append(value.lower())
    found: dict[str, dict[str, Any] | None] = {}
    host = host_of(url) or "the RPC host"
    for start in range(0, len(wanted), MAX_BATCH):
        chunk = wanted[start : start + MAX_BATCH]
        results = await rpc(http, url, [("eth_getTransactionReceipt", [tx]) for tx in chunk])
        for tx, receipt in zip(chunk, results, strict=True):
            if receipt is not None and (
                not isinstance(receipt, dict) or str(receipt.get("transactionHash", "")).lower() != tx
            ):
                raise RpcError(
                    f"eth_getTransactionReceipt to {host}: the answer for {tx} is not its receipt",
                    method="eth_getTransactionReceipt",
                )
            found[tx] = receipt
    return found


# --- decoding ---------------------------------------------------------------------------------------
def _units(amount: int) -> Decimal:
    """Base units (6 decimals) as an exact Decimal in plain notation: 606836364 -> 606.836364."""
    whole, fraction = divmod(amount, _UNITS)
    return Decimal(f"{whole}.{fraction:06d}".rstrip("0").rstrip("."))


def _price(usd: int, shares: int) -> Decimal | None:
    """usd / shares rounded half-even to 10 decimals, in integer arithmetic."""
    if shares == 0:
        return None
    quotient, remainder = divmod(usd * 10**10, shares)
    if 2 * remainder > shares or (2 * remainder == shares and quotient % 2):
        quotient += 1
    return Decimal(f"{quotient // 10**10}.{quotient % 10**10:010d}")


def _quantity(value: Any, what: str) -> int:
    if isinstance(value, str) and _QUANTITY.fullmatch(value):
        return int(value, 16)
    raise RpcError(f"{what} is not a hex number: {_show(value)}")


def _hash(value: Any, what: str) -> str:
    if isinstance(value, str) and _HASH.fullmatch(value):
        return value.lower()
    raise RpcError(f"{what} is not 0x followed by 64 hex digits: {_show(value)}")


def _topic_address(topic: str, what: str) -> str:
    number = int(topic, 16)
    if number >> 160:
        raise RpcError(f"{what} is not an address: {topic}")
    return f"0x{number:040x}"


def _decode_order_filled(entry: Mapping[str, Any], exchange: str) -> ChainFill:
    """Decode one OrderFilled log of a known exchange, strictly by the layout of spec 8.4."""
    where = f"OrderFilled log {_show(entry.get('logIndex'))} of {EXCHANGES[exchange]}"
    topics = [_hash(topic, f"{where}: a topic") for topic in entry["topics"]]
    if len(topics) != 4:
        raise RpcError(f"{where}: {len(topics)} topics, the layout has 4")
    data = entry.get("data")
    if not (
        isinstance(data, str) and re.fullmatch(r"0x[0-9a-fA-F]*", data) and len(data) == 2 + 64 * _DATA_WORDS
    ):
        raise RpcError(f"{where}: the data is not {_DATA_WORDS} words of 32 bytes")
    words = [int(data[2 + 64 * i : 66 + 64 * i], 16) for i in range(_DATA_WORDS)]
    side = _SIDES.get(words[0])
    if side is None:
        raise RpcError(f"{where}: side {words[0]} is neither 0 (BUY) nor 1 (SELL)")
    if entry.get("removed", False) is not False:
        raise RpcError(f"{where}: marked removed (chain reorganisation)")
    taker = _topic_address(topics[3], f"{where}: the taker topic")
    maker_amount, taker_amount = words[2], words[3]
    usd, shares = (maker_amount, taker_amount) if side == "BUY" else (taker_amount, maker_amount)
    stamp = entry.get("blockTimestamp")
    return ChainFill(
        tx_hash=_hash(entry.get("transactionHash"), f"{where}: the transaction hash"),
        log_index=_quantity(entry.get("logIndex"), f"{where}: logIndex"),
        block_number=_quantity(entry.get("blockNumber"), f"{where}: blockNumber"),
        block_timestamp=None if stamp is None else _quantity(stamp, f"{where}: blockTimestamp"),
        exchange=exchange,
        exchange_name=EXCHANGES[exchange],
        order_hash=topics[1],
        maker=_topic_address(topics[2], f"{where}: the maker topic"),
        taker=taker,
        is_taker_order=taker == exchange,
        side=side,
        token_id=str(words[1]),
        shares=_units(shares),
        usd=_units(usd),
        fee=_units(words[4]),
        price=_price(usd, shares),
    )


def _scan_logs(entries: Any) -> tuple[list[ChainFill], list[str]]:
    """Decode the OrderFilled logs of the known exchanges; also return the addresses of unknown
    contracts that emitted a log with the OrderFilled topic (ignored, but worth naming)."""
    if not isinstance(entries, list):
        raise RpcError(f"the logs are not a list: {_show(entries)}")
    fills: list[ChainFill] = []
    foreign: list[str] = []
    for entry in entries:
        address = entry.get("address") if isinstance(entry, dict) else None
        if not (isinstance(address, str) and _ADDRESS.fullmatch(address)):
            raise RpcError(f"a log has no readable address: {_show(entry)}")
        address = address.lower()
        topics = entry.get("topics")
        if not isinstance(topics, list):
            raise RpcError(f"log {_show(entry.get('logIndex'))} has no list of topics")
        if not topics or str(topics[0]).lower() != ORDER_FILLED_TOPIC:
            continue
        if address in EXCHANGES:
            fills.append(_decode_order_filled(entry, address))
        elif address not in foreign:
            foreign.append(address)
    fills.sort(key=lambda fill: (fill.block_number, fill.log_index))
    return fills, foreign


def decode_logs(entries: Sequence[Mapping[str, Any]]) -> list[ChainFill]:
    """Every ``OrderFilled`` log of the three known exchanges in ``entries`` (a receipt's ``logs``,
    or an ``eth_getLogs`` result), ordered by block and ``logIndex``.

    Logs of other contracts, and the other events of the exchanges, are ignored. An
    ``OrderFilled`` log of a known exchange that does not have the layout of spec 8.4, a log
    without a readable address, or a log marked ``removed`` raises :class:`RpcError`: a layout is
    never guessed.
    """
    return _scan_logs(entries)[0]


def decode_fills(receipt: Mapping[str, Any]) -> list[ChainFill]:
    """Every ``OrderFilled`` log of the known exchanges in an ``eth_getTransactionReceipt`` result.

    A failed transaction has no logs, so its list is empty; :func:`confirm` reads ``status``.
    Raises :class:`RpcError` like :func:`decode_logs`, and when the receipt has no list of logs.
    """
    if not isinstance(receipt, Mapping):
        raise RpcError(f"a receipt is not a JSON object: {_show(receipt)}")
    return _scan_logs(receipt.get("logs"))[0]


# --- confirmation -----------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Wanted:
    """A readable :class:`ExpectedFill`, normalised."""

    position: int
    ext_id: str
    tx_hash: str
    wallet: str
    token_id: str
    side: str
    shares: Decimal
    price: Decimal


def _decimal(value: Any, what: str) -> Decimal:
    if isinstance(value, float):
        value = repr(value)
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int) and not isinstance(value, bool):
        number = Decimal(value)
    elif isinstance(value, str):
        try:
            number = Decimal(value)
        except InvalidOperation:
            raise ValueError(f"{what} {_show(value)} is not a decimal number") from None
    else:
        raise ValueError(f"{what} {_show(value)} is not a decimal number")
    if not number.is_finite():
        raise ValueError(f"{what} {_show(value)} is not a finite number")
    return number


def _read_expected(position: int, item: Any) -> _Wanted | FillCheck:
    """Normalise one expected fill, or report it as unreadable (never guess a value)."""
    if isinstance(item, (str, bytes)) or not isinstance(item, Sequence) or len(item) != 7:
        return FillCheck(
            "", "", None, f"the fill cannot be read: {_show(item)} is not 7 values", unreadable=True
        )
    ext_id, tx_hash, wallet, token_id, side, shares, price = item
    shown_tx = tx_hash.lower() if isinstance(tx_hash, str) else ""
    try:
        if not (isinstance(tx_hash, str) and _HASH.fullmatch(tx_hash)):
            raise ValueError(f"transaction hash {_show(tx_hash)} is not 0x followed by 64 hex digits")
        if not (isinstance(wallet, str) and _ADDRESS.fullmatch(wallet)):
            raise ValueError(f"wallet {_show(wallet)} is not an address")
        if isinstance(token_id, int) and not isinstance(token_id, bool):
            token_id = str(token_id)
        if not (isinstance(token_id, str) and _DIGITS.fullmatch(token_id) and int(token_id) < 2**256):
            raise ValueError(f"token id {_show(token_id)} is not a decimal token id")
        side_text = side.upper() if isinstance(side, str) else ""
        if side_text not in ("BUY", "SELL"):
            raise ValueError(f"side {_show(side)} is neither BUY nor SELL")
        share_count = _decimal(shares, "shares")
        if share_count <= 0:
            raise ValueError(f"shares {_show(shares)} is not a positive number")
        unit_price = _decimal(price, "price")
        if not 0 < unit_price <= 1:
            raise ValueError(f"price {_show(price)} is not between 0 and 1")
    except ValueError as exc:
        return FillCheck(str(ext_id), shown_tx, None, f"the fill cannot be read: {exc}", unreadable=True)
    return _Wanted(
        position=position,
        ext_id=str(ext_id),
        tx_hash=tx_hash.lower(),
        wallet=wallet.lower(),
        token_id=str(int(token_id)),
        side=side_text,
        shares=share_count,
        price=unit_price,
    )


def _plain(number: Decimal | None) -> str:
    return "none" if number is None else format(number, "f")


def _distance(price: Decimal, fill: ChainFill) -> Fraction:
    """|feed price - exact on-chain ratio usd / shares|, computed exactly (``fill.shares`` > 0)."""
    return abs(Fraction(price) - Fraction(fill.usd) / Fraction(fill.shares))


def _differences(want: _Wanted, fill: ChainFill) -> list[str]:
    """What keeps ``fill`` (a log of the same wallet) from describing ``want``; empty when it fits."""
    found = []
    if fill.token_id != want.token_id:
        found.append(f"token (chain {fill.token_id}, feed {want.token_id})")
    if fill.side != want.side:
        found.append(f"side (chain {fill.side}, feed {want.side})")
    if fill.shares != want.shares:
        found.append(f"shares (chain {_plain(fill.shares)}, feed {_plain(want.shares)})")
    if fill.shares == 0 or _distance(want.price, fill) > PRICE_TOLERANCE:
        found.append(f"price (chain {_plain(fill.price)}, feed {_plain(want.price)})")
    return found


def _candidates(want: _Wanted, fills: Sequence[ChainFill]) -> list[int]:
    """Positions of the logs that fit ``want``, closest price first, then ascending ``logIndex``."""
    fitting = [
        j for j, fill in enumerate(fills) if fill.maker == want.wallet and not _differences(want, fill)
    ]

    def order(j: int) -> tuple[Fraction, int]:
        return _distance(want.price, fills[j]), fills[j].log_index

    return sorted(fitting, key=order)


def _assign(wanted: Sequence[_Wanted], fills: Sequence[ChainFill]) -> dict[int, int]:
    """Give each fill its own log (fill position -> log position); no log serves two fills.

    A maximum bipartite matching (augmenting paths): as many fills as possible get a fitting log.
    Fills are placed in the order given, trying their logs closest price first, then ascending
    ``logIndex``; a fill once placed keeps a log, so of several identical rows the last ones are
    the rows left without a log. Identical rows (same wallet, token, side, shares and price) fit
    the same logs, so they finally get their logs in ascending ``logIndex`` in the order given:
    the feed's ascending order is ascending ``logIndex`` inside one transaction (spec 6.7).
    """
    options = [_candidates(want, fills) for want in wanted]
    holder: dict[int, int] = {}

    def place(i: int, seen: set[int]) -> bool:
        for j in options[i]:
            if j not in seen:
                seen.add(j)
                if j not in holder or place(holder[j], seen):
                    holder[j] = i
                    return True
        return False

    for i in range(len(wanted)):
        place(i, set())
    assignment = {i: j for j, i in holder.items()}
    identical: dict[tuple[str, str, str, Decimal, Decimal], list[int]] = {}
    for i in sorted(assignment):
        want = wanted[i]
        identical.setdefault((want.wallet, want.token_id, want.side, want.shares, want.price), []).append(i)
    for rows in identical.values():
        logs = sorted((assignment[i] for i in rows), key=lambda j: fills[j].log_index)
        assignment.update(zip(rows, logs, strict=True))
    return assignment


def _mismatch(want: _Wanted, fills: Sequence[ChainFill]) -> str:
    """Why no log was left for ``want``, naming the values that differ."""
    mine = [fill for fill in fills if fill.maker == want.wallet]
    if not mine:
        return (
            f"no OrderFilled log in this transaction has maker {want.wallet} "
            f"({len(fills)} OrderFilled log(s) of other wallets)"
        )
    closest = min(mine, key=lambda fill: (len(_differences(want, fill)), fill.log_index))
    differences = _differences(want, closest)
    if not differences:
        fitting = sum(1 for fill in mine if not _differences(want, fill))
        return (
            f"each OrderFilled log of {want.wallet} that fits this fill ({fitting} log(s)) is already "
            "matched to another fill of this transaction"
        )
    return (
        f"no OrderFilled log of {want.wallet} in this transaction fits; the closest, log "
        f"{closest.log_index}, differs in {'; '.join(differences)}"
    )


def _matched(want: _Wanted, fill: ChainFill) -> FillCheck:
    role = "taker" if fill.is_taker_order else "maker"
    return FillCheck(
        ext_id=want.ext_id,
        tx_hash=want.tx_hash,
        verdict=True,
        reason=f"OrderFilled log {fill.log_index} of {fill.exchange_name} ({role} order)",
        log_index=fill.log_index,
        is_taker_order=fill.is_taker_order,
        shares=_plain(fill.shares),
        usd=_plain(fill.usd),
        fee=_plain(fill.fee),
        price=None if fill.price is None else _plain(fill.price),
        exchange=fill.exchange_name,
        block_number=fill.block_number,
        block_timestamp=fill.block_timestamp,
    )


def _check_transaction(
    tx: str, wanted: Sequence[_Wanted], receipt: Any, absent: str | None
) -> list[FillCheck]:
    """Verdicts for the fills of one transaction. ``absent`` is the reason used when no receipt
    was fetched at all (``None`` when one was: ``receipt`` is then the node's answer)."""

    def every(verdict: bool | None, reason: str, unreadable: bool = False) -> list[FillCheck]:
        return [FillCheck(want.ext_id, tx, verdict, reason, unreadable=unreadable) for want in wanted]

    if absent is not None:
        return every(None, absent)
    if receipt is None:
        return every(None, "the node has no receipt for this transaction (yet)")
    if not isinstance(receipt, Mapping):
        return every(None, "the receipt is not a JSON object", unreadable=True)
    if str(receipt.get("transactionHash", "")).lower() != tx:
        return every(None, "the receipt belongs to another transaction", unreadable=True)
    status = receipt.get("status")
    if status not in ("0x0", "0x1"):
        return every(None, f"the receipt has no readable status ({_show(status)})", unreadable=True)
    if status == "0x0":
        return every(False, "the transaction failed on chain (receipt status 0x0)")
    try:
        fills, foreign = _scan_logs(receipt.get("logs"))
    except RpcError as exc:
        return every(None, f"the receipt cannot be decoded: {exc}", unreadable=True)
    if any(fill.tx_hash != tx for fill in fills):
        return every(None, "the receipt holds logs of another transaction", unreadable=True)
    if not fills:
        reason = (
            "the transaction holds no OrderFilled log of the exchange contracts known on 2026-12-13 "
            f"({', '.join(EXCHANGES.values())})"
        )
        if foreign:
            reason += f"; OrderFilled logs of unknown contracts: {', '.join(foreign)}"
        return every(None, reason + "; the fill could not be checked", unreadable=True)
    assignment = _assign(wanted, fills)
    return [
        _matched(want, fills[assignment[i]])
        if i in assignment
        else FillCheck(want.ext_id, tx, False, _mismatch(want, fills))
        for i, want in enumerate(wanted)
    ]


def _confirm(expected: Iterable[Sequence[Any]], found: Mapping[Any, Any], absent: str) -> Confirmation:
    by_hash = {str(key).lower(): value for key, value in found.items()}
    checks: dict[int, FillCheck] = {}
    groups: dict[str, list[_Wanted]] = {}
    for position, item in enumerate(expected):
        read = _read_expected(position, item)
        if isinstance(read, FillCheck):
            checks[position] = read
        else:
            groups.setdefault(read.tx_hash, []).append(read)
    for tx, wanted in groups.items():
        present = tx in by_hash
        verdicts = _check_transaction(tx, wanted, by_hash.get(tx), None if present else absent)
        for want, check in zip(wanted, verdicts, strict=True):
            checks[want.position] = check
    ordered = tuple(checks[position] for position in sorted(checks))
    unreadable = sum(1 for check in ordered if check.unreadable)
    contradicted = [check for check in ordered if check.verdict is False]
    unchecked = [check for check in ordered if check.verdict is None]
    if not ordered:
        return Confirmation(None, "no fills to check", ordered)
    if contradicted:
        reason = f"the chain contradicts {len(contradicted)} of {len(ordered)} fill(s); first: {contradicted[0].reason}"
        return Confirmation(False, reason, ordered, unreadable)
    if unchecked:
        reason = (
            f"{len(unchecked)} of {len(ordered)} fill(s) could not be checked; first: {unchecked[0].reason}"
        )
        return Confirmation(None, reason, ordered, unreadable)
    return Confirmation(True, f"all {len(ordered)} fill(s) found on chain", ordered, unreadable)


def confirm(
    expected: Iterable[ExpectedFill | Sequence[Any]], found: Mapping[str, Mapping[str, Any] | None]
) -> Confirmation:
    """Check fills against receipts (``found``: transaction hash -> receipt or ``None``, e.g. the
    result of :func:`receipts`). Offline; never raises for a value it cannot read.

    A fill matches an ``OrderFilled`` log of a known exchange in its transaction when the log's
    maker is the wallet, the token id, side and shares are equal (shares exactly) and the price is
    within :data:`PRICE_TOLERANCE` of the exact on-chain ratio. Each log serves at most one fill
    (:func:`_assign`): pass the rows of one transaction in the feed's ascending order.

    Per fill: ``True``; ``False`` when the transaction failed or its readable receipt has no fitting
    log (the reason names the closest log of the wallet and every value that differs); ``None``
    when no receipt was fetched, the node has none (yet), the fill or the receipt cannot be read,
    or the transaction holds no ``OrderFilled`` log of the known exchanges.
    """
    return _confirm(expected, found, "no receipt was fetched for this transaction")


def _not_checked(expected: Iterable[Sequence[Any]], reason: str) -> Confirmation:
    """Every fill unchecked for one ``reason`` (fills that cannot be read are still marked so)."""
    result = _confirm(expected, {}, reason)
    return Confirmation(None, reason, result.fills, result.unreadable)


async def confirm_fills(
    http: Http, settings: Settings, expected: Iterable[ExpectedFill | Sequence[Any]]
) -> Confirmation:
    """Fetch the receipts of ``expected`` from the configured node and :func:`confirm` them.

    Verdict ``None`` with the reason ``"confirmation is switched off"`` when ``POLYGON_RPC_URL`` is
    off, and with the error text (method and host, never the address) when the node cannot be
    reached, refuses us or answers something unreadable. Never raises for such failures.
    """
    items = list(expected)
    url = rpc_url(settings)
    if url is None:
        return _not_checked(items, _OFF_REASON)
    readable = (_read_expected(position, item) for position, item in enumerate(items))
    hashes = [read.tx_hash for read in readable if isinstance(read, _Wanted)]
    try:
        found = await receipts(http, url, hashes)
    except RpcError as exc:
        log.warning("on-chain confirmation not possible: %s", exc)
        return _not_checked(items, str(exc))
    return confirm(items, found)
