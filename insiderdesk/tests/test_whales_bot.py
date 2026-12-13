"""WHALE TRACKER (bots/whales.py): tracked list, polling, clusters, dispositions, confirmation.

Offline: respx answers every request (``Service``), the clock is pinned (``Clock``) and each test
says what it reads:

* raw fixture: a capture of 2026-12-13 under ``tests/fixtures/polymarket/``, read as JSON with
  exact decimals; only fields the product uses are looked at;
* hand-built: rows, boards, markets or receipts written here. A hand-built Gamma market, CLOB book
  or receipt is a copy of a raw capture with the named fields changed.

Hand-built clusters trade the Yes token of the open market of
``gamma_markets_keyset_two_condition_ids.json``, so their market check reads that raw capture
unchanged. Hand-built wallets are ``0x00..01`` and up; no expected value holds a profile field.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest
import respx

from helpers import FIXTURES, no_sleep, run
from insiderdesk.bots.base import Context
from insiderdesk.bots.brief import Brief
from insiderdesk.bots.convergence import Convergence
from insiderdesk.bots.whales import (
    KV_BUILD,
    KV_CLUSTERS,
    KV_POLLS,
    ClusterRules,
    FillRecord,
    ListRules,
    Probe,
    WhaleTracker,
    evaluate_cluster,
    find_clusters,
    market_rejection,
    select_tracked,
)
from insiderdesk.briefing import build_brief, duration, short_address
from insiderdesk.http import Http
from insiderdesk.models import BOT_WHALES, ERROR, KEPT, KILLED, KIND_WHALE_CLUSTER, RunStats
from insiderdesk.scoring import load_rubric, score_signal
from insiderdesk.scoring.evidence import Evidence
from insiderdesk.sources import polymarket as pm
from insiderdesk.sources.polygon import CTF_EXCHANGE, DEFAULT_RPC_URL
from insiderdesk.timeutil import iso

POLY = FIXTURES / "polymarket"
T0 = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)  # the pinned clock of hand-built tests
T0S = int(T0.timestamp())
DAY = 86_400

# The open market of the raw Gamma capture: hand-built clusters trade its Yes token.
OPEN = "0xf6e7c89ec4b5d3c887ed9b70dfbcac9392e287367783ce475d32e8c16ed9f61c"
YES = "63563009510989471204377539732457086916124654411092982704760023438039220215330"
NO = "36342864926284644003283595741257595655709757799681943153551982143131732331338"
OPEN_SLUG = "will-there-be-no-change-in-fed-interest-rates-after-the-january-2027-meeting-20260729233815505"
OPEN_EVENT = "fed-decision-in-january-20260729233815502"
# The closed and resolved market of gamma_markets_keyset_closed_any.json; the 15-minute up/down
# market of synthetic/gamma_markets_keyset_updown_synthetic.json (a V2 binary token).
CLOSED = "0x3add6be7d7fea149ed394d603cb6c16689f0dbbf686a5a3eb9d555630c0e6661"
CLOSED_YES = "93452367589932442789818780057485259711915006933212065322879776834713677579750"
UPDOWN = "0x01a030aa1960ddfff36dbf3e8c1525941e000000000000000000000000000000"
UPDOWN_UP = "735344248636043384804430436652783189975655200092612153615173081987486318592"
# A combination position of dataapi_trades_condition_combo_5.json (62-digit condition id).
COMBO = "0x03d6700d27ec42e609a664878e56421ca70000000000000000000000000000"
COMBO_TOKEN = "1735817167886892273589926450736433469812642348380964739940382836918144991232"
# The rank-4 wallet: row 13 of dataapi_activity_rank4_active_100.json is its taker fill, log 513 of
# rpc_receipt_ctf_exchange_taker_fill.json (as in tests/test_polygon.py).
RANK4 = "0x2005d16a84ceefa912d4e380cd32e7ff827875ea"
MARKER = "profile-field-marker"  # the hand-built value of every profile field: never stored


def addr(n: int) -> str:
    return f"0x{n:040x}"


A, B, C, D, E = (addr(n) for n in range(1, 6))


def load(name: str) -> Any:
    """A raw fixture as JSON; numbers with a fraction become exact Decimals."""
    return json.loads((POLY / name).read_text(encoding="utf-8"), parse_float=Decimal)


def dumps(body: Any) -> str:
    """JSON text with every Decimal written as the bare number it holds (as the Data API serves)."""
    numbers: list[str] = []

    def number(value: Any) -> str:
        if not isinstance(value, Decimal):
            raise TypeError(type(value).__name__)
        numbers.append(str(value))
        return f"@number{len(numbers) - 1}@"

    text = json.dumps(body, default=number)
    return re.sub(r'"@number(\d+)@"', lambda m: numbers[int(m.group(1))], text)


def page(rows: list[Any]) -> httpx.Response:
    """The last page of a Data API list (spec 2.1)."""
    pagination = {"limit": max(len(rows), 1), "offset": 0, "has_more": False, "next_cursor": None}
    return httpx.Response(200, text=dumps({"data": rows, "pagination": pagination}))


_HASHES = iter(range(1, 1 << 40))


def fill(
    wallet: str,
    ts: int,
    *,
    shares: str = "200",
    price: str = "0.55",
    side: str = "BUY",
    token: str = YES,
    condition: str = OPEN,
    index: int = 0,
    outcome: str = "Yes",
    slug: str = OPEN_SLUG,
    event_slug: str = OPEN_EVENT,
    **extra: Any,
) -> dict[str, Any]:
    """Hand-built: one /v2/activity TRADE row with the fields of the 2026-12-13 schema."""
    size, unit = Decimal(shares), Decimal(price)
    row: dict[str, Any] = {
        "proxy_wallet": wallet,
        "timestamp": ts,
        "condition_id": condition,
        "type": "TRADE",
        "size": size,
        "usdc_size": (size * unit).quantize(Decimal("0.000001")),
        "transaction_hash": f"0x{next(_HASHES):064x}",
        "price": unit,
        "token_id": token,
        "side": side,
        "outcome_index": index,
        "title": "",
        "slug": slug,
        "icon": "",
        "event_slug": event_slug,
        "outcome": outcome,
    }
    row.update(extra)
    return row


def board_of(*wallets: str, pnl: str = "5000", volume: str = "100000") -> list[dict[str, Any]]:
    """Hand-built leaderboard rows in rank order: a profit of 0.05 dollars per share each."""
    return [
        {"rank": i + 1, "user_id": w, "pnl": Decimal(pnl), "volume": Decimal(volume)}
        for i, w in enumerate(wallets)
    ]


RAW_RECEIPT = load("rpc_receipt_ctf_exchange_taker_fill.json")["result"]
RAW_LOG_513 = next(entry for entry in RAW_RECEIPT["logs"] if int(entry["logIndex"], 16) == 513)


def receipt(row: dict[str, Any], *, shares: str | None = None, taker: bool = True) -> dict[str, Any]:
    """Constructed from the raw taker receipt: the transaction of ``row`` with one CTF Exchange
    OrderFilled log that matches it (log 513 copied; maker, side, token, amounts, fee and hashes
    changed). ``shares`` makes the log disagree with the row; ``taker=False`` makes it a maker order."""

    def word(value: int) -> str:
        return f"{value:064x}"

    log = copy.deepcopy(RAW_LOG_513)
    usd = int(Decimal(row["size"]) * Decimal(row["price"]) * 1_000_000)
    units = int(Decimal(shares if shares is not None else row["size"]) * 1_000_000)
    words = [log["data"][2 + 64 * i : 66 + 64 * i] for i in range(7)]
    words[0] = word(0 if row["side"] == "BUY" else 1)
    words[1] = word(int(row["token_id"]))
    words[2], words[3] = (word(usd), word(units)) if row["side"] == "BUY" else (word(units), word(usd))
    words[4] = word(0)
    log["data"] = "0x" + "".join(words)
    log["topics"][2] = "0x" + "0" * 24 + row["proxy_wallet"][2:]
    log["topics"][3] = "0x" + "0" * 24 + (CTF_EXCHANGE[2:] if taker else "ab" * 20)
    log["transactionHash"] = row["transaction_hash"]
    out = copy.deepcopy(RAW_RECEIPT)
    out["transactionHash"] = row["transaction_hash"]
    out["logs"] = [log]
    return out


def raw_markets() -> dict[str, dict[str, Any]]:
    """Every Gamma market of the raw captures (and the synthetic up/down set), by condition id."""
    out: dict[str, dict[str, Any]] = {}
    for name in (
        "gamma_markets_keyset_two_condition_ids.json",
        "gamma_markets_keyset_closed_any.json",
        "synthetic/gamma_markets_keyset_updown_synthetic.json",
    ):
        for market in load(name)["markets"]:
            out.setdefault(market["conditionId"].lower(), market)
    return out


class Service:
    """Hand-built stand-in for the Data API, Gamma, the CLOB and the Polygon node (respx side effects).

    A poll answers the TRADE rows of ``trades[wallet]`` at or after ``start``, oldest first;
    ``pages`` replaces that answer with a raw page. The activity probe (``sort_direction=DESC``)
    answers ``probe[wallet]`` when set, else the wallet's newest TRADE row. Gamma answers ``markets``
    (every raw capture by default); the CLOB answers ``books`` or the documented 404; the node
    answers ``receipts`` (``None`` for a transaction it does not know)."""

    def __init__(self) -> None:
        self.board: list[dict[str, Any]] = []
        self.board_text: str | None = None
        self.board_status = 200
        self.trades: dict[str, list[dict[str, Any]]] = {}
        self.pages: dict[str, str] = {}
        self.probe: dict[str, str] = {}
        self.poll_status: dict[str, int] = {}
        self.token_rows: list[dict[str, Any]] = []
        self.markets = raw_markets()
        self.gamma_status = 200
        self.books: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any] | None] = {}
        self.rpc_status = 200
        self.polls: list[tuple[str, int]] = []
        self.probes: list[str] = []
        self.count: Counter[str] = Counter()

    def add(self, *rows: dict[str, Any]) -> None:
        for row in rows:
            self.trades.setdefault(row["proxy_wallet"], []).append(row)

    def install(self, mock: respx.MockRouter) -> None:
        mock.get(pm.DATA_API + "/leaderboard").mock(side_effect=self._board)
        mock.get(pm.DATA_API + "/activity").mock(side_effect=self._activity)
        mock.get(pm.DATA_API + "/tokens").mock(side_effect=self._tokens)
        mock.get(pm.DATA_API + "/status").mock(side_effect=self._status)
        mock.get(pm.GAMMA_API + "/markets/keyset").mock(side_effect=self._gamma)
        mock.get(pm.CLOB_API + "/book").mock(side_effect=self._book)
        mock.post(DEFAULT_RPC_URL).mock(side_effect=self._rpc)

    def _board(self, request: httpx.Request) -> httpx.Response:
        self.count["board"] += 1
        if self.board_status != 200:
            return httpx.Response(self.board_status, text="board unavailable")
        if self.board_text is not None:
            return httpx.Response(200, text=self.board_text)
        return page(self.board[: int(request.url.params["limit"])])

    def _activity(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        wallet = params["user"]
        if params.get("sort_direction") == "DESC":
            self.count["probe"] += 1
            self.probes.append(wallet)
            if wallet in self.probe:
                return httpx.Response(200, text=self.probe[wallet])
            rows = sorted(self._typed(wallet, params), key=lambda row: row["timestamp"], reverse=True)
            return page(rows[: int(params["limit"])])
        self.count["poll"] += 1
        start = int(params["start"])
        self.polls.append((wallet, start))
        status = self.poll_status.get(wallet, 200)
        if status != 200:
            return httpx.Response(status, text="not now")
        if wallet in self.pages:
            return httpx.Response(200, text=self.pages[wallet])
        rows = [row for row in self._typed(wallet, params) if row["timestamp"] >= start]
        return page(sorted(rows, key=lambda row: row["timestamp"]))

    def _typed(self, wallet: str, params: Any) -> list[dict[str, Any]]:
        """The rows of ``wallet`` that the request's ``type`` filter lets through."""
        wanted = params.get("type")
        return [row for row in self.trades.get(wallet, []) if wanted is None or row.get("type") == wanted]

    def _tokens(self, request: httpx.Request) -> httpx.Response:
        self.count["tokens"] += 1
        wanted = request.url.params["token_id"].split(",")
        return httpx.Response(
            200, text=dumps({"data": [r for r in self.token_rows if r["token_id"] in wanted]})
        )

    def _status(self, request: httpx.Request) -> httpx.Response:
        self.count["status"] += 1
        return httpx.Response(200, text=(POLY / "dataapi_status.json").read_text(encoding="utf-8"))

    def _gamma(self, request: httpx.Request) -> httpx.Response:
        self.count["gamma"] += 1
        if self.gamma_status != 200:
            return httpx.Response(self.gamma_status, text="gamma unavailable")
        found = self.markets.get(request.url.params["condition_ids"])
        return httpx.Response(200, text=dumps({"markets": [found] if found else []}))

    def _book(self, request: httpx.Request) -> httpx.Response:
        self.count["book"] += 1
        book = self.books.get(request.url.params["token_id"])
        if book is None:
            return httpx.Response(404, json={"error": pm.NO_ORDERBOOK})
        return httpx.Response(200, text=dumps(book))

    def _rpc(self, request: httpx.Request) -> httpx.Response:
        self.count["rpc"] += 1
        if self.rpc_status != 200:
            return httpx.Response(self.rpc_status, text="node unavailable")
        answers = []
        for call in json.loads(request.content):
            if call["method"] == "eth_getTransactionReceipt":
                result: Any = self.receipts.get(call["params"][0])
            else:
                assert call["method"] == "eth_blockNumber", call["method"]
                result = RAW_RECEIPT["blockNumber"]
            answers.append({"jsonrpc": "2.0", "id": call["id"], "result": result})
        return httpx.Response(200, json=answers)


class Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class Desk:
    """A WhaleTracker on ``service``, a pinned clock and the test store. ``restart`` replaces the bot
    object (a restart: the store is all that survives)."""

    def __init__(self, settings: Any, store: Any, service: Service, start: datetime = T0) -> None:
        self.settings, self.store, self.service = settings, store, service
        self.clock = Clock(start)
        self.https: list[Http] = []
        self.bot = self.restart()

    def restart(self, cls: type[WhaleTracker] = WhaleTracker) -> WhaleTracker:
        http = Http(self.settings, self.store, sleep=no_sleep, retries=0)
        self.https.append(http)
        self.ctx = Context(settings=self.settings, store=self.store, http=http, now=self.clock)
        self.bot = cls(self.ctx)
        return self.bot

    def run(self, after: float = 0) -> RunStats:
        self.clock.advance(after)
        return run(self.bot.run_once())

    @property
    def ts(self) -> int:
        return int(self.clock.now.timestamp())

    def rows(self, **where: Any) -> list[dict[str, Any]]:
        """Stored fills, oldest first (optionally of one wallet)."""
        found = self.store.query("SELECT * FROM whale_trades ORDER BY traded_at, id")
        return [row for row in found if all(row[k] == v for k, v in where.items())]

    def signals(self) -> list[dict[str, Any]]:
        return self.store.query("SELECT * FROM signals WHERE kind = ? ORDER BY id", (KIND_WHALE_CLUSTER,))

    def close(self) -> None:
        for http in self.https:
            run(http.aclose())


@pytest.fixture
def service():
    svc = Service()
    with respx.mock(assert_all_called=False) as mock:
        svc.install(mock)
        yield svc


@pytest.fixture
def desk(settings, store, service):
    """Hand-built: wallets A, B, C on the board, confirmation off, no activity probe (WHALE_ACTIVE_DAYS 0)."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    service.board = board_of(A, B, C)
    d = Desk(settings, store, service)
    yield d
    d.close()


def started(desk: Desk) -> RunStats:
    """The first run at T0: the list is built and every wallet is polled cold (nothing to read)."""
    stats = desk.run()
    assert stats.errors == 0 and desk.store.kv_get(KV_BUILD)["tracked"] == len(desk.service.board)
    return stats


def three_buys(desk: Desk, start: int, wallets: tuple[str, ...] = (A, B, C), gap: int = 60, **kw: Any):
    """Hand-built: one BUY of 200 Yes at 0.55 (110 dollars) per wallet, ``gap`` seconds apart."""
    rows = [fill(w, start + i * gap, **kw) for i, w in enumerate(wallets)]
    desk.service.add(*rows)
    return rows


def at(ts: int) -> str:
    return iso(datetime.fromtimestamp(ts, timezone.utc))


def board_rows(name: str) -> list[pm.BoardRow]:
    """Raw fixture: a leaderboard capture as board rows (address, rank, pnl and volume only)."""
    return [
        pm.BoardRow(
            rank=row["rank"],
            address=row["user_id"].lower(),
            pnl=Decimal(str(row["pnl"])),
            volume=Decimal(str(row["volume"])),
        )
        for row in load(name)["data"]
    ]


NO_SKIPS = dict.fromkeys(
    ("contract", "artifact", "market_maker", "dormant", "activity_unknown", "not_probed", "duplicate"), 0
)


# --- the tracked list (rule A) ---------------------------------------------------------------------
def test_the_all_board_loses_its_market_makers_and_its_dormant_rank_1(settings, store, service):
    """Raw fixtures: the all-time profit board, and the activity rows of its rank-1 wallet (newest
    TRADE row November 2024), served through the probe's type=TRADE filter. Hand-built: the other
    probe answers (a trade of yesterday)."""
    settings.polygon_rpc_url = "none"
    service.board_text = (POLY / "dataapi_leaderboard_all_pnl_top50.json").read_text(encoding="utf-8")
    board = board_rows("dataapi_leaderboard_all_pnl_top50.json")
    rank1 = next(row.address for row in board if row.rank == 1)
    service.trades[rank1] = load("dataapi_activity_rank1_dormant_50.json")["data"]
    assert {row["proxy_wallet"].lower() for row in service.trades[rank1]} == {rank1}
    for row in board:
        if row.address != rank1:
            service.probe[row.address] = page([fill(row.address, T0S - DAY)]).text
    below = {row.rank for row in board if row.pnl / row.volume < Decimal("0.02")}
    assert below == {2, 4, 6, 22, 24, 31, 35, 36, 37, 38, 43, 47, 48}  # spec 3.4: 13 of the top 50

    desk = Desk(settings, store, service)
    stats = desk.run()
    desk.close()
    build = store.kv_get(KV_BUILD)
    expected = [row.rank for row in board if row.rank not in below | {1}]
    assert build["skipped"] == {**NO_SKIPS, "market_maker": 13, "dormant": 1}
    assert build["tracked"] == len(expected) and build["board_ran_out"] and build["complete"]
    assert build["probes"] == {"asked": len(expected) + 1, "failed": 0, "budget": 1000, "stale_answers": 0}
    tracked = store.tracked_whales()
    assert [w["rank"] for w in tracked] == expected
    assert [w["details"]["list_rank"] for w in tracked] == list(range(1, len(expected) + 1))
    assert {w["details"]["period"] for w in tracked} == {"all"}
    assert not {row.address for row in board if row.rank in below} & set(service.probes)  # never probed
    assert "13 below the profit-per-share minimum, 1 dormant" in stats.note
    assert "the board ran out before WHALE_TOP_N" in stats.note and stats.errors == 0


def test_zero_volume_rows_of_the_month_board_are_artefacts():
    """Raw fixture: the month board, whose zero-volume rows are split/redeem artefacts (spec 3.4)."""
    board = board_rows("dataapi_leaderboard_month_pnl_top50.json")
    zero = {row.address for row in board if row.volume == 0}
    assert len(zero) == 31  # spec 3.4
    walk = select_tracked(board, {}, ListRules("month", 1000, 0.02, 0), T0, can_probe=False)
    below = [row for row in board if row.volume > 0 and row.pnl / row.volume < Decimal("0.02")]
    assert walk.skipped == {**NO_SKIPS, "artifact": 31, "market_maker": len(below)}
    assert not zero & {w.address for w in walk.tracked} and walk.need_probe is None


def test_protocol_contracts_repeated_rows_and_a_switched_off_profit_rule():
    """Hand-built board rows: the CTF Exchange (spec 8.3), a market maker repeated, a trader."""
    rows = [
        pm.BoardRow(rank=1, address=CTF_EXCHANGE, pnl=Decimal(10), volume=Decimal(100)),
        pm.BoardRow(rank=2, address=A, pnl=Decimal(1), volume=Decimal(1000)),
        pm.BoardRow(rank=3, address=A, pnl=Decimal(1), volume=Decimal(1000)),
        pm.BoardRow(rank=4, address=B, pnl=Decimal(20), volume=Decimal(1000)),
    ]
    strict = select_tracked(rows, {}, ListRules("all", 10, 0.02, 0), T0, can_probe=False)
    assert strict.skipped == {**NO_SKIPS, "contract": 1, "market_maker": 1, "duplicate": 1}
    assert [(w.address, w.rank, w.list_rank) for w in strict.tracked] == [(B, 4, 1)]
    assert strict.tracked[0].profit_ratio == Decimal("0.02")  # the minimum itself is enough
    off = select_tracked(rows, {}, ListRules("all", 10, 0.0, 0), T0, can_probe=False)
    assert [w.address for w in off.tracked] == [A, B] and off.skipped["market_maker"] == 0
    first = select_tracked(rows, {}, ListRules("all", 1, 0.0, 0), T0, can_probe=False)
    assert [w.address for w in first.tracked] == [A] and not first.board_ran_out and first.rows_scanned == 2


def test_a_wallet_is_probed_when_its_answer_is_missing_or_a_day_old():
    """Hand-built answers: fresh, a day old (stale), failed; the walk names the wallet to probe."""
    rows = [
        pm.BoardRow(rank=i + 1, address=w, pnl=Decimal(50), volume=Decimal(1000))
        for i, w in enumerate((A, B))
    ]
    rules = ListRules("all", 10, 0.02, 30)
    fresh = Probe(asked_at=iso(T0 - timedelta(hours=23)), last_trade_at=iso(T0 - timedelta(days=29)))
    stale = Probe(asked_at=iso(T0 - timedelta(days=1, seconds=1)), last_trade_at=iso(T0 - timedelta(days=2)))
    assert select_tracked(rows, {A: fresh}, rules, T0, can_probe=True).need_probe == B
    walk = select_tracked(rows, {A: fresh, B: stale}, rules, T0, can_probe=True)
    assert walk.need_probe == B and [w.address for w in walk.tracked] == [A]  # partial: the walk stopped
    used = select_tracked(rows, {A: fresh, B: stale}, rules, T0, can_probe=False)
    assert [w.address for w in used.tracked] == [A, B] and used.stale_answers == 1
    asked = select_tracked(rows, {A: fresh}, rules, T0, can_probe=True, asked={B})
    assert asked.skipped["not_probed"] == 1 and [w.address for w in asked.tracked] == [A]
    failed = Probe(asked_at=iso(T0), failed="HTTP 500")
    unknown = select_tracked(rows, {A: fresh, B: failed}, rules, T0, can_probe=False)
    assert unknown.skipped["activity_unknown"] == 1
    old = Probe(asked_at=iso(T0), last_trade_at=iso(T0 - timedelta(days=30, seconds=1)))
    assert select_tracked(rows, {A: fresh, B: old}, rules, T0, can_probe=False).skipped["dormant"] == 1
    never = Probe(asked_at=iso(T0))  # no trade within the probe's three years
    assert select_tracked(rows, {A: fresh, B: never}, rules, T0, can_probe=False).skipped["dormant"] == 1


def test_a_probe_answer_that_ignored_the_type_filter_leaves_the_wallet_undecided(settings, store, service):
    """Raw fixture: dataapi_activity_rank1_dormant_50.json as served without the type=TRADE filter
    (its newest row is a REDEEM): the wallet is neither active nor dormant, and an error is counted."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A)
    service.probe[A] = (POLY / "dataapi_activity_rank1_dormant_50.json").read_text(encoding="utf-8")
    assert load("dataapi_activity_rank1_dormant_50.json")["data"][0]["type"] != "TRADE"
    desk = Desk(settings, store, service)
    stats = desk.run()
    desk.close()
    build = store.kv_get(KV_BUILD)
    assert build["skipped"] == {**NO_SKIPS, "activity_unknown": 1} and build["probes"]["failed"] == 1
    assert stats.errors == 1 and store.tracked_whales() == [] and store.kv_get("whales:probes") == {}


def test_probe_answers_are_cached_and_asked_again_only_once_a_day_old(settings, store, service):
    """Hand-built: three wallets with one trade two days old; the list is refreshed hourly."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - 2 * DAY) for w in (A, B, C)))
    desk = Desk(settings, store, service)
    desk.run()
    assert sorted(service.probes) == [A, B, C]
    desk.run(after=3600)  # due for a refresh; the cached answers are an hour old
    assert service.count["board"] == 2 and len(service.probes) == 3
    desk.run(after=DAY - 3600 + 1)  # the answers are now older than a day
    desk.close()
    assert service.count["board"] == 3 and sorted(service.probes[3:]) == [A, B, C]
    assert [w["details"]["last_trade_at"] for w in store.tracked_whales()] == [at(T0S - 2 * DAY)] * 3


def test_after_the_first_build_a_refresh_asks_at_most_60_probes(settings, store, service):
    """Hand-built: 65 active wallets. The first build probes them all; a refresh a day later asks 60
    and decides the other 5 on their day-old answers, which the build record names."""
    settings.polygon_rpc_url = "none"
    settings.whale_top_n = 65
    wallets = [addr(100 + n) for n in range(65)]
    service.board = board_of(*wallets)
    service.add(*(fill(w, T0S - 2 * DAY) for w in wallets))
    desk = Desk(settings, store, service)
    desk.run()
    assert len(service.probes) == 65 and store.kv_get(KV_BUILD)["probes"]["budget"] == 1000
    stats = desk.run(after=DAY + 60)
    desk.close()
    build = store.kv_get(KV_BUILD)
    assert len(service.probes) == 65 + 60 and service.probes[65:] == wallets[:60]
    assert build["probes"] == {"asked": 60, "failed": 0, "budget": 60, "stale_answers": 5}
    assert build["tracked"] == 65 and build["complete"] and not build["first_build"]
    assert "5 decided on probe answers older than a day" in stats.note


class SmallFirstBuild(WhaleTracker):
    first_build_probes = 2


def test_a_build_cut_short_by_its_probe_budget_is_continued_at_the_next_run(settings, store, service):
    """Hand-built: three active wallets and a first build allowed two probes. The third wallet is
    not probed and the build is incomplete; the next run (not an hour later) completes it."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - DAY // 2) for w in (A, B, C)))
    desk = Desk(settings, store, service)
    desk.restart(SmallFirstBuild)
    first = desk.run()
    build = store.kv_get(KV_BUILD)
    assert (
        build["skipped"] == {**NO_SKIPS, "not_probed": 1} and build["tracked"] == 2 and not build["complete"]
    )
    assert "incomplete (probe budget reached): continued at the next run" in first.note
    desk.run(after=60)
    desk.close()
    build = store.kv_get(KV_BUILD)
    assert build["complete"] and build["tracked"] == 3 and service.probes == [A, B, C]
    assert service.count["board"] == 2


def test_a_change_of_a_list_setting_rebuilds_the_list_at_once(desk):
    """Hand-built board of three wallets."""
    started(desk)
    desk.run(after=60)
    assert desk.service.count["board"] == 1  # not due: built a minute ago with the same settings
    desk.settings.whale_top_n = 2
    stats = desk.run(after=60)
    assert desk.service.count["board"] == 2 and "list rebuilt" in stats.note
    assert [w["address"] for w in desk.store.tracked_whales()] == [A, B]
    assert desk.store.kv_get(KV_BUILD)["fingerprint"] == {
        "period": "all",
        "top_n": 2,
        "min_profit_ratio": 0.02,
        "active_days": 0,
    }


def test_a_leaderboard_that_cannot_be_fetched_keeps_the_previous_list(desk):
    """Hand-built: the board answers 500 at the hourly refresh."""
    started(desk)
    desk.service.board_status = 500
    stats = desk.run(after=3600)
    assert stats.errors == 1 and "leaderboard not fetched" in stats.note
    assert "the previous list is kept" in stats.note
    assert [w["address"] for w in desk.store.tracked_whales()] == [A, B, C]
    assert [wallet for wallet, _ in desk.service.polls[3:]] == [A, B, C]  # still polled
    build = desk.store.kv_get(KV_BUILD)
    assert build["tracked"] == 3 and build["last_failure"]["at"] == iso(desk.clock.now)
    assert "the last refresh failed" in desk.bot.describe()["build_summary"]


def test_a_refused_leaderboard_stops_the_run_before_polling(desk):
    """Hand-built: the board answers 429 (a refusal: no retry, no other route)."""
    started(desk)
    desk.service.board_status = 429
    stats = desk.run(after=3600)
    assert "data-api.polymarket.com refused a request" in stats.note
    assert "list refresh and polling round stopped" in stats.note
    assert len(desk.service.polls) == 3 and desk.service.count["board"] == 2  # no retry
    assert [w["address"] for w in desk.store.tracked_whales()] == [A, B, C]


def test_profile_fields_are_never_stored(desk):
    """Hand-built: board rows and fills whose profile fields all hold a marker value."""
    profile = dict.fromkeys(("name", "pseudonym", "bio", "profile_image", "profile_image_optimized"), MARKER)
    desk.service.board = [
        dict(row, user_name=MARKER, x_username=MARKER, **profile) for row in board_of(A, B, C)
    ]
    started(desk)
    three_buys(desk, desk.ts + 10, **profile)
    desk.run(after=150)
    assert len(desk.signals()) == 1
    assert [row["name"] for row in desk.store.query("SELECT name FROM whales")] == [None] * 3
    assert all(wallet["name"] is None for wallet in desk.signals()[0]["details"]["wallets"])
    assert MARKER not in "\n".join(desk.store.conn.iterdump())


# --- polling (rule B) ------------------------------------------------------------------------------
def test_a_cold_poll_stores_history_and_a_warm_poll_stores_live_rows(desk):
    """Hand-built rows: two fills already there at the first poll, then one more, then a gap."""
    desk.service.add(fill(A, T0S - 300), fill(B, T0S - 30))
    first = desk.run()
    assert desk.service.polls == [(w, T0S - 900) for w in (A, B, C)]  # cold: one window back
    assert [row["is_backfill"] for row in desk.rows()] == [1, 1] and first.scanned == 0
    assert "2 new fills (0 live, 2 history)" in first.note

    desk.service.add(fill(A, T0S + 40))
    second = desk.run(after=60)
    assert desk.service.polls[3:] == [(w, T0S - 120) for w in (A, B, C)]  # warm: 120 s overlap
    assert [row["is_backfill"] for row in desk.rows()] == [1, 1, 0] and second.scanned == 1
    assert len(desk.rows()) == 3  # B's fill was read again inside the overlap: not stored twice
    assert desk.store.kv_get(KV_POLLS)[A] == {"at": iso(desk.clock.now), "resume_from": None}

    desk.service.add(fill(C, T0S + 1000))
    third = desk.run(after=1060)  # the last poll is older than the window: cold again
    assert desk.service.polls[-1] == (C, desk.ts - 900)
    assert desk.rows(address=C)[0]["is_backfill"] == 1 and third.scanned == 0


def test_a_999_row_is_resolved_by_the_token_lookup_or_deferred_never_stored_as_999(desk):
    """Raw fixture: the token lookup of dataapi_tokens_for_ctf_rows_with_outcome_index_999.json.
    Hand-built: fresh fills (empty outcome and event slug, spec 4.6) with its CTF token and with a
    token it does not know yet, both served with 999."""
    tokens = load("dataapi_tokens_for_ctf_rows_with_outcome_index_999.json")["data"]
    known = next(row for row in tokens if row["token_id"].startswith("88898018467830970438"))
    desk.service.token_rows = list(tokens)
    started(desk)
    fresh = {"index": 999, "outcome": "", "event_slug": ""}
    healed = fill(
        A,
        desk.ts + 20,
        token=known["token_id"],
        condition=known["condition_id"],
        slug=known["market_slug"],
        **fresh,
    )
    unknown = "123456789012345678901234567890"  # a CTF token id the lookup does not know (yet)
    waiting = fill(B, desk.ts + 25, token=unknown, **fresh)
    desk.service.add(healed, waiting)
    stats = desk.run(after=60)
    assert [(row["address"], row["outcome_index"]) for row in desk.rows()] == [(A, known["outcome_index"])]
    assert desk.rows()[0]["outcome"] == known["outcome"]  # filled in from the lookup
    assert "1 waiting for their outcome index" in stats.note
    assert desk.store.kv_get(KV_POLLS)[B]["resume_from"] == waiting["timestamp"]

    desk.service.token_rows.append(
        dict(known, token_id=unknown, condition_id=OPEN, outcome_index=0, opposite_token_id=None)
    )
    again = desk.run(after=60)
    assert [(row["address"], row["outcome_index"]) for row in desk.rows()] == [(A, 1), (B, 0)]
    assert desk.rows(address=B)[0]["is_backfill"] == 0 and again.scanned == 1
    assert desk.store.scalar("SELECT COUNT(*) FROM whale_trades WHERE outcome_index = 999") == 0


def test_a_row_whose_outcome_stays_unknown_past_the_window_is_counted_not_stored(desk):
    """Hand-built: a fill served with 999 for a CTF token that no lookup knows."""
    started(desk)
    stray = fill(
        A, desk.ts + 20, token="123456789012345678901234567890", index=999, outcome="", event_slug=""
    )
    desk.service.add(stray)
    first = desk.run(after=60)
    assert desk.rows() == [] and first.unparsed == 0 and desk.service.count["tokens"] == 1
    desk.run(after=240)  # still unknown: deferred again
    assert desk.rows() == [] and desk.service.count["tokens"] == 2
    later = desk.run(after=650)  # warm; the 120 s overlap no longer reaches the row, which is 930 s old
    assert desk.service.polls[-3] == (A, stray["timestamp"])  # the poll reached back for the deferred row
    assert desk.rows() == [] and later.unparsed == 1 and "1 unreadable row counted" in later.note
    assert desk.bot.describe()["unreadable_rows"] == {"outcome_unknown": 1}


def test_one_failing_wallet_does_not_stop_the_round(desk):
    """Hand-built: B's poll answers 500."""
    started(desk)
    before = desk.store.kv_get(KV_POLLS)[B]
    desk.service.add(fill(A, desk.ts + 10), fill(C, desk.ts + 20))
    desk.service.poll_status[B] = 500
    stats = desk.run(after=60)
    assert stats.errors == 1 and "polled 2 of 3 wallets (1 failed)" in stats.note
    assert {row["address"] for row in desk.rows()} == {A, C}
    assert desk.store.kv_get(KV_POLLS)[B] == before  # its last successful poll is unchanged
    del desk.service.poll_status[B]
    desk.run(after=60)
    assert desk.service.polls[-2] == (B, T0S - 120)  # still counted from its last successful poll


def test_a_refusal_stops_the_round_at_once_and_keeps_what_was_stored(desk):
    """Hand-built: B's poll answers 429."""
    started(desk)
    desk.service.add(fill(A, desk.ts + 10), fill(C, desk.ts + 20))
    desk.service.poll_status[B] = 429
    stats = desk.run(after=60)
    assert "data-api.polymarket.com refused a request" in stats.note
    assert "polling round stopped after 1 of 3 wallets" in stats.note
    assert [wallet for wallet, _ in desk.service.polls[3:]] == [A, B]  # C is not asked
    assert [row["address"] for row in desk.rows()] == [A]
    assert desk.store.kv_get(KV_POLLS)[A]["at"] == iso(desk.clock.now)


def test_a_wallet_that_left_the_list_is_polled_for_one_more_window(desk):
    """Hand-built: C drops off the board at a refresh (WHALE_LEADERBOARD_REFRESH_SECONDS 300)."""
    desk.settings.whale_leaderboard_refresh_seconds = 300
    started(desk)
    desk.service.board = board_of(A, B)
    desk.run(after=300)  # rebuilt: C leaves now
    assert [wallet for wallet, _ in desk.service.polls[3:]] == [A, B, C]
    desk.run(after=600)
    assert [wallet for wallet, _ in desk.service.polls[6:]] == [A, B, C]
    desk.run(after=301)  # 901 s after it left
    assert [wallet for wallet, _ in desk.service.polls[9:]] == [A, B]
    assert [w["address"] for w in desk.store.tracked_whales()] == [A, B]


def test_a_wallet_that_left_the_list_still_counts_in_a_cluster_and_is_marked(desk):
    """Hand-built: C leaves the list at a refresh, then completes a cluster inside its extra window.
    T counts it (3 of 3, never 3 of 2); its standing is that of the last list it was on."""
    desk.settings.whale_leaderboard_refresh_seconds = 300
    started(desk)
    desk.service.board = board_of(A, B)
    desk.run(after=300)  # rebuilt: C leaves now
    three_buys(desk, desk.ts + 10)
    stats = desk.run(after=150)
    assert stats.signals == 1
    (signal,) = desk.signals()
    assert signal["actor"] == "3 of 3 tracked wallets" and signal["details"]["tracked_count"] == 3
    wallets = signal["details"]["wallets"]
    assert [(w["address"], w["tracked"], w["rank"], w["list_rank"]) for w in wallets] == [
        (A, True, 1, 1),
        (B, True, 2, 2),
        (C, False, 3, 3),
    ]


def test_rows_the_parser_does_not_understand_are_counted_once(settings, store, service):
    """Raw fixture: synthetic/activity_unreadable_rows_synthetic.json as the rank-4 wallet's poll
    answer: one fill and 12 rows the parser must report as unreadable (its MANIFEST.md)."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    service.board = board_of(RANK4)
    service.pages[RANK4] = (POLY / "synthetic" / "activity_unreadable_rows_synthetic.json").read_text(
        encoding="utf-8"
    )
    stamps = [r["timestamp"] for r in load("synthetic/activity_unreadable_rows_synthetic.json")["data"]
              if isinstance(r, dict) and isinstance(r.get("timestamp"), int)]  # fmt: skip
    desk = Desk(settings, store, service, start=datetime.fromtimestamp(max(stamps) + 60, timezone.utc))
    first = desk.run()
    assert first.unparsed == 12 and first.errors == 0 and "12 unreadable rows counted" in first.note
    assert len(desk.rows()) == 1 and desk.rows()[0]["is_backfill"] == 1
    second = desk.run(after=60)
    desk.close()
    assert second.unparsed == 0 and len(desk.rows()) == 1  # the same rows: counted once
    assert sum(desk.bot.describe()["unreadable_rows"].values()) == 12


# --- the cluster rule (rule D), pure -----------------------------------------------------------------
RULES = ClusterRules(window=900, min_wallets=3, min_usd=Decimal(100))
_IDS = iter(range(1, 1 << 40))


def rec(
    wallet: str,
    ts: int,
    *,
    shares: str = "200",
    price: str = "0.55",
    side: str = "BUY",
    index: int = 0,
    **kw: Any,
) -> FillRecord:
    """Hand-built: one stored fill as the cluster rule reads it (default: 200 shares at 0.55, 110 dollars)."""
    size = Decimal(shares)
    return FillRecord(
        id=next(_IDS), address=wallet, condition_id=OPEN, outcome_index=index, side=side, ts=ts,
        shares=size, usd=size * Decimal(price), **kw,
    )  # fmt: skip


def test_three_counting_wallets_make_a_cluster_and_one_short_does_not():
    """Hand-built fill records."""
    fills = [rec(A, T0S), rec(B, T0S + 100), rec(C, T0S + 200)]
    (cluster,) = find_clusters(fills, RULES)
    assert cluster.key == f"{OPEN}:0:{T0S}" and [w.address for w in cluster.counting] == [A, B, C]
    assert cluster.completing == fills[2] and cluster.closes_at == T0S + 900 + 120
    assert (cluster.net_usd, cluster.net_shares, cluster.entry_price) == (
        Decimal("330"),
        600,
        Decimal("0.55"),
    )
    assert find_clusters(fills[:2], RULES) == []
    assert find_clusters([*fills[:2], rec(C, T0S + 200, shares="181")], RULES) == []  # 99.55 dollars
    assert len(find_clusters([*fills[:2], rec(C, T0S + 900)], RULES)) == 1  # the window's end is inside


def test_a_wallet_one_second_after_the_window_does_not_count_and_the_next_anchor_is_tried():
    """Hand-built fill records."""
    first, second, late = rec(A, T0S), rec(B, T0S + 100), rec(C, T0S + 901)
    assert find_clusters([first, second, late], RULES) == []
    joiner = rec(D, T0S + 950)
    (cluster,) = find_clusters([first, second, late, joiner], RULES)
    assert cluster.anchor == second and cluster.key == f"{OPEN}:0:{T0S + 100}"
    assert [w.address for w in cluster.counting] == [B, C, D] and first not in cluster.fills


def test_many_small_fills_add_up_to_the_minimum():
    """Hand-built fill records: four buys of 27.50 dollars by one wallet."""
    small = [rec(C, T0S + 200 + i, shares="50") for i in range(4)]
    (cluster,) = find_clusters([rec(A, T0S), rec(B, T0S + 100), *small], RULES)
    third = cluster.counting[2]
    assert third.address == C and third.net_usd == Decimal("110.00") and third.fills == tuple(small)
    assert cluster.completing == small[3]
    assert find_clusters([rec(A, T0S), rec(B, T0S + 100), *small[:3]], RULES) == []


def test_a_wallet_that_bought_both_outcomes_equally_does_not_count():
    """Hand-built fill records: C buys 200 Yes and 200 No."""
    fills = [rec(A, T0S), rec(B, T0S + 100), rec(C, T0S + 200), rec(C, T0S + 210, index=1, price="0.45")]
    cluster = evaluate_cluster(fills, condition_id=OPEN, outcome_index=0, anchor_ts=T0S, rules=RULES)
    hedger = next(w for w in cluster.wallets if w.address == C)
    assert (hedger.net_shares, hedger.other_bought, hedger.counts) == (0, 200, False)
    assert find_clusters(fills, RULES) == []


def test_a_wallet_that_sells_inside_the_window_stops_counting():
    """Hand-built fill records: C sells 150 of its 200 shares (27.50 dollars left)."""
    buys = [rec(A, T0S), rec(B, T0S + 100), rec(C, T0S + 200)]
    inside = rec(C, T0S + 300, side="SELL", shares="150")
    cluster = evaluate_cluster(
        [*buys, inside], condition_id=OPEN, outcome_index=0, anchor_ts=T0S, rules=RULES
    )
    seller = next(w for w in cluster.wallets if w.address == C)
    assert (seller.net_shares, seller.net_usd, seller.counts) == (50, Decimal("27.50"), False)
    assert find_clusters([*buys, inside], RULES) == []
    after = rec(C, T0S + 901, side="SELL", shares="150")  # a sell after the window changes nothing
    assert len(find_clusters([*buys, after], RULES)) == 1


def test_net_sellers_and_buyers_of_the_other_outcome_are_opposing():
    """Hand-built fill records: D sells 400 Yes, E buys 300 No, a sixth wallet sells 100 Yes."""
    fills = [
        rec(A, T0S),
        rec(B, T0S + 100),
        rec(C, T0S + 200),
        rec(D, T0S + 300, side="SELL", shares="400"),  # 400 x 0.55 (the entry price) = 220 dollars
        rec(E, T0S + 400, index=1, shares="300", price="0.45"),  # 300 x 0.55 = 165 dollars
        rec(addr(6), T0S + 500, side="SELL", shares="100"),  # 55 dollars: below the minimum
    ]
    (cluster,) = find_clusters(fills, RULES)
    assert [w.address for w in cluster.opposing] == [D, E] and cluster.opposing_usd == Decimal("385.00")
    assert [w.address for w in cluster.counting] == [A, B, C]


def test_a_fill_belongs_to_one_cluster_and_a_later_cluster_gets_its_own_key():
    """Hand-built fill records: the same three wallets buy again 2,000 s later."""
    first = [rec(A, T0S), rec(B, T0S + 100), rec(C, T0S + 200)]
    later = [rec(A, T0S + 2000), rec(B, T0S + 2100), rec(C, T0S + 2200)]
    found = find_clusters([*first, *later], RULES)
    assert [c.key for c in found] == [f"{OPEN}:0:{T0S}", f"{OPEN}:0:{T0S + 2000}"]
    marked = [replace(f, cluster=found[0].key) for f in first]
    assert [c.key for c in find_clusters([*marked, *later], RULES)] == [f"{OPEN}:0:{T0S + 2000}"]
    combos = [replace(f, combo=True) for f in later]
    assert find_clusters(combos, RULES) == []  # combination positions never cluster


def test_market_rejections():
    """Raw fixtures: the open, closed and 15-minute markets of the Gamma captures, parsed by
    sources/polymarket.py; the end-date test moves the completing fill, not the market."""
    markets = raw_markets()
    opened = pm.parse_market(markets[OPEN])
    assert market_rejection(opened, T0S, 900) is None
    assert market_rejection(pm.parse_market(markets[CLOSED]), T0S, 900) == (
        "pm_resolved",
        "the market is closed",
    )
    assert market_rejection(pm.parse_market(markets[UPDOWN]), T0S, 900) == (
        "pm_excluded_market",
        "a recurring intraday market (every 900 s)",
    )
    end = int(datetime.fromisoformat(opened.end_date.replace("Z", "+00:00")).timestamp())
    assert market_rejection(opened, end - 899, 900)[0] == "pm_excluded_market"
    assert market_rejection(opened, end - 900, 900) is None
    monthly = pm.parse_market(markets["0xe944062b6d02b59c5f6c39cd4d35538918053c0c7e5f8d7fa0ab1d4edb9baa46"])
    assert monthly.recurring_seconds is None and market_rejection(monthly, T0S, 900) is None
    unknown = replace(opened, closed=None, accepting_orders=None, end_date=None)
    assert market_rejection(unknown, T0S, 900) is None  # only a served value rejects
    assert market_rejection(replace(opened, accepting_orders=False), T0S, 900)[0] == "pm_resolved"


# --- clusters and signals (rules C, D, G) ----------------------------------------------------------
ARCHITECTURE_DETAILS = {
    "condition_id", "outcome", "outcome_index", "token_id", "market_url", "window_seconds", "first_trade_at",
    "last_trade_at", "span_seconds", "wallets", "wallet_count", "tracked_count", "opposing", "market",
    "price_now", "onchain_verified", "tx_hashes", "min_wallets", "board",
}  # fmt: skip


def test_a_cluster_emits_one_signal_with_every_documented_field(desk):
    """Hand-built fills; raw fixtures: the open market (Gamma capture, unchanged) and the CLOB book
    of clob_book_binary_yes.json with its asset_id set to the Yes token."""
    desk.service.books[YES] = dict(load("clob_book_binary_yes.json"), asset_id=YES)
    started(desk)
    start = desk.ts + 10
    rows = three_buys(desk, start)
    stats = desk.run(after=150)
    assert (stats.scanned, stats.kept, stats.killed, stats.signals, stats.errors) == (3, 3, 0, 1, 0)
    assert desk.ctx.wake.is_set()
    (signal,) = desk.signals()
    market = raw_markets()[OPEN]
    assert signal["key"] == f"{OPEN}:0:{start}" and signal["bot"] == BOT_WHALES
    assert signal["subject"] == market["slug"] == OPEN_SLUG and signal["subject_name"] == market["question"]
    assert signal["actor"] == "3 of 3 tracked wallets" and signal["direction"] == "buy"
    assert (signal["amount_usd"], signal["quantity"], signal["entry_price"]) == (330.0, 600.0, 0.55)
    assert signal["event_time"] == at(start) and signal["published_at"] == at(start + 120)
    assert signal["official_url"] == f"https://polygonscan.com/tx/{rows[0]['transaction_hash']}"
    assert signal["is_backfill"] == 0
    details = signal["details"]
    assert ARCHITECTURE_DETAILS <= set(details)
    assert details["wallets"] == [
        {
            "address": row["proxy_wallet"],
            "name": None,
            "tracked": True,
            "rank": rank,
            "list_rank": rank,
            "pnl": 5000.0,
            "profit_ratio": 0.05,
            "usd": 110.0,
            "shares": 200.0,
            "avg_price": 0.55,
            "first_trade_at": at(row["timestamp"]),
            "tx_hash": row["transaction_hash"],
            "taker": None,
        }
        for rank, row in enumerate(rows, start=1)
    ]
    assert details["market"] == {
        "end_date": market["endDate"],
        "liquidity": float(Decimal(market["liquidity"])),
        "volume": float(Decimal(market["volume"])),
        "closed": market["closed"],
        "neg_risk": market["negRisk"],
        "version": market["version"],
    }
    assert details["price_now"] == {
        "best_bid": 0.096,
        "best_ask": 0.097,
        "mid": 0.0965,
        "at": iso(desk.clock.now),
    }
    assert (details["condition_id"], details["outcome"], details["outcome_index"], details["token_id"]) == (
        OPEN,
        "Yes",
        0,
        YES,
    )
    assert details["market_url"] == pm.market_url(OPEN_EVENT, OPEN_SLUG)
    assert (details["first_trade_at"], details["last_trade_at"], details["span_seconds"]) == (
        at(start),
        at(start + 120),
        120,
    )
    assert (details["window_seconds"], details["wallet_count"], details["tracked_count"]) == (900, 3, 3)
    assert details["opposing"] == {"wallets": 0, "usd": 0.0} and details["min_wallets"] == 3
    assert details["board"] == {"period": "all", "min_profit_ratio": 0.02, "active_days": 0}
    assert details["onchain_verified"] is None and details["onchain_reason"] == "confirmation is switched off"
    assert details["tx_hashes"] == [row["transaction_hash"] for row in rows]
    assert [row["disposition"] for row in desk.rows()] == [KEPT] * 3
    assert {row["details"]["cluster"] for row in desk.rows()} == {signal["key"]}


def test_one_wallet_short_gives_no_signal_and_no_market_check(desk):
    """Hand-built fills: the third wallet buys 99.55 dollars."""
    started(desk)
    three_buys(desk, desk.ts + 10, wallets=(A, B))
    desk.service.add(fill(C, desk.ts + 130, shares="181"))
    stats = desk.run(after=150)
    assert desk.signals() == [] and stats.signals == 0 and desk.service.count["gamma"] == 0
    assert stats.kill_reasons == {"pm_no_cluster": 3} and stats.killed == 3
    assert "clusters" not in stats.note


def test_a_fourth_wallet_joining_an_open_cluster_refreshes_the_same_signal(desk):
    """Hand-built fills: D buys 220 dollars inside the window one run later."""
    desk.service.board = board_of(A, B, C, D)
    started(desk)
    three_buys(desk, desk.ts + 10)
    desk.run(after=150)
    (first,) = desk.signals()
    desk.service.add(fill(D, desk.ts + 20, shares="400"))
    desk.ctx.wake.clear()
    stats = desk.run(after=60)
    (signal,) = desk.signals()
    assert (signal["id"], signal["key"], signal["rescore"]) == (first["id"], first["key"], 1)
    assert (stats.signals, stats.kept, stats.scanned) == (0, 1, 1) and desk.ctx.wake.is_set()
    assert signal["actor"] == "4 of 4 tracked wallets" and signal["details"]["wallet_count"] == 4
    assert signal["amount_usd"] == 550.0 and signal["published_at"] == first["published_at"]
    assert desk.service.count["gamma"] == 1  # the market is checked once per cluster
    assert "clusters: 1 open, 0 new signals, 1 refreshed" in stats.note


def test_a_restart_never_builds_a_cluster_twice(desk):
    """Hand-built fills; the bot object is replaced after the signal (the store survives)."""
    started(desk)
    start = desk.ts + 10
    three_buys(desk, start)
    desk.run(after=150)
    desk.restart()
    stats = desk.run(after=60)
    assert len(desk.signals()) == 1 and stats.signals == 0
    assert list(desk.store.kv_get(KV_CLUSTERS)) == [f"{OPEN}:0:{start}"]
    assert {row["details"]["cluster"] for row in desk.rows()} == {f"{OPEN}:0:{start}"}


def test_new_buys_of_a_run_cut_short_are_searched_at_the_next_run(desk, monkeypatch):
    """Hand-built fills; the first cluster pass fails after the fills were stored."""
    started(desk)
    three_buys(desk, desk.ts + 10)

    def broken(self: WhaleTracker) -> list[Any]:
        raise RuntimeError("cut short")

    monkeypatch.setattr(WhaleTracker, "_discover", broken)
    with pytest.raises(RuntimeError):
        desk.run(after=150)
    monkeypatch.undo()
    assert len(desk.rows()) == 3 and desk.signals() == []
    stats = desk.run(after=60)  # nothing new arrives, yet the stored buys are searched
    assert stats.signals == 1 and len(desk.signals()) == 1


def test_a_later_cluster_on_the_same_outcome_gets_its_own_key(desk):
    """Hand-built fills: the same three wallets buy again after the first cluster closed."""
    started(desk)
    first = desk.ts + 10
    three_buys(desk, first)
    desk.run(after=150)
    desk.run(after=850)
    desk.run(after=100)  # T0 + 1,100: the first cluster closed at T0 + 1,030
    assert desk.store.kv_get(KV_CLUSTERS)[f"{OPEN}:0:{first}"]["closed"] is True
    second = desk.ts + 10
    three_buys(desk, second)
    stats = desk.run(after=150)
    assert stats.signals == 1 and [s["key"] for s in desk.signals()] == [
        f"{OPEN}:0:{first}",
        f"{OPEN}:0:{second}",
    ]
    assert desk.signals()[1]["event_time"] == at(second)


def test_a_closed_cluster_is_never_touched_again(desk):
    """Hand-built fills: a late fill inside the window of a cluster appears after the cluster closed."""
    desk.service.board = board_of(A, B, C, D)
    started(desk)
    start = desk.ts + 10
    three_buys(desk, start)
    desk.run(after=150)
    desk.run(after=850)  # T0 + 1,000: still open, refreshed
    before = desk.signals()[0]
    late = fill(D, start + 890, shares="400")  # inside the window, first served after the close
    desk.service.add(late)
    stats = desk.run(after=60)  # T0 + 1,060: past anchor + window + 120 s
    (signal,) = desk.signals()
    assert signal["details"] == before["details"] and signal["amount_usd"] == before["amount_usd"]
    assert desk.store.kv_get(KV_CLUSTERS)[before["key"]]["closed"] is True
    stored = desk.rows(address=D)[0]
    assert "cluster" not in stored["details"] and stored["kill_reason"] == "pm_no_cluster"
    assert stats.scanned == 1 and stats.kill_reasons == {"pm_no_cluster": 1}


def test_a_cluster_that_falls_below_the_minimum_keeps_its_signal_with_the_new_numbers(desk):
    """Hand-built fills: C sells 150 of its 200 shares inside the window one run later."""
    started(desk)
    three_buys(desk, desk.ts + 10)
    desk.run(after=150)
    desk.service.add(fill(C, desk.ts + 20, side="SELL", shares="150"))
    stats = desk.run(after=60)
    (signal,) = desk.signals()
    assert signal["details"]["wallet_count"] == 2 and signal["details"]["min_wallets"] == 3
    assert signal["actor"] == "2 of 3 tracked wallets" and signal["rescore"] == 1 and stats.signals == 0
    buys = {row["address"]: row for row in desk.rows(side="BUY")}
    assert (buys[A]["disposition"], buys[C]["kill_reason"]) == (KEPT, "pm_dust")
    assert desk.rows(side="SELL")[0]["kill_reason"] == "pm_not_buy"
    score = score_signal(signal, Evidence(), load_rubric())
    assert next(c.points for c in score.components if c.code == "dissolved") == -100


# --- dispositions (rule C) -------------------------------------------------------------------------
def test_every_row_has_one_disposition_and_the_funnel_adds_up(desk):
    """Hand-built fills: a history fill, a cluster with dust, a sell and a combination position (its
    token and 62-digit condition id copied from dataapi_trades_condition_combo_5.json)."""
    desk.service.board = board_of(A, B, C, D)
    desk.service.add(fill(A, T0S - 100, token=CLOSED_YES, condition=CLOSED))  # history
    started(desk)
    start = desk.ts + 10
    three_buys(desk, start)
    combo = {
        "token": COMBO_TOKEN,
        "condition": COMBO,
        "index": 999,
        "outcome": "",
        "slug": "",
        "event_slug": "",
    }
    desk.service.add(
        fill(D, start + 30, shares="100"),  # 55 dollars: dust
        fill(A, start + 40, side="SELL", shares="10"),  # A still counts: 190 shares, 104.50 dollars
        fill(B, start + 50, **combo),
    )
    stats = desk.run(after=150)
    rows = desk.rows()
    assert all(row["disposition"] in (KEPT, KILLED, ERROR) for row in rows)
    assert all((row["disposition"] == KILLED) == (row["kill_reason"] is not None) for row in rows)
    live = [row for row in rows if not row["is_backfill"]]
    assert Counter(row["kill_reason"] or row["disposition"] for row in live) == {
        KEPT: 3,
        "pm_dust": 1,
        "pm_not_buy": 1,
        "pm_excluded_market": 1,
    }
    funnel = desk.store.funnel()["by_source"]["polymarket"]
    assert funnel["scanned"] == len(live) == stats.scanned == 6
    assert funnel[KEPT] + funnel[KILLED] + funnel[ERROR] == funnel["scanned"]
    assert funnel["reasons"] == {"pm_dust": 1, "pm_not_buy": 1, "pm_excluded_market": 1} == stats.kill_reasons
    assert (stats.kept, stats.killed) == (3, 3)
    assert desk.store.history_counts()["by_source"]["polymarket"] == 1  # outside the funnel
    (combination,) = desk.rows(condition_id=COMBO)
    assert combination["outcome_index"] is None and combination["kill_reason"] == "pm_excluded_market"


@pytest.mark.parametrize(
    ("case", "reason", "why"),
    [
        ("closed", "pm_resolved", "the market is closed"),
        ("recurring", "pm_excluded_market", "a recurring intraday market (every 900 s)"),
        ("ending", "pm_excluded_market", "within one window of the completing fill"),
    ],
)
def test_a_rejected_market_kills_the_cluster_rows_and_emits_nothing(desk, case, reason, why):
    """Raw fixtures: the closed market (Gamma capture) and the 15-minute up/down market (synthetic
    capture). Hand-built: the open market with its end date 300 s after the completing fill."""
    started(desk)
    start = desk.ts + 10
    trade = {
        "closed": {"token": CLOSED_YES, "condition": CLOSED},
        "recurring": {
            "token": UPDOWN_UP,
            "condition": UPDOWN,
            "index": int(UPDOWN_UP) & 0xFF,
            "outcome": "Up",
        },
        "ending": {},
    }[case]
    if case == "ending":
        desk.service.markets[OPEN] = dict(desk.service.markets[OPEN], endDate=at(start + 120 + 300))
    three_buys(desk, start, **trade)
    stats = desk.run(after=150)
    assert desk.signals() == [] and stats.signals == 0 and stats.kill_reasons == {reason: 3}
    assert all(why in row["details"]["cluster_note"] for row in desk.rows())
    (record,) = desk.store.kv_get(KV_CLUSTERS).values()
    assert record["state"] == "rejected" and record["rejection"]["code"] == reason
    desk.run(after=60)
    assert desk.service.count["gamma"] == 1  # decided once: not asked again


# --- on-chain confirmation (rule F) ----------------------------------------------------------------
def test_confirmed_fills_give_a_verified_signal_with_on_chain_amounts_and_taker_flags(
    settings, store, service
):
    """Raw fixtures: the rank-4 wallet's taker fill (row 13 of dataapi_activity_rank4_active_100.json)
    and the receipt of its transaction (log 513). Hand-built: two more wallets buying the same token,
    their receipts constructed from the raw one (B's as a maker order), and the market of that
    condition (the raw open market with condition id and slug changed)."""
    row13 = load("dataapi_activity_rank4_active_100.json")["data"][13]
    assert (row13["proxy_wallet"], row13["side"]) == (RANK4, "BUY")
    service.markets = {
        row13["condition_id"]: dict(
            raw_markets()[OPEN], conditionId=row13["condition_id"], slug=row13["slug"]
        )
    }
    service.board = board_of(RANK4, A, B)
    settings.whale_active_days = 0  # confirmation stays on: the default keyless node
    same = {k: row13[k] for k in ("outcome", "slug", "event_slug")}
    same.update(token=row13["token_id"], condition=row13["condition_id"], index=row13["outcome_index"])
    others = [
        fill(A, row13["timestamp"] + 60, **same),
        fill(B, row13["timestamp"] + 120, shares="300", price="0.5", **same),
    ]
    service.receipts = {
        row13["transaction_hash"]: RAW_RECEIPT,
        others[0]["transaction_hash"]: receipt(others[0]),
        others[1]["transaction_hash"]: receipt(others[1], taker=False),
    }
    desk = Desk(
        settings, store, service, start=datetime.fromtimestamp(row13["timestamp"] - 100, timezone.utc)
    )
    desk.run()
    service.add(row13, *others)
    stats = desk.run(after=230)
    desk.close()
    (signal,) = desk.signals()
    details = signal["details"]
    assert stats.signals == 1 and stats.errors == 0 and service.count["rpc"] == 1
    assert details["onchain_verified"] is True and details["onchain_reason"] == "all 3 fill(s) found on chain"
    assert [(w["address"], w["taker"]) for w in details["wallets"]] == [(RANK4, True), (A, True), (B, False)]
    # The exact on-chain dollars of log 513 (333.76) replace the served size x price (333.7599998...).
    assert details["wallets"][0]["usd"] == 333.76 and details["wallets"][0]["shares"] == float(row13["size"])
    onchain = desk.rows(address=RANK4)[0]["details"]["onchain"]
    assert (onchain["verdict"], onchain["log_index"], onchain["usd"], onchain["exchange"]) == (
        True,
        513,
        "333.76",
        "CTF Exchange",
    )
    assert [row["disposition"] for row in desk.rows()] == [KEPT] * 3


@pytest.mark.parametrize("node", ["no receipt yet", "unavailable"])
def test_fills_that_cannot_be_checked_leave_the_signal_unconfirmed_until_they_can(desk, node):
    """Hand-built fills; the node first does not know their transactions (or answers 503), then
    serves receipts constructed from the raw taker receipt."""
    desk.settings.polygon_rpc_url = ""  # the default keyless node
    started(desk)
    rows = three_buys(desk, desk.ts + 10)
    if node == "unavailable":
        desk.service.rpc_status = 503
    first = desk.run(after=150)
    (signal,) = desk.signals()
    assert first.signals == 1 and first.errors == 0 and signal["details"]["onchain_verified"] is None
    assert all("onchain" not in row["details"] for row in desk.rows())  # nothing is stored for "not checked"
    desk.service.rpc_status = 200
    desk.service.receipts = {row["transaction_hash"]: receipt(row) for row in rows}
    second = desk.run(after=60)
    (signal,) = desk.signals()
    assert second.signals == 0 and signal["rescore"] == 1 and signal["details"]["onchain_verified"] is True
    assert [w["taker"] for w in signal["details"]["wallets"]] == [True, True, True]
    desk.run(after=60)
    assert desk.service.count["rpc"] == 2  # matched transactions are not asked again


def test_with_confirmation_switched_off_nothing_is_sent_to_a_node(desk):
    """Hand-built fills; POLYGON_RPC_URL=none (the desk fixture)."""
    started(desk)
    three_buys(desk, desk.ts + 10)
    desk.run(after=150)
    details = desk.signals()[0]["details"]
    assert desk.service.count["rpc"] == 0 and details["onchain_verified"] is None
    assert details["onchain_reason"] == "confirmation is switched off"


def test_a_cluster_the_chain_contradicts_is_not_emitted_until_the_chain_agrees(desk):
    """Hand-built fills; receipts constructed from the raw taker receipt, B's first with 190 shares."""
    desk.settings.polygon_rpc_url = ""
    started(desk)
    rows = three_buys(desk, desk.ts + 10)
    desk.service.receipts = {row["transaction_hash"]: receipt(row) for row in rows}
    desk.service.receipts[rows[1]["transaction_hash"]] = receipt(rows[1], shares="190")
    stats = desk.run(after=150)
    assert desk.signals() == [] and (stats.signals, stats.errors, stats.killed, stats.kept) == (0, 1, 0, 0)
    assert [row["disposition"] for row in desk.rows()] == [ERROR] * 3
    assert all(
        "not emitted: the chain contradicts 1 of 3 fill(s)" in r["details"]["cluster_note"]
        for r in desk.rows()
    )
    assert desk.rows(address=B)[0]["details"]["onchain"]["verdict"] is False
    assert desk.store.funnel()["by_source"]["polymarket"][ERROR] == 3

    desk.service.receipts[rows[1]["transaction_hash"]] = receipt(rows[1])  # checked again while open
    again = desk.run(after=60)
    assert (
        again.signals == 1 and again.kept == 3 and [row["disposition"] for row in desk.rows()] == [KEPT] * 3
    )
    assert desk.signals()[0]["details"]["onchain_verified"] is True
    assert all(row["details"]["cluster_note"] is None for row in desk.rows())


# --- history ---------------------------------------------------------------------------------------
def test_a_cluster_completed_by_history_rows_is_a_history_signal_that_brief_never_sees(desk, capsys):
    """Hand-built fills already there at the first (cold) poll; the real CONVERGENCE and BRIEF run
    after it (console delivery, as in tests/test_brief_bot.py)."""
    three_buys(desk, T0S - 400)
    stats = desk.run()
    (signal,) = desk.signals()
    assert signal["is_backfill"] == 1 and stats.signals == 1 and stats.scanned == 0
    assert all(row["is_backfill"] == 1 and row["disposition"] == KEPT for row in desk.rows())
    assert desk.store.funnel()["by_source"]["polymarket"]["scanned"] == 0
    assert desk.store.history_counts()["signals"] == 1
    run(Convergence(desk.ctx).run_once())
    assert desk.store.get_signal(signal["id"])["kill_reason"] == "stale_at_first_sight"
    brief = Brief(desk.ctx)
    assert brief.pending() == 0
    run(brief.run_once())
    assert desk.store.recent_alerts() == [] and capsys.readouterr().out == ""


# --- scoring and the brief -------------------------------------------------------------------------
def test_the_real_scorer_and_brief_read_the_signal_without_a_missing_field(desk):
    """Hand-built fills; raw fixtures: the open market and the CLOB book (asset_id set to Yes)."""
    desk.service.books[YES] = dict(load("clob_book_binary_yes.json"), asset_id=YES)
    started(desk)
    three_buys(desk, desk.ts + 10)
    desk.run(after=150)
    row = desk.signals()[0]
    score = score_signal(row, Evidence(), load_rubric())
    assert {c.code for c in score.components} >= {"base", "tight", "rank", "price_room"}
    row.update(score=score.total, score_detail=score.to_dict())
    lines = build_brief(row).split("\n")
    assert len(lines) == 5
    assert lines[0].startswith("**WHALE CLUSTER · BUY Yes**")
    roster = ", ".join(f"#{rank} {short_address(w)}" for rank, w in enumerate((A, B, C), start=1))
    assert lines[1] == f"WHO: 3 of the 3 tracked wallets in {duration(120)}: {roster}"
    assert "$330 net buying - 600 shares @ 0.550 avg; now 0.096 bid / 0.097 ask" in lines[2]
    assert "fills not confirmed on chain" in lines[4]


# --- the bot surface (rule H) ----------------------------------------------------------------------
def test_run_stats_count_requests_and_the_note_says_what_happened(desk):
    """Hand-built fills: a cluster, a dust buy and a sell in one run."""
    desk.service.board = board_of(A, B, C, D)
    first = started(desk)
    assert first.requests == 1 + 4 == sum(desk.service.count.values())  # the board, then one poll each
    assert first.note.startswith("list rebuilt: 4 of 50 wallets from 4 of 4 rows of the all profit board")
    assert "polled 4 of 4 wallets: 0 new fills (0 live, 0 history)" in first.note
    start = desk.ts + 10
    three_buys(desk, start)
    desk.service.add(fill(D, start + 30, shares="100"), fill(D, start + 40, side="SELL", shares="10"))
    before = sum(desk.service.count.values())
    stats = desk.run(after=150)
    assert stats.requests == sum(desk.service.count.values()) - before == 4 + 1 + 1  # polls, Gamma, book
    assert (stats.scanned, stats.kept, stats.killed, stats.signals, stats.errors, stats.unparsed) == (
        5,
        3,
        2,
        1,
        0,
        0,
    )
    assert stats.kill_reasons == {"pm_dust": 1, "pm_not_buy": 1}
    assert stats.note == (
        "polled 4 of 4 wallets: 5 new fills (5 live, 0 history); clusters: 1 open, 1 new signal, 0 refreshed"
    )


def test_rounds_are_at_least_30_seconds_apart(desk):
    """Hand-built board; WHALE_POLL_SECONDS 10 (its minimum)."""
    desk.settings.whale_poll_seconds = 10
    assert desk.bot.interval() == 30.0 and desk.bot.enabled() == (True, "")
    started(desk)
    early = desk.run(after=20)
    assert early.note == "skipped: the last round began 20 s ago (at most two per minute)"
    assert early.requests == 0 and len(desk.service.polls) == 3
    desk.run(after=10)
    assert len(desk.service.polls) == 6
    desk.settings.whale_poll_seconds = 90
    assert desk.bot.interval() == 90.0


def test_describe_names_what_is_watched_and_the_last_build(desk):
    """Hand-built board of three wallets."""
    assert desk.bot.describe()["build_summary"] == "not built yet"
    started(desk)
    info = desk.bot.describe()
    assert info["watches"].startswith("the first 50 wallets of the all profit board that trade")
    assert "earn at least 0.02 dollars per share traded" in info["watches"]
    assert (
        "a cluster is 3 or more of them net buying one outcome for at least 100 dollars each within 900 s"
        in info["watches"]
    )
    assert (info["tracked"], info["open_clusters"], info["onchain_confirmation"]) == (3, 0, "off")
    assert info["build"]["skipped"] == NO_SKIPS and info["build"]["board_ran_out"] is True
    assert info["build_summary"].startswith("3 of 50 wallets from 3 of 3 rows of the all profit board")
    assert (info["poll_seconds"], info["refresh_seconds"], info["window_seconds"]) == (60.0, 3600.0, 900.0)


def test_doctor_checks_the_source_the_board_the_node_and_the_build_without_writing(desk):
    """Raw fixtures: dataapi_status.json (lag 3 s) and the all-time board; the node is hand-built."""
    desk.service.board_text = (POLY / "dataapi_leaderboard_all_pnl_top50.json").read_text(encoding="utf-8")
    checks = run(desk.bot.doctor())
    assert [(c.name, c.ok) for c in checks] == [
        ("Polymarket Data API", True),
        ("leaderboard", True),
        ("on-chain confirmation", None),
        ("tracked list", None),
    ]
    assert checks[0].detail == "serving 3 s behind the chain"
    assert checks[1].detail == (
        "all profit board answered: first 50 rows, 0 zero-volume artefacts, "
        "13 below the profit-per-share minimum"
    )
    assert checks[2].detail.startswith("off (POLYGON_RPC_URL=none)") and checks[3].detail == "not built yet"
    assert desk.service.count["rpc"] == 0 and desk.service.count["probe"] == 0
    assert desk.signals() == [] and desk.store.query("SELECT key FROM kv WHERE key LIKE 'whales:%'") == []

    desk.settings.polygon_rpc_url = ""  # the default keyless node
    desk.run()  # the list: the 37 wallets of the board that are not below the minimum
    checks = run(desk.bot.doctor())
    head = int(RAW_RECEIPT["blockNumber"], 16)  # the hand-built node answers the raw receipt's block
    assert (checks[2].ok, checks[2].detail) == (
        True,
        f"polygon-bor-rpc.publicnode.com answers: block {head:,}",
    )
    assert checks[3].ok is True and checks[3].detail.startswith("37 of 50 wallets from 50 of 50 rows")
    desk.service.rpc_status = 503
    checks = run(desk.bot.doctor())
    assert checks[2].ok is False and "polygon-bor-rpc.publicnode.com" in checks[2].detail
