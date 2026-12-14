"""Polymarket client: parsers against the raw captures, requests against respx, live checks.

Raw fixtures are read as JSON and only the fields the product uses are looked at (the profile
strings in them are blanked before commit). Hand-made cases are in
``tests/fixtures/polymarket/synthetic/`` (see its MANIFEST). Live tests are deselected by default.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import time
from dataclasses import fields, is_dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from helpers import FIXTURES, no_sleep, run
from insiderdesk.config import Settings
from insiderdesk.http import Http, HTTPError, Response
from insiderdesk.sources import polymarket as pm

PM = FIXTURES / "polymarket"
SYN = PM / "synthetic"
EXPECTED = PM / "expected"
DATA = "https://data-api.polymarket.com/v2"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
PROFILE_KEYS = {
    "name", "pseudonym", "bio", "profile_image", "profile_image_optimized", "user_name", "x_username", "verified",
}  # fmt: skip
RANK4 = "0x2005d16a84ceefa912d4e380cd32e7ff827875ea"
MAKER = "0xbd0f6c867e2a852807ef8fcdd76d696053da48fd"
CTF_RESOLVED = "0x3add6be7d7fea149ed394d603cb6c16689f0dbbf686a5a3eb9d555630c0e6661"


def doc(path: Path) -> Any:
    """A fixture as JSON, numbers with their exact text (spec 2.3)."""
    return json.loads(path.read_text(), parse_float=Decimal)


def served(path: Path, status: int = 200) -> httpx.Response:
    """A fixture's bytes as an HTTP response, unchanged."""
    return httpx.Response(status, content=path.read_bytes(), headers={"content-type": "application/json"})


def call(settings: Settings, func, *args, **kwargs):
    async def go():
        async with Http(settings, sleep=no_sleep) as http:
            return await func(http, *args, **kwargs)

    return run(go())


def sent(route: respx.Route, index: int = 0) -> list[tuple[str, str]]:
    """The query parameters of one recorded request, in order."""
    return list(route.calls[index].request.url.params.multi_items())


def last_page() -> httpx.Response:
    """A raw empty last page (``has_more`` false) that ends a walk whose captured pages say ``has_more``."""
    return served(PM / "dataapi_trades_two_users_comma_empty.json")


def assert_identity(route: respx.Route, settings: Settings) -> None:
    for recorded in route.calls:
        assert recorded.request.headers["user-agent"] == settings.user_agent
        assert "cookie" not in recorded.request.headers


# --- golden files -------------------------------------------------------------------------------------
def test_trades_rows_reproduce_the_normalized_golden_file():
    golden = json.loads((EXPECTED / "dataapi_trades_condition_negrisk_10.normalized.json").read_text())
    fills, unreadable = pm.read_fills(doc(PM / golden["fixture"])["data"], typed=False)
    assert unreadable == []
    assert len(fills) == len(golden["rows"]) == 10
    for fill, want in zip(fills, golden["rows"], strict=True):
        got = {
            "wallet": fill.wallet,
            "side": fill.side,
            "is_buy": fill.side == "BUY",
            "condition_id": fill.condition_id,
            "outcome_index": fill.outcome_index,
            "outcome": fill.outcome,
            "token_id": fill.token_id,
            "size": float(fill.shares),
            "price": float(fill.price),
            "timestamp": fill.timestamp,
            "timestamp_utc": fill.traded_at,
            "transaction_hash": fill.tx_hash,
            "market_slug": fill.market_slug,
            "event_slug": fill.event_slug,
        }
        assert got == {key: value for key, value in want.items() if key != "row_index"}
        assert fill.cash is None  # /v2/trades rows have no usdc_size


@respx.mock
def test_leaderboard_page_reproduces_the_ranks_golden_file(settings):
    golden = json.loads((EXPECTED / "dataapi_leaderboard_all_pnl_top50.ranks.json").read_text())
    board = golden["board"]
    route = respx.get(DATA + "/leaderboard").mock(return_value=served(PM / golden["fixture"]))
    page = call(
        settings, pm.leaderboard_page, period=board["time_period"], limit=50, sort_by=board["sort_by"]
    )
    rows, cursor = page.rows, page.next_cursor
    assert page.unreadable == ()
    assert sent(route) == [("time_period", "all"), ("sort_by", "PNL"), ("limit", "50")]
    assert_identity(route, settings)
    assert cursor == doc(PM / golden["fixture"])["pagination"]["next_cursor"]
    assert [(r.rank, r.address, float(r.pnl), float(r.volume)) for r in rows] == [
        (want["rank"], want["wallet"], want["pnl"], want["volume_shares"]) for want in golden["rows"]
    ]
    assert isinstance(rows[0].pnl, Decimal) and str(rows[1].volume) == "1850584673.0641103"


@respx.mock
def test_cluster_key_cases_reproduce_the_golden_file(settings):
    cases = json.loads((EXPECTED / "cluster_key_cases.json").read_text())["cases"]
    assert len(cases) == 10
    for case in cases:
        row = doc(PM / case["fixture"])["data"][case["row_index"]]
        assert (row.get("type", "TRADE"), row["side"], row["token_id"], row["condition_id"]) == (
            case["row_type"],
            case["side"],
            case["token_id"],
            case["condition_id"],
        )
        assert row["outcome_index"] == case["raw_outcome_index"]
        assert pm.position_system(row["token_id"]) == case["position_system"], case["name"]
        fills, unreadable = pm.read_fills([row], typed=case["fixture"].startswith("dataapi_activity"))
        if case["row_type"] != "TRADE":
            assert fills == [] and [u.reason for u in unreadable] == ["not_a_trade"], case["name"]
            index, source = pm.outcome_index_of(row["token_id"], row["outcome_index"])
        else:
            assert len(fills) == 1 and unreadable == [], case["name"]
            if case["resolved_by"] == "token_lookup":
                assert (fills[0].outcome_index, fills[0].outcome_source) == (None, None)
                respx.get(DATA + "/tokens").mock(return_value=served(PM / case["confirmed_by_fixture"]))
                fills = pm.with_outcomes(fills, call(settings, pm.tokens, [row["token_id"]]))
            index, source = fills[0].outcome_index, fills[0].outcome_source
        assert (index, source) == (case["resolved_outcome_index"], case["resolved_by"]), case["name"]
        counts = bool(fills) and fills[0].side == "BUY" and not fills[0].combo
        assert counts == case["counts_as_buy"], case["name"]
        assert (pm.cluster_key(fills[0]) if fills else None) == case["cluster_key"], case["name"]
        if case["resolved_by"] == "token_low_byte":
            lookup = {t["token_id"]: t for t in doc(PM / case["confirmed_by_fixture"])["data"]}
            assert lookup[row["token_id"]]["outcome_index"] == index


# --- leaderboard --------------------------------------------------------------------------------------
@respx.mock
def test_leaderboard_cursor_page_sends_the_cursor_alone(settings):
    first = doc(PM / "dataapi_leaderboard_all_pnl_top50.json")
    route = respx.get(DATA + "/leaderboard").mock(
        return_value=served(PM / "dataapi_leaderboard_all_pnl_page2_by_cursor.json")
    )
    cursor = first["pagination"]["next_cursor"]
    rows = call(settings, pm.leaderboard_page, period="all", limit=50, cursor=cursor).rows
    assert sent(route) == [("cursor", cursor)]
    assert_identity(route, settings)
    assert [r.rank for r in rows] == list(range(51, 101))


@respx.mock
def test_leaderboard_walks_pages_until_depth(settings):
    route = respx.get(DATA + "/leaderboard").mock(
        side_effect=[
            served(PM / "dataapi_leaderboard_all_pnl_top50.json"),
            served(PM / "dataapi_leaderboard_all_pnl_page2_by_cursor.json"),
        ]
    )
    rows = call(settings, pm.leaderboard, period="all", depth=60)
    assert route.call_count == 2
    assert sent(route, 0) == [("time_period", "all"), ("sort_by", "PNL"), ("limit", "60")]
    assert sent(route, 1) == [
        ("cursor", doc(PM / "dataapi_leaderboard_all_pnl_top50.json")["pagination"]["next_cursor"])
    ]
    assert [r.rank for r in rows] == list(range(1, 61))
    assert len({r.address for r in rows}) == 60


@respx.mock
def test_leaderboard_stops_when_a_cursor_comes_back(settings):
    # The first page served again as the cursor page repeats its cursor and its wallets.
    route = respx.get(DATA + "/leaderboard").mock(
        return_value=served(PM / "dataapi_leaderboard_all_pnl_top50.json")
    )
    with pytest.raises(pm.PolymarketError, match="does not end"):
        call(settings, pm.leaderboard, period="all", depth=200)
    assert route.call_count == 2


@respx.mock
def test_leaderboard_keeps_zero_volume_rows_and_tied_ranks(settings):
    respx.get(DATA + "/leaderboard").mock(
        return_value=served(PM / "dataapi_leaderboard_month_pnl_top50.json")
    )
    page = call(settings, pm.leaderboard_page, period="month", limit=50)
    rows, cursor = page.rows, page.next_cursor
    assert len(rows) == 50 and cursor
    assert (
        sum(1 for r in rows if r.volume == 0) == 31
    )  # spec 3.4: split/redeem artefacts, filtered by the bot
    assert [r.rank for r in rows][4:11] == [5, 6, 6, 8, 8, 8, 11]


@respx.mock
def test_leaderboard_page_reports_rows_it_cannot_read_and_keeps_the_others(settings):
    """Raw fixture: dataapi_leaderboard_all_pnl_page2_by_cursor.json (ranks 51 to 100), served with
    five rows changed by hand: a volume that is not a number, a ``user_id`` that is not an address,
    no ``rank``, a row that is not an object and a null ``pnl``. Each is reported by its position
    and a reason, never with a value; the other rows keep their served ranks."""
    body = json.loads((PM / "dataapi_leaderboard_all_pnl_page2_by_cursor.json").read_text())
    data = body["data"]
    data[10]["volume"] = "abc"
    data[20]["user_id"] = "0x12"
    del data[30]["rank"]
    data[40] = "not a row"
    data[49]["pnl"] = None
    respx.get(DATA + "/leaderboard").mock(return_value=httpx.Response(200, text=json.dumps(body)))
    page = call(settings, pm.leaderboard_page, period="all", limit=50)
    assert [(u.position, u.reason) for u in page.unreadable] == [
        (10, "bad_numbers"), (20, "bad_address"), (30, "bad_rank"), (40, "not_an_object"), (49, "bad_numbers"),
    ]  # fmt: skip
    assert [r.rank for r in page.rows] == [51 + i for i in range(50) if i not in (10, 20, 30, 40, 49)]
    assert page.next_cursor == body["pagination"]["next_cursor"]
    assert [f.name for f in fields(pm.BoardUnreadable)] == ["position", "reason"]


@respx.mock
def test_leaderboard_walk_leaves_unreadable_rows_out(settings, caplog):
    """Raw fixtures: the first two pages of the all-time board, the first with its row 3 (rank 4)
    changed by hand to a null ``volume``: the walk goes on and the row is counted in the log."""
    first = json.loads((PM / "dataapi_leaderboard_all_pnl_top50.json").read_text())
    first["data"][3]["volume"] = None
    respx.get(DATA + "/leaderboard").mock(
        side_effect=[
            httpx.Response(200, text=json.dumps(first)),
            served(PM / "dataapi_leaderboard_all_pnl_page2_by_cursor.json"),
        ]
    )
    with caplog.at_level("WARNING", logger="insiderdesk.sources.polymarket"):
        rows = call(settings, pm.leaderboard, period="all", depth=60)
    assert [r.rank for r in rows] == [r for r in range(1, 62) if r != 4]
    assert "1 unreadable leaderboard row(s) left out" in caplog.text


@respx.mock
def test_leaderboard_empty_first_page_is_a_red_flag(settings):
    respx.get(DATA + "/leaderboard").mock(
        return_value=served(PM / "dataapi_leaderboard_unknown_category_empty.json")
    )
    with pytest.raises(pm.PolymarketError, match="empty first page"):
        call(settings, pm.leaderboard_page, period="all", limit=50)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"period": "year", "limit": 50},
        {"period": "all", "limit": 0},
        {"period": "all", "limit": 1001},
        {"period": "all", "limit": 50, "sort_by": "CASH"},
    ],
)
@respx.mock
def test_leaderboard_refuses_arguments_the_api_rejects(settings, kwargs):
    route = respx.get(DATA + "/leaderboard")
    with pytest.raises(ValueError):
        call(settings, pm.leaderboard_page, **kwargs)
    assert route.call_count == 0


# --- wallet fills: requests ---------------------------------------------------------------------------
@respx.mock
def test_wallet_fills_follows_the_cursor_and_resends_every_filter(settings):
    page1 = doc(PM / "dataapi_activity_trade_page1_limit5.json")
    page2 = doc(PM / "dataapi_activity_trade_page2_by_cursor.json")
    route = respx.get(DATA + "/activity").mock(
        side_effect=[
            served(PM / "dataapi_activity_trade_page1_limit5.json"),
            served(PM / "dataapi_activity_trade_page2_by_cursor.json"),
            last_page(),
        ]
    )
    result = call(settings, pm.wallet_fills, RANK4.upper().replace("0X", "0x"), start=1797136700, limit=5)
    filters = [
        ("user", RANK4),
        ("type", "TRADE"),
        ("sort_direction", "ASC"),
        ("start", "1797136700"),
        ("limit", "5"),
    ]
    assert route.call_count == 3
    assert sent(route, 0) == filters
    assert sent(route, 1) == [*filters, ("cursor", page1["pagination"]["next_cursor"])]
    assert sent(route, 2) == [*filters, ("cursor", page2["pagination"]["next_cursor"])]
    assert_identity(route, settings)
    assert (result.wallet, result.pages, result.rows, len(result.fills), result.unreadable) == (
        RANK4,
        3,
        10,
        10,
        (),
    )
    assert [f.timestamp for f in result.fills] == sorted(f.timestamp for f in result.fills)
    assert len({f.ext_id for f in result.fills}) == 10


@respx.mock
def test_wallet_fills_reads_a_busy_wallet(settings):
    respx.get(DATA + "/activity").mock(
        side_effect=[served(PM / "dataapi_activity_rank4_active_100.json"), last_page()]
    )
    result = call(settings, pm.wallet_fills, RANK4, start=1797136000)
    assert (result.rows, len(result.fills)) == (100, 97)
    assert [(u.reason, u.row_type) for u in result.unreadable] == [("not_a_trade", "REDEEM")] * 3
    assert all(u.key.startswith("unreadable:") and u.wallet == RANK4 for u in result.unreadable)
    rows = doc(PM / "dataapi_activity_rank4_active_100.json")["data"]
    by_tx = {f.tx_hash: f for f in result.fills}
    taker, maker = by_tx[rows[13]["transaction_hash"]], by_tx[rows[5]["transaction_hash"]]
    assert (taker.shares_text, taker.price_text) == ("606.836364", "0.5499999997")
    assert taker.usd == Decimal("606.836364") * Decimal("0.5499999997")
    assert taker.cash == Decimal("341.2696") and taker.cash > taker.usd  # taker BUY: fee added (spec 4.3)
    assert maker.usd == maker.cash == Decimal("1.111111")  # maker BUY: no fee
    assert rows[13]["condition_id"].startswith("0x01") and taker.system == "ctf"  # spec 13 case 29


@respx.mock
def test_wallet_fills_taker_sell_has_the_fee_taken_out(settings):
    row = doc(PM / "dataapi_activity_trade_side_sell.json")["data"][0]
    respx.get(DATA + "/activity").mock(
        side_effect=[served(PM / "dataapi_activity_trade_side_sell.json"), last_page()]
    )
    result = call(settings, pm.wallet_fills, row["proxy_wallet"], start=0)
    (sell,) = [f for f in result.fills if f.tx_hash == row["transaction_hash"]]
    assert sell.side == "SELL" and (sell.shares_text, sell.price_text) == ("27172.83", "0.47")
    assert sell.usd == Decimal("12771.2301") and sell.cash == Decimal(
        "12568.16755"
    )  # spec 4.3: fee taken out
    assert pm.cluster_key(sell) is None


@respx.mock
def test_wallet_fills_stops_on_a_cursor_that_repeats(settings):
    route = respx.get(DATA + "/activity").mock(
        return_value=served(PM / "dataapi_activity_trade_page1_limit5.json")
    )
    with pytest.raises(pm.PolymarketError, match="does not end"):
        call(settings, pm.wallet_fills, RANK4, start=0, limit=5)
    assert route.call_count == 2


@respx.mock
def test_wallet_fills_empty_page_is_reported_as_zero_rows(settings):
    respx.get(DATA + "/activity").mock(return_value=served(PM / "dataapi_trades_two_users_comma_empty.json"))
    result = call(settings, pm.wallet_fills, RANK4, start=1797136000)
    assert (result.rows, result.pages, result.fills, result.unreadable) == (0, 1, (), ())


@respx.mock
def test_wallet_fills_refuses_a_malformed_wallet_before_any_request(settings):
    route = respx.get(DATA + "/activity")
    for wallet in ("0x123", RANK4 + "0", "", RANK4[2:]):
        with pytest.raises(ValueError):
            call(settings, pm.wallet_fills, wallet, start=0)
    with pytest.raises(ValueError):
        call(settings, pm.wallet_fills, RANK4, start=0, limit=1001)
    assert route.call_count == 0


# --- wallet fills: rows the parser must survive ------------------------------------------------------
@respx.mock
def test_unreadable_rows_are_reported_and_counted_never_raised(settings):
    respx.get(DATA + "/activity").mock(return_value=served(SYN / "activity_unreadable_rows_synthetic.json"))
    result = call(settings, pm.wallet_fills, RANK4, start=0)
    assert result.rows == 13 and len(result.fills) == 1
    assert (
        result.fills[0].tx_hash
        == doc(PM / "dataapi_activity_rank4_active_100.json")["data"][0]["transaction_hash"]
    )
    assert sorted(u.reason for u in result.unreadable) == sorted(
        [
            "no_transaction_hash",
            "no_transaction_hash",
            "bad_side",
            "unknown_type",
            "unknown_field",
            "bad_size",
            "bad_price",
            "outcome_index_conflict",
            "combo_signs_disagree",
            "bad_timestamp",
            "not_an_object",
            "bad_usdc_size",
        ]
    )
    by_reason = {u.reason: u for u in result.unreadable}
    assert "settlement_id" in by_reason["unknown_field"].detail
    assert by_reason["unknown_type"].row_type == "SETTLEMENT"
    assert by_reason["no_transaction_hash"].tx_hash == "" and by_reason["no_transaction_hash"].wallet == RANK4
    assert by_reason["bad_timestamp"].timestamp is None
    # The same rows give the same keys in a later poll, and every key is distinct within one poll.
    _, again = pm.read_fills(doc(SYN / "activity_unreadable_rows_synthetic.json")["data"])
    assert sorted(u.key for u in again) == sorted(u.key for u in result.unreadable)
    assert len({u.key for u in result.unreadable}) == 12


def one_row_page(field: str, number: str) -> httpx.Response:
    """The first row of dataapi_activity_rank4_active_100.json, with ``field`` served as the bare JSON
    number ``number``, as the only row of a last page."""
    row = json.loads((PM / "dataapi_activity_rank4_active_100.json").read_text())["data"][0]
    row[field] = "NUMBER"
    page = json.dumps({"data": [row], "pagination": {"limit": 100, "has_more": False, "next_cursor": None}})
    return httpx.Response(200, text=page.replace('"NUMBER"', number))


@pytest.mark.parametrize(
    ("field", "number", "reason"),
    [
        ("size", "1E+999", "bad_size"),  # a finite Decimal, but inf as a float
        ("size", "1E-999", "bad_size"),  # above zero, but 0.0 as a float
        ("size", "1000000000000", "bad_size"),  # a trillion shares in one fill
        ("size", "0.0000001", "bad_size"),  # below one base unit (6 decimals)
        ("price", "1E-999", "bad_price"),
        ("price", "0.00000000001", "bad_price"),  # below the 10 decimals prices are rounded to
        ("usdc_size", "1E+999", "bad_usdc_size"),
        ("usdc_size", "1E-999", "bad_usdc_size"),
    ],
)
@respx.mock
def test_amounts_no_fill_can_have_make_the_row_unreadable(settings, field, number, reason):
    """SEC-4: a size or price that no fill can have never reaches the bot, where it would become
    inf or 0.0 as a float and reach scoring and the brief. The row is unreadable, with a reason
    and a detail that says why."""
    respx.get(DATA + "/activity").mock(return_value=one_row_page(field, number))
    result = call(settings, pm.wallet_fills, RANK4, start=0)
    assert result.fills == ()
    assert [u.reason for u in result.unreadable] == [reason]
    assert number in result.unreadable[0].detail and "not" in result.unreadable[0].detail


@respx.mock
def test_amounts_with_an_exponent_in_range_are_still_read(settings):
    respx.get(DATA + "/activity").mock(return_value=one_row_page("size", "7.8897E+2"))
    (fill,) = call(settings, pm.wallet_fills, RANK4, start=0).fills
    assert (fill.shares, fill.shares_text, fill.usd) == (Decimal("788.97"), "7.8897E+2", Decimal("149.9043"))


def test_board_and_market_numbers_that_are_not_finite_as_floats_are_not_read():
    """SEC-4: the same guard for every served amount: a leaderboard row with a profit of 1E+999 is
    unreadable (``bad_numbers``), and a Gamma volume of ``"1E+999"`` reads as unknown."""
    row = doc(PM / "dataapi_leaderboard_all_pnl_top50.json")["data"][0]
    assert isinstance(pm._board_row(dict(row, pnl=Decimal("1E+999")), 0), pm.BoardUnreadable)
    assert isinstance(pm._board_row(dict(row, volume=Decimal("1E+13")), 0), pm.BoardUnreadable)
    assert isinstance(pm._board_row(row, 0), pm.BoardRow)
    assert pm._decimal("1E+999") is None and pm._decimal("1E-999") is None
    assert pm._decimal("2E+2") == Decimal("200") and pm._decimal("0") == Decimal(0)


def test_a_board_volume_below_one_base_unit_is_not_read(settings):
    """R3W-07: a volume above 0 but below 0.000001, one base unit, is no trade's: profit over such a
    volume can be too large for a float (``1E-320`` gave a profit per share of ``inf``, stored in the
    signal and dumped as ``Infinity``). The row is unreadable (``bad_numbers``); a volume of exactly
    0 stays a zero-volume artefact, which the whale bot skips."""
    row = doc(PM / "dataapi_leaderboard_all_pnl_top50.json")["data"][0]
    for tiny in ("1E-320", "0.0000009"):
        unread = pm._board_row(dict(row, volume=Decimal(tiny)), 0)
        assert unread == pm.BoardUnreadable(0, "bad_numbers"), tiny
    for volume in ("0.000001", "0"):
        read = pm._board_row(dict(row, volume=Decimal(volume)), 0)
        assert isinstance(read, pm.BoardRow) and read.volume == Decimal(volume)
    user = row["user_id"]
    text = (
        f'{{"data": [{{"rank": 1, "user_id": "{user}", "pnl": 5000, "volume": 1e-320}}], '
        '"pagination": {"has_more": false}}'
    )
    with respx.mock() as mock:
        mock.get(DATA + "/leaderboard").mock(return_value=httpx.Response(200, text=text))
        got = call(settings, pm.leaderboard_page, period="all", limit=1)
    assert (got.rows, got.unreadable) == ((), (pm.BoardUnreadable(0, "bad_numbers"),))


@respx.mock
def test_wallet_fills_reads_rows_before_start_with_their_keys_and_counts_them(settings):
    """Raw fixture: dataapi_activity_trade_start_end_window.json, served for a start 10 s after its
    oldest row, as if the filter were not honoured. That row is read like the others, with the key
    it has when the filter is honoured (so a fill already stored is not counted twice, ACC-8), and
    counted in ``before_start``; it is never an unreadable row."""
    respx.get(DATA + "/activity").mock(
        return_value=served(PM / "dataapi_activity_trade_start_end_window.json")
    )
    result = call(settings, pm.wallet_fills, RANK4, start=1797136751)
    assert [f.timestamp for f in result.fills] == [1797136741, 1797136751, 1797136751]
    assert (result.unreadable, result.before_start) == ((), 1)
    honoured = call(settings, pm.wallet_fills, RANK4, start=1797136741)
    assert honoured.before_start == 0
    assert [f.ext_id for f in honoured.fills] == [f.ext_id for f in result.fills]


def test_served_time_is_the_date_header_less_the_age_of_a_cached_copy():
    """TIME-3: the Data API's clock. Header values in the format of exchanges.json (a cache hit
    carries the current time and the copy is ``age`` seconds older, MANIFEST.md): the clock is the
    ``Date``, the copy was made ``age`` seconds before it."""

    def answer(**headers: str) -> Response:
        return Response(200, DATA + "/activity", httpx.Headers(headers), b"{}")

    date = "Sun, 13 Dec 2026 04:58:01 GMT"
    assert pm.served_time(answer(date=date)) == calendar.timegm((2026, 12, 13, 4, 58, 1))
    assert pm.served_time(answer(date=date, age="8")) == calendar.timegm((2026, 12, 13, 4, 57, 53))
    assert pm.answer_time(answer(date=date, age="8")) == calendar.timegm((2026, 12, 13, 4, 58, 1))
    for blank in (answer(), answer(date="not a date"), answer(date="13 Dec 2026 04:58:01")):
        assert pm.served_time(blank) is None and pm.answer_time(blank) is None


def test_the_data_api_clock_is_read_only_from_well_formed_headers():
    """R3W-03, R3W-04: the clock headers move polls, so only well-formed values are read. A ``Date``
    in the IMF-fixdate form of HTTP, as all 319 answers of the recon log carried it; an ``Age`` of 1
    to 6 ASCII digits and at most an hour (the 11 cache hits of the recon log were 3 to 291 s old).
    Any other value is ignored, never converted: ``²`` and a 5,000-digit ``Age`` raised before (the
    whale run failed) and an ``Age`` of 10**10 sent the next polls back to 1970."""

    def answer(date: bytes = b"Sun, 13 Dec 2026 04:58:01 GMT", age: bytes | None = None) -> Response:
        raw = [(b"date", date)] + ([(b"age", age)] if age is not None else [])
        return Response(200, DATA + "/activity", httpx.Headers(raw), b"{}")

    clock = calendar.timegm((2026, 12, 13, 4, 58, 1))
    for age, seconds in ((b"0", 0), (b"291", 291), (b" 3600 ", 3600), (b"000012", 12)):
        assert pm.served_time(answer(age=age)) == clock - seconds, age
    ignored = (b"\xb2", b"9" * 5000, b"10000000000", b"3601", b"1234567", b"-5", b"+5", b"5.0", b"5 5", b"")
    for age in ignored:
        assert pm.served_time(answer(age=age)) == clock, age
    odd_dates = (
        b"Sun, 13 Dec 2026 04:58:01 +0000",
        b"Sunday, 13-Dec-26 04:58:01 GMT",
        b"Sun Dec 13 04:58:01 2026",
        b"Sun, 3 Dec 2026 04:58:01 GMT",
        b"Sun, 13 Dec 22026 04:58:01 GMT",
        b"Sun, 13 Dec 2026 25:61:61 GMT",
        b"Sun, 31 Feb 2026 04:58:01 GMT",
        b"Sun, 13 Dec 2026 04:58:01 GMT\xb2",
    )
    for date in odd_dates:
        assert pm.answer_time(answer(date)) is None and pm.served_time(answer(date, b"8")) is None, date


@respx.mock
def test_wallet_fills_says_when_the_data_api_made_its_oldest_page(settings):
    first = served(PM / "dataapi_activity_trade_page1_limit5.json")
    first.headers["date"], first.headers["age"] = "Sun, 13 Dec 2026 04:40:38 GMT", "6"
    second = served(PM / "dataapi_activity_trade_page2_by_cursor.json")
    second.headers["date"] = "Sun, 13 Dec 2026 04:40:39 GMT"
    respx.get(DATA + "/activity").mock(side_effect=[first, second, last_page()])
    result = call(settings, pm.wallet_fills, RANK4, start=1797136700, limit=5)
    assert result.served_at == calendar.timegm((2026, 12, 13, 4, 40, 32))  # the cached first page
    assert result.answered_at == calendar.timegm((2026, 12, 13, 4, 40, 39))  # the clock, last page


@respx.mock
def test_wallet_fills_does_not_read_a_block_time_after_the_data_api_clock(settings):
    """S13: a row dated after the Data API's own clock was read like any other, up to year 9999 (the
    whale bot then raised at every run). Captured page 1 with three rows moved: one to the bound,
    FUTURE_SLACK_SECONDS after the Date of the answer (read), one a week after it and one to year
    9999 (unreadable). Without a Date header nothing is bounded."""
    clock = calendar.timegm((2026, 12, 13, 4, 40, 38))
    week, year_9999 = clock + 7 * 86400, 253402300000
    text = (PM / "dataapi_activity_trade_page1_limit5.json").read_text()
    for old, new in ((1797136802, year_9999), (1797136801, week), (1797136783, clock + 300)):
        text = text.replace(f'"timestamp":{old},', f'"timestamp":{new},', 1)
    dated = httpx.Response(200, text=text, headers={"date": "Sun, 13 Dec 2026 04:40:38 GMT"})
    undated = httpx.Response(200, text=text)
    respx.get(DATA + "/activity").mock(side_effect=[dated, last_page(), undated, last_page()])
    result = call(settings, pm.wallet_fills, RANK4, start=1797136700, limit=5)
    assert [(row.reason, row.timestamp, row.detail) for row in result.unreadable] == [
        ("bad_timestamp", week, f"timestamp {week} is 604800 s after the Data API's clock"),
        (
            "bad_timestamp",
            year_9999,
            f"timestamp {year_9999} is {year_9999 - clock} s after the Data API's clock",
        ),
    ]
    assert [fill.timestamp for fill in result.fills] == [1797136787, 1797136787, clock + 300]
    assert len(call(settings, pm.wallet_fills, RANK4, start=1797136700, limit=5).fills) == 5
    assert pm.FUTURE_SLACK_SECONDS == 300


def test_an_unreadable_row_carries_a_block_time_only_when_it_is_one():
    """R3W-05: an unreadable row keeps its served ``timestamp`` only when that is a block time, an
    integer above 0 that is a date, as a fill's must be. A served 0 or -5 was kept as such, and the
    whale bot left the row out as older than the requested start: it disappeared without a trace."""
    row = doc(PM / "dataapi_activity_trade_page1_limit5.json")["data"][0]
    rows = [dict(row, timestamp=stamp) for stamp in (0, -5, 10**13, "1797136787")]
    rows.append(dict(row, price=Decimal("1.7")))  # unreadable for its price, dated
    fills, unreadable = pm.read_fills(rows)
    assert fills == []
    assert [(item.reason, item.timestamp) for item in unreadable] == [
        ("bad_timestamp", None),
        ("bad_timestamp", None),
        ("bad_timestamp", None),
        ("bad_timestamp", None),
        ("bad_price", row["timestamp"]),
    ]


def test_newest_trade_does_not_take_a_block_time_after_the_data_api_clock(settings):
    """S13: a newest row in year 9999 made the wallet look active until then."""
    rows = json.loads((PM / "dataapi_activity_rank1_dormant_50.json").read_text())["data"]
    trade = dict(next(row for row in rows if row.get("type") == "TRADE"), timestamp=253402300000)
    answer = httpx.Response(
        200,
        json={"data": [trade], "pagination": {"has_more": True, "next_cursor": "x"}},
        headers={"date": "Sun, 13 Dec 2026 04:40:38 GMT"},
    )
    with respx.mock() as mock:
        mock.get(DATA + "/activity").mock(return_value=answer)
        got = call(settings, pm.newest_trade, trade["proxy_wallet"])
    assert got.traded_at is None
    assert got.failed == "the newest row could not be read (bad_timestamp)"
    # The row is handed on as unreadable (OPS-5), so it is recorded once instead of disappearing.
    assert got.unreadable is not None and got.unreadable.reason == "bad_timestamp"


@pytest.mark.parametrize("date", [None, "Sunday, 13-Dec-26 04:40:38 GMT", "Sun Dec 13 04:40:38 2026"])
def test_without_a_readable_date_newest_trade_bounds_the_row_by_the_clock_it_is_given(settings, date):
    """R4W-05: an answer without a ``Date``, or with one in an obsolete form (RFC 850, asctime) that
    ``answer_time`` does not read, bounded no block time, so a newest row in year 9999 made a dormant
    wallet look active until then. The caller's clock bounds it instead, as in a poll: that row is
    unreadable, and one up to ``FUTURE_SLACK_SECONDS`` after the clock is read."""
    rows = json.loads((PM / "dataapi_activity_rank1_dormant_50.json").read_text())["data"]
    trade = next(row for row in rows if row.get("type") == "TRADE")
    clock = trade["timestamp"] + 3600

    def answer(timestamp: int) -> httpx.Response:
        body = {"data": [dict(trade, timestamp=timestamp)], "pagination": {"has_more": False}}
        return httpx.Response(200, json=body, headers={"date": date} if date else {})

    with respx.mock() as mock:
        mock.get(DATA + "/activity").mock(
            side_effect=[answer(253402300000), answer(clock + pm.FUTURE_SLACK_SECONDS)]
        )
        far = call(settings, pm.newest_trade, trade["proxy_wallet"], clock=clock)
        near = call(settings, pm.newest_trade, trade["proxy_wallet"], clock=clock)
    assert (far.traded_at, far.failed) == (None, "the newest row could not be read (bad_timestamp)")
    assert far.unreadable is not None and far.unreadable.reason == "bad_timestamp"
    assert near.failed is None and near.traded_at is not None


# --- wallet fills: the key ---------------------------------------------------------------------------
@respx.mock
def test_ext_id_is_the_same_across_a_page_boundary_and_identical_rows_get_ordinals(settings):
    route = respx.get(DATA + "/activity").mock(
        side_effect=[
            served(SYN / "activity_identical_rows_page1_synthetic.json"),
            served(SYN / "activity_identical_rows_page2_synthetic.json"),
            served(SYN / "activity_identical_rows_single_page_synthetic.json"),
        ]
    )
    split = call(settings, pm.wallet_fills, MAKER, start=1797137800, limit=1)
    whole = call(settings, pm.wallet_fills, MAKER, start=1797137800, limit=1)
    assert sent(route, 1)[-1] == ("cursor", "synthetic-cursor-1")
    assert split.pages == 2 and whole.pages == 1
    assert [f.ext_id for f in split.fills] == [f.ext_id for f in whole.fills]
    tx = "0xe6f6232b3d06a357d422833b0068324f30b9804f205fbfbfe4b15b792a6cb264"
    token = "540381332790947062071524497426751747626366973545023213516985963944215576576"
    assert [f.ext_id for f in whole.fills][:2] == [
        f"{tx}:{MAKER}:{token}:BUY:34.88:0.43:0",
        f"{tx}:{MAKER}:{token}:BUY:34.88:0.43:1",
    ]


def test_identical_rows_of_the_raw_feed_get_ordinals_zero_and_one():
    rows = doc(PM / "dataapi_trades_global_taker_only_false_100.json")["data"]
    assert {k: v for k, v in rows[97].items()} == {k: v for k, v in rows[98].items()}
    fills, _ = pm.read_fills(rows, typed=False)
    assert fills[97].ext_id.rsplit(":", 1) == [fills[98].ext_id.rsplit(":", 1)[0], "0"]
    assert fills[98].ext_id.endswith(":1")


def test_maker_and_taker_rows_of_one_transaction_have_distinct_keys():
    rows = doc(PM / "dataapi_trades_global_taker_only_false_100.json")["data"]
    fills, _ = pm.read_fills(rows, typed=False)
    one_tx = fills[88:100]
    assert len({f.tx_hash for f in one_tx}) == 1
    assert len({f.ext_id for f in one_tx}) == 12
    assert one_tx[0].outcome_index != one_tx[1].outcome_index  # the taker bought the other outcome
    assert len({f.ext_id for f in fills}) == len(fills)


def test_ext_id_uses_canonical_numbers_and_keeps_the_served_text():
    rows = doc(PM / "dataapi_trades_condition_negrisk_10.json")["data"]
    fills, _ = pm.read_fills(rows, typed=False)
    assert rows[0]["size"] == Decimal("5.0") and fills[0].shares_text == "5.0"
    assert fills[0].ext_id.split(":")[4:6] == ["5", "0.24"]


def test_placeholder_rows_keep_their_key_when_they_heal():
    ctf_row = doc(PM / "dataapi_trades_global_13_with_ctf_rows_index_999.json")["data"][2]
    v2_row = doc(PM / "dataapi_trades_global_taker_only_false_100.json")["data"][0]
    assert ctf_row["outcome_index"] == v2_row["outcome_index"] == 999
    fresh, _ = pm.read_fills([ctf_row, v2_row], typed=False)
    healed, _ = pm.read_fills(doc(SYN / "trades_healed_rows_synthetic.json")["data"], typed=False)
    assert [f.ext_id for f in fresh] == [f.ext_id for f in healed]
    assert [(f.outcome_index, f.outcome_source, f.event_slug) for f in fresh] == [
        (None, None, ""),
        (1, "token_low_byte", ""),
    ]
    assert [(f.outcome_index, f.outcome_source) for f in healed] == [(1, "row"), (1, "row")]
    assert all(999 not in (f.outcome_index,) for f in fresh + healed)
    assert pm.cluster_key(fresh[0]) is None and pm.cluster_key(fresh[1]) == pm.cluster_key(healed[1])


def test_every_placeholder_row_of_the_captures_is_read_without_999():
    for name in (
        "dataapi_trades_global_taker_only_false_100.json",
        "dataapi_trades_global_13_with_ctf_rows_index_999.json",
        "dataapi_trades_global_default_3.json",
    ):
        rows = doc(PM / name)["data"]
        fills, unreadable = pm.read_fills(rows, typed=False)
        assert unreadable == [] and len(fills) == len(rows)
        for row, fill in zip(rows, fills, strict=True):
            assert fill.outcome_index != 999
            if row["outcome_index"] == 999:
                expected = (
                    (int(row["token_id"]) & 0xFF, "token_low_byte") if fill.system != "ctf" else (None, None)
                )
                assert (fill.outcome_index, fill.outcome_source) == expected
                assert row["event_slug"] == "" and row["slug"]


# --- position systems and combos ---------------------------------------------------------------------
def test_ctf_v2_binary_v2_negrisk_and_combo_rows():
    ctf, _ = pm.read_fills(doc(PM / "dataapi_trades_condition_negrisk_10.json")["data"], typed=False)
    v2, _ = pm.read_fills(doc(PM / "dataapi_activity_rank4_active_100.json")["data"])
    negrisk, _ = pm.read_fills(doc(PM / "dataapi_trades_condition_v2_negrisk_6.json")["data"], typed=False)
    combos, unreadable = pm.read_fills(doc(PM / "dataapi_trades_condition_combo_5.json")["data"], typed=False)
    assert {f.system for f in ctf} == {"ctf"} and not any(f.combo for f in ctf)
    assert {f.system for f in v2} == {"ctf", "v2_binary"}
    for fill in (f for f in v2 + negrisk if f.system != "ctf"):
        assert fill.outcome_index == int(fill.token_id) & 0xFF
        assert fill.condition_id == f"0x{int(fill.token_id) & ~0xFF:064x}"
    assert {f.system for f in negrisk} == {"v2_neg_risk"}
    assert unreadable == [] and len(combos) == 5
    for fill in combos:
        assert (fill.combo, fill.system, fill.outcome_index, fill.outcome_source) == (
            True,
            "combo",
            None,
            "not_applicable",
        )
        assert len(fill.condition_id) == 64 and fill.market_slug == "" and pm.cluster_key(fill) is None


def test_position_system_and_outcome_index_of():
    assert (
        pm.position_system("") is None
        and pm.position_system("0123") is None
        and pm.position_system("x") is None
    )
    assert pm.position_system(str(1 << 256)) is None
    v2 = str((1 << 248) | (0xABC << 120) | 1)
    assert pm.position_system(v2) == "v2_binary"
    assert pm.position_system(str((1 << 248) | (1 << 60) | 1)) == "ctf"  # reserved bits set: a CTF hash
    assert pm.outcome_index_of(v2, 999) == (1, "token_low_byte")
    assert pm.outcome_index_of(v2, 1) == (1, "row")
    assert pm.outcome_index_of(v2, 0) == (None, "conflict")
    assert pm.outcome_index_of(v2, "1") == (None, "unreadable")
    assert pm.outcome_index_of(v2, True) == (None, "unreadable")
    assert pm.outcome_index_of("123", 999) == (None, None)
    assert pm.outcome_index_of("123", 1000) == (None, "unreadable")
    assert pm.outcome_index_of(str((3 << 248) | 1), 999) == (None, "not_applicable")


def test_with_outcomes_never_picks_between_disagreeing_sources():
    row = doc(PM / "dataapi_trades_global_13_with_ctf_rows_index_999.json")["data"][2]
    (fill,) = pm.read_fills([row], typed=False)[0]
    agreeing = pm.TokenInfo(
        token_id=fill.token_id, condition_id=fill.condition_id, outcome_index=1, module="v1_ctf",
        market_slug=fill.market_slug, event_slug="nba-den-uta-2026-12-12", neg_risk=False, opposite_token_id=None,
        structural_condition_id=None, event_id=None, question_index=None, outcome="Jazz", title=None, closed=None,
        resolved=None, final_price=None,
    )  # fmt: skip
    (looked_up,) = pm.with_outcomes([fill], {fill.token_id: agreeing})
    assert (looked_up.outcome_index, looked_up.outcome_source) == (1, "token_lookup")
    assert looked_up.event_slug == "nba-den-uta-2026-12-12" and looked_up.ext_id == fill.ext_id
    other_market = pm.with_outcomes(
        [fill], {fill.token_id: replace_info(agreeing, condition_id="0x" + "ab" * 32)}
    )
    other_index = pm.with_outcomes([looked_up], {fill.token_id: replace_info(agreeing, outcome_index=0)})
    for (result,) in (other_market, other_index):
        assert (result.outcome_index, result.outcome_source) == (None, "conflict")
    assert pm.with_outcomes([fill], {}) == [fill]


def replace_info(info: pm.TokenInfo, **changes: Any) -> pm.TokenInfo:
    from dataclasses import replace

    return replace(info, **changes)


# --- privacy -----------------------------------------------------------------------------------------
def test_no_dataclass_has_a_profile_field():
    classes = (pm.BoardRow, pm.BoardUnreadable, pm.BoardPage, pm.Fill, pm.Unreadable, pm.WalletFills)
    for cls in (*classes, pm.TokenInfo, pm.Market, pm.Resolution):
        assert is_dataclass(cls)
        assert not PROFILE_KEYS & {f.name for f in fields(cls)}, cls.__name__


def test_profile_values_never_reach_a_record():
    sentinel = "PROFILE-SENTINEL"
    row = dict(doc(PM / "dataapi_activity_rank4_active_100.json")["data"][0])
    board_row = dict(doc(PM / "dataapi_leaderboard_all_pnl_top50.json")["data"][0])
    for record in (row, board_row):
        for key in PROFILE_KEYS & set(record):
            record[key] = sentinel if key != "verified" else True
    fills, _ = pm.read_fills([row])
    broken = dict(row, side="HOLD")
    _, unreadable = pm.read_fills([broken])
    board = pm._board_row(board_row, 0)
    assert isinstance(board, pm.BoardRow)
    for record in (fills[0], unreadable[0], board):
        assert sentinel not in repr(record)


# --- token lookup ------------------------------------------------------------------------------------
def test_tokens_asks_in_batches_of_50_and_leaves_out_rows_not_asked_for(settings):
    fifty = [row["token_id"] for row in doc(PM / "dataapi_tokens_by_token_id_50.json")["data"]]
    ctf_rows = doc(PM / "dataapi_tokens_for_ctf_rows_with_outcome_index_999.json")["data"]
    extra = ctf_rows[0]["token_id"]
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(DATA + "/tokens").mock(
            side_effect=[
                served(PM / "dataapi_tokens_by_token_id_50.json"),
                served(PM / "dataapi_tokens_for_ctf_rows_with_outcome_index_999.json"),
            ]
        )
        infos = call(settings, pm.tokens, [*fifty, extra, fifty[0]])
    assert sent(route, 0) == [("token_id", ",".join(fifty))]
    assert sent(route, 1) == [("token_id", extra)]
    assert_identity(route, settings)
    assert set(infos) == {*fifty, extra}  # the two rows of the second answer nobody asked for are left out
    first = infos[fifty[0]]
    assert (first.condition_id, first.outcome_index, first.module) == (CTF_RESOLVED, 0, "v1_ctf")
    assert (first.closed, first.resolved, first.final_price, first.cached) == (
        True,
        True,
        Decimal("1.0"),
        False,
    )
    for info in infos.values():
        if info.module != "v1_ctf":
            assert info.outcome_index == int(info.token_id) & 0xFF
    assert (infos[extra].condition_id, infos[extra].outcome_index) == (ctf_rows[0]["condition_id"], 1)


def test_tokens_unknown_id_is_absent_and_malformed_ids_are_refused(settings):
    rows = doc(PM / "dataapi_tokens_for_ctf_rows_with_outcome_index_999.json")["data"]
    asked = [row["token_id"] for row in rows] + ["12345"]
    with respx.mock(assert_all_called=True) as mock:
        mock.get(DATA + "/tokens").mock(
            return_value=served(PM / "dataapi_tokens_for_ctf_rows_with_outcome_index_999.json")
        )
        infos = call(settings, pm.tokens, asked)
    assert set(infos) == set(asked[:3])
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(DATA + "/tokens")
        for bad in ("0123", "-1", "1e5", "", str(1 << 256)):
            with pytest.raises(ValueError):
                call(settings, pm.tokens, [bad])
        assert route.call_count == 0


def test_tokens_cache_keeps_reference_fields_only(settings, store):
    rows = doc(PM / "dataapi_tokens_for_ctf_rows_with_outcome_index_999.json")["data"]
    asked = [row["token_id"] for row in rows]
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(DATA + "/tokens").mock(
            return_value=served(PM / "dataapi_tokens_for_ctf_rows_with_outcome_index_999.json")
        )
        fresh = call(settings, pm.tokens, asked, store=store)
        cached = call(settings, pm.tokens, asked, store=store)
    assert route.call_count == 1
    for token in asked:
        kept = store.kv_get(f"pm:token:{token}")
        assert set(kept) == {
            "condition_id", "outcome_index", "module", "market_slug", "event_slug", "neg_risk", "opposite_token_id",
            "structural_condition_id", "event_id", "question_index",
        }  # fmt: skip
        assert cached[token].cached and not fresh[token].cached
        assert (cached[token].closed, cached[token].resolved, cached[token].outcome, cached[token].title) == (
            None, None, None, None,
        )  # fmt: skip
        for name in (
            "condition_id",
            "outcome_index",
            "module",
            "market_slug",
            "event_slug",
            "opposite_token_id",
        ):
            assert getattr(cached[token], name) == getattr(fresh[token], name)


def test_tokens_rejects_a_v2_row_whose_low_byte_disagrees(settings):
    body = json.loads((PM / "dataapi_tokens_for_rows_with_outcome_index_999.json").read_text())
    row = next(r for r in body["data"] if r["module"] == "binary")
    assert pm._token_info(row) is not None
    assert pm._token_info(dict(row, outcome_index=1 - row["outcome_index"])) is None
    assert pm._token_info(dict(row, condition_id="0x12")) is None
    assert pm._token_info(dict(row, module="")) is None


# --- Gamma market metadata ---------------------------------------------------------------------------
def test_market_closed_v1_from_keyset(settings):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(GAMMA + "/markets/keyset").mock(
            return_value=served(PM / "gamma_markets_keyset_closed_any.json")
        )
        found = call(settings, pm.market, CTF_RESOLVED.upper().replace("0X", "0x"))
    assert sent(route) == [("condition_ids", CTF_RESOLVED), ("closed", "any")]
    assert_identity(route, settings)
    assert found == pm.Market(
        condition_id=CTF_RESOLVED, question="Will FC Barcelona win on 2026-12-05?",
        market_slug="lal-bar-cel-2026-12-05-bar", event_slug="lal-bar-cel-2026-12-05", end_date="2026-12-05T20:00:00Z",
        closed=True, accepting_orders=False, liquidity=None, volume=Decimal("1087776.0416859998"), neg_risk=True,
        version="v1", start_date="2026-11-27T20:06:35Z", created_at="2026-11-27T20:06:22Z",
        event_start="2026-12-05T20:00:00Z", closed_time="2026-12-05T22:19:46Z", resolution_status="resolved",
        series_slug="la-liga-2025", recurrence="daily", recurring_seconds=None, gamma_id="7401045",
    )  # fmt: skip
    # A match of a "daily" league series: its own window (endDate - gameStartTime) is 0 s: no recurrence.


def test_market_open_v1_picked_among_several_and_unknown_gives_none(settings):
    fomc = "0xf6e7c89ec4b5d3c887ed9b70dfbcac9392e287367783ce475d32e8c16ed9f61c"
    with respx.mock(assert_all_called=True) as mock:
        mock.get(GAMMA + "/markets/keyset").mock(
            return_value=served(PM / "gamma_markets_keyset_two_condition_ids.json")
        )
        found = call(settings, pm.market, fomc)
        absent = call(settings, pm.market, "0x" + "ab" * 32)
    assert absent is None
    assert (found.condition_id, found.closed, found.accepting_orders) == (fomc, False, True)
    assert (found.liquidity, found.volume) == (Decimal("941400.1847"), Decimal("3058179.947138"))
    assert found.created_at == "2026-07-30T00:37:27Z"  # served with a 5-digit fraction (.93058Z)
    assert found.start_date == "2026-07-30T00:51:46Z"
    assert (found.series_slug, found.recurrence, found.recurring_seconds) == ("fomc", "monthly", None)
    assert (found.event_start, found.closed_time, found.resolution_status) == (None, None, None)


def test_market_v2_negrisk_resolved_and_market_without_events():
    resolved = pm.parse_market(doc(PM / "gamma_markets_keyset_v2_negrisk.json")["markets"][0])
    assert (resolved.version, resolved.neg_risk, resolved.closed, resolved.resolution_status) == (
        "v2",
        True,
        True,
        "resolved",
    )
    assert (resolved.closed_time, resolved.liquidity) == ("2026-12-13T04:20:33Z", None)
    by_id = pm.parse_market(doc(PM / "gamma_market_binary_v2_by_id.json"))  # /markets/<id>: no events
    assert (by_id.event_slug, by_id.series_slug, by_id.recurrence, by_id.recurring_seconds) == (
        "",
        None,
        None,
        None,
    )
    assert by_id.event_start == "2026-12-13T10:00:00Z" and by_id.volume == Decimal("607156.24055799998")
    assert (by_id.resolution_status, by_id.accepting_orders, by_id.gamma_id) == ("active", True, "7770281")


def test_market_bodies_not_as_described_raise(settings):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(GAMMA + "/markets/keyset").mock(
            return_value=served(PM / "gamma_markets_condition_ids_comma_empty.json")
        )
        with pytest.raises(pm.PolymarketError):
            call(settings, pm.market, CTF_RESOLVED)
    with pytest.raises(pm.PolymarketError):
        pm.parse_market({"conditionId": "0x12"})
    with pytest.raises(pm.PolymarketError):
        pm.parse_market([])


def test_recurring_updown_markets_and_their_windows():
    markets = {
        m.market_slug: m
        for m in map(pm.parse_market, doc(SYN / "gamma_markets_keyset_updown_synthetic.json")["markets"])
    }
    expected = {
        "btc-updown-5m-1797155100": ("5m", 300),
        "btc-updown-15m-1797155100": ("15m", 900),
        "btc-updown-1h-1797152400": ("hourly", 3600),
        "highest-temperature-in-munich-on-december-13-2026-7c": ("daily", None),  # window 46,800 s
        "will-anthropic-have-the-best-ai-model-at-the-end-of-december-2026": ("monthly", None),
    }
    assert {slug: (m.recurrence, m.recurring_seconds) for slug, m in markets.items()} == expected
    for slug in list(expected)[:3]:
        market = markets[slug]
        window = _epoch(market.end_date) - _epoch(market.event_start)
        assert window == market.recurring_seconds
    two = pm.parse_market(doc(SYN / "gamma_market_two_series_synthetic.json"))
    assert (two.series_slug, two.recurrence, two.recurring_seconds) == ("btc-up-or-down-5m", None, None)


def test_the_whole_live_keyset_answer_gives_the_same_recurrences():
    """The raw answer the synthetic up/down file was trimmed from, all seven markets as served."""
    markets = {
        m.market_slug: m
        for m in map(pm.parse_market, doc(PM / "gamma_markets_keyset_recurring_live.json")["markets"])
    }
    assert {slug: (m.recurrence, m.recurring_seconds) for slug, m in markets.items()} == {
        "btc-updown-5m-1797155100": ("5m", 300),
        "btc-updown-15m-1797155100": ("15m", 900),
        "btc-updown-1h-1797152400": ("hourly", 3600),
        "highest-temperature-in-munich-on-december-13-2026-7c": ("daily", None),  # window 46,800 s
        "will-anthropic-have-the-best-ai-model-at-the-end-of-december-2026": ("monthly", None),
        "bitcoin-above-46k-on-december-13-2026": ("weekly", None),  # no eventStartTime served
        "elon-musk-of-tweets-december-15-december-22-2026-180-199": ("weekly", None),
    }
    trimmed = {m["slug"] for m in doc(SYN / "gamma_markets_keyset_updown_synthetic.json")["markets"]}
    assert trimmed <= set(markets)


def test_a_daily_league_series_does_not_make_its_matches_recurring():
    """Raw fixtures: the open CS2 match (series ``counter-strike``), the closed La Liga match and the
    resolved Argentine exact-score market, all in series served with recurrence ``daily``. Their own
    windows (21,600 s, 0 s and 0 s) are not the series period, so none of them recurs; the series
    code is kept as served. Hand-built: the 15-minute up/down market with its end one second later."""
    cs2 = next(
        pm.parse_market(m)
        for m in doc(PM / "gamma_markets_by_two_condition_ids.json")
        if m["slug"] == "cs2-navi-furia-2026-12-13"
    )
    liga = pm.parse_market(doc(PM / "gamma_markets_keyset_closed_any.json")["markets"][0])
    argentina = pm.parse_market(doc(PM / "gamma_markets_keyset_v2_negrisk.json")["markets"][0])
    assert (cs2.closed, cs2.accepting_orders, cs2.series_slug) == (False, True, "counter-strike")
    windows = [_epoch(m.end_date) - _epoch(m.event_start) for m in (cs2, liga, argentina)]
    assert windows == [21_600, 0, 0]
    assert [(m.recurrence, m.recurring_seconds) for m in (cs2, liga, argentina)] == [("daily", None)] * 3
    quarter = next(
        m
        for m in doc(SYN / "gamma_markets_keyset_updown_synthetic.json")["markets"]
        if m["slug"] == "btc-updown-15m-1797155100"
    )
    assert pm.parse_market(quarter).recurring_seconds == 900
    later = pm.parse_market(dict(quarter, endDate="2026-12-13T10:00:01Z"))
    assert (later.recurrence, later.recurring_seconds) == ("15m", None)
    assert pm.parse_market(dict(quarter, eventStartTime=None)).recurring_seconds is None


def _epoch(text: str | None) -> int:
    assert text is not None
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


@pytest.mark.parametrize(
    ("code", "seconds"),
    [
        ("5m", 300), ("15m", 900), ("hourly", 3600), ("daily", 86_400), ("weekly", 604_800), ("4h", 14_400),
        ("30m", 1800), ("monthly", None), ("annual", None), ("", None), (None, None), ("0m", None),
        ("5x", None), ("5 m", None), (5, None),
    ],
)  # fmt: skip
def test_recurring_seconds_of(code, seconds):
    assert pm.recurring_seconds_of(code) == seconds


def test_the_spec_marks_the_series_recurrences_that_no_fixture_holds():
    """S27: polymarket.md listed "annual" and series without a recurrence among the values seen, with
    no record behind them: no fixture holds either (only a live answer that is not kept). The spec
    says so now; a fixture that holds one must come with a change of that line."""
    seen: set[Any] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for series in node.get("series") if isinstance(node.get("series"), list) else ():
                if isinstance(series, dict):
                    seen.add(series.get("recurrence"))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for path in PM.rglob("*.json"):
        walk(json.loads(path.read_text(encoding="utf-8")))
    assert {"5m", "15m", "hourly", "daily", "weekly", "monthly"} <= seen
    assert "annual" not in seen and None not in seen
    spec = (FIXTURES.parent.parent / "docs" / "sources" / "polymarket.md").read_text(encoding="utf-8")
    start = spec.index('- `"annual"`')
    claim = " ".join(spec[start : spec.index("\n\n", start)].split())
    assert "**Not recorded**" in claim and "no fixture holds either" in claim


# --- CLOB prices -------------------------------------------------------------------------------------
BOOK_TOKEN = "19830138103155427354579425893303398904208550475895360582465715721785944321950"


def test_top_of_book_takes_the_best_levels_not_the_first(settings):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(CLOB + "/book").mock(return_value=served(PM / "clob_book_binary_yes.json"))
        top = call(settings, pm.top_of_book, BOOK_TOKEN)
        floats = call(settings, pm.ledger_token_top, BOOK_TOKEN)
    assert top == (Decimal("0.096"), Decimal("0.097"))  # the last elements: bids ascend, asks descend
    assert floats == (0.096, 0.097) and all(type(x) is float for x in floats)
    assert sent(route) == [("token_id", BOOK_TOKEN)]
    assert_identity(route, settings)


def test_top_of_book_empty_side_and_no_orderbook(settings):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CLOB + "/book").mock(
            side_effect=[
                served(SYN / "clob_book_one_sided_synthetic.json"),
                served(PM / "clob_price_unknown_token_404.json", 404),
            ]
        )
        assert call(settings, pm.top_of_book, BOOK_TOKEN) == (Decimal("0.096"), None)
        assert call(settings, pm.ledger_token_top, "1") == (None, None)


def test_the_closed_market_book_404_the_spec_cites_is_on_record_and_reads_as_no_price(settings):
    """S26: polymarket.md said a /book 404 for a closed V2 market was observed live, but neither a
    fixture nor exchanges.json held that answer (its six 404s are other routes). The body is kept
    now, its request in the MANIFEST and the market in the two other live captures of that run."""
    record = PM / "clob_book_closed_v2_404_live.json"
    token = "481298427127375820714202089132872703526274341512967494430262727078691471360"
    manifest = (PM / "MANIFEST.md").read_text(encoding="utf-8")
    row = next(line for line in manifest.splitlines() if line.startswith(f"| `{record.name}` |"))
    assert hashlib.sha256(record.read_bytes()).hexdigest() in row and f"/book?token_id={token}` -> 404" in row
    assert token in (PM / "gamma_markets_keyset_recurring_live.json").read_text(encoding="utf-8")
    spec = (FIXTURES.parent.parent / "docs" / "sources" / "polymarket.md").read_text(encoding="utf-8")
    for claim in ("A closed market's token gives the", "| 19 | CLOB answer for the token of a closed market"):
        assert record.name in spec[spec.index(claim) : spec.index(claim) + 400]
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CLOB + "/book").mock(return_value=served(record, 404))
        assert call(settings, pm.top_of_book, token) == (None, None)


def test_top_of_book_refuses_what_it_cannot_read(settings):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(CLOB + "/book").mock(
            side_effect=[
                served(PM / "clob_book_binary_yes.json"),  # a book for another token
                served(PM / "dataapi_v2_root_404.json", 404),  # a 404 without the documented body
                served(PM / "clob_midpoints_get_400.json", 400),
            ]
        )
        with pytest.raises(pm.PolymarketError):
            call(
                settings,
                pm.top_of_book,
                "106725919441008051918080506395399719013818419425017982342714970506626839446049",
            )
        with pytest.raises(pm.PolymarketError):
            call(settings, pm.top_of_book, BOOK_TOKEN)
        with pytest.raises(HTTPError) as failed:
            call(settings, pm.top_of_book, BOOK_TOKEN)
    assert pm.describe_error(failed.value) == "HTTP 400: Invalid payload"
    bad_level = doc(PM / "clob_book_binary_yes.json")
    bad_level["bids"][-1] = {"price": "1.5", "size": "1"}
    with pytest.raises(pm.PolymarketError):
        pm._book_top(bad_level, BOOK_TOKEN)


# --- resolutions and settlement ----------------------------------------------------------------------
def test_resolutions_read_both_timestamp_shapes(settings):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(DATA + "/resolutions").mock(
            return_value=served(PM / "dataapi_resolutions_by_condition.json")
        )
        rows = doc(PM / "dataapi_resolutions_by_condition.json")["data"]
        asked = [row["condition_id"] for row in rows]
        found = call(settings, pm.resolutions, asked)
    assert sent(route) == [("condition", ",".join(asked))]
    assert_identity(route, settings)
    active, posed, resolved, _ = (found[cid] for cid in asked)
    assert (active.status, active.updated_at, active.payouts) == ("active", "2026-12-12T14:18:34Z", None)
    assert (posed.status, posed.updated_at) == ("posed", "2025-11-24T19:06:33Z")  # served as "1764011193"
    assert resolved == pm.Resolution(
        condition_id=CTF_RESOLVED, status="resolved", payouts=(1_000_000, 0), resolved_at="2026-12-05T22:20:12Z",
        resolved_block=98_535_812, updated_at="2026-12-05T22:20:12Z",
    )  # fmt: skip


def test_resolutions_batches_of_20_and_two_rows_for_one_condition(settings):
    asked = [f"0x{i:064x}" for i in range(1, 22)]
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(DATA + "/resolutions").mock(
            return_value=served(PM / "dataapi_resolutions_by_condition.json")
        )
        assert call(settings, pm.resolutions, asked) == {}  # rows nobody asked for are left out
    assert [len(dict(sent(route, i))["condition"].split(",")) for i in range(2)] == [20, 1]
    with respx.mock(assert_all_called=True) as mock:
        mock.get(DATA + "/resolutions").mock(
            return_value=served(SYN / "resolutions_two_rows_one_condition_synthetic.json")
        )
        with pytest.raises(pm.PolymarketError):
            call(settings, pm.resolutions, [CTF_RESOLVED])


def test_payout_rules():
    resolved = pm.Resolution(CTF_RESOLVED, "resolved", (1_000_000, 0), None, None, None)
    assert (resolved.payout(0), resolved.payout(1), resolved.payout(2)) == (Decimal(1), Decimal(0), None)
    assert pm.Resolution(CTF_RESOLVED, "resolved", (500_000, 500_000), None, None, None).payout(1) == Decimal(
        "0.5"
    )
    assert pm.Resolution(CTF_RESOLVED, "resolved", (1_000_000, 1), None, None, None).payout(0) is None
    assert pm.Resolution(CTF_RESOLVED, "posed", (1_000_000, 0), None, None, None).payout(0) is None
    assert pm.Resolution(CTF_RESOLVED, "resolved", None, None, None, None).payout(0) is None


def _tokens_of(condition: str, module: str) -> list[str]:
    rows = doc(PM / "dataapi_tokens_by_condition.json")["data"]
    picked = [r for r in rows if r["condition_id"] == condition and r["module"] == module]
    return [r["token_id"] for r in sorted(picked, key=lambda r: r["outcome_index"])]


@pytest.mark.parametrize("module", ["v1_ctf", "neg_risk"])
def test_ledger_settlement_of_a_resolved_condition_through_the_token_lookup(settings, module):
    # The neg_risk pair is a V2 position whose structural condition is not CTF_RESOLVED: the low
    # byte alone must not be trusted, the lookup decides.
    winner, loser = _tokens_of(CTF_RESOLVED, module)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(DATA + "/resolutions").mock(
            return_value=served(PM / "dataapi_resolutions_by_condition.json")
        )
        lookup = mock.get(DATA + "/tokens").mock(return_value=served(PM / "dataapi_tokens_by_condition.json"))
        paid = [call(settings, pm.ledger_settlement, CTF_RESOLVED, token) for token in (winner, loser)]
    assert paid == [1.0, 0.0] and all(type(x) is float for x in paid)
    assert [dict(sent(lookup, i))["token_id"] for i in range(2)] == [winner, loser]


def test_ledger_settlement_native_v2_needs_no_lookup_and_open_conditions_give_none(settings):
    rows = doc(PM / "dataapi_resolutions_v2_resolved_live.json")["data"]
    resolved_v2, active_v2 = rows[0]["condition_id"], rows[1]["condition_id"]
    up, down = (str(int(resolved_v2, 16) | index) for index in (0, 1))
    with respx.mock(assert_all_called=False) as mock:
        mock.get(DATA + "/resolutions").mock(
            return_value=served(PM / "dataapi_resolutions_v2_resolved_live.json")
        )
        lookup = mock.get(DATA + "/tokens")
        assert call(settings, pm.ledger_settlement, resolved_v2, up) == 1.0
        assert call(settings, pm.ledger_settlement, resolved_v2, down) == 0.0
        assert call(settings, pm.ledger_settlement, active_v2, str(int(active_v2, 16))) is None
        assert call(settings, pm.ledger_settlement, "0x" + "ab" * 32, "1") is None  # unknown condition
        # The same answer with the moment of resolution, for the ledger's exit stamp.
        assert call(settings, pm.ledger_resolution, resolved_v2, up) == (1.0, "2026-12-13T09:50:23Z")
        assert call(settings, pm.ledger_resolution, active_v2, str(int(active_v2, 16))) is None
        assert lookup.call_count == 0


def test_ledger_settlement_refuses_a_token_of_another_market(settings):
    stranger = _tokens_of("0x2745c38ff0617cb345c1d2df19b4f74ea777508e07411e88eeb6ab3affcda2a2", "v1_ctf")[0]
    with respx.mock(assert_all_called=True) as mock:
        mock.get(DATA + "/resolutions").mock(
            return_value=served(PM / "dataapi_resolutions_by_condition.json")
        )
        mock.get(DATA + "/tokens").mock(return_value=served(PM / "dataapi_tokens_by_condition.json"))
        with pytest.raises(pm.PolymarketError):
            call(settings, pm.ledger_settlement, CTF_RESOLVED, stranger)


# --- status, errors, links, identity -----------------------------------------------------------------
def test_status_reads_the_serving_lag(settings):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(DATA + "/status").mock(
            side_effect=[served(PM / "dataapi_status.json"), served(PM / "dataapi_user_stats_null.json")]
        )
        health = call(settings, pm.status)
        with pytest.raises(pm.PolymarketError):
            call(settings, pm.status)  # {"data": null}: no lag, which is not "no lag"
    assert sent(route) == []
    assert_identity(route, settings)
    assert health == {
        "lag_seconds": 3, "worst": "custody_balances", "computed_at": "2026-12-13T04:57:53Z", "age_seconds": 8,
        "max_synced_block": 98_954_903, "min_synced_block": 98_954_902, "cursors": 211,
        "answered_at": calendar.timegm((2026, 12, 13, 4, 58, 1)),  # computed_at + age_seconds: no Date header
    }  # fmt: skip


@respx.mock
def test_status_reads_the_data_api_clock_from_its_date_header(settings):
    answer = served(PM / "dataapi_status.json")
    answer.headers["date"], answer.headers["age"] = "Sun, 13 Dec 2026 04:58:02 GMT", "5"
    respx.get(DATA + "/status").mock(return_value=answer)
    assert call(settings, pm.status)["answered_at"] == calendar.timegm((2026, 12, 13, 4, 58, 2))


ERRORS = [
    (
        "dataapi_leaderboard_err_400_time_period.json", 400, DATA + "/leaderboard", pm.leaderboard_page,
        {"period": "all", "limit": 50},
        "HTTP 400 invalid_request: time_period must be one of day, week, month, all "
        "(parameter time_period; retryable false; trace 360397289422415aabab54e808732154)",
    ),
    (
        "dataapi_activity_err_400_cursor_without_user.json", 400, DATA + "/activity", pm.wallet_fills,
        {"wallet": RANK4, "start": 1},
        "HTTP 400 invalid_request: required query param 'user' not provided "
        "(parameter user; retryable false; trace d30efd751ae64cc79c58a0767e35fe0c)",
    ),
    (
        "dataapi_activity_err_400_unknown_type.json", 400, DATA + "/activity", pm.wallet_fills,
        {"wallet": RANK4, "start": 1},
        "HTTP 400 invalid_request: unknown activity type: BOGUS "
        "(parameter type; retryable false; trace 652c49e4ba704b0ca6e9b67341cc8cab)",
    ),
    (
        "dataapi_trades_err_400_user_repeated.json", 400, DATA + "/activity", pm.wallet_fills,
        {"wallet": RANK4, "start": 1},
        "HTTP 400 invalid_request: Failed to deserialize query string: duplicate field `user` "
        "(retryable false; trace ef3f4a8477a24216893d557cec255984)",
    ),
    (
        "dataapi_v1_trades_410_retired.json", 410, DATA + "/status", pm.status, {},
        "HTTP 410: Data API v1 has been retired",
    ),
    (
        "lbapi_root_410_retired.json", 410, DATA + "/leaderboard", pm.leaderboard, {"period": "all", "depth": 5},
        "HTTP 410: lb-api.polymarket.com has been retired. Use https://data-api.polymarket.com/v2/leaderboard instead.",
    ),
    (
        "gamma_event_slug_404.json", 404, GAMMA + "/markets/keyset", pm.market, {"condition_id": CTF_RESOLVED},
        "HTTP 404: slug not found",
    ),
]  # fmt: skip


@pytest.mark.parametrize(("fixture", "status", "url", "func", "kwargs", "described"), ERRORS)
def test_error_bodies_propagate_and_are_described(settings, fixture, status, url, func, kwargs, described):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(url).mock(return_value=served(PM / fixture, status))
        with pytest.raises(HTTPError) as failed:
            call(settings, func, **kwargs)
    assert route.call_count == 1  # 4xx is not retried
    assert failed.value.status == status
    assert pm.describe_error(failed.value) == described


def test_bodies_that_are_not_json_or_not_pages():
    with pytest.raises(pm.PolymarketError):
        pm._decode(Response(200, DATA + "/status", httpx.Headers(), b"<html>busy</html>"), "test")
    assert (
        pm._decode(Response(200, CLOB + "/time", httpx.Headers(), (PM / "clob_time.txt").read_bytes()), "t")
        == 1797137067
    )
    assert pm.describe_error(HTTPError(502, CLOB + "/book", "<html>bad gateway</html>")) == "HTTP 502"
    # R4W-04: JSON nested deeper than Python's parser follows raised RecursionError, which no caller
    # caught (a whole bot run failed). It is a body that is not JSON, and no error object.
    nested = "[" * 100_000 + "]" * 100_000
    with pytest.raises(pm.PolymarketError, match="the body is not JSON"):
        pm._decode(Response(200, DATA + "/activity", httpx.Headers(), nested.encode()), "test")
    assert pm.describe_error(HTTPError(500, DATA + "/activity", nested)) == "HTTP 500"
    for body in ({"data": []}, {"data": [], "pagination": {"has_more": True}}, {"data": None}, [], 7):
        with pytest.raises(pm.PolymarketError):
            pm._page(body, "test")
    assert pm._page({"data": [1], "pagination": {"has_more": False, "next_cursor": "x"}}, "t") == ([1], None)


@respx.mock
def test_a_request_without_an_answer_is_described_by_its_reason_not_as_http_0(settings):
    """DOC-7: a request that gets no HTTP answer has status 0; its description names the exception
    and its message (what the doctor and the run notes show), never a bare ``HTTP 0``."""
    respx.get(DATA + "/status").mock(side_effect=httpx.ConnectError("All connection attempts failed"))
    with pytest.raises(HTTPError) as failed:
        call(settings, pm.status)
    assert failed.value.status == 0
    assert pm.describe_error(failed.value) == "no answer: ConnectError: All connection attempts failed"
    assert pm.describe_error(HTTPError(0, DATA + "/status", "")) == "no answer"


def test_links():
    assert pm.market_url("lal-bar-cel-2026-12-05", "lal-bar-cel-2026-12-05-bar") == (
        "https://polymarket.com/event/lal-bar-cel-2026-12-05/lal-bar-cel-2026-12-05-bar"
    )
    assert (
        pm.market_url("", "cs2-navi-furia-2026-12-13")
        == "https://polymarket.com/market/cs2-navi-furia-2026-12-13"
    )
    assert pm.market_url("fomc", "") == "https://polymarket.com/event/fomc"
    assert pm.market_url("a b", "c/d?e") == "https://polymarket.com/event/a%20b/c%2Fd%3Fe"
    with pytest.raises(ValueError):
        pm.market_url("", "")
    assert pm.tx_url("0x" + "AB" * 32) == "https://polygonscan.com/tx/0x" + "ab" * 32
    for bad in ("", "0x12", "ab" * 32, "0x" + "g" * 64, None):
        with pytest.raises(ValueError):
            pm.tx_url(bad)


def test_no_cookie_is_sent_back(settings):
    # A made-up cookie, as Cloudflare sets one (``__cf_bm``) on data-api and the CLOB (spec 11.4).
    with_cookie = served(PM / "dataapi_status.json")
    with_cookie.headers["set-cookie"] = "synthetic=1; Domain=.polymarket.com; Path=/"

    async def go():
        async with Http(settings, sleep=no_sleep) as http:
            await pm.status(http)
            # The shared HTTP layer never stores a Polymarket cookie (insiderdesk.http blocks the
            # domain); the module's own clearing before each request is a second guard.
            assert not any(cookie.name == "synthetic" for cookie in http.cookies.jar)
            await pm.status(http)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(DATA + "/status").mock(side_effect=[with_cookie, served(PM / "dataapi_status.json")])
        run(go())
    assert route.call_count == 2
    assert_identity(route, settings)


def test_newest_trade_reads_the_first_trade_row_and_says_why_an_answer_is_unusable(settings):
    rows = json.loads((PM / "dataapi_activity_rank1_dormant_50.json").read_text())["data"]
    trade = next(row for row in rows if row.get("type") == "TRADE")
    wallet = trade["proxy_wallet"] if "proxy_wallet" in trade else trade["proxyWallet"]
    answers = [
        httpx.Response(200, json={"data": [trade], "pagination": {"has_more": True, "next_cursor": "x"}}),
        httpx.Response(200, json={"data": [], "pagination": {"has_more": False}}),
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(200, json={"rows": []}),
        httpx.Response(400, json={"error": "bad user", "code": "INVALID_PARAMETER", "retryable": False}),
    ]
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(DATA + "/activity").mock(side_effect=answers)
        got = [call(settings, pm.newest_trade, wallet.upper().replace("0X", "0x")) for _ in answers]
    newest = got[0]
    exact = next(
        row for row in doc(PM / "dataapi_activity_rank1_dormant_50.json")["data"] if row["type"] == "TRADE"
    )
    assert newest.failed is None and newest.traded_at == pm.read_fills([exact], typed=True)[0][0].traded_at
    assert got[1] == pm.NewestTrade()  # no trade at all: undecided only by age, not a failure
    assert got[2].failed == "the answer is not JSON" and got[2].traded_at is None
    assert got[3].failed == "the answer has no 'data' array"
    assert got[4].failed and got[4].failed.startswith("HTTP 400")
    for recorded in route.calls:
        params = dict(recorded.request.url.params)
        assert params == {"user": wallet.lower(), "type": "TRADE", "sort_direction": "DESC", "limit": "1"}
    assert_identity(route, settings)


def test_newest_trade_gives_a_row_it_cannot_read_the_key_a_poll_gives_it(settings):
    """OPS-5. Raw fixture: the first TRADE row of dataapi_activity_rank1_dormant_50.json, with a
    field added by hand that the format of 2026-12-13 does not have. The probe's answer fails and
    carries the row as unreadable, under the key a poll of the same wallet gives the same row, so a
    caller can record it once whichever request sees it first. No fill is made from it."""
    rows = json.loads((PM / "dataapi_activity_rank1_dormant_50.json").read_text())["data"]
    trade = dict(next(row for row in rows if row.get("type") == "TRADE"), settlement_id="s1")
    body = {"data": [trade], "pagination": {"has_more": False}}
    with respx.mock(assert_all_called=True) as mock:
        mock.get(DATA + "/activity").mock(side_effect=[httpx.Response(200, json=body) for _ in range(2)])
        probe = call(settings, pm.newest_trade, trade["proxy_wallet"])
        poll = call(settings, pm.wallet_fills, trade["proxy_wallet"], start=0)
    assert (probe.traded_at, probe.failed) == (None, "the newest row could not be read (unknown_field)")
    assert probe.unreadable is not None and probe.unreadable.reason == "unknown_field"
    assert poll.fills == () and [row.key for row in poll.unreadable] == [probe.unreadable.key]
    assert probe.unreadable.timestamp == trade["timestamp"]


def test_newest_trade_says_an_answer_nested_too_deep_to_parse_is_not_json(settings):
    """R4W-04: a probe answer, or the body of its HTTP error, nested deeper than Python's JSON parser
    follows raised RecursionError out of the probe; the probe now fails like any other."""
    nested = "[" * 100_000 + "]" * 100_000
    got = []
    for status in (200, 500):  # a 500 is retried: every try gets the same body
        with respx.mock() as mock:
            mock.get(DATA + "/activity").mock(return_value=httpx.Response(status, text=nested))
            got.append(call(settings, pm.newest_trade, MAKER))
    assert [(answer.failed, answer.traded_at) for answer in got] == [
        ("the answer is not JSON", None),
        ("HTTP 500", None),
    ]


def test_newest_trade_lets_a_refusal_through_and_refuses_a_bad_address(settings):
    with respx.mock() as mock:
        mock.get(DATA + "/activity").mock(return_value=httpx.Response(403, text="denied"))
        with pytest.raises(HTTPError) as caught:
            call(settings, pm.newest_trade, "0x" + "ab" * 20)
    assert caught.value.status == 403 and type(caught.value).__name__ == "HostBlocked"
    with pytest.raises(ValueError):
        call(settings, pm.newest_trade, "not-a-wallet")


# --- live (one request per route; deselected by default) ---------------------------------------------
@pytest.fixture
def live_settings(tmp_path: Path) -> Settings:
    """The project's own generic client name, no store, nothing read from the environment."""
    return Settings(db_path=tmp_path / "live.db", price_provider="none")


def live(settings: Settings, func, *args, **kwargs):
    """One live call with a fresh Http; the pause keeps 0.25 s between requests to one host across tests."""

    async def go():
        async with Http(settings) as http:
            return await func(http, *args, **kwargs)

    time.sleep(0.3)
    return run(go())


@pytest.mark.live
def test_live_leaderboard_page(live_settings):
    page = live(live_settings, pm.leaderboard_page, period="all", limit=10)
    rows, cursor = page.rows, page.next_cursor
    assert [row.rank for row in rows] == list(range(1, 11))
    assert cursor and all(row.address == row.address.lower() and len(row.address) == 42 for row in rows)


@pytest.mark.live
def test_live_wallet_fills(live_settings):
    start = int(time.time()) - 900
    got = live(live_settings, pm.wallet_fills, RANK4, start=start, limit=1000)
    assert got.pages >= 1 and got.rows == len(got.fills) + len(got.unreadable)
    assert [f.timestamp for f in got.fills] == sorted(f.timestamp for f in got.fills)
    assert all(f.timestamp >= start and f.outcome_index != 999 for f in got.fills)


@pytest.mark.live
def test_live_tokens(live_settings):
    winner, loser = _tokens_of(CTF_RESOLVED, "v1_ctf")
    infos = live(live_settings, pm.tokens, [winner, loser])
    assert (infos[winner].condition_id, infos[winner].outcome_index, infos[winner].final_price) == (
        CTF_RESOLVED,
        0,
        1,
    )
    assert (infos[loser].outcome_index, infos[loser].resolved) == (1, True)


@pytest.mark.live
def test_live_gamma_market(live_settings):
    found = live(live_settings, pm.market, CTF_RESOLVED)
    assert found is not None and (found.closed, found.version, found.recurrence) == (True, "v1", "daily")
    assert found.event_slug == "lal-bar-cel-2026-12-05" and found.closed_time == "2026-12-05T22:19:46Z"


@pytest.mark.live
def test_live_top_of_book(live_settings):
    bid, ask = live(live_settings, pm.top_of_book, BOOK_TOKEN)  # market open until 2027-01-01
    assert all(side is None or 0 < side < 1 for side in (bid, ask))
    assert bid is None or ask is None or bid < ask


@pytest.mark.live
def test_live_status(live_settings):
    health = live(live_settings, pm.status)
    assert 0 <= health["lag_seconds"] < 3600 and health["max_synced_block"]


@pytest.mark.live
def test_live_resolutions(live_settings):
    found = live(live_settings, pm.resolutions, [CTF_RESOLVED])
    assert (found[CTF_RESOLVED].status, found[CTF_RESOLVED].payouts) == ("resolved", (1_000_000, 0))
