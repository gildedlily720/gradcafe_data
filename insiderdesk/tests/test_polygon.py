"""Tests for the on-chain confirmation of Polymarket fills (``insiderdesk.sources.polygon``).

Offline. Receipts and logs are the raw ``tests/fixtures/polymarket/rpc_*.json`` fixtures, the
expected values come from the golden files in ``expected/``, and the Data API rows from the raw feed
fixtures, read as JSON with exact decimals and only for the fields the product uses (transaction
hash, wallet, token id, side, size, price). A receipt called "constructed" is a copy of a fixture
receipt changed in one stated way, for a case no fixture shows (a failed transaction, one wallet
with two identical fills in one transaction, a log the decoder must refuse). The JSON-RPC transport
is mocked with respx. Tests marked ``live`` ask the keyless public node and are skipped by default.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from helpers import FIXTURES, no_sleep, run
from insiderdesk.config import GENERIC_USER_AGENT, Settings
from insiderdesk.http import Http
from insiderdesk.sources.polygon import (
    CTF_EXCHANGE,
    DEFAULT_RPC_URL,
    EXCHANGE_V3,
    EXCHANGES,
    MAX_BATCH,
    ORDER_FILLED_TOPIC,
    ChainFill,
    Confirmation,
    ExpectedFill,
    RpcError,
    block_number,
    confirm,
    confirm_fills,
    decode_fills,
    decode_logs,
    receipts,
    rpc,
    rpc_url,
)

POLY = FIXTURES / "polymarket"
GOLDEN = POLY / "expected"
GOLDEN_RECEIPTS = sorted(path.name for path in GOLDEN.glob("rpc_receipt_*.decoded.json"))
GETLOGS = "rpc_getlogs_orderfilled_one_wallet_100_blocks"

# Facts of the fixtures used by several tests (each is also in a golden file).
WALLET = "0x2005d16a84ceefa912d4e380cd32e7ff827875ea"  # the rank-4 leaderboard wallet
TAKER_FIXTURE = "rpc_receipt_ctf_exchange_taker_fill.json"
TAKER_TX = "0x9dd8a0f48792587ceb118a54adb2813279d5a9d2b5ff0c6b5405f3b7f696a9a9"
TAKER_ROW = ("dataapi_activity_rank4_active_100.json", 13)  # its taker fill: log 513
OTHER_TOKEN = "53873824094299973661978294067088340995318717513710808106711709373476366205849"  # log 509
MAKER_FIXTURE = "rpc_receipt_ctf_exchange_maker_fill.json"
MAKER_TX = "0xbc1cb07d80dc624f75b4ad7265dcf448a48e040fea77c03b6881618083c0aec8"
MAKER_ROW = ("dataapi_activity_rank4_active_100.json", 5)  # its maker fill: log 66
NOBODY = "0x000000000000000000000000000000000000dEaD"
# topics[0] of the ExchangeV3 event that spec 8.4 does not list (log 67 of the combo-sell receipt).
UNLISTED_V3_TOPIC = "0x487a6267199416c0bbe78f0070d5c682db17b3e67707eb5c8f60c449fc82e336"

# A custom endpoint with an API key in its path, as an operator would configure it.
SECRET_KEY = "PolygonTestKey-7f3a9c2e5b1d"
CUSTOM_RPC = f"https://rpc.polygon-confirm.test/v2/{SECRET_KEY}"


# --- helpers -------------------------------------------------------------------------------------
def load(name: str) -> Any:
    """A fixture as JSON; numbers with a fraction become exact Decimals (spec 6.7)."""
    return json.loads((POLY / name).read_text(encoding="utf-8"), parse_float=Decimal)


def golden(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / name).read_text(encoding="utf-8"))


def receipt_of(fixture: str) -> dict[str, Any]:
    """The receipt in an ``eth_getTransactionReceipt`` fixture (a JSON-RPC response)."""
    return load(fixture)["result"]


def expected_row(fixture: str, index: int, ext_id: str | None = None) -> ExpectedFill:
    """A Data API trade row as the bot hands it over: only the fields the product uses."""
    row = load(fixture)["data"][index]
    return ExpectedFill(
        ext_id=ext_id or f"{fixture}#{index}",
        tx_hash=row["transaction_hash"],
        wallet=row["proxy_wallet"],
        token_id=row["token_id"],
        side=row["side"],
        shares=str(row["size"]),
        price=str(row["price"]),
    )


def text(number: Decimal | None) -> str | None:
    return None if number is None else format(number, "f")


def decoded_view(fill: ChainFill) -> dict[str, Any]:
    """A decoded fill in the vocabulary of the golden files."""
    return {
        "log_index": fill.log_index,
        "maker": fill.maker,
        "taker": fill.taker,
        "is_taker_order": fill.is_taker_order,
        "side": fill.side,
        "token_id": fill.token_id,
        "shares": text(fill.shares),
        "usdc": text(fill.usd),
        "price_10dp": text(fill.price),
        "fee_usdc": text(fill.fee),
    }


GOLDEN_KEYS = (
    "log_index",
    "maker",
    "taker",
    "is_taker_order",
    "side",
    "token_id",
    "shares",
    "usdc",
    "price_10dp",
    "fee_usdc",
)


def golden_view(entry: dict[str, Any]) -> dict[str, Any]:
    """The same fields of a golden file entry."""
    return {key: entry[key] for key in GOLDEN_KEYS}


def make_http(settings: Settings, **kw: Any) -> Http:
    return Http(settings, sleep=no_sleep, **kw)


def answer(request: httpx.Request, results: dict[str, Any]) -> httpx.Response:
    """A node that answers each call of a batch with ``results[method]`` (callable: per params)."""
    calls = json.loads(request.content)
    out = []
    for call in calls:
        result = results[call["method"]]
        out.append(
            {
                "jsonrpc": "2.0",
                "id": call["id"],
                "result": result(call["params"]) if callable(result) else result,
            }
        )
    return httpx.Response(200, json=out)


def receipt_server(found: dict[str, Any]) -> Callable[[httpx.Request], httpx.Response]:
    """A respx side effect serving ``eth_getTransactionReceipt`` from ``found`` (``None`` if absent)."""
    return lambda request: answer(request, {"eth_getTransactionReceipt": lambda params: found.get(params[0])})


def log_of(receipt: dict[str, Any], index: int) -> dict[str, Any]:
    """The log with ``logIndex`` == ``index`` of a receipt."""
    return next(entry for entry in receipt["logs"] if int(entry["logIndex"], 16) == index)


def with_amounts(
    entry: dict[str, Any], *, index: int, maker_amount: int, taker_amount: int
) -> dict[str, Any]:
    """Constructed: a copy of an OrderFilled log at another ``logIndex``, with another order hash
    and other maker/taker amounts (data words 2 and 3)."""
    twin = copy.deepcopy(entry)
    words = [twin["data"][2 + 64 * i : 66 + 64 * i] for i in range(7)]
    words[2], words[3] = f"{maker_amount:064x}", f"{taker_amount:064x}"
    twin["data"] = "0x" + "".join(words)
    twin["logIndex"] = hex(index)
    twin["topics"][1] = f"0x{index:064x}"
    return twin


# --- decoding: the golden files ------------------------------------------------------------------
def test_there_are_six_golden_receipts():
    assert len(GOLDEN_RECEIPTS) == 6


@pytest.mark.parametrize("name", GOLDEN_RECEIPTS)
def test_decode_fills_reproduces_the_golden_receipt(name: str):
    expected = golden(name)
    fills = decode_fills(receipt_of(expected["fixture"]))
    assert [decoded_view(fill) for fill in fills] == [golden_view(entry) for entry in expected["fills"]]
    for fill, entry in zip(fills, expected["fills"], strict=True):
        assert fill.cash == Decimal(entry["usdc_size_as_data_api"])
        assert fill.order_hash == entry["order_hash"]
        assert {"BUY": 0, "SELL": 1}[fill.side] == entry["side_raw"]
        assert fill.tx_hash == expected["transaction_hash"]
        assert (fill.block_number, fill.block_timestamp) == (
            expected["block_number"],
            expected["block_timestamp"],
        )
        assert (fill.exchange, fill.exchange_name) == (
            expected["exchange"]["address"],
            expected["exchange"]["name"],
        )
        # The integers behind the amounts: a BUY pays usd for shares, a SELL the other way round.
        usd, shares = int(fill.usd * 10**6), int(fill.shares * 10**6)
        paid, received = (usd, shares) if fill.side == "BUY" else (shares, usd)
        assert (str(paid), str(received), str(int(fill.fee * 10**6))) == (
            entry["maker_amount_filled"],
            entry["taker_amount_filled"],
            entry["fee"],
        )


def test_decode_logs_reproduces_the_getlogs_golden_file():
    expected = golden(f"{GETLOGS}.decoded.json")
    fills = decode_logs(load(f"{GETLOGS}.json")["result"])
    entries = sorted(expected["fills"], key=lambda entry: (entry["block_number"], entry["log_index"]))
    assert [decoded_view(fill) for fill in fills] == [golden_view(entry) for entry in entries]
    for fill, entry in zip(fills, entries, strict=True):
        assert fill.cash == Decimal(entry["usdc_size_as_data_api"])
        assert (fill.tx_hash, fill.block_number, fill.block_timestamp) == (
            entry["transaction_hash"],
            entry["block_number"],
            entry["block_timestamp"],
        )
        assert (fill.exchange, fill.exchange_name) == (entry["exchange"], EXCHANGES[entry["exchange"]])
        assert fill.maker == expected["wallet"]


def test_other_events_and_unknown_contracts_are_not_fills():
    receipt = copy.deepcopy(receipt_of("rpc_receipt_exchange_v3_combo_sell.json"))
    # ExchangeV3 emitted an event that spec 8.4 does not list (log 67): it is ignored.
    v3_topics = {entry["topics"][0] for entry in receipt["logs"] if entry["address"].lower() == EXCHANGE_V3}
    assert UNLISTED_V3_TOPIC in v3_topics and ORDER_FILLED_TOPIC in v3_topics
    assert [fill.log_index for fill in decode_fills(receipt)] == [59, 65]
    # An OrderFilled log emitted by a contract that is not a known exchange is not read as a fill.
    stray = copy.deepcopy(log_of(receipt, 65))
    stray.update(address=NOBODY, logIndex=hex(200))
    receipt["logs"].append(stray)
    assert [fill.log_index for fill in decode_fills(receipt)] == [59, 65]


def test_upper_case_addresses_in_a_receipt_are_read():
    receipt = copy.deepcopy(receipt_of(TAKER_FIXTURE))
    for entry in receipt["logs"]:
        entry["address"] = "0x" + entry["address"][2:].upper()
    assert [fill.exchange for fill in decode_fills(receipt)] == [CTF_EXCHANGE, CTF_EXCHANGE]


def _drop_a_word(entry: dict[str, Any]) -> None:
    entry["data"] = entry["data"][:-64]


def _add_a_word(entry: dict[str, Any]) -> None:
    entry["data"] += "00" * 32


def _drop_a_topic(entry: dict[str, Any]) -> None:
    entry["topics"].pop()


def _side_two(entry: dict[str, Any]) -> None:
    entry["data"] = entry["data"][:2] + f"{2:064x}" + entry["data"][66:]


def _removed(entry: dict[str, Any]) -> None:
    entry["removed"] = True


def _maker_not_an_address(entry: dict[str, Any]) -> None:
    entry["topics"][2] = "0x" + "f" * 64


def _decimal_log_index(entry: dict[str, Any]) -> None:
    entry["logIndex"] = "513"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_drop_a_word, "OrderFilled log '0x201' of CTF Exchange: the data is not 7 words of 32 bytes"),
        (_add_a_word, "OrderFilled log '0x201' of CTF Exchange: the data is not 7 words of 32 bytes"),
        (_drop_a_topic, "OrderFilled log '0x201' of CTF Exchange: 3 topics, the layout has 4"),
        (_side_two, "side 2 is neither 0 (BUY) nor 1 (SELL)"),
        (_removed, "marked removed (chain reorganisation)"),
        (_maker_not_an_address, "the maker topic is not an address"),
        (_decimal_log_index, "logIndex is not a hex number: '513'"),
    ],
)
def test_a_known_exchange_log_that_does_not_fit_the_layout_is_refused(
    change: Callable[[dict[str, Any]], None], message: str
):
    receipt = copy.deepcopy(receipt_of(TAKER_FIXTURE))
    change(log_of(receipt, 513))
    with pytest.raises(RpcError) as caught:
        decode_fills(receipt)
    assert message in str(caught.value)


@pytest.mark.parametrize(
    ("receipt", "message"),
    [
        (["not", "a", "receipt"], "a receipt is not a JSON object"),
        ({"status": "0x1"}, "the logs are not a list"),
        ({"logs": [{"topics": []}]}, "a log has no readable address"),
        ({"logs": [{"address": CTF_EXCHANGE, "topics": "0x00"}]}, "has no list of topics"),
    ],
)
def test_a_receipt_without_readable_logs_is_refused(receipt: Any, message: str):
    with pytest.raises(RpcError) as caught:
        decode_fills(receipt)
    assert message in str(caught.value)


# --- confirmation: golden Data API rows ----------------------------------------------------------
GOLDEN_ROWS = [
    (name, position) for name in GOLDEN_RECEIPTS for position in range(len(golden(name)["data_api_rows"]))
]


def test_the_golden_rows_cover_taker_and_maker_fills_of_every_exchange():
    kinds = set()
    for name, position in GOLDEN_ROWS:
        expected = golden(name)
        row = expected["data_api_rows"][position]
        log = next(
            entry for entry in expected["fills"] if entry["log_index"] == row["matches_fill_log_index"]
        )
        kinds.add((expected["exchange"]["name"], log["is_taker_order"], log["side"]))
    assert {("CTF Exchange", True, "BUY"), ("CTF Exchange", False, "BUY")} <= kinds
    assert {("ExchangeV3", True, "BUY"), ("ExchangeV3", True, "SELL"), ("ExchangeV3", False, "BUY")} <= kinds
    assert {("Neg Risk CTF Exchange", True, "BUY"), ("Neg Risk CTF Exchange", False, "SELL")} <= kinds


@pytest.mark.parametrize(("name", "position"), GOLDEN_ROWS)
def test_a_golden_data_api_row_matches_its_log(name: str, position: int):
    expected = golden(name)
    row = expected["data_api_rows"][position]
    log = next(entry for entry in expected["fills"] if entry["log_index"] == row["matches_fill_log_index"])
    result = confirm(
        [expected_row(row["fixture"], row["row_index"])],
        {expected["transaction_hash"]: receipt_of(expected["fixture"])},
    )
    (check,) = result.fills
    assert (result.verdict, check.verdict, result.unreadable) == (True, True, 0), check.reason
    assert result.reason == "all 1 fill(s) found on chain"
    assert check.log_index == row["matches_fill_log_index"]
    assert check.is_taker_order is log["is_taker_order"]
    assert (check.shares, check.usd, check.fee, check.price) == (
        log["shares"],
        log["usdc"],
        log["fee_usdc"],
        log["price_10dp"],
    )
    assert (check.exchange, check.block_number, check.block_timestamp) == (
        expected["exchange"]["name"],
        expected["block_number"],
        expected["block_timestamp"],
    )
    role = "taker" if log["is_taker_order"] else "maker"
    assert (
        check.reason == f"OrderFilled log {log['log_index']} of {expected['exchange']['name']} ({role} order)"
    )


@pytest.mark.parametrize("name", GOLDEN_RECEIPTS)
def test_the_rows_of_one_feed_page_take_distinct_logs(name: str):
    expected = golden(name)
    pages: dict[str, list[dict[str, Any]]] = {}
    for row in expected["data_api_rows"]:
        pages.setdefault(row["fixture"], []).append(row)
    for fixture, rows in pages.items():
        result = confirm(
            [expected_row(fixture, row["row_index"]) for row in rows],
            {expected["transaction_hash"]: receipt_of(expected["fixture"])},
        )
        assert result.verdict is True, result.reason
        assert [check.log_index for check in result.fills] == [row["matches_fill_log_index"] for row in rows]


def test_the_activity_rows_of_the_getlogs_window_match_their_logs():
    expected = golden(f"{GETLOGS}.decoded.json")
    logs = load(f"{GETLOGS}.json")["result"]
    # Constructed receipts: the wallet's OrderFilled logs of each transaction (an eth_getLogs result
    # holds no other logs), status 0x1.
    found: dict[str, dict[str, Any]] = {}
    for entry in logs:
        tx = entry["transactionHash"]
        found.setdefault(tx, {"transactionHash": tx, "status": "0x1", "logs": []})["logs"].append(entry)
    entries = expected["fills"]
    fills = [
        expected_row(
            expected["data_api_fixture"], entry["data_api_row_index"], ext_id=str(entry["log_index"])
        )
        for entry in entries
    ]
    result = confirm(fills, found)
    assert result.verdict is True, result.reason
    assert [check.log_index for check in result.fills] == [entry["log_index"] for entry in entries]
    assert [check.usd for check in result.fills] == [entry["usdc"] for entry in entries]


# --- confirmation: contradictions, one field at a time -------------------------------------------
TAKER_LOG_TOKEN = "59933447497687480014416423478153118566823443868673117217929761756943127866953"
CLOSEST_513 = f"no OrderFilled log of {WALLET} in this transaction fits; the closest, log 513, differs in "


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        (
            "wallet",
            NOBODY,
            f"no OrderFilled log in this transaction has maker {NOBODY.lower()} "
            "(2 OrderFilled log(s) of other wallets)",
        ),
        (
            "wallet",
            "0x228b8d11eba89bf1c554f8879a9293b7106daf4c",
            "no OrderFilled log of 0x228b8d11eba89bf1c554f8879a9293b7106daf4c in this transaction fits; the "
            f"closest, log 509, differs in token (chain {OTHER_TOKEN}, feed {TAKER_LOG_TOKEN}); "
            "price (chain 0.4500000003, feed 0.5499999997)",
        ),
        ("token_id", OTHER_TOKEN, CLOSEST_513 + f"token (chain {TAKER_LOG_TOKEN}, feed {OTHER_TOKEN})"),
        ("side", "SELL", CLOSEST_513 + "side (chain BUY, feed SELL)"),
        ("shares", "606.836365", CLOSEST_513 + "shares (chain 606.836364, feed 606.836365)"),
        ("shares", "606.83636", CLOSEST_513 + "shares (chain 606.836364, feed 606.83636)"),
        # The exact ratio is 333.76 / 606.836364 = 0.549999999670...: 0.5499999998 is 1.30e-10 away,
        # 0.5499999995 is 1.70e-10 away, both beyond the tolerance of 1e-10.
        ("price", "0.5499999998", CLOSEST_513 + "price (chain 0.5499999997, feed 0.5499999998)"),
        ("price", "0.5499999995", CLOSEST_513 + "price (chain 0.5499999997, feed 0.5499999995)"),
        ("price", "0.56", CLOSEST_513 + "price (chain 0.5499999997, feed 0.56)"),
    ],
)
def test_one_changed_field_is_a_contradiction(field: str, value: str, reason: str):
    fill = expected_row(*TAKER_ROW)._replace(**{field: value})
    result = confirm([fill], {TAKER_TX: receipt_of(TAKER_FIXTURE)})
    (check,) = result.fills
    assert (result.verdict, check.verdict, check.unreadable) == (False, False, False)
    assert check.reason == reason
    assert result.reason == f"the chain contradicts 1 of 1 fill(s); first: {reason}"
    assert check.log_index is None and check.shares is None


@pytest.mark.parametrize(
    "price",
    # 0.5499999997 is the served price (0.30e-10 from the exact ratio); 0.5499999996 is what
    # truncation would serve (0.70e-10 away); a Decimal and a float of the served value read the same.
    ["0.5499999997", "0.5499999996", Decimal("0.5499999997"), 0.5499999997],
)
def test_a_price_within_one_unit_of_the_tenth_decimal_matches(price: Any):
    fill = expected_row(*TAKER_ROW)._replace(price=price)
    result = confirm([fill], {TAKER_TX: receipt_of(TAKER_FIXTURE)})
    assert result.verdict is True and result.fills[0].log_index == 513


def upper(hex_text: str) -> str:
    """The same hex value with upper-case digits (the ``0x`` prefix stays lower case)."""
    return "0x" + hex_text[2:].upper()


def test_shares_compare_by_value_and_addresses_by_lower_case():
    fill = expected_row(*TAKER_ROW)._replace(
        shares="606.8363640", wallet=upper(WALLET), tx_hash=upper(TAKER_TX)
    )
    result = confirm([fill], {upper(TAKER_TX): receipt_of(TAKER_FIXTURE)})
    assert result.verdict is True and result.fills[0].log_index == 513
    assert result.fills[0].tx_hash == TAKER_TX


# --- confirmation: receipts that are missing, failed or unreadable -------------------------------
def test_a_missing_receipt_is_not_a_verdict():
    fill = expected_row(*TAKER_ROW)
    pending = confirm([fill], {TAKER_TX: None})
    assert (pending.verdict, pending.fills[0].verdict) == (None, None)
    assert pending.fills[0].reason == "the node has no receipt for this transaction (yet)"
    assert pending.reason == "1 of 1 fill(s) could not be checked; first: " + pending.fills[0].reason
    never_fetched = confirm([fill], {})
    assert never_fetched.verdict is None
    assert never_fetched.fills[0].reason == "no receipt was fetched for this transaction"
    assert (pending.unreadable, never_fetched.unreadable) == (0, 0)


def test_a_failed_transaction_contradicts_its_fills():
    # Constructed: the taker-fill receipt as a reverted transaction (status 0x0, no logs).
    failed = copy.deepcopy(receipt_of(TAKER_FIXTURE))
    failed.update(status="0x0", logs=[])
    result = confirm([expected_row(*TAKER_ROW)], {TAKER_TX: failed})
    assert (result.verdict, result.fills[0].verdict) == (False, False)
    assert result.fills[0].reason == "the transaction failed on chain (receipt status 0x0)"


def test_identical_rows_of_one_transaction_need_one_log_each():
    row = expected_row(*MAKER_ROW)
    first, second, third = (row._replace(ext_id=name) for name in ("first", "second", "third"))
    # The real receipt has one fitting log: the second identical row is contradicted.
    result = confirm([first, second], {MAKER_TX: receipt_of(MAKER_FIXTURE)})
    assert [(check.ext_id, check.verdict, check.log_index) for check in result.fills] == [
        ("first", True, 66),
        ("second", False, None),
    ]
    assert result.fills[1].reason == (
        f"each OrderFilled log of {WALLET} that fits this fill (1 log(s)) is already matched to another "
        "fill of this transaction"
    )
    # Constructed: a second, identical log of the wallet (log 66 copied to the unused logIndex 73).
    doubled = copy.deepcopy(receipt_of(MAKER_FIXTURE))
    original = log_of(doubled, 66)
    words = [int(original["data"][2 + 64 * i : 66 + 64 * i], 16) for i in (2, 3)]
    doubled["logs"].append(with_amounts(original, index=73, maker_amount=words[0], taker_amount=words[1]))
    result = confirm([first, second], {MAKER_TX: doubled})
    assert result.verdict is True
    assert [check.log_index for check in result.fills] == [66, 73]  # feed order = ascending logIndex
    result = confirm([first, second, third], {MAKER_TX: doubled})
    assert [check.log_index for check in result.fills] == [66, 73, None]
    assert result.verdict is False and result.reason.startswith("the chain contradicts 1 of 3 fill(s)")


def test_identical_rows_keep_ascending_log_order_when_another_row_competes():
    # Constructed: three identical logs of the wallet (66, 73, 74), and a row that fits only log 66
    # by price. Matching moves the identical rows off log 66, and they still get 73 then 74.
    receipt = copy.deepcopy(receipt_of(MAKER_FIXTURE))
    original = log_of(receipt, 66)
    shares = 10_000 * 10**6
    receipt["logs"].remove(original)
    receipt["logs"] += [
        with_amounts(original, index=66, maker_amount=5_000 * 10**6 - 1, taker_amount=shares),
        with_amounts(original, index=73, maker_amount=5_000 * 10**6, taker_amount=shares),
        with_amounts(original, index=74, maker_amount=5_000 * 10**6, taker_amount=shares),
    ]
    row = expected_row(*MAKER_ROW)._replace(shares="10000")
    # Exact prices: log 66 0.4999999999, logs 73 and 74 0.5. "0.5" fits all three; "0.4999999998"
    # fits only log 66 (1e-10 away; 2e-10 from the others).
    a1, a2 = row._replace(ext_id="a1", price="0.5"), row._replace(ext_id="a2", price="0.5")
    b = row._replace(ext_id="b", price="0.4999999998")
    result = confirm([a1, a2, b], {MAKER_TX: receipt})
    assert result.verdict is True, result.reason
    assert [(check.ext_id, check.log_index) for check in result.fills] == [("a1", 73), ("a2", 74), ("b", 66)]


def test_a_fill_that_only_one_log_fits_gets_it_even_if_an_earlier_fill_preferred_it():
    # Constructed: log 66 at price 0.5 exactly and log 73 at 0.5000000001 (10,000 shares each).
    receipt = copy.deepcopy(receipt_of(MAKER_FIXTURE))
    original = log_of(receipt, 66)
    shares = 10_000 * 10**6
    receipt["logs"].remove(original)
    receipt["logs"] += [
        with_amounts(original, index=66, maker_amount=5_000 * 10**6, taker_amount=shares),
        with_amounts(original, index=73, maker_amount=5_000 * 10**6 + 1, taker_amount=shares),
    ]
    row = expected_row(*MAKER_ROW)._replace(shares="10000")
    near = row._replace(ext_id="near", price="0.5")  # fits both, closest to log 66
    low = row._replace(ext_id="low", price="0.4999999999")  # fits log 66 only
    result = confirm([near, low], {MAKER_TX: receipt})
    assert [(check.ext_id, check.verdict, check.log_index) for check in result.fills] == [
        ("near", True, 73),
        ("low", True, 66),
    ]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"transactionHash": MAKER_TX}, "the receipt belongs to another transaction"),
        ({"status": "0x2"}, "the receipt has no readable status ('0x2')"),
        ({"status": None}, "the receipt has no readable status (None)"),
        ({"logs": None}, "the receipt cannot be decoded: the logs are not a list: None"),
    ],
)
def test_an_unreadable_receipt_is_counted_not_judged(change: dict[str, Any], reason: str):
    receipt = copy.deepcopy(receipt_of(TAKER_FIXTURE))
    receipt.update(change)
    result = confirm([expected_row(*TAKER_ROW)], {TAKER_TX: receipt})
    assert (result.verdict, result.unreadable) == (None, 1)
    assert (result.fills[0].verdict, result.fills[0].unreadable, result.fills[0].reason) == (
        None,
        True,
        reason,
    )


def test_a_known_exchange_log_that_cannot_be_decoded_leaves_the_fill_unchecked():
    receipt = copy.deepcopy(receipt_of(TAKER_FIXTURE))
    _side_two(log_of(receipt, 513))
    result = confirm([expected_row(*TAKER_ROW)], {TAKER_TX: receipt})
    assert (result.verdict, result.unreadable) == (None, 1)
    assert result.fills[0].reason.startswith("the receipt cannot be decoded: OrderFilled log '0x201' of CTF")


def test_a_receipt_without_a_known_exchange_fill_is_not_a_contradiction():
    # Constructed: the taker-fill receipt with its two OrderFilled logs moved to an unknown contract,
    # as a settlement contract this module does not know might emit them after 2026-12-14.
    receipt = copy.deepcopy(receipt_of(TAKER_FIXTURE))
    for entry in receipt["logs"]:
        if entry["topics"] and entry["topics"][0] == ORDER_FILLED_TOPIC:
            entry["address"] = NOBODY
    assert decode_fills(receipt) == []
    result = confirm([expected_row(*TAKER_ROW)], {TAKER_TX: receipt})
    assert (result.verdict, result.unreadable, result.fills[0].unreadable) == (None, 1, True)
    assert result.fills[0].reason == (
        "the transaction holds no OrderFilled log of the exchange contracts known on 2026-12-13 "
        "(CTF Exchange, Neg Risk CTF Exchange, ExchangeV3); OrderFilled logs of unknown contracts: "
        f"{NOBODY.lower()}; the fill could not be checked"
    )


# --- confirmation: rows that cannot be read --------------------------------------------------------
@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("tx_hash", "", "transaction hash '' is not 0x followed by 64 hex digits"),
        ("tx_hash", None, "transaction hash None is not 0x followed by 64 hex digits"),
        ("tx_hash", TAKER_TX[:-2], "is not 0x followed by 64 hex digits"),
        ("wallet", "", "wallet '' is not an address"),
        ("token_id", "", "token id '' is not a decimal token id"),
        ("token_id", "0x84812110", "token id '0x84812110' is not a decimal token id"),
        ("token_id", str(2**256), "is not a decimal token id"),
        ("side", "MERGE", "side 'MERGE' is neither BUY nor SELL"),
        ("side", None, "side None is neither BUY nor SELL"),
        ("shares", "", "shares '' is not a decimal number"),
        ("shares", "NaN", "shares 'NaN' is not a finite number"),
        ("shares", "0", "shares '0' is not a positive number"),
        ("shares", None, "shares None is not a decimal number"),
        ("price", "1.5", "price '1.5' is not between 0 and 1"),
        ("price", "0", "price '0' is not between 0 and 1"),
        ("price", True, "price True is not a decimal number"),
    ],
)
def test_a_row_that_cannot_be_read_is_counted_never_guessed(field: str, value: Any, reason: str):
    good = expected_row(*TAKER_ROW, ext_id="good")
    bad = good._replace(ext_id="bad", **{field: value})
    result = confirm([good, bad], {TAKER_TX: receipt_of(TAKER_FIXTURE)})
    assert result.unreadable == 1 and result.verdict is None
    assert (result.fills[0].ext_id, result.fills[0].verdict) == ("good", True)
    check = result.fills[1]
    assert (check.ext_id, check.verdict, check.unreadable) == ("bad", None, True)
    assert check.reason.startswith("the fill cannot be read: ") and reason in check.reason
    assert result.reason == f"1 of 2 fill(s) could not be checked; first: {check.reason}"


def test_a_row_of_the_wrong_shape_is_unreadable():
    result = confirm([("only", "three", "values")], {})
    assert (result.verdict, result.unreadable) == (None, 1)
    assert result.fills[0].reason == "the fill cannot be read: ('only', 'three', 'values') is not 7 values"


def test_token_ids_may_be_integers_and_sides_lower_case():
    row = expected_row(*TAKER_ROW)
    fill = row._replace(token_id=int(row.token_id), side="buy")
    assert confirm([fill], {TAKER_TX: receipt_of(TAKER_FIXTURE)}).verdict is True


def test_the_overall_verdict():
    taker = expected_row(*TAKER_ROW)
    maker = expected_row(*MAKER_ROW)
    found = {TAKER_TX: receipt_of(TAKER_FIXTURE), MAKER_TX: receipt_of(MAKER_FIXTURE)}
    assert confirm([], found) == Confirmation(None, "no fills to check", ())
    both = confirm([taker, maker], found)
    assert both.verdict is True and both.reason == "all 2 fill(s) found on chain"
    assert [check.log_index for check in both.fills] == [513, 66]
    # One fill unchecked: the whole set is unchecked, never confirmed.
    assert confirm([taker, maker], {TAKER_TX: found[TAKER_TX], MAKER_TX: None}).verdict is None
    # One fill contradicted: the whole set is contradicted, even when another one is unchecked.
    wrong = maker._replace(side="SELL")
    mixed = confirm([taker, wrong, taker._replace(tx_hash="")], found)
    assert [check.verdict for check in mixed.fills] == [True, False, None]
    assert mixed.verdict is False and mixed.unreadable == 1
    assert mixed.reason.startswith("the chain contradicts 1 of 3 fill(s); first: no OrderFilled log of ")


# --- transport: rpc() ----------------------------------------------------------------------------
HOST = "polygon-bor-rpc.publicnode.com"


def call_rpc(settings: Settings, calls: list[tuple[str, Any]], url: str = DEFAULT_RPC_URL, **kw: Any) -> Any:
    async def go():
        async with make_http(settings, **kw) as http:
            return await rpc(http, url, calls)

    return run(go())


def rpc_error(
    settings: Settings, calls: list[tuple[str, Any]], url: str = DEFAULT_RPC_URL, **kw: Any
) -> RpcError:
    with pytest.raises(RpcError) as caught:
        call_rpc(settings, calls, url, **kw)
    assert url not in str(caught.value)
    return caught.value


def test_rpc_url_follows_the_three_modes(settings: Settings):
    assert settings.polygon_rpc_url == "" and rpc_url(settings) == DEFAULT_RPC_URL
    assert rpc_url(replace(settings, polygon_rpc_url=CUSTOM_RPC)) == CUSTOM_RPC
    assert rpc_url(replace(settings, polygon_rpc_url=f" {CUSTOM_RPC} ")) == CUSTOM_RPC
    for off in ("none", "off", "OFF", "no", "false", "0"):
        assert rpc_url(replace(settings, polygon_rpc_url=off)) is None
    assert rpc_url(Settings.load({"POLYGON_RPC_URL": "None"}, use_files=False)) is None


@respx.mock
def test_rpc_sends_one_batch_and_matches_answers_by_id(settings: Settings):
    def node(request: httpx.Request) -> httpx.Response:
        calls = json.loads(request.content)
        # The answers come back in reverse order; each carries its id.
        return httpx.Response(
            200,
            json=[
                {"jsonrpc": "2.0", "id": call["id"], "result": f"r{call['id']}"} for call in reversed(calls)
            ],
        )

    route = respx.post(DEFAULT_RPC_URL).mock(side_effect=node)
    calls = [
        ("eth_blockNumber", []),
        ("eth_getTransactionReceipt", [TAKER_TX]),
        ("eth_getBlockByNumber", ("finalized", False)),
    ]
    assert call_rpc(settings, calls) == ["r1", "r2", "r3"]
    assert route.call_count == 1
    request = route.calls[0].request
    assert request.method == "POST" and request.headers["content-type"] == "application/json"
    assert request.headers["user-agent"] == settings.user_agent
    assert json.loads(request.content) == [
        {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []},
        {"jsonrpc": "2.0", "id": 2, "method": "eth_getTransactionReceipt", "params": [TAKER_TX]},
        {"jsonrpc": "2.0", "id": 3, "method": "eth_getBlockByNumber", "params": ["finalized", False]},
    ]


@respx.mock
def test_no_calls_send_nothing_and_too_many_calls_are_refused(settings: Settings):
    route = respx.post(DEFAULT_RPC_URL).mock(return_value=httpx.Response(200, json=[]))
    assert call_rpc(settings, []) == []
    with pytest.raises(ValueError):
        call_rpc(settings, [("eth_blockNumber", [])] * (MAX_BATCH + 1))
    assert route.call_count == 0


@respx.mock
def test_an_error_object_in_a_batch_names_method_code_and_message(settings: Settings):
    respx.post(DEFAULT_RPC_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {"jsonrpc": "2.0", "id": 1, "result": "0x5e5f1a8"},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "error": {"code": -32000, "message": "invalid block range params"},
                },
            ],
        )
    )
    error = rpc_error(settings, [("eth_blockNumber", []), ("eth_getLogs", [{"fromBlock": "0x1"}])])
    assert str(error) == f"eth_getLogs to {HOST}: JSON-RPC error -32000: invalid block range params"
    assert (error.method, error.code, error.retry_in) == ("eth_getLogs", -32000, None)


@respx.mock
def test_a_single_error_object_as_the_node_served_it(settings: Settings):
    served = load("rpc_getlogs_err_block_range.json")  # the node's answer to a span of 10,001 blocks
    respx.post(DEFAULT_RPC_URL).mock(return_value=httpx.Response(200, json=served))
    error = rpc_error(settings, [("eth_getLogs", [{"fromBlock": "0x1", "toBlock": "0x2712"}])])
    assert error.code == served["error"]["code"]
    assert (
        str(error)
        == f"eth_getLogs to {HOST}: JSON-RPC error {served['error']['code']}: {served['error']['message']}"
    )


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"<html><body>502 Bad Gateway</body></html>", "the answer is not JSON"),
        (b"[" * 100_000, "the answer is not JSON"),  # json.loads raises RecursionError
        (b'{"jsonrpc": "2.0", "id": 1, "result": "0x1"}', "the answer is not a JSON-RPC batch response"),
        (
            b'[{"jsonrpc": "2.0", "id": 1, "result": "0x1"}]',
            "the answer does not fit the request (answer ids [1] for call ids 1 to 2)",
        ),
        (
            b'[{"id": 1, "result": "0x1"}, {"id": 1, "result": "0x2"}]',
            "the answer does not fit the request (item",
        ),
        (
            b'[{"id": "1", "result": "0x1"}, {"id": 2, "result": "0x2"}]',
            "the answer does not fit the request (item",
        ),
        (
            b'[{"id": 1, "result": "0x1"}, {"id": 3, "result": "0x2"}]',
            "the answer does not fit the request (answer ids [1, 3] for call ids 1 to 2)",
        ),
        (
            b'[{"id": 1, "result": "0x1"}, {"id": 2}]',
            "eth_chainId to polygon-bor-rpc.publicnode.com: an answer has neither",
        ),
    ],
)
@respx.mock
def test_an_answer_that_does_not_fit_the_request_is_an_error(settings: Settings, body: bytes, message: str):
    respx.post(DEFAULT_RPC_URL).mock(return_value=httpx.Response(200, content=body))
    error = rpc_error(settings, [("eth_blockNumber", []), ("eth_chainId", [])])
    assert message in str(error)


@respx.mock
def test_a_refusal_is_could_not_check_and_nothing_is_retried(
    settings: Settings, caplog: pytest.LogCaptureFixture
):
    route = respx.post(DEFAULT_RPC_URL).mock(return_value=httpx.Response(403, text="forbidden"))

    async def go():
        async with make_http(settings) as http:
            errors = []
            for _ in range(2):
                with pytest.raises(RpcError) as caught:
                    await rpc(http, DEFAULT_RPC_URL, [("eth_blockNumber", [])])
                errors.append(caught.value)
            return errors

    with caplog.at_level(logging.DEBUG):
        first, second = run(go())
    assert route.call_count == 1  # the second call is refused locally: the host is cooling down
    for error in (first, second):
        assert str(error).startswith(
            f"eth_blockNumber to {HOST}: the host refused the request or is cooling down"
        )
        assert error.retry_in is not None and error.retry_in > 0
    assert DEFAULT_RPC_URL not in caplog.text + str(first) + str(second)


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(429, text="slow down"), "the host refused the request or is cooling down"),
        (httpx.Response(500, text=f"failure at {DEFAULT_RPC_URL}"), "HTTP 500"),
        (httpx.Response(401, json=load("rpc_polygon_rpc_com_401.json")), "HTTP 401"),
        (httpx.ConnectError(f"cannot connect to {DEFAULT_RPC_URL}"), "transport error (ConnectError)"),
        (httpx.ReadTimeout("timed out"), "transport error (ReadTimeout)"),
    ],
)
@respx.mock
def test_http_failures_become_rpc_errors(settings: Settings, response: Any, message: str):
    respx.post(DEFAULT_RPC_URL).mock(side_effect=[response])
    error = rpc_error(settings, [("eth_blockNumber", [])], retries=0)
    assert str(error).startswith(f"eth_blockNumber to {HOST}: {message}")
    assert "failure at" not in str(error) and "API key disabled" not in str(error)  # bodies are not quoted


# --- transport: receipts(), block_number() -------------------------------------------------------
def fetch_receipts(settings: Settings, hashes: list[Any]) -> dict[str, Any]:
    async def go():
        async with make_http(settings) as http:
            return await receipts(http, DEFAULT_RPC_URL, hashes)

    return run(go())


@respx.mock
def test_receipts_are_fetched_in_batches_of_eight(settings: Settings):
    hashes = [f"0x{number:064x}" for number in range(1, 10)]  # nine transactions
    known = {hashes[0]: {"transactionHash": hashes[0], "status": "0x1", "logs": []}}
    route = respx.post(DEFAULT_RPC_URL).mock(side_effect=receipt_server(known))
    # A duplicate in other letter case and three values that are not hashes are not sent.
    found = fetch_receipts(settings, [*hashes, upper(hashes[0]), "", "0x1234", None])
    assert [len(json.loads(call.request.content)) for call in route.calls] == [MAX_BATCH, 1]
    assert found == {tx: known.get(tx) for tx in hashes}


@respx.mock
def test_a_receipt_of_another_transaction_is_refused(settings: Settings):
    respx.post(DEFAULT_RPC_URL).mock(side_effect=receipt_server({TAKER_TX: receipt_of(MAKER_FIXTURE)}))
    with pytest.raises(RpcError) as caught:
        fetch_receipts(settings, [TAKER_TX])
    assert (
        str(caught.value)
        == f"eth_getTransactionReceipt to {HOST}: the answer for {TAKER_TX} is not its receipt"
    )


@respx.mock
def test_block_number(settings: Settings):
    route = respx.post(DEFAULT_RPC_URL).mock(
        side_effect=lambda request: answer(request, {"eth_blockNumber": "0x5e5f1a8"})
    )

    async def go():
        async with make_http(settings) as http:
            return await block_number(http, DEFAULT_RPC_URL)

    assert run(go()) == 0x5E5F1A8
    route.mock(side_effect=lambda request: answer(request, {"eth_blockNumber": "latest"}))
    with pytest.raises(RpcError) as caught:
        run(go())
    assert str(caught.value) == f"eth_blockNumber to {HOST}: the result is not a hex number"


# --- confirm_fills() -----------------------------------------------------------------------------
def check_fills(settings: Settings, expected: list[Any], **kw: Any) -> Confirmation:
    async def go():
        async with make_http(settings, **kw) as http:
            return await confirm_fills(http, settings, expected)

    return run(go())


@respx.mock
def test_confirm_fills_asks_the_node_and_confirms(settings: Settings):
    route = respx.post(DEFAULT_RPC_URL).mock(
        side_effect=receipt_server({TAKER_TX: receipt_of(TAKER_FIXTURE), MAKER_TX: receipt_of(MAKER_FIXTURE)})
    )
    result = check_fills(settings, [expected_row(*TAKER_ROW), expected_row(*MAKER_ROW)])
    assert result.verdict is True and [check.log_index for check in result.fills] == [513, 66]
    assert route.call_count == 1


@respx.mock
def test_confirm_fills_switched_off_sends_nothing(settings: Settings):
    route = respx.post(DEFAULT_RPC_URL).mock(return_value=httpx.Response(200, json=[]))
    result = check_fills(replace(settings, polygon_rpc_url="none"), [expected_row(*TAKER_ROW), ("short",)])
    assert (result.verdict, result.reason, result.unreadable) == (None, "confirmation is switched off", 1)
    assert (result.fills[0].verdict, result.fills[0].reason) == (None, "confirmation is switched off")
    assert result.fills[1].unreadable is True
    assert route.call_count == 0


@respx.mock
def test_confirm_fills_never_fetches_a_row_it_cannot_read(settings: Settings):
    route = respx.post(DEFAULT_RPC_URL).mock(
        side_effect=receipt_server({TAKER_TX: receipt_of(TAKER_FIXTURE)})
    )
    good = expected_row(*TAKER_ROW)
    result = check_fills(settings, [good, good._replace(ext_id="no hash", tx_hash="")])
    assert [json.loads(call.request.content)[0]["params"] for call in route.calls] == [[TAKER_TX]]
    assert [check.verdict for check in result.fills] == [True, None] and result.unreadable == 1
    only_bad = check_fills(settings, [good._replace(tx_hash="")])
    assert only_bad.verdict is None and route.call_count == 1


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (
            httpx.ConnectError("unreachable"),
            f"eth_getTransactionReceipt to {HOST}: transport error (ConnectError)",
        ),
        (httpx.Response(403), f"eth_getTransactionReceipt to {HOST}: the host refused the request"),
        (
            httpx.Response(200, text="not json"),
            f"eth_getTransactionReceipt to {HOST}: the answer is not JSON",
        ),
    ],
)
@respx.mock
def test_confirm_fills_reports_an_unreachable_node_without_raising(
    settings: Settings, failure: Any, reason: str
):
    respx.post(DEFAULT_RPC_URL).mock(side_effect=[failure])
    result = check_fills(settings, [expected_row(*TAKER_ROW)], retries=0)
    assert result.verdict is None and result.reason.startswith(reason)
    assert result.fills[0].verdict is None and result.fills[0].reason == result.reason


# --- the address of a custom endpoint never shows ------------------------------------------------
LEAKY_FAILURES = {
    "error object echoing the address": lambda: httpx.Response(
        200, json=[{"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": f"bad key {CUSTOM_RPC}"}}]
    ),
    "single error object echoing the key": lambda: httpx.Response(
        200,
        json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32051, "message": f"key {SECRET_KEY} disabled"}},
    ),
    "401 echoing the key": lambda: httpx.Response(401, text=f"invalid API key {SECRET_KEY}"),
    "403 echoing the address": lambda: httpx.Response(403, text=f"forbidden for {CUSTOM_RPC}"),
    "503 echoing the address": lambda: httpx.Response(503, text=f"unavailable: {CUSTOM_RPC}"),
    "transport error naming the address": lambda: httpx.ConnectError(f"cannot connect to {CUSTOM_RPC}"),
    "answer with a wrong id": lambda: httpx.Response(
        200, json=[{"jsonrpc": "2.0", "id": 7, "result": CUSTOM_RPC}]
    ),
}


@pytest.mark.parametrize("failure", list(LEAKY_FAILURES))
@respx.mock
def test_a_custom_endpoint_address_never_reaches_an_error_or_a_log_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: str
):
    custom = Settings(
        polygon_rpc_url=CUSTOM_RPC, db_path=tmp_path / "x.db", user_agent="insiderdesk-test/0 (unit tests)"
    )

    def node(request: httpx.Request) -> httpx.Response:
        made = LEAKY_FAILURES[failure]()
        if isinstance(made, Exception):
            raise made
        return made

    respx.post(CUSTOM_RPC).mock(side_effect=node)
    with caplog.at_level(logging.DEBUG):
        error = rpc_error(custom, [("eth_blockNumber", [])], url=CUSTOM_RPC, retries=1)
        result = check_fills(custom, [expected_row(*TAKER_ROW)], retries=0)
    shown = "\n".join(
        [str(error), repr(error), result.reason, caplog.text, *(check.reason for check in result.fills)]
    )
    assert SECRET_KEY not in shown and CUSTOM_RPC not in shown and "rpc.polygon-confirm.test/v2" not in shown
    assert str(error).startswith("eth_blockNumber to rpc.polygon-confirm.test: ")
    assert result.verdict is None and "rpc.polygon-confirm.test" in result.reason


# Review finding F3: custom endpoints whose key the HTTP layer does not remember (a key given as the
# user name, or one shorter than 12 characters), and node answers that echo that key bare.
UNREMEMBERED_KEYS = {
    "key as the user name": ("https://{key}@rpc.user-key.test/", "rpc.user-key.test", "UserNameKey-4d2f8a6c"),
    "short key in the path": ("https://rpc.short-path.test/{key}", "rpc.short-path.test", "k9Fa3e1b"),
    "short key in the query": (
        "https://rpc.short-query.test/?apikey={key}",
        "rpc.short-query.test",
        "q7Gb2d4c",
    ),
    "short password": ("https://user:{key}@rpc.short-pass.test/", "rpc.short-pass.test", "p5Hc1e3d"),
}
ECHOES: dict[str, Callable[[str], Any]] = {
    "single error object": lambda key: {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {"code": -32000, "message": f"unknown api key {key}"},
    },
    "error in a batch item": lambda key: [
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": f"unknown api key {key}"}}
    ],
    "error code that is not a number": lambda key: {"jsonrpc": "2.0", "id": 1, "error": {"code": key}},
    "item without a usable id": lambda key: [{"jsonrpc": "2.0", "id": key, "result": None}],
}
WITHHELD = "(the message of a custom endpoint is not shown)"
SHOWN_INSTEAD = {
    "single error object": (f"JSON-RPC error -32000 {WITHHELD}", -32000),
    "error in a batch item": (f"JSON-RPC error -32000 {WITHHELD}", -32000),
    "error code that is not a number": (f"JSON-RPC error without a numeric code {WITHHELD}", None),
    "item without a usable id": ("the answer does not fit the request (an item without a usable id)", None),
}


@pytest.mark.parametrize("echo", list(ECHOES))
@pytest.mark.parametrize("shape", list(UNREMEMBERED_KEYS))
@respx.mock
def test_the_node_text_of_a_custom_endpoint_is_never_quoted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, shape: str, echo: str
):
    template, host, key = UNREMEMBERED_KEYS[shape]
    url = template.format(key=key)
    custom = Settings(
        polygon_rpc_url=url, db_path=tmp_path / "x.db", user_agent="insiderdesk-test/0 (unit tests)"
    )
    respx.route(host=host).mock(side_effect=lambda request: httpx.Response(200, json=ECHOES[echo](key)))
    with caplog.at_level(logging.DEBUG):
        error = rpc_error(custom, [("eth_blockNumber", [])], url=url)
        result = check_fills(custom, [expected_row(*TAKER_ROW)], retries=0)
    shown = "\n".join(
        [str(error), repr(error), result.reason, caplog.text, *(check.reason for check in result.fills)]
    )
    assert key not in shown
    assert (str(error), error.code) == (
        f"eth_blockNumber to {host}: {SHOWN_INSTEAD[echo][0]}",
        SHOWN_INSTEAD[echo][1],
    )
    assert result.verdict is None and host in result.reason


@respx.mock
def test_the_keyless_default_endpoint_keeps_the_node_text(settings: Settings):
    respx.post(DEFAULT_RPC_URL).mock(
        return_value=httpx.Response(200, json=[{"jsonrpc": "2.0", "id": "x", "result": None}])
    )
    error = rpc_error(settings, [("eth_blockNumber", [])])
    assert str(error) == f"eth_blockNumber to {HOST}: the answer does not fit the request (item " + (
        "{'jsonrpc': '2.0', 'id': 'x', 'result': None})"
    )


# --- live: the keyless public node (skipped by default; run with -m live) -----------------------
# Each live test opens its own client, so the spacing between their requests is kept here: one
# request per test, at least half a second after the previous one. No retries: a refusal ends it.
LIVE_SPACING = 0.5


def live_http(tmp_path: Path) -> Http:
    """The default endpoint and the generic client name, as the product sends them."""
    return Http(Settings(db_path=tmp_path / "live.db", user_agent=GENERIC_USER_AGENT), retries=0)


@pytest.mark.live
def test_live_block_number(tmp_path: Path):
    async def go():
        await asyncio.sleep(LIVE_SPACING)
        async with live_http(tmp_path) as http:
            return await block_number(http, DEFAULT_RPC_URL)

    assert run(go()) > golden(f"{GETLOGS}.decoded.json")["to_block"]


@pytest.mark.live
def test_live_receipt_of_a_fixture_transaction(tmp_path: Path):
    expected = golden("rpc_receipt_ctf_exchange_taker_fill.decoded.json")

    async def go():
        await asyncio.sleep(LIVE_SPACING)
        async with live_http(tmp_path) as http:
            return await receipts(http, DEFAULT_RPC_URL, [expected["transaction_hash"]])

    receipt = run(go())[expected["transaction_hash"]]
    assert receipt is not None, "the node did not serve this receipt"
    assert [decoded_view(fill) for fill in decode_fills(receipt)] == [
        golden_view(entry) for entry in expected["fills"]
    ]
