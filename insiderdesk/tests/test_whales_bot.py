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
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.utils import format_datetime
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
    build_summary,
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
    ``pages`` replaces that answer with a raw page. With ``unreachable`` set, no Data API request
    gets an HTTP answer (the connection fails). The activity probe (``sort_direction=DESC``)
    answers ``probe_status[wallet]`` when set, else ``probe[wallet]`` when set, else the wallet's
    newest TRADE row. Gamma answers ``markets``
    (every raw capture by default); the CLOB answers ``books`` or the documented 404; the node
    answers ``receipts`` (``None`` for a transaction it does not know). Every Data API answer
    carries a ``Date`` header on the Data API's clock, which is block time: the desk's clock
    (``clock``, set by :class:`Desk`) less ``skew``, the seconds the desk's clock runs ahead. With
    ``age`` set, every Data API answer is a CDN copy made ``age`` seconds before its ``Date`` (the
    ``Age`` header), and a poll holds no row newer than that. With ``lag`` set, the Data API serves
    ``lag`` seconds behind the chain: no answer (poll or probe) holds a row younger than that, and
    ``/v2/status`` reports it as ``serving.lag_seconds``."""

    def __init__(self) -> None:
        self.board: list[dict[str, Any]] = []
        self.board_text: str | None = None
        self.board_status = 200
        self.trades: dict[str, list[dict[str, Any]]] = {}
        self.pages: dict[str, str] = {}
        self.probe: dict[str, str] = {}
        self.probe_status: dict[str, int] = {}
        self.poll_status: dict[str, int] = {}
        self.token_rows: list[dict[str, Any]] = []
        self.markets = raw_markets()
        self.gamma_status = 200
        self.books: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any] | None] = {}
        self.rpc_status = 200
        self.unreachable = False
        self.clock: Clock | None = None
        self.skew = 0
        self.age = 0
        self.lag = 0
        self.polls: list[tuple[str, int]] = []
        self.probes: list[str] = []
        self.count: Counter[str] = Counter()

    def add(self, *rows: dict[str, Any]) -> None:
        for row in rows:
            self.trades.setdefault(row["proxy_wallet"], []).append(row)

    def install(self, mock: respx.MockRouter) -> None:
        mock.get(pm.DATA_API + "/leaderboard").mock(side_effect=self._dated(self._board))
        mock.get(pm.DATA_API + "/activity").mock(side_effect=self._dated(self._activity))
        mock.get(pm.DATA_API + "/tokens").mock(side_effect=self._dated(self._tokens))
        mock.get(pm.DATA_API + "/status").mock(side_effect=self._dated(self._status))
        mock.get(pm.GAMMA_API + "/markets/keyset").mock(side_effect=self._gamma)
        mock.get(pm.CLOB_API + "/book").mock(side_effect=self._book)
        mock.post(DEFAULT_RPC_URL).mock(side_effect=self._rpc)

    def _dated(
        self, answer: Callable[[httpx.Request], httpx.Response]
    ) -> Callable[[httpx.Request], httpx.Response]:
        def dated(request: httpx.Request) -> httpx.Response:
            response = answer(request)
            if self.clock is not None:
                moment = self.clock.now - timedelta(seconds=self.skew)
                response.headers["date"] = format_datetime(moment, usegmt=True)
            if self.age:
                response.headers["age"] = str(self.age)
            return response

        return dated

    def _reach(self, request: httpx.Request) -> None:
        if self.unreachable:
            raise httpx.ConnectError("All connection attempts failed", request=request)

    def _board(self, request: httpx.Request) -> httpx.Response:
        self._reach(request)
        self.count["board"] += 1
        if self.board_status != 200:
            return httpx.Response(self.board_status, text="board unavailable")
        if self.board_text is not None:
            return httpx.Response(200, text=self.board_text)
        return page(self.board[: int(request.url.params["limit"])])

    def _activity(self, request: httpx.Request) -> httpx.Response:
        self._reach(request)
        params = request.url.params
        wallet = params["user"]
        if params.get("sort_direction") == "DESC":
            self.count["probe"] += 1
            self.probes.append(wallet)
            if self.probe_status.get(wallet, 200) != 200:
                return httpx.Response(self.probe_status[wallet], text="not now")
            if wallet in self.probe:
                return httpx.Response(200, text=self.probe[wallet])
            rows = sorted(self._held(self._typed(wallet, params)), key=lambda r: r["timestamp"], reverse=True)
            return page(rows[: int(params["limit"])])
        self.count["poll"] += 1
        start = int(params["start"])
        self.polls.append((wallet, start))
        status = self.poll_status.get(wallet, 200)
        if status != 200:
            return httpx.Response(status, text="not now")
        if wallet in self.pages:
            return httpx.Response(200, text=self.pages[wallet])
        rows = [row for row in self._held(self._typed(wallet, params)) if row["timestamp"] >= start]
        return page(sorted(rows, key=lambda row: row["timestamp"]))

    def _held(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The rows the answer holds: none younger than the moment its copy was made (``skew``,
        ``age``) less the serving lag (``lag``)."""
        if self.clock is None:
            return rows
        made = int(self.clock.now.timestamp()) - self.skew - self.age - self.lag
        return [row for row in rows if row["timestamp"] <= made]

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
        self._reach(request)
        self.count["status"] += 1
        if not self.lag:
            return httpx.Response(200, text=(POLY / "dataapi_status.json").read_text(encoding="utf-8"))
        body = load("dataapi_status.json")
        body["data"]["serving"]["lag_seconds"] = self.lag
        return httpx.Response(200, text=dumps(body))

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
        service.clock = self.clock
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
ALARM = "have failed for more than a day"  # tracked wallets whose probes keep failing (R4W-02)


def doctor(desk: Desk) -> dict[str, Any]:
    return {check.name: check for check in run(desk.bot.doctor())}


def panel_problems(desk: Desk) -> list[str]:
    """The problems the bots panel shows in red for the Data API (none when it shows none)."""
    sources = desk.bot.describe().get("sources") or {}
    return sources["polymarket"]["state"]["problems"] if sources else []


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


def test_a_failed_probe_keeps_a_wallet_of_the_last_list_only_while_the_failure_says_nothing():
    """Hand-built answers (R3W-10, R3W-11): ``standing`` is the last list, ``failed`` the probes that
    failed in this refresh. A failed probe says nothing about its wallet, whatever a stale answer
    says (here: a last trade 31 days ago). A wallet of the last list is kept, undecided, with the
    newest trade that list knew of, when its probe failed on a row the parser cannot read (a format
    change) or while a successful answer of the last week is cached; one whose probe failed on an
    HTTP error with no such answer is skipped as activity unknown. A wallet not on the last list is
    still decided by its stale answer, and with no answer it is skipped."""
    rows = [
        pm.BoardRow(rank=i + 1, address=w, pnl=Decimal(50), volume=Decimal(1000))
        for i, w in enumerate((A, B, C, D, E))
    ]
    rules = ListRules("all", 10, 0.02, 30)
    stale = Probe(asked_at=iso(T0 - timedelta(days=6)), last_trade_at=iso(T0 - timedelta(days=31)))
    unreadable = Probe(
        asked_at=iso(T0), failed="the newest row could not be read (unknown_field)", unreadable=True
    )
    http = Probe(asked_at=iso(T0), failed="HTTP 404")
    last = iso(T0 - timedelta(days=25))
    standing = dict.fromkeys((A, B, C), last)
    answers = {A: stale, B: stale, D: stale}
    failed = {A: unreadable, B: http, C: http, D: http, E: unreadable}
    walk = select_tracked(rows, answers, rules, T0, can_probe=True, standing=standing, failed=failed)
    assert walk.need_probe is None  # a wallet that failed in this refresh is not asked again
    assert [(w.address, w.last_trade_at) for w in walk.tracked] == [(A, last), (B, last)]
    assert (walk.undecided_kept, walk.stale_answers) == (2, 1)
    assert walk.skipped == {**NO_SKIPS, "activity_unknown": 2, "dormant": 1}  # C and E; D
    plain = select_tracked(rows, answers, rules, T0, can_probe=False, standing=standing)
    assert plain.tracked == () and plain.skipped["dormant"] == 3  # no failure: the answers decide
    gone = select_tracked(rows, answers, rules, T0, can_probe=False, failed=failed)
    assert gone.tracked == () and gone.skipped == {**NO_SKIPS, "activity_unknown": 2, "dormant": 3}
    # A failed answer handed in as an answer is such a failure (no stale answer behind it).
    assert select_tracked(rows[:1], {A: http}, rules, T0, can_probe=False, standing=standing).tracked == ()
    kept = select_tracked(rows[:1], {A: unreadable}, rules, T0, can_probe=False, standing=standing)
    assert kept.undecided_kept == 1


def test_a_listed_wallet_whose_probe_fails_with_no_answer_left_is_decided_on_its_own_polls():
    """Hand-built answers (R4W-02): ``own`` is what the desk's own data shows of a wallet, the newest
    trade it knows of, as of its last successful poll. For a wallet of the last list whose probe
    failed for want of an answer and whose last good answer is gone, it decides as an answer would:
    A traded two hours ago and stays, with that trade; B last traded 31 days ago and is dormant; C
    has no such data and is skipped as activity unknown. D's probe failed on a row the parser cannot
    read: D is kept, undecided, whatever its polls say. A wallet not on the last list, or one whose
    last good answer is still cached, is not decided on its polls."""
    rows = [
        pm.BoardRow(rank=i + 1, address=w, pnl=Decimal(50), volume=Decimal(1000))
        for i, w in enumerate((A, B, C, D))
    ]
    rules = ListRules("all", 10, 0.02, 30)
    http = Probe(asked_at=iso(T0), failed="HTTP 504")
    odd = Probe(asked_at=iso(T0), failed="the newest row could not be read (bad_price)", unreadable=True)
    polled = iso(T0 - timedelta(minutes=1))
    recent, old = iso(T0 - timedelta(hours=2)), iso(T0 - timedelta(days=31))
    own = {A: Probe(polled, recent), B: Probe(polled, old), D: Probe(polled, recent)}
    last = iso(T0 - timedelta(days=25))
    standing = dict.fromkeys((A, B, C, D), last)
    failed = {A: http, B: http, C: http, D: odd}
    walk = select_tracked(rows, {}, rules, T0, can_probe=True, standing=standing, failed=failed, own=own)
    assert [(w.address, w.last_trade_at) for w in walk.tracked] == [(A, recent), (D, last)]
    assert walk.skipped == {**NO_SKIPS, "dormant": 1, "activity_unknown": 1}  # B; C
    assert (walk.decided_on_polls, walk.failing, walk.stale_answers) == (1, (A,), 0)
    assert (walk.undecided_kept, walk.unreadable_kept, walk.unreadable_skipped) == (1, 1, 0)
    gone = select_tracked(rows, {}, rules, T0, can_probe=False, failed=failed, own=own)
    assert gone.tracked == () and gone.skipped["activity_unknown"] == 4 and gone.unreadable_skipped == 1
    cached = {A: Probe(asked_at=iso(T0 - timedelta(days=6)), last_trade_at=old)}
    kept = select_tracked(
        rows[:2], cached, rules, T0, can_probe=False, standing=standing, failed=failed, own=own
    )
    assert [(w.address, w.last_trade_at) for w in kept.tracked] == [(A, last)]  # B: dormant by its polls
    assert (kept.undecided_kept, kept.decided_on_polls, kept.failing) == (1, 0, (A,))


def test_a_listed_wallet_the_probe_budget_leaves_unasked_is_decided_on_its_own_polls():
    """Hand-built answers (R7W-02): A is on the last list, its last good answer is gone, and the probe
    budget of the refresh is spent (``can_probe`` false), so A is not asked: its own polls decide, as
    for a wallet whose probe failed for want of an answer. A traded two hours ago and stays, with
    that trade; its probe did not fail, so it is not counted as failing. Without such polls, A is
    skipped as not probed (before, it was skipped so even with them)."""
    rows = [pm.BoardRow(rank=1, address=A, pnl=Decimal(50), volume=Decimal(1000))]
    rules = ListRules("all", 10, 0.02, 30)
    recent = iso(T0 - timedelta(hours=2))
    own = {A: Probe(iso(T0 - timedelta(minutes=1)), recent)}
    standing = {A: iso(T0 - timedelta(days=25))}
    walk = select_tracked(rows, {}, rules, T0, can_probe=False, standing=standing, own=own)
    assert [(w.address, w.last_trade_at) for w in walk.tracked] == [(A, recent)]
    assert (walk.decided_on_polls, walk.failing, walk.skipped) == (1, (), NO_SKIPS)
    alone = select_tracked(rows, {}, rules, T0, can_probe=False, standing=standing)
    assert alone.tracked == () and alone.skipped == {**NO_SKIPS, "not_probed": 1}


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


CHANGED = "the activity format has changed since 2026-12-13"
FRESH_FIELDS = (
    "3 activity rows recorded in the last day with fields that the format of 2026-12-13 does not have: "
    "the feed has changed, and such rows stay unread until the parser knows the fields"
)


def test_unreadable_probe_answers_keep_the_last_list_and_are_recorded_once(settings, store, service):
    """Hand-built (OPS-5): the list is built on readable probe answers; then every new row carries a
    field the format of 2026-12-13 does not have. Eight days later the cached answers have expired
    and the newest row of each wallet cannot be read. An answer the desk cannot read says nothing
    about a wallet, so the last list is kept, not emptied; each row is recorded once, under the key
    a poll gives it (the cold polls of the same run read the rows again), no fill is stored from it,
    and the run note, the bots panel and the doctor say that the format has changed. The next try
    is the hourly refresh, with no more probes than rule A allows."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - 2 * DAY) for w in (A, B, C)))
    desk = Desk(settings, store, service)
    desk.run()
    later = T0S + 8 * DAY
    service.add(*(fill(w, later - 100 + 10 * i, settlement_id=f"s{i}") for i, w in enumerate((A, B, C))))
    stats = desk.run(after=8 * DAY)
    build = store.kv_get(KV_BUILD)
    assert [w["address"] for w in store.tracked_whales()] == [A, B, C]
    assert [w["details"]["last_trade_at"] for w in store.tracked_whales()] == [at(T0S - 2 * DAY)] * 3
    assert (build["tracked"], build["kept_undecided"], build["skipped"]) == (3, 3, NO_SKIPS)
    assert build["probes"] == {
        "asked": 3,
        "failed": 3,
        "budget": 60,
        "stale_answers": 0,
        "unreadable": {"unknown_field": 3},
    }
    assert (service.count["board"], service.count["probe"]) == (2, 6) and stats.errors == 3
    assert desk.bot.describe()["unreadable_history_rows"] == {"unknown_field": 3}  # the polls were cold
    assert store.scalar("SELECT COUNT(*) FROM unreadable_rows") == 3 and desk.rows() == []
    reading = f"3 probe answers with a newest row this desk cannot read (unknown_field 3): {CHANGED}"
    assert f"{reading}; 3 wallets of the last list kept, undecided" in stats.note
    assert "3 unreadable history rows recorded" in stats.note and "no wallet to poll" not in stats.note
    assert desk.bot.describe()["sources"] == {
        "polymarket": {
            "label": "Polymarket Data API",
            "enabled": True,
            "state": {
                "problems": [
                    "the activity probes of the last list build answered 3 rows this desk cannot read "
                    f"(unknown_field 3): {CHANGED}; 3 wallets of the last list kept, undecided",
                    FRESH_FIELDS,
                ]
            },
        }
    }
    desk.run(after=60)  # within the hour: no board, no probe
    assert (service.count["board"], service.count["probe"]) == (2, 6)
    desk.run(after=3600)
    assert (service.count["board"], service.count["probe"]) == (3, 9)  # asked again: never cached
    assert [w["address"] for w in store.tracked_whales()] == [A, B, C]
    assert store.scalar("SELECT COUNT(*) FROM unreadable_rows") == 3
    checks = {check.name: check for check in run(desk.bot.doctor())}
    desk.close()
    assert checks["tracked list"].ok is False and reading in checks["tracked list"].detail
    assert checks["activity rows"].ok is False and checks["activity rows"].detail.startswith(
        "3 unreadable rows recorded: 3 history, outside it (unknown_field 3); 3 of them, in the last day"
    )


def test_a_row_a_probe_could_not_read_is_not_counted_again_by_a_poll(desk):
    """Hand-built (OPS-5): A, B and C are polled warm (WHALE_ACTIVE_DAYS 0); then the newest row of
    each carries a field the format of 2026-12-13 does not have, and WHALE_ACTIVE_DAYS becomes 30,
    which rebuilds the list at once with one probe per wallet. The wallets stay on the list. Each
    probe's row is young and its wallet polled warm, so the probe records it as a live unreadable
    row, counted in the funnel by this run although every poll of the run fails. The next run's
    polls read the same rows and count none of them again: the probe used the key a poll uses."""
    started(desk)
    t = desk.ts
    desk.service.add(*(fill(w, t + 10 + 10 * i, settlement_id=f"s{i}") for i, w in enumerate((A, B, C))))
    desk.settings.whale_active_days = 30
    desk.service.poll_status.update(dict.fromkeys((A, B, C), 500))
    first = desk.run(after=60)
    assert [w["address"] for w in desk.store.tracked_whales()] == [A, B, C]
    assert desk.store.kv_get(KV_BUILD)["kept_undecided"] == 3 and desk.service.count["probe"] == 3
    assert (first.scanned, first.unparsed, first.errors) == (3, 3, 6)  # 3 probes and 3 polls failed
    assert "3 unreadable rows counted" in first.note
    desk.service.poll_status.clear()
    second = desk.run(after=60)
    assert [wallet for wallet, _ in desk.service.polls[-3:]] == [A, B, C]
    assert (second.scanned, second.unparsed) == (0, 0) and "unreadable" not in second.note
    funnel = desk.store.funnel()["by_source"]["polymarket"]
    assert (funnel["scanned"], funnel["unparsed"]) == (3, 3) and desk.rows() == []
    assert desk.bot.describe()["unreadable_rows"] == {"unknown_field": 3}


def test_a_row_a_probe_could_not_read_older_than_the_window_is_history_for_a_warm_wallet(desk):
    """Hand-built (R3W-12): A, B and C are polled warm when WHALE_ACTIVE_DAYS becomes 30 and the list
    is rebuilt with probes. A's newest row, 2,000 s old, carries a field the format of 2026-12-13
    does not have: the probe records it once, as history, because it is older than the window
    (although A is polled warm); the funnel counts nothing. B and C traded a day ago."""
    started(desk)
    desk.service.add(fill(A, desk.ts + 120 - 2000, settlement_id="x"), fill(B, T0S - DAY), fill(C, T0S - DAY))
    desk.run(after=60)  # warm: the row is older than any poll reads
    desk.settings.whale_active_days = 30
    stats = desk.run(after=60)
    bad = desk.store.query("SELECT why, is_backfill FROM unreadable_rows")
    assert [(row["why"], row["is_backfill"]) for row in bad] == [("unknown_field", 1)]
    assert (stats.scanned, stats.unparsed) == (0, 0) and desk.service.count["probe"] == 3
    assert desk.store.kv_get(KV_BUILD)["kept_undecided"] == 1


def test_unreadable_probe_answers_on_the_first_run_track_nobody_and_say_why(settings, store, service):
    """Hand-built (OPS-5): a new desk. The newest row of A, B and C carries a field the format of
    2026-12-13 does not have; D has no trade at all. With no last list to keep, a wallet whose
    activity cannot be read is not tracked: the list is empty, the rows are recorded once, as
    history (no wallet was polled yet), and D is dormant (an empty answer is no unreadable row).
    The run note, the bots panel and the doctor say why the list is empty, and keep saying it until
    the next try, the hourly refresh with at most 60 probes (rule A): no board or probe before it."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C, D)
    service.add(*(fill(w, T0S - 100 + 10 * i, settlement_id=f"s{i}") for i, w in enumerate((A, B, C))))
    desk = Desk(settings, store, service)
    stats = desk.run()
    build = store.kv_get(KV_BUILD)
    assert store.tracked_whales() == [] and (build["tracked"], build["kept_undecided"]) == (0, 0)
    assert build["skipped"] == {**NO_SKIPS, "dormant": 1, "activity_unknown": 3} and build["complete"]
    assert build["probes"]["unreadable"] == {"unknown_field": 3} and stats.errors == 3
    assert desk.bot.describe()["unreadable_history_rows"] == {"unknown_field": 3}
    assert desk.bot.describe()["unreadable_rows"] == {} and stats.unparsed == 0
    reading = f"3 probe answers with a newest row this desk cannot read (unknown_field 3): {CHANGED}"
    empty = (
        "no wallet to poll: the tracked list is empty, and the last list build left out 3 candidates "
        "whose newest activity row this desk cannot read (unknown_field 3)"
    )
    assert reading in stats.note and empty in stats.note
    assert "3 unreadable history rows recorded" in stats.note
    assert desk.bot.describe()["sources"]["polymarket"]["state"]["problems"] == [
        "the activity probes of the last list build answered 3 rows this desk cannot read "
        f"(unknown_field 3): {CHANGED}; 3 candidates are not tracked until such rows can be read",
        FRESH_FIELDS,
    ]
    again = desk.run(after=60)
    assert again.note == empty and (service.count["board"], service.count["probe"]) == (1, 4)
    desk.run(after=3600 - 60)
    assert (service.count["board"], service.count["probe"]) == (2, 4 + 3)  # D's answer is cached
    assert store.scalar("SELECT COUNT(*) FROM unreadable_rows") == 3
    checks = {check.name: check for check in run(desk.bot.doctor())}
    desk.close()
    assert checks["tracked list"].ok is False and reading in checks["tracked list"].detail
    assert checks["activity rows"].ok is False


def test_one_odd_newest_row_among_a_full_list_is_information_not_a_problem(settings, store, service):
    """Hand-built (R3W-09): WHALE_TOP_N 3 and the board A, D, B, C. D's newest row has a price no
    fill can have; A, B and C traded a day ago. The list is full without D and the odd row is no
    format change: the run note and the doctor name it, but the doctor's check passes and the bots
    panel shows no problem (before, both raised the alarm for as long as D's row stayed odd)."""
    settings.polygon_rpc_url = "none"
    settings.whale_top_n = 3
    service.board = board_of(A, D, B, C)
    service.add(*(fill(w, T0S - DAY) for w in (A, B, C)), fill(D, T0S - DAY, price="1.7"))
    desk = Desk(settings, store, service)
    stats = desk.run()
    build = store.kv_get(KV_BUILD)
    checks = {check.name: check for check in run(desk.bot.doctor())}
    info = desk.bot.describe()
    desk.close()
    assert [w["address"] for w in store.tracked_whales()] == [A, B, C]
    assert build["probes"]["unreadable"] == {"bad_price": 1} and build["skipped"]["activity_unknown"] == 1
    reading = "1 probe answer with a newest row this desk cannot read (bad_price 1)"
    assert reading in stats.note and reading in checks["tracked list"].detail
    assert checks["tracked list"].ok is True and "sources" not in info


def test_an_empty_list_names_only_the_candidates_left_out_for_their_rows(settings, store, service):
    """Hand-built (R3W-09): A and B last traded 90 days ago (dormant); C's newest row carries a field
    the format of 2026-12-13 does not have. The list is empty, but only C was left out for its row,
    and the bots panel says so (before: "no wallet is tracked until such rows can be read")."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(fill(A, T0S - 90 * DAY), fill(B, T0S - 90 * DAY), fill(C, T0S - DAY, settlement_id="x"))
    desk = Desk(settings, store, service)
    desk.run()
    problems = desk.bot.describe()["sources"]["polymarket"]["state"]["problems"]
    desk.close()
    assert store.tracked_whales() == []
    assert problems[0] == (
        "the activity probes of the last list build answered 1 row this desk cannot read "
        f"(unknown_field 1): {CHANGED}; 1 candidate is not tracked until such rows can be read"
    )


def test_a_wallet_kept_for_an_http_error_is_not_blamed_on_an_odd_row(settings, store, service):
    """Hand-built (R4W-08): WHALE_TOP_N 3 and the list A, B, C. Two days later A's probe answers HTTP
    500 (A is kept: its last answer is cached), and D, ranked second now, has a newest row with a
    price no fill can have. The list is full without D, and A was kept for its HTTP error, not for
    D's row: the row costs nothing, so the doctor's check passes and the bots panel shows no problem
    (before, both blamed the row for the wallet kept)."""
    settings.polygon_rpc_url = "none"
    settings.whale_top_n = 3
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - 2 * DAY) for w in (A, B, C)))
    desk = Desk(settings, store, service)
    desk.run()
    service.board = board_of(A, D, B, C)
    service.add(fill(D, T0S + DAY, price="1.7"))
    service.probe_status[A] = 500
    stats = desk.run(after=2 * DAY)
    build = store.kv_get(KV_BUILD)
    checks, shown = doctor(desk), panel_problems(desk)
    desk.close()
    assert [w["address"] for w in store.tracked_whales()] == [A, B, C]
    reading = "1 probe answer with a newest row this desk cannot read (bad_price 1)"
    assert f"{reading}; 1 wallet of the last list kept, undecided" in stats.note
    assert checks["tracked list"].ok is True and shown == []
    assert (build["kept_undecided"], build["unreadable_kept"], build["unreadable_skipped"]) == (1, 0, 1)


def test_the_panel_names_only_the_candidates_left_out_for_their_rows(settings, store, service):
    """Hand-built (R4W-08): a new desk. A's probe answers HTTP 500 and B's newest row carries a field
    the format of 2026-12-13 does not have; C and D traded a day ago. A and B are both left out as
    activity unknown, but only B for its row: the bots panel names one candidate (before, two)."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C, D)
    service.add(fill(B, T0S - DAY, settlement_id="x"), fill(C, T0S - DAY), fill(D, T0S - DAY))
    service.probe_status[A] = 500
    desk = Desk(settings, store, service)
    desk.run()
    build = store.kv_get(KV_BUILD)
    shown = panel_problems(desk)
    desk.close()
    assert [w["address"] for w in store.tracked_whales()] == [C, D]
    assert shown[0] == (
        "the activity probes of the last list build answered 1 row this desk cannot read "
        f"(unknown_field 1): {CHANGED}; 1 candidate is not tracked until such rows can be read"
    )
    assert (build["skipped"]["activity_unknown"], build["unreadable_skipped"]) == (2, 1)


def test_the_panel_counts_only_the_wallets_kept_for_their_rows(settings, store, service):
    """Hand-built (R4W-08, R7W-04): WHALE_TOP_N 3 and the list A, B, C. Two days later A's newest row
    has a price no fill can have, B's probe answers HTTP 500 (B's last answer is cached), and D,
    ranked second now, has such a row too. A and B are both kept, undecided, but only A for its row,
    and D is left out for its: the bots panel names the one wallet kept for a row, not two."""
    settings.polygon_rpc_url = "none"
    settings.whale_top_n = 3
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - 2 * DAY) for w in (A, B, C)))
    desk = Desk(settings, store, service)
    desk.run()
    service.board = board_of(A, D, B, C)
    service.add(fill(A, T0S + DAY, price="1.7"), fill(D, T0S + DAY, price="1.7"))
    service.probe_status[B] = 500
    desk.run(after=2 * DAY)
    build = store.kv_get(KV_BUILD)
    shown = panel_problems(desk)
    desk.close()
    assert [w["address"] for w in store.tracked_whales()] == [A, B, C]
    assert (build["kept_undecided"], build["unreadable_kept"], build["unreadable_skipped"]) == (2, 1, 1)
    assert shown == [
        "the activity probes of the last list build answered 2 rows this desk cannot read (bad_price 2); "
        "1 wallet of the last list kept, undecided"
    ]


def test_a_field_the_format_does_not_have_is_a_problem_even_when_it_costs_the_list_nothing(
    settings, store, service
):
    """Hand-built (R3W-09, R4W-06): WHALE_TOP_N 3 and the board A, D, B, C. D's newest row carries a
    field the format of 2026-12-13 does not have; A, B and C traded a day ago. The list is full
    without D and no wallet was kept for the row, but a field the format does not have is a format
    change: the doctor's check fails and the bots panel says so."""
    settings.polygon_rpc_url = "none"
    settings.whale_top_n = 3
    service.board = board_of(A, D, B, C)
    service.add(*(fill(w, T0S - DAY) for w in (A, B, C)), fill(D, T0S - DAY, settlement_id="x"))
    desk = Desk(settings, store, service)
    desk.run()
    build = store.kv_get(KV_BUILD)
    checks, shown = doctor(desk), panel_problems(desk)
    desk.close()
    assert [w["address"] for w in store.tracked_whales()] == [A, B, C]
    assert checks["tracked list"].ok is False
    assert shown[0] == (
        "the activity probes of the last list build answered 1 row this desk cannot read "
        f"(unknown_field 1): {CHANGED}; 1 candidate is not tracked until such rows can be read"
    )
    assert (build["unreadable_kept"], build["unreadable_skipped"]) == (0, 1)


def test_a_wallet_kept_for_an_odd_row_is_a_problem_even_when_the_list_is_full(settings, store, service):
    """Hand-built (R3W-09, R4W-06): WHALE_TOP_N 3 and the list A, B, C. Two days later A's newest row
    has a price no fill can have, so its probe fails on that row and A is kept, undecided: the list
    is full only because it keeps a wallet it cannot decide. The doctor's check fails and the bots
    panel says so."""
    settings.polygon_rpc_url = "none"
    settings.whale_top_n = 3
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - 2 * DAY) for w in (A, B, C)))
    desk = Desk(settings, store, service)
    desk.run()
    service.add(fill(A, T0S + DAY, price="1.7"))
    desk.run(after=2 * DAY)
    build = store.kv_get(KV_BUILD)
    checks, shown = doctor(desk), panel_problems(desk)
    desk.close()
    assert [w["address"] for w in store.tracked_whales()] == [A, B, C]
    assert checks["tracked list"].ok is False
    assert shown == [
        "the activity probes of the last list build answered 1 row this desk cannot read (bad_price 1); "
        "1 wallet of the last list kept, undecided"
    ]
    assert (build["kept_undecided"], build["unreadable_kept"], build["unreadable_skipped"]) == (1, 1, 0)


def test_a_candidate_left_out_for_an_odd_row_is_a_problem_while_the_list_is_short(settings, store, service):
    """Hand-built (R3W-09, R4W-06): a new desk, WHALE_TOP_N 50 and the board A, B, C, D. A's newest
    row has a price no fill can have; B, C and D traded a day ago. A is left out for its row while
    the list is short of WHALE_TOP_N: the doctor's check fails and the bots panel says so (in a full
    list the same row is information, see above)."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C, D)
    service.add(fill(A, T0S - DAY, price="1.7"), *(fill(w, T0S - DAY) for w in (B, C, D)))
    desk = Desk(settings, store, service)
    desk.run()
    build = store.kv_get(KV_BUILD)
    checks, shown = doctor(desk), panel_problems(desk)
    desk.close()
    assert [w["address"] for w in store.tracked_whales()] == [B, C, D]
    assert checks["tracked list"].ok is False
    assert shown == [
        "the activity probes of the last list build answered 1 row this desk cannot read (bad_price 1); "
        "1 candidate is not tracked until such rows can be read"
    ]
    assert (build["kept_undecided"], build["unreadable_kept"], build["unreadable_skipped"]) == (0, 0, 1)


def test_a_stale_answer_does_not_drop_a_listed_wallet_whose_probe_fails(settings, store, service):
    """Hand-built (R3W-10): A last traded 25 days before the format changes, B and C a day before;
    then all three trade every day, each row with a field the format of 2026-12-13 does not have.
    Six days later A's cached answer (a last trade 31 days ago) is older than WHALE_ACTIVE_DAYS, but
    A's probe failed in this refresh, and a failed probe says nothing: A stays on the list with B and
    C, undecided (before, the stale answer dropped A as dormant). The answers stay cached."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(fill(A, T0S - 25 * DAY), fill(B, T0S - DAY), fill(C, T0S - DAY))
    desk = Desk(settings, store, service)
    desk.run()
    for day in range(1, 7):
        service.add(*(fill(w, T0S + day * DAY - 50, settlement_id=f"d{day}") for w in (A, B, C)))
    stats = desk.run(after=6 * DAY + 60)
    build = store.kv_get(KV_BUILD)
    desk.close()
    assert [w["address"] for w in store.tracked_whales()] == [A, B, C]
    assert [w["details"]["last_trade_at"] for w in store.tracked_whales()] == [
        at(T0S - 25 * DAY),
        at(T0S - DAY),
        at(T0S - DAY),
    ]
    assert (build["kept_undecided"], build["skipped"], build["probes"]["failed"]) == (3, NO_SKIPS, 3)
    assert "3 wallets of the last list kept, undecided" in stats.note
    assert set(store.kv_get("whales:probes")) == {A, B, C}


def test_a_listed_wallet_whose_probes_fail_on_http_errors_is_dropped_after_a_week(settings, store, service):
    """Hand-built (R3W-11): from the day after the list is built, A's probes and polls answer HTTP
    404. An HTTP error says nothing about A, so A is kept, undecided, while its last good answer is
    cached, a week; after that it is skipped as activity unknown, as its last successful poll, and
    the fill that poll stored, are more than a week old too (before, a wallet that always fails
    stayed on the list for good, failing every round). B and C, answered every day, stay. From day
    4, when A's probes have failed for more than a day, the build record raises the alarm, before A
    leaves (R4W-02)."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - 2 * DAY) for w in (A, B, C)), fill(A, T0S - 60))  # A's, stored at T0
    desk = Desk(settings, store, service)
    desk.run()
    service.probe_status[A] = service.poll_status[A] = 404
    days = []
    for _ in range(8):
        desk.run(after=DAY)
        build = store.kv_get(KV_BUILD)
        counts = (len(store.tracked_whales()), build["kept_undecided"], build["skipped"]["activity_unknown"])
        days.append((*counts, ALARM in build_summary(build)))
    desk.close()
    # Day 1: the answer is still fresh; day 2: the first failed probe.
    assert days == [(3, 0, 0, False)] + [(3, 1, 0, False)] * 2 + [(3, 1, 0, True)] * 4 + [(2, 0, 1, False)]
    assert [w["address"] for w in store.tracked_whales()] == [B, C]


def test_a_listed_wallet_whose_probes_alone_fail_stays_on_its_own_polls(settings, store, service):
    """Hand-built (R4W-02): from the day after the list is built, A's probes answer HTTP 504 while its
    polls work, and A trades 30 s before every daily run. A is kept, undecided, while its last good
    answer is cached (a week); then its own polls decide: its newest fill stored is a day old, so A
    is active and stays, with that trade (before, it left the list on day 8 although it traded every
    day). From day 4 its probes have failed for more than a day: the doctor's check fails and the
    bots panel says so."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - 2 * DAY) for w in (A, B, C)))
    desk = Desk(settings, store, service)
    desk.run()
    service.probe_status[A] = 504
    days = []
    for _ in range(9):
        desk.clock.advance(DAY - 30)
        service.add(fill(A, desk.ts))  # read by the run's poll
        desk.run(after=30)
        build = store.kv_get(KV_BUILD)
        days.append((len(store.tracked_whales()), build["kept_undecided"], build.get("decided_on_polls", 0)))
    checks, shown = doctor(desk), panel_problems(desk)
    desk.close()
    assert days == [(3, 0, 0)] + [(3, 1, 0)] * 6 + [(3, 0, 1)] * 2
    assert store.tracked_whales()[0]["details"]["last_trade_at"] == at(T0S + 8 * DAY - 30)
    assert len(desk.rows(address=A)) == 9
    alarm = f"the activity probes of 1 tracked wallet {ALARM}"
    detail = checks["tracked list"].detail
    assert checks["tracked list"].ok is False and alarm in detail
    assert (
        "1 wallet of the last list decided on this desk's own polls (probe failed or not asked, no answer "
        "cached)" in detail
    )
    assert shown == [
        f"{alarm}: a wallet whose probe fails stays on the list while its last answer or its own polls are "
        "less than a week old"
    ]


def test_a_quiet_listed_wallet_whose_probes_alone_fail_stays_while_its_last_trade_is_recent(
    settings, store, service
):
    """Hand-built (R4W-02): A last traded 20 days and an hour before the first build, B and C two days
    before it. From the day after, A's probes answer HTTP 502 while its polls work, and A does not
    trade. A is kept, undecided, while its last answer is cached (a week); then its polls, which
    still work, decide on the last trade the list knew of it: it stays until that trade is more than
    WHALE_ACTIVE_DAYS (30) old, on day 10, and then leaves as dormant (before, it left on day 8 as
    activity unknown, although its last trade was 28 days old). Off the list, a candidate whose
    probe fails is activity unknown again."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(fill(A, T0S - 20 * DAY - 3600), fill(B, T0S - 2 * DAY), fill(C, T0S - 2 * DAY))
    desk = Desk(settings, store, service)
    desk.run()
    service.probe_status[A] = 502
    days = []
    for _ in range(11):
        desk.run(after=DAY)
        build = store.kv_get(KV_BUILD)
        skipped = build["skipped"]
        days.append(
            (
                len(store.tracked_whales()),
                build["kept_undecided"],
                build.get("decided_on_polls", 0),
                skipped["dormant"],
                skipped["activity_unknown"],
            )
        )
    desk.close()
    assert days == [(3, 0, 0, 0, 0)] + [(3, 1, 0, 0, 0)] * 6 + [(3, 0, 1, 0, 0)] * 2 + [
        (2, 0, 0, 1, 0),
        (2, 0, 0, 0, 1),
    ]
    assert desk.rows(address=A) == []


def test_a_listed_wallet_with_no_answer_cached_is_decided_on_what_its_polls_read(desk):
    """Hand-built (R4W-02): the list was built without probes (WHALE_ACTIVE_DAYS 0), so no answer is
    cached. A's fill was stored, then A's polls failed for longer than the window, so its last poll
    was cold and its poll record no longer names that fill; B's last poll read a fill whose outcome
    index is not known yet, which is not stored, but the poll record keeps its block time (``hwm``);
    C's polls read nothing. Then WHALE_ACTIVE_DAYS becomes 30, which rebuilds the list at once with
    probes, and every probe answers HTTP 500. A and B are decided on what their polls read (A's
    stored fill, B's high-water mark) and stay; C, with nothing to decide on, is skipped as activity
    unknown."""
    started(desk)
    desk.service.add(fill(A, T0S + 10))
    desk.run(after=60)
    desk.service.poll_status[A] = 500
    for _ in range(16):
        desk.run(after=60)
    del desk.service.poll_status[A]
    unknown = "123456789012345678901234567890"  # a CTF token id the lookup does not know (yet)
    desk.service.add(fill(B, desk.ts + 30, token=unknown, index=999, outcome="", event_slug=""))
    desk.run(after=60)  # A's poll is cold; B's reads the fill and defers it
    polls = desk.store.kv_get(KV_POLLS)
    assert "hwm" not in polls[A] and polls[B]["hwm"] == desk.ts - 30
    assert [row["address"] for row in desk.rows()] == [A]
    desk.settings.whale_active_days = 30
    desk.service.probe_status.update(dict.fromkeys((A, B, C), 500))
    desk.run(after=60)
    tracked = [(w["address"], w["details"]["last_trade_at"]) for w in desk.store.tracked_whales()]
    build = desk.store.kv_get(KV_BUILD)
    assert tracked == [(A, at(T0S + 10)), (B, at(desk.ts - 90))]
    assert (build["decided_on_polls"], build["skipped"]) == (2, {**NO_SKIPS, "activity_unknown": 1})


def test_every_probe_failing_while_polls_work_keeps_the_list_and_raises_the_alarm(settings, store, service):
    """Hand-built (R4W-02): from the day after the list is built, every activity probe answers HTTP
    400 (as a change of the API could make it), while polls work and A, B and C trade 30 s before
    every daily run. The wallets are kept, undecided, while their last good answers are cached, then
    decided on their own polls: the list stays whole (before, it emptied on day 8, and nothing had
    warned). The alarm comes first: from day 4, when the probes have failed for more than a day, the
    doctor's check fails and the bots panel says so."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - 2 * DAY) for w in (A, B, C)))
    desk = Desk(settings, store, service)
    desk.run()
    service.probe_status.update(dict.fromkeys((A, B, C), 400))
    days = []
    for _ in range(9):
        desk.clock.advance(DAY - 30)
        service.add(*(fill(w, desk.ts) for w in (A, B, C)))
        desk.run(after=30)
        days.append((len(store.tracked_whales()), doctor(desk)["tracked list"].ok, len(panel_problems(desk))))
    build = store.kv_get(KV_BUILD)
    desk.close()
    assert days == [(3, True, 0)] * 3 + [(3, False, 1)] * 6
    assert (build["kept_undecided"], build["decided_on_polls"], build["skipped"]) == (0, 3, NO_SKIPS)
    assert build["probe_failing"] == dict.fromkeys((A, B, C), at(T0S + 2 * DAY))
    assert len(desk.rows()) == 27 and service.count["probe"] == 3 + 8 * 3


class TwoProbesARefresh(WhaleTracker):
    refresh_probes = 2


def test_a_failing_wallet_the_probe_budget_leaves_out_keeps_the_date_its_probes_began_to_fail(
    settings, store, service
):
    """Hand-built (R4W-02): a refresh after the first build may ask two probes, and the list is
    refreshed every hour. A, B and C traded two days ago; from the first build on, C's probes answer
    HTTP 503. Each day, when A's and B's answers expire together, the budget goes to them, and C,
    ranked last, is not asked in that refresh. C has not answered since its probes began to fail an
    hour after the first expiry, so it keeps that date, and the alarm comes on once they have failed
    for more than a day (before, C's date was dropped in that refresh and set anew an hour later, so
    the alarm never came)."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - 2 * DAY) for w in (A, B, C)))
    desk = Desk(settings, store, service)
    desk.restart(TwoProbesARefresh)
    desk.run()
    service.probe_status[C] = 503
    alarms, dates = [], []
    for _ in range(60):
        desk.run(after=3600)
        build = store.kv_get(KV_BUILD)
        alarms.append(ALARM in build_summary(build))
        dates.append(build.get("probe_failing", {}).get(C))
    desk.close()
    assert dates == [None] * 25 + [at(T0S + 26 * 3600)] * 35
    assert alarms == [False] * 50 + [True] * 10
    assert [w["address"] for w in store.tracked_whales()] == [A, B, C]


def test_a_listed_wallet_the_probe_budget_never_reaches_stays_on_its_own_polls(settings, store, service):
    """Hand-built (R7W-02): a refresh after the first build may ask two probes, and the list is A, B, C.
    From the day after, every probe answers HTTP 400, while polls work and A, B and C trade 30 s
    before every daily run. Each refresh spends its budget on A and B, ranked first, so C is never
    asked again. Once the last answers are gone (a week), the desk's own polls decide for all three:
    C stays (before, it was skipped as not probed on day 8, although its polls worked). C's probe did
    not fail, it was not asked: the alarm counts A and B."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - 2 * DAY) for w in (A, B, C)))
    desk = Desk(settings, store, service)
    desk.restart(TwoProbesARefresh)
    desk.run()
    service.probe_status.update(dict.fromkeys((A, B, C), 400))
    days = []
    for _ in range(10):
        desk.clock.advance(DAY - 30)
        service.add(*(fill(w, desk.ts) for w in (A, B, C)))
        desk.run(after=30)
        build = store.kv_get(KV_BUILD)
        days.append(
            (len(store.tracked_whales()), build.get("decided_on_polls", 0), build["skipped"]["not_probed"])
        )
    desk.close()
    assert days == [(3, 0, 0)] * 7 + [(3, 3, 0)] * 3
    assert sorted(build["probe_failing"]) == [A, B]
    assert f"the activity probes of 2 tracked wallets {ALARM}" in build_summary(build)


def test_listed_wallets_past_the_probe_budget_stay_on_their_polls_while_every_probe_fails(
    settings, store, service
):
    """Hand-built (R7W-02): the defaults (WHALE_TOP_N 50, 60 probes a refresh). The board ranks 12
    dormant wallets (last trade 60 days ago) first, then 50 active ones. From the day after the first
    build every probe answers HTTP 400, while polls work and the 50 trade 30 s before every daily
    run. Each refresh asks the 12 dormant wallets and the first 48 listed ones, never the last two.
    Once the answers are gone (a week), all 50 are decided on their own polls: the list stays whole
    (before, the last two were skipped as not probed from day 8)."""
    settings.polygon_rpc_url = "none"
    dormant = [addr(100 + i) for i in range(12)]
    active = [addr(200 + i) for i in range(50)]
    service.board = board_of(*dormant, *active)
    service.add(*(fill(w, T0S - 60 * DAY) for w in dormant), *(fill(w, T0S - 2 * DAY) for w in active))
    desk = Desk(settings, store, service)
    desk.run()
    service.probe_status.update(dict.fromkeys(dormant + active, 400))
    days = []
    for _ in range(9):
        desk.clock.advance(DAY - 30)
        service.add(*(fill(w, desk.ts) for w in active))
        desk.run(after=30)
        build = store.kv_get(KV_BUILD)
        days.append(
            (len(store.tracked_whales()), build.get("decided_on_polls", 0), build["skipped"]["not_probed"])
        )
    desk.close()
    assert days == [(50, 0, 0)] * 7 + [(50, 50, 0)] * 2
    assert build["probes"]["asked"] == 60 and len(build["probe_failing"]) == 48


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


def test_a_refresh_out_of_probe_budget_keeps_its_partial_list_until_the_next_refresh(
    settings, store, service
):
    """Hand-built: a first build of five wallets (WHALE_TOP_N 150: the board runs out); an hour later
    the board holds 200 active wallets never probed. The refresh asks 60 probes and keeps a partial
    list; the runs that follow within the hour fetch no board and send no probe; the next hourly
    refresh asks 60 more (rule A: at most 60 probes per refresh after the first build)."""
    settings.polygon_rpc_url = "none"
    settings.whale_top_n = 150
    first = [addr(1000 + n) for n in range(5)]
    service.board = board_of(*first)
    service.add(*(fill(w, T0S - 2 * DAY) for w in first))
    desk = Desk(settings, store, service)
    desk.run()
    newcomers = [addr(2000 + n) for n in range(200)]
    service.board = board_of(*newcomers)
    service.add(*(fill(w, T0S - 2 * DAY) for w in newcomers))
    stats = desk.run(after=3600)
    build = store.kv_get(KV_BUILD)
    assert (service.count["board"], service.count["probe"]) == (2, 5 + 60)
    assert (build["tracked"], build["complete"], build["skipped"]["not_probed"]) == (60, False, 140)
    assert "incomplete (probe budget reached): continued at the next refresh" in stats.note
    desk.run(after=60)
    desk.run(after=60)
    assert (service.count["board"], service.count["probe"]) == (2, 65)
    assert len(store.tracked_whales()) == 60
    desk.run(after=3600 - 120)  # an hour after the last refresh
    desk.close()
    assert (service.count["board"], service.count["probe"]) == (3, 125)
    assert store.kv_get(KV_BUILD)["tracked"] == 120


def test_a_refusal_during_the_probes_keeps_the_answers_already_received(settings, store, service):
    """Hand-built: ten active wallets; the seventh probe of the first build answers 429 (a refusal:
    the round stops). The six answers received are kept, so the bot restarted after the cool-down
    probes only the four wallets still unanswered."""
    settings.polygon_rpc_url = "none"
    settings.whale_top_n = 10
    wallets = [addr(100 + n) for n in range(10)]
    service.board = board_of(*wallets)
    service.add(*(fill(w, T0S - 2 * DAY) for w in wallets))
    service.probe_status[wallets[6]] = 429
    desk = Desk(settings, store, service)
    first = desk.run()
    assert "refused a request" in first.note and store.tracked_whales() == []
    assert sorted(store.kv_get("whales:probes")) == sorted(wallets[:6])
    del service.probe_status[wallets[6]]
    desk.restart()
    desk.run(after=130)
    desk.close()
    assert service.probes == wallets[:7] + wallets[6:]  # nobody answered is asked twice
    assert [w["address"] for w in store.tracked_whales()] == wallets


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


def test_a_board_row_the_parser_cannot_read_is_counted_and_the_list_is_built_from_the_others(
    settings, store, service
):
    """Raw fixture: the all-time profit board with its rank-3 row's pnl changed by hand to null. The
    row is reported and counted in the build record, never raised; the list is built from the other
    rows, whose served ranks do not move. A board row is no record of the funnel, so the run does
    not count it as unparsed (ACC-6)."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    body = load("dataapi_leaderboard_all_pnl_top50.json")
    assert body["data"][2]["rank"] == 3
    body["data"][2]["pnl"] = None
    service.board_text = dumps(body)
    board = board_rows("dataapi_leaderboard_all_pnl_top50.json")
    below = {row.rank for row in board if row.pnl / row.volume < Decimal("0.02")}
    desk = Desk(settings, store, service)
    stats = desk.run()
    desk.close()
    build = store.kv_get(KV_BUILD)
    assert (build["board_rows"], build["board_unreadable"], build["rows_scanned"]) == (50, 1, 49)
    assert [w["rank"] for w in store.tracked_whales()] == [r.rank for r in board if r.rank not in below | {3}]
    assert stats.unparsed == 0 and stats.errors == 0 and "1 unreadable board row left out" in stats.note


def test_a_board_without_one_readable_row_keeps_the_previous_list(desk):
    """Hand-built: at the hourly refresh every board row has a null pnl."""
    started(desk)
    desk.service.board_text = page([dict(row, pnl=None) for row in board_of(D, E)]).text
    stats = desk.run(after=3600)
    assert stats.errors == 1 and "leaderboard not readable (2 of 2 rows unreadable)" in stats.note
    assert "the previous list is kept" in stats.note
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
    assert "2 new fills (0 live, 2 history)" in first.note and "polled cold" not in first.note

    desk.service.add(fill(A, T0S + 40))
    second = desk.run(after=60)
    # Warm: 120 s before the newest fill read (A's and B's), or one window back (C has none).
    assert desk.service.polls[3:] == [(A, T0S - 420), (B, T0S - 150), (C, T0S + 60 - 900)]
    assert [row["is_backfill"] for row in desk.rows()] == [1, 1, 0] and second.scanned == 1
    assert len(desk.rows()) == 3  # A's and B's fills were read again: not stored twice
    assert desk.store.kv_get(KV_POLLS)[A] == {
        "at": iso(desk.clock.now),
        "start": T0S - 420,  # a row of A dated before it would have been history in the next poll
        "resume_from": None,
        "served_at": desk.ts,
        "ahead": 0,
        "hwm": T0S + 40,
    }

    desk.service.add(fill(C, T0S + 1000))
    third = desk.run(after=1060)  # the last poll is older than the window: cold again
    assert desk.service.polls[-1] == (C, desk.ts - 900)
    assert desk.rows(address=C)[0]["is_backfill"] == 1 and third.scanned == 0
    assert "3 polled cold: last polled more than the 900 s window ago" in third.note


def test_polls_are_anchored_on_the_data_api_clock_when_this_machine_runs_ahead(settings, store, service):
    """Hand-built (TIME-3): this machine's clock runs 300 s ahead of block time, which is the clock
    of the Data API's Date header. Warm polls go by the Data API's clock (on the machine's, the
    120 s overlap would start after every new fill): with no fill read yet they read one window
    back on that clock, so each fill is read and stored live, the cluster gives a live signal, and
    the run note and the doctor say how far this machine's clock is off."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    service.board = board_of(A, B, C)
    service.skew = 300
    desk = Desk(settings, store, service, start=T0 + timedelta(seconds=300))
    desk.run()  # block time T0: the list is built and every wallet polled cold
    three_buys(desk, T0S + 10, gap=20)
    stats = desk.run(after=60)
    assert service.polls[3:] == [(w, T0S + 60 - 900) for w in (A, B, C)]  # not 300 s later
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(A, 0), (B, 0), (C, 0)]
    (signal,) = desk.signals()
    assert signal["is_backfill"] == 0 and stats.signals == 1
    assert "this machine's clock runs 300 s ahead of the Data API's: polls go by the Data API's" in stats.note
    clock = {check.name: check for check in run(desk.bot.doctor())}["clock"]
    desk.close()
    assert clock.ok is False and clock.detail.startswith(
        "this machine's clock runs 300 s ahead of the Data API's"
    )


def test_a_machine_clock_behind_the_data_api_loses_no_row_and_is_reported(desk):
    """Hand-built (TIME-3): this machine's clock runs 300 s behind the Data API's. Warm polls go by
    this machine's clock, so they start earlier than they need to (one window back on it, with no
    fill read yet), and every fill is read and stored live; nothing is set forward, and the doctor
    says how far the clock is off."""
    desk.service.skew = -300
    started(desk)
    three_buys(desk, T0S + 300 + 10, gap=20)  # block time is 300 s ahead of this machine's clock
    stats = desk.run(after=60)
    assert desk.service.polls[3:] == [(w, T0S + 60 - 900) for w in (A, B, C)]
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(A, 0), (B, 0), (C, 0)]
    assert stats.signals == 1 and "clock" not in stats.note
    clock = {check.name: check for check in run(desk.bot.doctor())}["clock"]
    assert (clock.ok, clock.detail) == (
        False,
        "this machine's clock runs 300 s behind the Data API's: polls start earlier than they need to, "
        "and rows stay live up to 300 s too long; set this machine's clock right (NTP)",
    )


def test_a_cached_copy_is_read_again_from_the_moment_it_was_made_and_not_taken_for_clock_skew(
    settings, store, service
):
    """Hand-built (TIME-3): every Data API answer is a CDN copy made 200 s before its Date, which is
    longer than the 120 s overlap. No warm poll starts later than 120 s before the last copy was
    made (rule B's start goes by the copy, not by this machine's last poll), and with no fill read
    yet each reads one window back, so the fills a copy did not hold yet are read from the next
    one, live; and the clocks agree, so the copy's age is not taken for clock skew."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    service.board = board_of(A, B, C)
    service.age = 200
    desk = Desk(settings, store, service)
    desk.run()  # the list is built and every wallet polled cold
    three_buys(desk, T0S + 10, gap=20)
    notes = [desk.run(after=60).note for _ in range(5)]
    assert service.polls[3:6] == [(w, T0S + 60 - 900) for w in (A, B, C)]
    assert all(start <= T0S + 40 - 120 for _, start in service.polls[-3:])  # the last copy: T0 + 40
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(A, 0), (B, 0), (C, 0)]
    (signal,) = desk.signals()
    assert signal["is_backfill"] == 0
    assert not any("clock" in note for note in notes)
    clock = {check.name: check for check in run(desk.bot.doctor())}["clock"]
    desk.close()
    assert (clock.ok, clock.detail) == (True, "within 30 s of the Data API's (0 s apart)")


def test_fills_served_later_than_the_overlap_are_read_once_and_live(desk):
    """Hand-built (NF-a33c-5): the Data API serves 300 s behind the chain (its /v2/status says so),
    longer than the 120 s overlap. A buys every 15 s for five minutes, B and C once. A warm poll
    reads back to 120 s before the newest fill it has read (one window at most), so every fill is
    stored once and live, with one request per wallet and round, and the cluster is a live signal.
    When the lag falls back to 3 s, eight fills served at once are read too: none is lost, none is
    counted twice. The doctor says what the lag does to the desk."""
    desk.service.lag = 300
    started(desk)
    t = desk.ts
    desk.service.add(*(fill(A, t + 5 + 15 * i) for i in range(20)), fill(B, t + 100), fill(C, t + 200))
    moments = []
    for _ in range(12):
        desk.run(after=60)
        moments += [desk.ts] * 3
    assert len(desk.rows()) == 22 and {row["is_backfill"] for row in desk.rows()} == {0}
    (signal,) = desk.signals()
    assert (signal["is_backfill"], signal["published_at"]) == (0, at(t + 200))
    polls = desk.service.polls[3:]
    assert len(polls) == len(moments) and desk.service.count["poll"] == 3 + 36  # one page per poll
    assert all(start >= moment - 900 for (_, start), moment in zip(polls, moments, strict=True))
    check = {check.name: check for check in run(desk.bot.doctor())}["Polymarket Data API"]
    assert (check.ok, check.detail) == (
        False,
        "source degraded: serving 300 s behind the chain, so fills, and the clusters they make, can reach "
        "the desk that much later; each poll reads back to 120 s before the newest fill it has read, so a "
        "fill served late is still read while it is younger than the 900 s window",
    )

    desk.service.add(*(fill(A, t + 1100 + 15 * i) for i in range(8)))  # served from t + 1400 on
    for _ in range(11):
        desk.run(after=60)
    assert len(desk.rows()) == 22 and desk.ts == t + 1380
    desk.service.lag = 3
    recovered = desk.run(after=60)  # all eight are served at once
    assert len(desk.rows()) == 30 and {row["is_backfill"] for row in desk.rows()} == {0}
    assert recovered.scanned == 8 and desk.store.funnel()["by_source"]["polymarket"]["scanned"] == 30
    assert len(desk.signals()) == 1  # A alone: no new cluster

    desk.service.lag = 1000
    check = {check.name: check for check in run(desk.bot.doctor())}["Polymarket Data API"]
    assert (check.ok, check.detail) == (
        False,
        "source degraded: serving 1000 s behind the chain, more than the 900 s window: if the activity "
        "feed is that far behind, its fills are older than the window when they are served, further back "
        "than any poll reads, and no cluster can be found until the lag is back under the window",
    )


def test_a_warm_poll_starts_120_s_before_the_last_answer_was_made_on_the_data_api_clock(
    settings, store, service
):
    """Hand-built (R3W-12, TIME-3): this machine's clock runs 300 s ahead of block time. After A's
    fill is read, A's next poll comes 850 s later, still warm: it starts 120 s before that answer was
    made on the Data API's clock (``served_at``), not 120 s before the last poll on this machine's
    clock, 300 s later."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    service.board = board_of(A, B, C)
    service.skew = 300
    desk = Desk(settings, store, service, start=T0 + timedelta(seconds=300))
    desk.run()  # block time T0
    service.add(fill(A, T0S + 10))
    desk.run(after=60)
    record = store.kv_get(KV_POLLS)[A]
    assert (record["served_at"], record["hwm"]) == (T0S + 60, T0S + 10)
    desk.run(after=850)
    desk.close()
    assert service.polls[-3] == (A, T0S + 60 - 120)


def test_a_fill_dated_after_the_answer_was_made_does_not_count_as_the_newest_fill_read(desk):
    """Hand-built (R3W-12): A's page holds a fill dated 200 s after the answer's Date and this
    machine's clock, inside the 300 s that S13 lets pass. No fill is served before its block, so it
    does not count as the newest fill read (``hwm``), from which the next poll reads back for fills
    served late: the record keeps the older fill."""
    started(desk)
    now = desk.ts + 60
    desk.service.pages[A] = page([fill(A, now - 30), fill(A, now + 200)]).text
    desk.run(after=60)
    assert len(desk.rows(address=A)) == 2
    record = desk.store.kv_get(KV_POLLS)[A]
    assert record["hwm"] == now - 30 and "date_behind" not in record


def test_no_warm_poll_reads_further_back_than_the_window_and_the_overlap(desk):
    """Hand-built (R3W-03): one round is served from a CDN copy an hour old (an Age of 3600 s, the
    most that is read). Rule B's start, 120 s before that copy was made, would read an hour back at
    the next poll of every wallet; no warm poll starts further back than the window and the 120 s
    overlap (an older row is history), unless it reads a deferred row again."""
    started(desk)
    desk.service.age = 3600
    desk.run(after=60)
    desk.service.age = 0
    desk.run(after=60)
    assert desk.service.polls[-3:] == [(w, desk.ts - 900 - 120) for w in (A, B, C)]


class LateDate(Service):
    """A Data API whose ``Date`` header runs ``skew`` seconds behind block time, which is this
    machine's clock here: its answers hold the rows up to block time (less ``age`` and ``lag``)."""

    def _held(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.clock is None:
            return rows
        made = int(self.clock.now.timestamp()) - self.age - self.lag
        return [row for row in rows if row["timestamp"] <= made]


class RawAge(Service):
    """Every Data API answer also carries the ``Age`` header ``raw_age``, bytes as served."""

    raw_age: bytes | None = None

    def _dated(
        self, answer: Callable[[httpx.Request], httpx.Response]
    ) -> Callable[[httpx.Request], httpx.Response]:
        dated = super()._dated(answer)

        def raw(request: httpx.Request) -> httpx.Response:
            response = dated(request)
            if self.raw_age is not None:
                response.headers = httpx.Headers([*response.headers.raw, (b"age", self.raw_age)])
            return response

        return raw


@pytest.fixture
def late_desk(settings, store):
    """``desk`` on :class:`LateDate`."""
    late = LateDate()
    with respx.mock(assert_all_called=False) as mock:
        late.install(mock)
        settings.polygon_rpc_url = "none"
        settings.whale_active_days = 0
        late.board = board_of(A, B, C)
        d = Desk(settings, store, late)
        yield d
        d.close()


def test_a_date_header_behind_block_time_is_not_taken_for_this_machine_running_ahead(desk):
    """Hand-built (R3W-03): from the second round on, every Date header runs 200 s behind block time,
    which is this machine's clock here. A's page holds a fill 10 s old, dated 190 s after the Date:
    no row is served before its block, so the Date is behind, and says nothing of this machine's
    clock. The run goes by this machine's clock: a fill 950 s old is history (by the Date it would be
    750 s old, inside the 900 s window, and live), and the note, the poll record and the doctor say
    why."""
    started(desk)
    desk.service.skew = 200
    now = desk.ts + 850
    desk.service.pages[A] = page([fill(A, now - 950), fill(A, now - 10)]).text
    stats = desk.run(after=850)
    assert [(row["traded_at"], row["is_backfill"]) for row in desk.rows()] == [
        (at(now - 950), 1),
        (at(now - 10), 0),
    ]
    assert desk.store.kv_get(KV_POLLS)[A]["date_behind"] == 190
    assert (
        "the Data API served rows dated up to 190 s after its Date header: that Date is behind block "
        "time, so polls went by this machine's clock from that answer on"
    ) in stats.note
    assert "ahead" not in stats.note
    clock = {check.name: check for check in run(desk.bot.doctor())}["clock"]
    assert (clock.ok, clock.detail) == (
        False,
        "the last polls were served rows dated up to 190 s after the Data API's Date header: that Date is "
        "behind block time, so polls go by this machine's clock, not the Date",
    )


def test_a_date_header_far_behind_moves_polls_and_the_live_boundary_an_hour_at_most(late_desk):
    """Hand-built (R3W-03): every Date header runs 49 hours behind block time, and A, B and C bought
    the same outcome 49 hours ago, just before the time those headers give. Before, polls went by the
    headers: each read back to that time, and the fills, older than ALERT_MAX_AGE_HOURS (48), were
    stored live and made a live signal. A header now sets this machine's clock back an hour at most:
    no poll reads further back than that, the window and the overlap, so those fills are not read,
    and the note and the doctor say how far the header is off."""
    desk = late_desk
    desk.service.skew = 49 * 3600
    started(desk)
    three_buys(desk, desk.ts - 49 * 3600, gap=20)
    stats = desk.run(after=60)
    assert desk.rows() == [] and desk.signals() == []
    assert all(start >= desk.ts - 3600 - 900 - 120 for _, start in desk.service.polls)
    assert (
        "this machine's clock runs 176400 s ahead of the Data API's Date header, more than the 3600 s "
        "polls follow: polls went by this machine's clock set back 3600 s"
    ) in stats.note
    clock = {check.name: check for check in run(desk.bot.doctor())}["clock"]
    assert clock.ok is False and clock.detail.startswith(
        "this machine's clock runs 176400 s ahead of the Data API's, more than the 3600 s polls follow"
    )


def test_no_header_makes_a_fill_older_than_alert_max_age_hours_live(late_desk):
    """Hand-built (R3W-03, R7W-03): ALERT_MAX_AGE_HOURS 0.5, and every Date header an hour behind block
    time. A, B and C bought just before that Date, an hour ago, and no row of the answers contradicts
    it. With a lead of an hour followed, those fills would be live; with ALERT_MAX_AGE_HOURS set, no
    lead of more than that age and the window is followed for live rows, even when rows confirm the
    Date, and a Date alone sets this machine's clock back by that age less the window at most (here
    900 s): no fill live by it is older than ALERT_MAX_AGE_HOURS. Polls still read the window before
    the Date, so that a machine clock that runs ahead of a right Date loses no fill, and store what
    they read there as history: nothing is live, and the cluster of those fills is history."""
    desk = late_desk
    desk.settings.alert_max_age_hours = 0.5
    desk.service.skew = 3600
    started(desk)
    three_buys(desk, desk.ts - 3600, gap=20)
    stats = desk.run(after=60)
    assert [row["is_backfill"] for row in desk.rows()] == [1, 1, 1] and stats.scanned == 0
    assert [signal["is_backfill"] for signal in desk.signals()] == [1]
    assert all(start >= desk.ts - 3600 - 900 - 120 for _, start in desk.service.polls[3:])
    assert "polls read the window before that Date, but every fill they read is history" in stats.note


@pytest.mark.parametrize(("hours", "ahead", "limit"), [(48.0, 7200, 3600), (0.25, 1200, 0)])
def test_a_machine_clock_far_ahead_of_a_correct_date_loses_no_fill(
    settings, store, service, hours, ahead, limit
):
    """Hand-built (R4W-01): the Data API's Date is right and this machine's clock runs two hours ahead
    (a hardware clock kept in local time and read as UTC, east of UTC), or 20 minutes with
    ALERT_MAX_AGE_HOURS 0.25, which leaves a Date nothing confirms no lead at all. A buys eight times
    and B and C once each, then six rounds run 60 s apart. Before, polls went by this machine's clock
    set back by that cap (an hour, or 0 s): every poll started after the Data API's now and no fill
    was read. Polls now read the window before the Date while rows can confirm it, and the first
    rows do (dated within the window before the Date, none after): the whole lead is followed for
    the run and the next, and every fill is stored live. Until then the note says so; after, the
    note and the doctor say that polls follow the Date the rows confirm, and still that if this
    machine's clock is right, the Date is wrong (R7W-01)."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    settings.alert_max_age_hours = hours
    service.board = board_of(A, B, C)
    service.skew = ahead
    desk = Desk(settings, store, service, start=T0 + timedelta(seconds=ahead))
    first = desk.run()  # cold, nothing to read yet: nothing confirms the Date
    service.add(*(fill(A, T0S + 5 + 15 * i) for i in range(8)), fill(B, T0S + 50), fill(C, T0S + 70))
    notes = [desk.run(after=60).note for _ in range(6)]
    rows, record, clock = desk.rows(), store.kv_get(KV_POLLS)[A], doctor(desk)["clock"]
    desk.close()
    assert len(rows) == 10 and {row["is_backfill"] for row in rows} == {0}
    assert (record["ahead"], record["confirmed"]) == (ahead, ahead)
    assert (
        f"this machine's clock runs {ahead} s ahead of the Data API's Date header, more than the {limit} s "
        f"polls follow until rows served up to that Date confirm it: polls went by this machine's clock set "
        f"back {limit} s, but read the window before that Date; check this machine's clock (NTP): if it is "
        "right, the Date is wrong"
    ) in first.note
    assert all(
        f"this machine's clock runs {ahead} s ahead of the Data API's Date header, more than the {limit} s "
        "polls follow on that Date alone; rows served up to that Date confirm it, so polls went by the Data "
        "API's clock; check this machine's clock (NTP): if it is right, the Date is wrong" in note
        for note in notes
    )
    assert (clock.ok, clock.detail) == (
        False,
        f"this machine's clock runs {ahead} s ahead of the Data API's, more than the {limit} s polls follow on "
        "its Date header alone; rows served up to that Date confirm it, so polls go by the Data API's clock; "
        "check this machine's clock (NTP): if it is right, the Data API's Date header is wrong",
    )


def test_a_confirmed_lead_that_moves_is_followed_only_once_rows_confirm_it_again(settings, store, service):
    """Hand-built (R4W-01): this machine runs two hours ahead of a correct Date, and A's fill confirmed
    it. A lead 10 s longer is jitter: the doctor says that polls go by the Data API's clock (and, as
    that lead is more than a Date alone moves polls, that the Date is wrong if this machine's clock is
    right, R7W-01). Then
    this machine's clock jumps 3,000 s further ahead. The lead the rows confirmed is no longer the
    lead: until rows confirm the new one, polls follow an hour at most, and the doctor, the poll
    records and the note say so; polls still read the window before the Date, so the next fill read
    confirms the new lead, and B's fill is live."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    service.board = board_of(A, B, C)
    service.skew = 7200
    desk = Desk(settings, store, service, start=T0 + timedelta(seconds=7200))
    desk.run()
    service.add(fill(A, T0S + 30))
    desk.run(after=60)
    assert store.kv_get(KV_POLLS)[A]["confirmed"] == 7200
    service.skew = 7210
    desk.clock.advance(10)  # this machine's clock moves 10 s, the Data API's does not
    jitter = doctor(desk)["clock"]
    service.skew = 10200
    desk.clock.advance(2990)
    jumped = doctor(desk)["clock"]
    stats = desk.run(after=60)  # the Data API's clock moves 60 s, this machine's 3,060 s
    assert (jitter.ok, jitter.detail) == (
        False,
        "this machine's clock runs 7210 s ahead of the Data API's, more than the 3600 s polls follow on its "
        "Date header alone; rows served up to that Date confirm it, so polls go by the Data API's clock; check "
        "this machine's clock (NTP): if it is right, the Data API's Date header is wrong",
    )
    assert jumped.detail.startswith(
        "this machine's clock runs 10200 s ahead of the Data API's, more than the 3600 s polls follow until "
        "rows served up to its Date header confirm it"
    )
    assert not any("confirmed" in record for record in store.kv_get(KV_POLLS).values())
    assert (
        "this machine's clock runs 10200 s ahead of the Data API's Date header, more than the 3600 s polls "
        "follow until rows served up to that Date confirm it"
    ) in stats.note
    service.add(fill(B, T0S + 100))
    desk.run(after=60)
    desk.close()
    assert store.kv_get(KV_POLLS)[B]["confirmed"] == 10200
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(A, 0), (B, 0)]


def test_a_lead_no_row_can_lift_the_cap_for_stores_what_polls_read_as_history(settings, store, service):
    """Hand-built (R4W-01, R7W-03): ALERT_MAX_AGE_HOURS 0.25 and this machine 40 minutes ahead of a
    correct Date. Rows lift the cap only up to that age and one window (1,800 s here): beyond it, a
    Date behind block time with rows dated just before it would make fills older than the age live
    (R3W-03). Before, polls went by this machine's clock then and started after the Data API's now:
    no fill was read. Polls now read the window before the Date all the same, and store what they
    read as history: every fill is stored, none is live, no poll record keeps a confirmed lead, and
    the note and the doctor say so, and that the clock must be checked."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    settings.alert_max_age_hours = 0.25
    service.board = board_of(A, B, C)
    service.skew = 2400
    desk = Desk(settings, store, service, start=T0 + timedelta(seconds=2400))
    desk.run()
    three_buys(desk, T0S + 10, gap=5)
    stats = desk.run(after=60)
    clock, records = doctor(desk)["clock"], store.kv_get(KV_POLLS)
    desk.close()
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(A, 1), (B, 1), (C, 1)]
    assert stats.scanned == 0 and [signal["is_backfill"] for signal in desk.signals()] == [1]
    assert not any("confirmed" in record for record in records.values())
    history = (
        "but every fill they read is history, as a lead of more than 1800 s is not followed for live rows "
        "even when rows confirm the Date (ALERT_MAX_AGE_HOURS and one window); check this machine's clock (NTP)"
    )
    assert (
        "this machine's clock runs 2400 s ahead of the Data API's Date header, more than the 0 s polls follow: "
        f"polls read the window before that Date, {history}: if it is right, the Date is wrong"
    ) in stats.note
    assert (clock.ok, clock.detail) == (
        False,
        "this machine's clock runs 2400 s ahead of the Data API's, more than the 0 s polls follow: polls read "
        f"the window before its Date header, {history}: if it is right, the Data API's Date header is wrong",
    )


def test_a_date_far_behind_is_not_confirmed_by_rows_dated_just_before_it(late_desk):
    """Hand-built (R3W-03, R4W-01): no ALERT_MAX_AGE_HOURS, and every Date header 16 hours behind block
    time; A, B and C bought just before the time those headers give, and nothing since, so no row
    shows the Date to be behind, and the rows look as if they confirmed it. No hardware clock kept in
    local time runs more than 14 hours ahead, so rows lift the cap only up to 15 hours: polls go by
    this machine's clock set back an hour at most, and those fills, 16 hours old, are not read."""
    desk = late_desk
    desk.settings.alert_max_age_hours = 0
    desk.service.skew = 16 * 3600
    started(desk)
    three_buys(desk, desk.ts - 16 * 3600, gap=20)
    stats = desk.run(after=60)
    assert desk.rows() == [] and desk.signals() == []
    assert "a lead of more than 54000 s is not followed even when rows confirm the Date" in stats.note


@pytest.mark.parametrize(("skew", "hours"), [(5 * 3600, 48.0), (14 * 3600, 48.0), (1800, 0.25), (2700, 0.5)])
def test_a_date_hours_behind_block_time_makes_no_old_fill_of_quiet_wallets_live(late_desk, skew, hours):
    """Hand-built (R7W-01, R7W-03): a fresh desk, and every Date header ``skew`` s behind block time
    (this machine's clock is right). B, C and A bought 300, 250 and 200 s before the first Date, and
    nothing since: no row is dated after a Date, and the rows look as if they confirmed it. Before,
    A's first poll started a window before this machine's clock, then a warm poll read back to the
    Date: A's fill, about ``skew`` s old, was new to it and live, and made a live signal with B's and
    C's (with ALERT_MAX_AGE_HOURS set too: each lead is within that age and one window). Now the
    board's Date gives a fresh desk the lead, so every first poll reads the window before the Date
    and stores those fills as history; and a row dated before the start of its wallet's last poll,
    never asked for, is history. Nothing is live, and the note and the doctor keep saying that if
    this machine's clock is right, the Date is wrong."""
    desk = late_desk
    desk.settings.alert_max_age_hours = hours
    desk.service.skew = skew
    date = T0S - skew
    desk.service.add(fill(B, date - 300), fill(C, date - 250), fill(A, date - 200))
    notes = [desk.run(after=0 if i == 0 else 60).note for i in range(3)]
    clock = doctor(desk)["clock"]
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(B, 1), (C, 1), (A, 1)]
    assert [signal["is_backfill"] for signal in desk.signals()] == [1]
    assert all(
        "check this machine's clock (NTP): if it is right, the Date is wrong" in note for note in notes
    )
    assert clock.ok is False and clock.detail.endswith("if it is right, the Data API's Date header is wrong")


def test_a_date_that_falls_hours_behind_on_a_running_desk_makes_no_old_fill_live(late_desk):
    """Hand-built (R7W-01): a desk polls once with a right Date; then every Date header runs five
    hours behind block time. B and C bought 300 and 250 s before the first of those Dates, B also
    100 s before it (served with 999 for a token the lookup does not know yet), and A 20 s after it,
    and nothing since. A's poll, the first of the round, measures the lead; B's and C's read back to
    the Date, and their rows confirm it. Before, B's and C's fills were live (by the Date they were
    minutes old), and A's in the next round. Each is dated before the start of its wallet's last
    poll, never asked for, so history: A's too (dated after the Date of that poll, but before its
    start), and B's deferred row once its outcome is known."""
    desk = late_desk
    started(desk)
    desk.service.skew = 5 * 3600
    date = desk.ts + 60 - 5 * 3600  # the Date of the next round
    unknown = "123456789012345678901234567890"
    waiting = fill(B, date - 100, token=unknown, index=999, outcome="", event_slug="")
    desk.service.add(fill(B, date - 300), fill(C, date - 250), fill(A, date + 20), waiting)
    desk.run(after=60)
    desk.run(after=60)
    record = desk.store.kv_get(KV_POLLS)[B]
    tokens = load("dataapi_tokens_for_ctf_rows_with_outcome_index_999.json")["data"]
    desk.service.token_rows.append(
        dict(tokens[0], token_id=unknown, condition_id=OPEN, outcome_index=0, opposite_token_id=None)
    )
    stats = desk.run(after=60)
    rows = [(row["address"], row["traded_at"], row["is_backfill"]) for row in desk.rows()]
    assert rows == [
        (B, at(date - 300), 1),
        (C, at(date - 250), 1),
        (B, at(date - 100), 1),
        (A, at(date + 20), 1),
    ]
    assert [signal["is_backfill"] for signal in desk.signals()] == [1]
    assert len(record["cold_rows"]) == 1 and "live_rows" not in record  # the deferred row kept its standing
    assert "1 new fill (0 live, 1 history)" in stats.note


def test_a_date_five_hours_behind_briefs_no_old_whale_cluster(late_desk):
    """Hand-built (R7W-01): the defaults (ALERT_MAX_AGE_HOURS 48), a fresh desk, every Date header five
    hours behind block time, and B, C and A bought big just before the first, and nothing since.
    Before, those fills were live, the signal scored and passed CONVERGENCE, and BRIEF sent a
    cluster five hours old as news. Now the fills are history: the signal is history, CONVERGENCE
    kills it as stale, and no alert goes out."""
    desk = late_desk
    desk.service.skew = 5 * 3600
    desk.service.books[YES] = dict(load("clob_book_binary_yes.json"), asset_id=YES)
    date = T0S - 5 * 3600
    desk.service.add(*(fill(w, date - 300 + 50 * i, shares="200000") for i, w in enumerate((B, C, A))))
    desk.run()
    desk.run(after=60)
    (signal,) = desk.signals()
    run(Convergence(desk.ctx).run_once())
    run(Brief(desk.ctx).run_once())
    assert signal["is_backfill"] == 1
    assert desk.store.get_signal(signal["id"])["kill_reason"] == "stale_at_first_sight"
    assert desk.store.recent_alerts() == []


def test_after_this_machines_clock_jumps_ahead_a_run_that_refreshes_the_list_loses_no_live_fill(desk):
    """Hand-built (R7W-01): the clocks agree; then this machine's clock jumps 4,000 s ahead (the Data
    API's does not move), more than the window and the refresh interval, so the next run refreshes
    the list and polls every wallet cold, as after any gap longer than the window. The board's Date
    gives the lead before the first poll, so A, polled first, is polled from the window before the
    Data API's clock, and its fill made just after that poll is live at the next. Had that poll
    started from this machine's clock, after the Data API's, the start it recorded would have made
    the fill history (dated before it)."""
    started(desk)
    desk.run(after=60)
    desk.clock.advance(4000)
    desk.service.skew = 4000
    jumped = desk.run(after=60)
    date = desk.ts - 4000  # the Data API's clock at the cold polls
    desk.service.add(fill(A, date + 30))
    desk.run(after=60)
    assert jumped.note.startswith("list rebuilt") and desk.service.polls[-6][0] == A
    assert desk.service.polls[-6][1] <= date - 900
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(A, 0)]


def test_after_a_date_seen_behind_polls_do_not_read_back_to_it_every_round(late_desk):
    """Hand-built (R7W-01): every Date header runs five hours behind block time; A is quiet, and B and
    C trade every ten minutes. B's rows, dated after the Date, show it behind block time in the
    first round. Before, every later round read back to the Date again, five hours of rows per busy
    wallet, as the first answer of each round measured the lead anew. A run whose last run saw the
    Date behind does not follow a lead that no row has confirmed since: later rounds read an hour
    and a window back at most (the cap of a Date alone), and still find the Date behind."""
    desk = late_desk
    desk.service.skew = 5 * 3600
    for wallet in (B, C):
        desk.service.add(*(fill(wallet, T0S - 6 * 3600 + 600 * i) for i in range(48)))
    first = desk.run()
    notes = [desk.run(after=60).note for _ in range(4)]
    assert all(start >= T0S - 3600 - 900 - 120 for _, start in desk.service.polls[3:])
    assert all("that Date is behind block time" in note for note in [first.note, *notes])


@pytest.mark.parametrize(("offsets", "confirmed"), [((-1000,), None), ((20,), 7200), ((-30, 7300), None)])
def test_rows_confirm_a_date_when_one_is_dated_within_the_window_before_it_and_none_after(
    settings, store, service, offsets, confirmed
):
    """Hand-built (R4W-01, R7W-04): this machine runs two hours ahead of the Data API's Date, and A's
    page holds rows at the given offsets from it. Rows confirm the Date when one is dated within the
    window before it, or up to 30 s after it (jitter), and none later, a row the parser cannot read
    counted by its block time: a row 1,000 s before the Date confirms nothing; one 20 s after it
    confirms the lead; and a row dated after the Date and after this machine's clock, which the
    parser leaves unread (bad_timestamp) and which shows no Date behind, keeps a row 30 s before the
    Date from confirming it."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    service.board = board_of(A, B, C)
    service.skew = 7200
    desk = Desk(settings, store, service, start=T0 + timedelta(seconds=7200))
    desk.run()
    date = T0S + 60  # the Data API's clock at the next run
    service.pages[A] = page([fill(A, date + offset) for offset in offsets]).text
    desk.run(after=60)
    record = store.kv_get(KV_POLLS)[A]
    desk.close()
    assert (record["ahead"], record.get("confirmed"), record.get("date_behind")) == (7200, confirmed, None)


def test_runs_whose_answers_confirm_nothing_keep_the_confirmed_lead(settings, store, service):
    """Hand-built (R4W-01, R7W-04): this machine runs two hours ahead of a correct Date; the fills of A,
    B and C confirm it and make a live signal, whose cluster stays open until 1,020 s after its first
    fill on the Data API's clock. In the next run every poll fails (HTTP 500): no answer confirms
    the Date, but the lead the last run confirmed holds, so the cluster is not closed early (by this
    machine's clock set back an hour it would be). Then four quiet runs ten minutes apart: once the
    fills are older than the window no answer confirms anything, and every poll record keeps the
    lead."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    service.board = board_of(A, B, C)
    service.skew = 7200
    desk = Desk(settings, store, service, start=T0 + timedelta(seconds=7200))
    desk.run()
    three_buys(desk, T0S + 10, gap=5)
    desk.run(after=60)
    (signal,) = desk.signals()
    service.poll_status.update(dict.fromkeys((A, B, C), 500))
    failed = desk.run(after=60)
    still = [record["closed"] for record in store.kv_get(KV_CLUSTERS).values()]
    service.poll_status.clear()
    for _ in range(4):
        desk.run(after=600)
    records, clock = store.kv_get(KV_POLLS), doctor(desk)["clock"]
    desk.close()
    assert signal["is_backfill"] == 0 and failed.errors == 3 and still == [False]
    assert {record.get("confirmed") for record in records.values()} == {7200}
    assert "rows served up to that Date confirm it, so polls go by the Data API's clock" in clock.detail


def test_a_lead_just_past_what_polls_read_back_to_but_within_the_confirmed_cap_loses_no_fill(
    settings, store, service
):
    """Hand-built (R4W-01, R7W-04): this machine runs 53,990 s ahead of a correct Date, within the 15
    hours (54,000 s) rows can confirm, and the rows confirm it. Then this machine's clock moves 20 s
    further, jitter that keeps the confirmed lead: 54,010 s is past what polls read back to, but the
    confirmed cap sets this machine's clock back 54,000 s, only 10 s short of the Data API's, so
    polls still read the window before the Date. The doctor says the lead is more than polls
    follow, and not that no fill can be read."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    service.board = board_of(A, B, C)
    service.skew = 53990
    desk = Desk(settings, store, service, start=T0 + timedelta(seconds=53990))
    desk.run()
    three_buys(desk, T0S + 10, gap=5)
    desk.run(after=60)
    confirmed = store.kv_get(KV_POLLS)[A]["confirmed"]
    service.skew = 54010
    desk.clock.advance(20)
    clock = doctor(desk)["clock"]
    desk.close()
    assert confirmed == 53990 and [row["is_backfill"] for row in desk.rows()] == [0, 0, 0]
    assert (clock.ok, clock.detail) == (
        False,
        "this machine's clock runs 54010 s ahead of the Data API's, more than the 54000 s polls follow: polls "
        "go by this machine's clock set back 54000 s; check this machine's clock (NTP): if it is right, the "
        "Data API's Date header is wrong",
    )


def test_a_row_dated_after_the_date_and_this_machines_clock_confirms_nothing(desk):
    """Hand-built (R4W-01): ALERT_MAX_AGE_HOURS 0.25 leaves a Date nothing confirms no lead, and this
    machine runs 100 s ahead of the Date. A's page holds a fill 850 s old by the Date and one dated
    200 s after it, also after this machine's clock: that row does not show the Date behind block
    time (this machine's clock could be the one behind), but it is a row after the Date, so the rows
    do not confirm it. Polls go by this machine's clock: the first fill, 950 s old by it, is
    history."""
    desk.settings.alert_max_age_hours = 0.25
    desk.service.skew = 100
    started(desk)
    date = desk.ts + 60 - 100  # the Data API's clock at the next run
    desk.service.pages[A] = page([fill(A, date - 850), fill(A, date + 200)]).text
    desk.run(after=60)
    rows = [(row["traded_at"], row["is_backfill"]) for row in desk.rows()]
    assert rows == [(at(date - 850), 1), (at(date + 200), 0)]
    assert not any(
        "confirmed" in record or "date_behind" in record for record in desk.store.kv_get(KV_POLLS).values()
    )


def test_a_run_whose_date_was_behind_keeps_no_confirmed_lead(desk):
    """Hand-built (R4W-01, R3W-03): ALERT_MAX_AGE_HOURS 0.25 leaves a Date nothing confirms no lead,
    and this machine runs 100 s ahead of a correct Date: A's fill confirms it, and every poll record
    keeps that lead for the next run. In the next round A's page holds a fill dated 90 s after the
    Date (it is behind block time now): the run goes by this machine's clock, and no poll record of
    it keeps a confirmed lead."""
    desk.settings.alert_max_age_hours = 0.25
    desk.service.skew = 100
    started(desk)
    desk.service.add(fill(A, T0S - 70))
    desk.run(after=60)
    assert {record.get("confirmed") for record in desk.store.kv_get(KV_POLLS).values()} == {100}
    desk.service.pages[A] = page([fill(A, desk.ts + 50)]).text
    stats = desk.run(after=60)
    records = desk.store.kv_get(KV_POLLS)
    assert records[A]["date_behind"] == 90 and not any("confirmed" in record for record in records.values())
    assert "the Data API served rows dated up to 90 s after its Date header" in stats.note


def test_a_lead_confirmed_in_a_run_whose_date_was_then_seen_behind_is_not_reused(desk):
    """Hand-built (R4W-01, R3W-03): ALERT_MAX_AGE_HOURS 0.25 leaves a Date nothing confirms no lead,
    and this machine runs 100 s ahead of the Date. In one round A's fill, 30 s before the Date,
    confirms it, and A's poll record keeps that lead; then B's fill, dated 90 s after the Date and
    not after this machine's clock, shows the Date behind block time. The next round, in which every
    wallet is quiet, does not start from the lead that A's rows confirmed: no record of it keeps
    one, and its note says that polls follow no lead and, as the last polls were served rows dated
    after their Date, do not read back to it either (R7W-01)."""
    desk.settings.alert_max_age_hours = 0.25
    desk.service.skew = 100
    started(desk)
    date = desk.ts + 60 - 100  # the Data API's clock at the next run
    desk.service.pages[A] = page([fill(A, date - 30)]).text
    desk.service.pages[B] = page([fill(B, date + 90)]).text
    desk.run(after=60)
    records = desk.store.kv_get(KV_POLLS)
    assert (records[A].get("confirmed"), records[B].get("date_behind")) == (100, 90)
    desk.service.pages.clear()
    stats = desk.run(after=60)
    assert not any("confirmed" in record for record in desk.store.kv_get(KV_POLLS).values())
    assert (
        "this machine's clock runs 100 s ahead of the Data API's Date header, more than the 0 s polls "
        "follow: polls went by this machine's clock set back 0 s and did not read back to that Date, as the "
        "last polls were served rows dated after their Date; check this machine's clock (NTP)"
    ) in stats.note


@pytest.mark.parametrize(
    ("hours", "window", "ahead"), [(0.25, 900, 1), (0.25, 900, 5), (1.0, 3600, 2), (0.255, 900, 20)]
)
def test_clock_jitter_is_no_clock_problem_whatever_the_lead_limit(desk, hours, window, ahead):
    """Hand-built (R4W-03): ALERT_MAX_AGE_HOURS less the window leaves a Date nothing confirms a lead
    of 0 s (18 s for 0.255 h). This machine running 1 to 20 s ahead of a correct Date is jitter,
    within CLOCK_SKEW_SECONDS: the fills are live, no run note speaks of the clock and the doctor's
    clock check passes, before rows confirm the Date and after (before, each case added a note and
    failed the check)."""
    desk.settings.alert_max_age_hours = hours
    desk.settings.whale_window_seconds = window
    desk.service.skew = ahead
    first = started(desk)
    quiet = doctor(desk)["clock"]  # no row has confirmed the Date yet
    three_buys(desk, desk.ts - ahead + 10, gap=5)
    stats = desk.run(after=60)
    clock = doctor(desk)["clock"]
    assert "this machine's clock" not in first.note + stats.note
    within = (True, f"within 30 s of the Data API's ({ahead} s apart)")
    assert (quiet.ok, quiet.detail) == (clock.ok, clock.detail) == within
    assert [row["is_backfill"] for row in desk.rows()] == [0, 0, 0]


def test_with_an_alert_age_under_the_window_a_date_nothing_confirms_moves_no_clock(desk):
    """Hand-built (R4W-06): ALERT_MAX_AGE_HOURS 0.1 (360 s) is less than the 900 s window, which
    leaves a Date nothing confirms a lead of 0 s, never less (that would set this machine's clock
    forward). This machine runs 60 s ahead of a correct Date. With nothing to read, nothing confirms
    the Date, and the note says so. Once rows confirm it, a fill 960 s old on the Data API's clock,
    read by a warm poll that starts 120 s before the last one, is history, and one 890 s old live;
    the note says that polls follow the Date, and, as that lead is more than the 0 s a Date alone
    moves polls, that the Date is wrong if this machine's clock is right (R7W-01)."""
    desk.settings.alert_max_age_hours = 0.1
    desk.service.skew = 60
    first = started(desk)
    desk.service.add(fill(A, T0S - 120), fill(A, T0S - 50))
    stats = desk.run(after=900)  # still warm: the last poll is not older than the window
    assert (
        "this machine's clock runs 60 s ahead of the Data API's Date header, more than the 0 s polls follow "
        "until rows served up to that Date confirm it: polls went by this machine's clock set back 0 s"
    ) in first.note
    assert [(row["traded_at"], row["is_backfill"]) for row in desk.rows()] == [
        (at(T0S - 120), 1),
        (at(T0S - 50), 0),
    ]
    assert (
        "this machine's clock runs 60 s ahead of the Data API's Date header, more than the 0 s polls follow on "
        "that Date alone; rows served up to that Date confirm it, so polls went by the Data API's clock"
    ) in stats.note


def test_a_lead_measured_in_a_run_whose_date_was_behind_is_not_reused(desk):
    """Hand-built (R3W-03, R4W-06): in the second round every Date header runs 200 s behind block
    time, and A's page shows it (a fill dated 190 s after the Date). The next round comes more than
    the window later, so every poll is cold, and A has nothing new: its poll, the first of the run,
    starts one window before this machine's clock, not before that clock set back by the 200 s
    measured in a run whose Date was behind. In the second round, B's poll, after A's, already goes
    by this machine's clock: it starts 120 s before B's last poll, not a window before the Date."""
    started(desk)
    desk.service.skew = 200
    desk.service.pages[A] = page([fill(A, desk.ts + 840)]).text
    desk.run(after=850)
    assert desk.store.kv_get(KV_POLLS)[A]["date_behind"] == 190
    assert desk.service.polls[-2] == (B, T0S - 120)
    del desk.service.pages[A]
    desk.run(after=1000)
    assert desk.service.polls[-3] == (A, desk.ts - 900)


def test_an_unreadable_row_dated_after_the_date_still_shows_it_behind(desk):
    """Hand-built (R3W-03, R4W-06): as in the test before the last, but the one row dated after the
    Date (10 s old, 190 s after it) has a price no fill can have. It is no fill, but its block time
    can be read, and no row is served before its block: the Date is behind, and the run goes by this
    machine's clock (the fill 950 s old is history)."""
    started(desk)
    desk.service.skew = 200
    now = desk.ts + 850
    desk.service.pages[A] = page([fill(A, now - 950), fill(A, now - 10, price="1.7")]).text
    stats = desk.run(after=850)
    assert [(row["traded_at"], row["is_backfill"]) for row in desk.rows()] == [(at(now - 950), 1)]
    assert desk.store.kv_get(KV_POLLS)[A]["date_behind"] == 190
    assert "the Data API served rows dated up to 190 s after its Date header" in stats.note


@pytest.mark.parametrize("age", [b"\xb2", b"9" * 5000, b"10000000000"])
def test_an_age_header_that_is_no_cache_age_is_ignored(settings, store, age):
    """Hand-built (R3W-03, R3W-04): every answer of one round carries an Age header that is no cache
    age: a non-ASCII digit, 5,000 digits or 10**10 s. Before, the first two failed the whole run
    (ValueError) and the third sent the next poll of every wallet back to 1970. The header is
    ignored: the round stores the fills live, and the next polls start where rule B says."""
    service = RawAge()
    with respx.mock(assert_all_called=False) as mock:
        service.install(mock)
        settings.polygon_rpc_url = "none"
        settings.whale_active_days = 0
        service.board = board_of(A, B, C)
        desk = Desk(settings, store, service)
        started(desk)
        three_buys(desk, desk.ts + 10, gap=20)
        service.raw_age = age
        stats = desk.run(after=60)
        service.raw_age = None
        desk.run(after=60)
        desk.close()
    assert (stats.errors, stats.signals) == (0, 1)
    assert [row["is_backfill"] for row in desk.rows()] == [0, 0, 0]
    assert all(start >= desk.ts - 900 - 120 for _, start in service.polls[-3:])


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


def test_a_row_deferred_by_a_cold_poll_stays_history_when_a_warm_poll_stores_it(desk):
    """Hand-built (review finding R8): A and B bought before the desk's first poll, and C five seconds
    before it, served with 999 for a CTF token the lookup does not know yet. Rule B: every row of a
    cold poll is history, also when the next poll is the one that can store it."""
    tokens = load("dataapi_tokens_for_ctf_rows_with_outcome_index_999.json")["data"]
    unknown = "123456789012345678901234567890"
    late = fill(C, T0S - 5, token=unknown, index=999, outcome="", event_slug="")
    desk.service.add(fill(A, T0S - 300), fill(B, T0S - 200), late)
    first = desk.run()  # cold
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(A, 1), (B, 1)]
    assert "1 waiting for their outcome index" in first.note
    record = desk.store.kv_get(KV_POLLS)[C]
    assert record["resume_from"] == late["timestamp"] and len(record["cold_rows"]) == 1
    assert record["cold_rows"][0].startswith(late["transaction_hash"])

    desk.service.token_rows.append(
        dict(tokens[0], token_id=unknown, condition_id=OPEN, outcome_index=0, opposite_token_id=None)
    )
    second = desk.run(after=60)  # warm: C's row is read again and its outcome is known now
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(A, 1), (B, 1), (C, 1)]
    assert second.scanned == 0 and "1 new fill (0 live, 1 history)" in second.note
    [signal] = desk.signals()  # completed by C's fill, which happened before the desk was watching
    assert signal["is_backfill"] == 1 and signal["published_at"] == at(T0S - 5)
    assert desk.store.kv_get(KV_POLLS)[C] == {
        "at": iso(desk.clock.now),
        "start": T0S - 125,
        "resume_from": None,
        "served_at": desk.ts,
        "ahead": 0,
        "hwm": T0S - 5,
    }


def test_a_row_a_warm_poll_deferred_stays_live_when_its_outcome_is_known_after_the_window(desk):
    """Hand-built (ACC-5): B and C buy once the desk is watching; A's buy, 40 s after the first poll,
    is served with 999 for a CTF token the lookup learns only 980 s after that poll. A warm poll saw
    the row young, so it is stored live although it is older than the window by then (the give-up
    path agrees: a row given up after waiting is live too), and the cluster it completes is live."""
    tokens = load("dataapi_tokens_for_ctf_rows_with_outcome_index_999.json")["data"]
    unknown = "123456789012345678901234567890"
    started(desk)
    t = desk.ts
    late = fill(A, t + 40, token=unknown, index=999, outcome="", event_slug="")
    desk.service.add(fill(B, t + 20), fill(C, t + 30), late)
    desk.run(after=60)  # A's row is deferred
    for _ in range(7):
        desk.run(after=120)  # still unknown: deferred again, read again from its timestamp
    waiting = desk.store.kv_get(KV_POLLS)[A]
    desk.service.token_rows.append(
        dict(tokens[0], token_id=unknown, condition_id=OPEN, outcome_index=0, opposite_token_id=None)
    )
    healed = desk.run(after=80)  # 980 s after the first poll: the row is 940 s old
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(B, 0), (C, 0), (A, 0)]
    assert healed.scanned == 1 and "1 new fill (1 live, 0 history)" in healed.note
    (signal,) = desk.signals()
    assert (signal["is_backfill"], signal["published_at"]) == (0, at(t + 40))
    assert desk.store.funnel()["by_source"]["polymarket"]["scanned"] == 3
    # The poll record kept the row's standing while it waited, and forgets it once it is stored.
    assert waiting["resume_from"] == late["timestamp"] and "cold_rows" not in waiting
    assert [key.split(":")[0] for key in waiting.get("live_rows", [])] == [late["transaction_hash"]]
    assert "live_rows" not in desk.store.kv_get(KV_POLLS)[A]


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
    funnel = desk.store.funnel()["by_source"]["polymarket"]  # first seen 20 s old: a live row
    assert (funnel["scanned"], funnel["unparsed"], funnel["reasons"]) == (1, 1, {"pm_unreadable_row": 1})


def test_a_row_given_up_on_its_outcome_is_history_when_first_seen_older_than_the_window(desk):
    """Hand-built (R3W-08): one round is served from a CDN copy 900 s old, so two fills of A are first
    read by the next warm poll, older than the window by then. The readable one is stored as history;
    the one whose outcome stays unknown is given up at once and judged by the same rule: a history
    row, outside the funnel (before, it was counted as a live unreadable row)."""
    started(desk)
    desk.service.age = 900
    t = desk.ts + 60
    unknown = dict(token="123456789012345678901234567890", index=999, outcome="", event_slug="")
    desk.service.add(fill(A, t - 895), fill(A, t - 890, **unknown))
    desk.run(after=60)  # the copy holds neither
    desk.service.age = 0
    stats = desk.run(after=60)  # both are 950 s old or more
    assert [(row["address"], row["is_backfill"]) for row in desk.rows()] == [(A, 1)]
    bad = desk.store.query("SELECT why, is_backfill FROM unreadable_rows")
    assert [(row["why"], row["is_backfill"]) for row in bad] == [("outcome_unknown", 1)]
    assert (stats.scanned, stats.unparsed) == (0, 0) and "1 unreadable history row recorded" in stats.note


def test_rows_in_a_schema_the_desk_has_not_seen_fill_the_funnel_as_unreadable(desk):
    """Hand-built: once the desk is watching, every row carries a field the schema of 2026-12-13 does
    not have, as a change of the matching engine might add. No fill is stored or guessed at, and the
    rows are counted in the funnel as scanned and unreadable, so the feed cannot look merely quiet."""
    started(desk)
    start = desk.ts + 10
    desk.service.add(*(fill(w, start + i * 20, settlement_id=f"s{i}") for i, w in enumerate((A, B, C))))
    stats = desk.run(after=90)
    assert desk.rows() == [] and desk.signals() == []
    assert (stats.scanned, stats.unparsed) == (3, 3) and "3 unreadable rows counted" in stats.note
    funnel = desk.store.funnel()
    polymarket = funnel["by_source"]["polymarket"]
    assert (polymarket["scanned"], polymarket["unparsed"], polymarket[KEPT], polymarket[KILLED]) == (
        3,
        3,
        0,
        0,
    )
    assert polymarket["reasons"] == {"pm_unreadable_row": 3} and funnel["unparsed"] == 3
    assert desk.bot.describe()["unreadable_rows"] == {"unknown_field": 3}
    again = desk.run(after=60)  # served again inside the overlap: counted once
    assert again.unparsed == 0 and desk.store.funnel()["by_source"]["polymarket"]["scanned"] == 3
    check = {check.name: check for check in run(desk.bot.doctor())}["activity rows"]
    assert check.ok is False and check.detail.startswith(
        "3 unreadable rows recorded: 3 counted in the funnel (unknown_field 3); 3 of them"
    )


def test_a_fill_with_an_amount_no_fill_can_have_is_unreadable_and_never_scored(desk):
    """Hand-built (SEC-4): B's fill is served with the bare JSON number 1E+999 as its size (a finite
    Decimal, but inf as a float). It is recorded as an unreadable row (bad_size) and counted in the
    funnel; no infinite amount is stored and no cluster is built on it."""
    started(desk)
    rows = three_buys(desk, desk.ts + 10)
    rows[1]["size"] = Decimal("1E+999")
    del rows[1]["usdc_size"]
    stats = desk.run(after=150)
    assert [row["address"] for row in desk.rows()] == [A, C]
    assert desk.signals() == [] and stats.signals == 0
    assert desk.bot.describe()["unreadable_rows"] == {"bad_size": 1}
    funnel = desk.store.funnel()["by_source"]["polymarket"]
    assert (funnel["scanned"], funnel["unparsed"]) == (3, 1)
    assert desk.store.scalar("SELECT MAX(size) FROM whale_trades") == 200


def test_one_failing_wallet_does_not_stop_the_round(desk):
    """Hand-built: B's poll answers 500."""
    started(desk)
    before = desk.store.kv_get(KV_POLLS)[B]
    desk.service.add(fill(A, desk.ts + 10), fill(C, desk.ts + 20))
    desk.service.poll_status[B] = 500
    stats = desk.run(after=60)
    assert stats.errors == 1 and "polled 2 of 3 wallets (1 failed: HTTP 500)" in stats.note
    assert {row["address"] for row in desk.rows()} == {A, C}
    assert desk.store.kv_get(KV_POLLS)[B] == before  # its last successful poll is unchanged
    del desk.service.poll_status[B]
    desk.service.add(fill(B, desk.ts + 10))
    desk.run(after=60)
    # Still warm, from its last successful poll, which read no fill: one window back.
    assert desk.service.polls[-2] == (B, desk.ts - 900) and desk.rows(address=B)[0]["is_backfill"] == 0


def test_an_answer_that_raises_while_it_is_read_fails_its_wallet_not_the_run(desk, monkeypatch):
    """Hand-built (R3W-04): reading A's answer raises ValueError, as a malformed Age header did. That
    fails A's poll, counted and named in the note, not the whole run: B and C are polled and stored."""
    started(desk)
    three_buys(desk, desk.ts + 10, gap=20)
    real = pm.wallet_fills

    async def wallet_fills(http: Http, wallet: str, **kwargs: Any) -> pm.WalletFills:
        if wallet == A:
            raise ValueError("invalid literal for int() with base 10: '²'")
        return await real(http, wallet, **kwargs)

    monkeypatch.setattr(pm, "wallet_fills", wallet_fills)
    stats = desk.run(after=60)
    assert stats.errors == 1 and [row["address"] for row in desk.rows()] == [B, C]
    assert "polled 2 of 3 wallets (1 failed: invalid literal for int() with base 10: '²')" in stats.note


NESTED = "[" * 100_000 + "]" * 100_000  # deeper than Python's JSON parser follows (RecursionError)


@pytest.mark.parametrize(
    "body",
    [
        NESTED,
        '{"data": ' + NESTED + "}",
        '{"data": [], "pagination": {"has_more": true, "next_cursor": ' + NESTED + "}}",
    ],
    ids=["root", "data", "cursor"],
)
def test_an_answer_nested_deeper_than_the_parser_follows_fails_its_wallet_not_the_run(desk, body):
    """Hand-built (R4W-04): A's answer is JSON nested 100,000 deep, at its root, in ``data`` or in
    ``pagination.next_cursor``. Python's parser gives up on it with RecursionError, which no handler
    caught, so the whole run failed. It is a body that is not JSON: A's poll fails, counted and named
    in the note, and B and C are polled and stored."""
    started(desk)
    three_buys(desk, desk.ts + 10, gap=20)
    desk.service.pages[A] = body
    stats = desk.run(after=60)
    assert stats.errors == 1 and [row["address"] for row in desk.rows()] == [B, C]
    assert (
        "polled 2 of 3 wallets (1 failed: data-api /v2/activity: the body is not JSON (HTTP 200))"
        in stats.note
    )


def test_a_probe_answer_nested_deeper_than_the_parser_follows_fails_its_probe_not_the_run(
    settings, store, service
):
    """Hand-built (R4W-04): a new desk; A's probe answer is JSON nested 100,000 deep. Before, the
    RecursionError failed the whole run; now A's probe fails ("the answer is not JSON"), counted, and
    the list is built of B and C."""
    settings.polygon_rpc_url = "none"
    service.board = board_of(A, B, C)
    service.add(*(fill(w, T0S - DAY) for w in (A, B, C)))
    service.probe[A] = NESTED
    desk = Desk(settings, store, service)
    stats = desk.run()
    desk.close()
    assert stats.errors == 1 and [w["address"] for w in store.tracked_whales()] == [B, C]
    assert store.kv_get(KV_BUILD)["skipped"] == {**NO_SKIPS, "activity_unknown": 1}


def test_requests_that_get_no_answer_are_reported_with_their_reason(desk):
    """Hand-built (DOC-7): the Data API cannot be reached at all, so no request gets an HTTP answer
    (status 0). The run note and the doctor name the reason, never a bare HTTP 0."""
    started(desk)
    desk.service.unreachable = True
    stats = desk.run(after=3600)  # the hourly refresh asks for the board first
    why = "no answer: ConnectError: All connection attempts failed"
    assert f"leaderboard not fetched ({why}): the previous list is kept" in stats.note
    assert f"polled 0 of 3 wallets (3 failed, the last: {why})" in stats.note
    checks = {check.name: check for check in run(desk.bot.doctor())}
    assert checks["Polymarket Data API"].detail == f"status not read: {why}"
    assert checks["leaderboard"].detail == f"not read: {why}"
    assert f"leaderboard not fetched: {why}" in checks["tracked list"].detail
    assert "HTTP 0" not in stats.note + "".join(check.detail for check in checks.values())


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


def test_fills_dated_after_the_data_api_clock_are_unreadable_and_open_no_cluster(desk):
    """Hand-built (S13): three buys dated a week after the Data API's clock (its Date header), then
    three in year 9999. Before, the first were stored live, gave a signal dated a week ahead and
    kept its cluster open (its book asked for at every run) all week; the second made this run and
    every later one raise (year 10000 is out of range). Now each row is unreadable (bad_timestamp)."""
    started(desk)
    for when in (desk.ts + 7 * 86400, 253402300000):
        rows = [fill(wallet, when + i * 60) for i, wallet in enumerate((A, B, C))]
        for wallet, row in zip((A, B, C), rows, strict=True):
            desk.service.pages[wallet] = page([row]).text
        stats = desk.run(after=150)
        assert (stats.signals, stats.errors) == (0, 0)
    assert desk.rows() == [] and desk.signals() == []
    assert not desk.store.kv_get(KV_CLUSTERS) and desk.service.count["book"] == 0
    assert desk.bot.describe()["unreadable_rows"] == {"bad_timestamp": 6}
    desk.run(after=150)  # the next run goes through too


class OddDate(Service):
    """Every Data API answer carries ``date`` as its ``Date`` header, none when ``None``."""

    date: str | None = None

    def _dated(
        self, answer: Callable[[httpx.Request], httpx.Response]
    ) -> Callable[[httpx.Request], httpx.Response]:
        dated = super()._dated(answer)

        def odd(request: httpx.Request) -> httpx.Response:
            response = dated(request)
            raw = [(name, value) for name, value in response.headers.raw if name.lower() != b"date"]
            response.headers = httpx.Headers(raw + ([(b"date", self.date.encode())] if self.date else []))
            return response

        return odd


@pytest.mark.parametrize("date", [None, "Sunday, 13-Dec-26 12:00:00 GMT"])
def test_without_a_readable_date_this_machine_clock_bounds_block_times(settings, store, date):
    """Hand-built (R3W-03, S13): an answer without a ``Date``, or with one in a form the client does
    not read (RFC 850, obsolete), bounds no block time in the client. This machine's clock does, an
    hour and 300 s ahead: buys dated a week ahead and in year 9999 are unreadable (bad_timestamp);
    before, they were stored, and the second made every later run raise (year 10000 is out of
    range). A buy 450 s after this machine's clock, which may run behind, is read."""
    service = OddDate()
    service.date = date
    with respx.mock(assert_all_called=False) as mock:
        service.install(mock)
        settings.polygon_rpc_url = "none"
        settings.whale_active_days = 0
        service.board = board_of(A, B, C)
        desk = Desk(settings, store, service)
        started(desk)
        for when in (desk.ts + 7 * 86400, 253402300000):
            rows = [fill(wallet, when + i * 60) for i, wallet in enumerate((A, B, C))]
            for wallet, row in zip((A, B, C), rows, strict=True):
                service.pages[wallet] = page([row]).text
            stats = desk.run(after=150)
            assert (stats.signals, stats.errors) == (0, 0)
        assert desk.rows() == [] and desk.signals() == []
        assert desk.bot.describe()["unreadable_rows"] == {"bad_timestamp": 6}
        service.pages[A] = page([fill(A, desk.ts + 600)]).text
        stats = desk.run(after=150)  # the next run goes through too
        rows = [(row["address"], row["is_backfill"]) for row in desk.rows()]
        # A probe answer is bounded the same way (R4W-05): D's newest row, in year 9999, is unreadable,
        # so D is not tracked (before, it was, as a wallet trading until then).
        service.board = board_of(A, B, C, D)
        for wallet in (A, B, C):
            service.probe[wallet] = page([fill(wallet, desk.ts - 86400)]).text
        service.probe[D] = page([fill(D, 253402300000)]).text
        settings.whale_active_days = 30  # rebuilds the list at once, with probes
        probed = desk.run(after=150)
        tracked = [w["address"] for w in store.tracked_whales()]
        desk.close()
    assert stats.errors == 0 and rows == [(A, 0)]
    assert tracked == [A, B, C] and probed.signals == 0
    assert store.kv_get(KV_BUILD)["probes"]["unreadable"] == {"bad_timestamp": 1}


def test_without_a_date_a_probe_row_up_to_an_hour_after_this_machines_clock_is_read(settings, store):
    """Hand-built (R4W-05, R7W-04): no answer carries a Date, and A's newest trade is dated 1,800 s
    after this machine's clock, which may run behind the Data API's. A probe bounds the row's block
    time by this machine's clock an hour ahead (and 300 s), as a poll does: the row is read, A is
    active and tracked (bounded by this machine's clock alone, it would be unreadable and A left out)."""
    service = OddDate()
    with respx.mock(assert_all_called=False) as mock:
        service.install(mock)
        settings.polygon_rpc_url = "none"
        service.board = board_of(A)
        service.probe[A] = page([fill(A, T0S + 1800)]).text
        desk = Desk(settings, store, service)
        stats = desk.run()
        build = store.kv_get(KV_BUILD)
        desk.close()
    assert [w["address"] for w in store.tracked_whales()] == [A]
    assert stats.errors == 0 and "unreadable" not in build["probes"]


def test_the_poll_record_of_a_wallet_polled_no_more_is_dropped_once_it_is_cold(desk):
    """Hand-built (S38): the record of the last poll was kept for every wallet ever polled, and
    rewritten every round; the doctor kept counting what the last poll of a long-gone wallet said.
    A wallet that left the list and its extra window loses its record once that is older than the
    window, when a poll would start cold without it anyway."""
    desk.settings.whale_leaderboard_refresh_seconds = 300
    started(desk)
    desk.service.pages[C] = page([fill(C, desk.ts - 2000)]).text  # served whatever start says (ACC-8)
    desk.service.board = board_of(A, B)
    desk.run(after=300)  # rebuilt: C leaves now, and is polled for one more window
    desk.run(after=600)
    assert desk.store.kv_get(KV_POLLS)[C]["before_start"] == 1

    def doctor_says() -> str:
        return {check.name: check for check in run(desk.bot.doctor())}["activity rows"].detail

    assert "the last poll of 1 wallet served rows older than the requested start" in doctor_says()
    desk.run(after=301)  # C is polled no more; its last poll, 301 s old, could still start a warm one
    assert sorted(desk.store.kv_get(KV_POLLS)) == sorted([A, B, C])
    desk.run(after=600)  # 901 s old: dropped
    assert sorted(desk.store.kv_get(KV_POLLS)) == sorted([A, B])
    assert "older than the requested start" not in doctor_says()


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
    first = desk.run()  # cold: history, which no run counts (ACC-6); the note names the rows
    assert (first.scanned, first.unparsed, first.errors) == (0, 0, 0)
    assert "12 unreadable history rows recorded" in first.note
    assert len(desk.rows()) == 1 and desk.rows()[0]["is_backfill"] == 1
    second = desk.run(after=60)
    desk.close()
    assert "unreadable" not in second.note and len(desk.rows()) == 1  # the same rows: recorded once
    assert sum(desk.bot.describe()["unreadable_history_rows"].values()) == 12
    assert desk.bot.describe()["unreadable_rows"] == {}
    assert store.funnel()["by_source"]["polymarket"]["scanned"] == 0  # a cold poll reads history only
    assert store.history_counts()["by_source"]["polymarket"] == 13  # the fill and the 12 rows


@pytest.mark.parametrize("stamp", [0, -5])
def test_a_row_served_with_no_block_time_is_recorded_once(desk, stamp):
    """Hand-built (R3W-05): a row served with a timestamp of 0 or below has no block time: it is
    unreadable (bad_timestamp) and recorded once. A warm poll cannot date it, so it is a live row,
    as any undated row a warm poll sees first (a cold poll records it as history), and counted in
    the funnel. Before, the poll left it out as older than its start, and it left no trace."""
    started(desk)
    desk.service.pages[A] = page([fill(A, stamp), fill(A, desk.ts + 10)]).text
    stats = desk.run(after=60)
    bad = desk.store.query("SELECT why, is_backfill FROM unreadable_rows")
    assert [(row["why"], row["is_backfill"]) for row in bad] == [("bad_timestamp", 0)]
    assert (stats.scanned, stats.unparsed) == (2, 1) and "1 unreadable row counted" in stats.note
    again = desk.run(after=60)
    assert again.unparsed == 0 and desk.store.scalar("SELECT COUNT(*) FROM unreadable_rows") == 1


def test_a_fill_served_again_older_than_start_is_not_counted_twice(desk):
    """Hand-built (ACC-8): the Data API stops honouring ``start`` and serves A's page on every poll:
    a fill of 10 s after the first poll and one of 2,000 s before it, and from the third poll on
    one of 150 s after it, which moves the start of the next polls past the first. The fill already
    stored keeps its key when it is served older than start, so it is neither stored nor counted
    again; the old one, older than the window, is left out. The run note and the doctor say the
    filter was not honoured."""
    started(desk)
    old, row, newer = fill(A, desk.ts - 2000), fill(A, desk.ts + 10), fill(A, desk.ts + 150)
    desk.service.pages[A] = page([old, row]).text  # served whatever start says
    for _ in range(2):
        desk.run(after=60)
    desk.service.pages[A] = page([old, row, newer]).text
    for _ in range(3):
        stats = desk.run(after=60)
    assert desk.service.polls[-3][1] > row["timestamp"]  # the last polls asked for a later start
    keys = [r["ext_id"].split(":")[0] for r in desk.rows()]
    assert keys == [row["transaction_hash"], newer["transaction_hash"]]
    assert desk.store.scalar("SELECT COUNT(*) FROM unreadable_rows") == 0
    funnel = desk.store.funnel()["by_source"]["polymarket"]
    assert (funnel["scanned"], funnel["unparsed"]) == (2, 0) and stats.scanned == 0
    assert (
        "2 rows served older than the requested start (the start filter was not honoured), "
        "1 of them older than the window left out"
    ) in stats.note
    check = {check.name: check for check in run(desk.bot.doctor())}["activity rows"]
    assert check.ok is False and "the last poll of 1 wallet served rows older than the requested start" in (
        check.detail
    )


def test_rows_served_before_start_to_a_wallet_polled_no_more_do_not_fail_the_doctor(desk):
    """Hand-built (R3W-06): the Data API ignores start for B as long as B is polled, so the doctor's
    activity check fails. B then leaves the list and, once its extra window is over, is polled no
    more; its last poll record stays for one more window (S38), but it is no evidence of what the
    Data API does now: the check counts only the recent records of wallets still polled."""
    started(desk)
    desk.service.pages[B] = page([fill(B, desk.ts - 2000), fill(B, desk.ts + 10)]).text
    desk.run(after=60)
    assert desk.store.kv_get(KV_POLLS)[B]["before_start"] == 1
    assert {check.name: check for check in run(desk.bot.doctor())}["activity rows"].ok is False
    desk.service.board = board_of(A, C, D)
    desk.run(after=3600)  # the hourly refresh: B leaves the list and is polled for one more window
    for _ in range(16):
        desk.run(after=60)
    assert B not in {wallet for wallet, _ in desk.service.polls[-3:]}  # its extra window is over
    assert desk.store.kv_get(KV_POLLS)[B]["before_start"] == 2  # kept for one more window (S38)
    check = {check.name: check for check in run(desk.bot.doctor())}["activity rows"]
    assert (check.ok, check.detail) == (None, "no unreadable row recorded")


def test_rows_served_before_start_to_the_last_good_poll_of_a_failing_wallet_do_not_fail_the_doctor(desk):
    """Hand-built (R3W-06, R4W-06): the Data API ignores start for B once; then B's polls fail for
    longer than the window. B is still tracked, but its last good poll, older than the window, is no
    evidence of what the Data API does now: the doctor's activity check does not fail on it."""
    started(desk)
    desk.service.pages[B] = page([fill(B, desk.ts - 2000), fill(B, desk.ts + 10)]).text
    desk.run(after=60)
    desk.service.poll_status[B] = 500
    for _ in range(16):
        desk.run(after=60)
    assert B in {w["address"] for w in desk.store.tracked_whales()}
    assert desk.store.kv_get(KV_POLLS)[B]["before_start"] == 1  # 960 s old
    check = doctor(desk)["activity rows"]
    assert (check.ok, check.detail) == (None, "no unreadable row recorded")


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
        rec(D, T0S + 300, side="SELL", shares="400"),  # sold at 0.55: 220 dollars
        rec(E, T0S + 400, index=1, shares="300", price="0.45"),  # No bought at 0.45: 135 dollars paid
        rec(addr(6), T0S + 500, side="SELL", shares="100"),  # 55 dollars: below the minimum
    ]
    (cluster,) = find_clusters(fills, RULES)
    assert [w.address for w in cluster.opposing] == [D, E] and cluster.opposing_usd == Decimal("355.00")
    assert [w.address for w in cluster.counting] == [A, B, C]


def test_the_entry_price_is_the_price_of_the_net_position_the_signal_reports():
    """Hand-built fill records: A buys 1,000 at 0.50 and sells 700 of them at 0.52 inside the window;
    B and C buy 200 at 0.90. The counting wallets hold 300 + 200 + 200 net shares bought for
    150 + 180 + 180 dollars: the entry price is those 510 dollars over 700 shares, the figure printed
    next to them, not the 0.614 of every gross buy."""
    fills = [
        rec(A, T0S, shares="1000", price="0.50"),
        rec(A, T0S + 50, side="SELL", shares="700", price="0.52"),
        rec(B, T0S + 100, price="0.90"),
        rec(C, T0S + 200, price="0.90"),
    ]
    (cluster,) = find_clusters(fills, RULES)
    assert (cluster.net_usd, cluster.net_shares) == (Decimal("510.00"), Decimal("700"))
    assert cluster.entry_price == Decimal("510.00") / Decimal("700")
    assert round(cluster.entry_price, 4) == Decimal("0.7286")


def test_an_opposing_wallet_is_valued_at_the_dollars_it_traded_against_the_outcome():
    """Hand-built fill records: Yes trades at 0.95. D buys 2,100 No at 0.05 (105 dollars paid); E buys
    1,000 No at 0.05 (50 dollars: below the minimum); a sixth wallet sells 200 Yes at 0.95 (190
    dollars received); a seventh buys 100 Yes at 0.95 and 1,000 No at 0.10 (net 900 short, made by
    No bought at 0.10: 90 dollars, below the minimum). Not this outcome's price: what was traded."""
    fills = [
        rec(A, T0S, price="0.95"),
        rec(B, T0S + 100, price="0.95"),
        rec(C, T0S + 200, price="0.95"),
        rec(D, T0S + 300, index=1, shares="2100", price="0.05"),
        rec(E, T0S + 400, index=1, shares="1000", price="0.05"),
        rec(addr(6), T0S + 500, side="SELL", shares="200", price="0.95"),
        rec(addr(7), T0S + 600, shares="100", price="0.95"),
        rec(addr(7), T0S + 610, index=1, shares="1000", price="0.10"),
    ]
    (cluster,) = find_clusters(fills, RULES)
    assert [w.address for w in cluster.counting] == [A, B, C]
    assert [w.address for w in cluster.opposing] == [D, addr(6)]
    assert cluster.opposing_usd == Decimal("105.00") + Decimal("190.00")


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


def test_an_open_match_of_a_daily_league_series_is_not_a_recurring_intraday_market():
    """Raw fixture: the open CS2 match of gamma_markets_by_two_condition_ids.json. Its series
    (``counter-strike``) is served with recurrence ``daily``, the posting cadence of a league; the
    match itself does not recur, so a cluster completed four hours before its end is not rejected."""
    raw = next(m for m in load("gamma_markets_by_two_condition_ids.json") if m["slug"].startswith("cs2-"))
    match = pm.parse_market(raw)
    assert (match.closed, match.accepting_orders, match.recurrence) == (False, True, "daily")
    assert match.recurring_seconds is None and market_rejection(match, T0S, 900) is None
    end = int(datetime.fromisoformat(match.end_date.replace("Z", "+00:00")).timestamp())
    assert market_rejection(match, end - 899, 900)[0] == "pm_excluded_market"  # the end rule still holds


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


def test_buys_stored_just_before_a_crash_are_searched_after_the_restart(desk, monkeypatch):
    """Hand-built fills: A's and B's buys are stored and searched (no cluster yet); C's buy is stored
    and the process dies at once, before anything else is written. The restarted bot still finds the
    cluster: what to search comes from the stored rows, not from a second write."""
    started(desk)
    desk.service.add(fill(A, desk.ts + 10), fill(B, desk.ts + 20))
    desk.run(after=60)
    assert desk.signals() == [] and len(desk.rows()) == 2
    desk.service.add(fill(C, desk.ts + 30))
    save = type(desk.store).save_whale_trades

    def dies(self: Any, trades: Any) -> list[int]:
        ids = save(self, trades)
        if ids:
            raise SystemExit("killed right after the rows were committed")
        return ids

    monkeypatch.setattr(type(desk.store), "save_whale_trades", dies)
    with pytest.raises(SystemExit):
        desk.run(after=60)
    monkeypatch.undo()
    assert len(desk.rows()) == 3 and desk.signals() == []
    desk.restart()
    stats = desk.run(after=60)  # C's buy is not new to this poll: it is found by the search
    assert stats.signals == 1 and desk.signals()[0]["actor"] == "3 of 3 tracked wallets"
    assert desk.run(after=60).signals == 0  # searched once: nothing is built twice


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


def test_a_late_row_before_the_completing_fill_leaves_publication_and_history_flag_as_found(desk):
    """Hand-built (review finding R9; kept by design, see the module docstring): D joins the list at a
    refresh and its cold poll stores, as history, a buy made before C's. In time order D's row now
    completes the cluster, but the desk saw the cluster complete live with C's buy: ``published_at``
    and ``is_backfill`` stay as they were when it was found, and a live signal never turns history."""
    started(desk)
    start = desk.ts
    desk.service.add(fill(A, start + 10), fill(B, start + 20), fill(D, start + 50), fill(C, start + 200))
    desk.run(after=240)  # A, B and C are polled: C's buy completes the cluster
    (found,) = desk.signals()
    assert (found["actor"], found["published_at"], found["is_backfill"]) == (
        "3 of 3 tracked wallets",
        at(start + 200),
        0,
    )
    desk.service.board = board_of(A, B, C, D)
    desk.settings.whale_top_n = 4  # a list setting: the list is rebuilt at once, with D
    desk.run(after=60)
    assert desk.rows(address=D)[0]["is_backfill"] == 1  # D's first poll is cold
    (signal,) = desk.signals()
    assert (signal["actor"], signal["published_at"], signal["is_backfill"]) == (
        "4 of 4 tracked wallets",
        at(start + 200),
        0,
    )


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


def test_run_stats_count_one_outcome_per_new_live_record_as_the_funnel_does(settings, store, service):
    """Hand-built (ACC-6): at the first (cold) poll a history fill and a history row in a schema the
    desk has not seen; then a cluster of three, a sell and a live row in that schema; the same rows
    again; then an hourly refresh whose board has a row the parser cannot read. Each new live record
    is one outcome of the run that first records it, so scanned = kept + killed + unparsed (+ error
    fills) in every run, and the totals of the runs equal the funnel. History rows and board rows
    are no outcome of a run: the note, describe() and the doctor report them apart."""
    settings.polygon_rpc_url = "none"
    settings.whale_active_days = 0
    service.board = board_of(A, B, C)
    service.add(fill(A, T0S - 300), fill(B, T0S - 200, settlement_id="s0"))  # before the desk watched
    desk = Desk(settings, store, service)
    runs = [desk.run()]
    start = desk.ts + 10
    three_buys(desk, start)
    service.add(fill(A, start + 100, side="SELL", shares="10"), fill(C, start + 110, settlement_id="s1"))
    runs.append(desk.run(after=150))
    runs.append(desk.run(after=60))  # the same rows again, inside the overlap: nothing new
    service.board.append({"rank": 4, "user_id": "0x12", "pnl": Decimal("1"), "volume": Decimal("10")})
    runs.append(desk.run(after=3600))  # the hourly refresh
    check = {check.name: check for check in run(desk.bot.doctor())}["activity rows"]
    desk.close()
    for stats in runs:
        assert stats.errors == 0 and stats.scanned == stats.kept + stats.killed + stats.unparsed, stats
    assert [(r.scanned, r.kept, r.killed, r.unparsed) for r in runs] == [
        (0, 0, 0, 0),
        (5, 3, 1, 1),
        (0,) * 4,
        (0,) * 4,
    ]
    funnel = store.funnel()["by_source"]["polymarket"]
    for counted in ("scanned", "kept", "killed", "unparsed"):
        assert funnel[counted] == sum(getattr(stats, counted) for stats in runs), counted
    assert funnel["reasons"] == {"pm_not_buy": 1, "pm_unreadable_row": 1}
    assert "1 unreadable history row recorded" in runs[0].note
    assert "1 unreadable row counted" in runs[1].note
    assert "1 unreadable board row left out" in runs[3].note
    info = desk.bot.describe()
    assert (info["unreadable_rows"], info["unreadable_history_rows"]) == (
        {"unknown_field": 1},
        {"unknown_field": 1},
    )
    assert store.history_counts()["by_source"]["polymarket"] == 2  # the history fill and row
    assert check.detail.startswith(
        "2 unreadable rows recorded: 1 counted in the funnel (unknown_field 1), 1 history, outside it "
        "(unknown_field 1); 2 of them, in the last day"
    )


def test_a_fill_a_later_run_keeps_is_counted_once_and_named_in_the_note(desk):
    """Hand-built (ACC-6): A and B buy (no cluster yet: killed, pm_no_cluster); C's buy at the next
    run completes the cluster. The earlier fills are counted by the run that stored them; the run
    that keeps them says so in its note instead of counting them again."""
    started(desk)
    three_buys(desk, desk.ts + 10, wallets=(A, B), gap=20)
    one = desk.run(after=60)
    assert (one.scanned, one.kept, one.killed, one.kill_reasons) == (2, 0, 2, {"pm_no_cluster": 2})
    desk.service.add(fill(C, desk.ts + 10))
    two = desk.run(after=60)
    assert (two.scanned, two.kept, two.killed, two.signals) == (1, 1, 0, 1)
    assert "2 live fills of earlier runs changed: 2 now kept" in two.note
    funnel = desk.store.funnel()["by_source"]["polymarket"]
    assert funnel["scanned"] == one.scanned + two.scanned and funnel[KEPT] == 3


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
    # The run's three new fills end it as errors: each is one error of the run (ACC-6).
    assert desk.signals() == []
    assert (stats.scanned, stats.signals, stats.errors, stats.killed, stats.kept) == (3, 0, 3, 0, 0)
    assert [row["disposition"] for row in desk.rows()] == [ERROR] * 3
    assert all(
        "not emitted: the chain contradicts 1 of 3 fill(s)" in r["details"]["cluster_note"]
        for r in desk.rows()
    )
    assert desk.rows(address=B)[0]["details"]["onchain"]["verdict"] is False
    assert desk.store.funnel()["by_source"]["polymarket"][ERROR] == 3

    desk.service.receipts[rows[1]["transaction_hash"]] = receipt(rows[1])  # checked again while open
    again = desk.run(after=60)
    assert again.signals == 1 and [row["disposition"] for row in desk.rows()] == [KEPT] * 3
    assert again.kept == 0 and "3 live fills of earlier runs changed: 3 now kept" in again.note
    assert desk.signals()[0]["details"]["onchain_verified"] is True
    assert all(row["details"]["cluster_note"] is None for row in desk.rows())


def test_a_contradicted_cluster_is_emitted_once_nothing_contradicts_it_though_a_fill_is_unchecked(desk):
    """Hand-built fills; receipts constructed from the raw taker receipt, B's first with 190 shares,
    C's unknown to the node. Once the chain contradicts no fill the cluster is emitted, with
    onchain_verified null while C cannot be checked (docs/ARCHITECTURE.md)."""
    desk.settings.polygon_rpc_url = ""
    started(desk)
    rows = three_buys(desk, desk.ts + 10)
    desk.service.receipts = {row["transaction_hash"]: receipt(row) for row in rows}
    desk.service.receipts[rows[1]["transaction_hash"]] = receipt(rows[1], shares="190")
    desk.service.receipts[rows[2]["transaction_hash"]] = None  # the node does not know it yet
    desk.run(after=150)
    assert desk.signals() == [] and [row["disposition"] for row in desk.rows()] == [ERROR] * 3

    desk.service.receipts[rows[1]["transaction_hash"]] = receipt(rows[1])
    again = desk.run(after=60)
    assert again.signals == 1 and [row["disposition"] for row in desk.rows()] == [KEPT] * 3
    assert desk.signals()[0]["details"]["onchain_verified"] is None


def test_a_signal_emitted_unconfirmed_and_then_contradicted_is_marked_false_not_left_unconfirmed(desk):
    """Hand-built fills; the node answers 503 first (signal emitted, not checked), then serves
    receipts constructed from the raw taker receipt with B's at 190 shares. A signal cannot be
    withdrawn, so it is refreshed with onchain_verified false and its rows become errors."""
    desk.settings.polygon_rpc_url = ""
    started(desk)
    rows = three_buys(desk, desk.ts + 10)
    desk.service.rpc_status = 503
    desk.run(after=150)
    (first,) = desk.signals()
    assert first["details"]["onchain_verified"] is None
    desk.service.rpc_status = 200
    desk.service.receipts = {row["transaction_hash"]: receipt(row) for row in rows}
    desk.service.receipts[rows[1]["transaction_hash"]] = receipt(rows[1], shares="190")
    stats = desk.run(after=60)
    (signal,) = desk.signals()
    assert (signal["id"], signal["rescore"], stats.signals, stats.errors) == (first["id"], 1, 0, 1)
    assert "3 live fills of earlier runs changed: 3 now error" in stats.note
    assert signal["details"]["onchain_verified"] is False
    assert signal["details"]["onchain_reason"].startswith("the chain contradicts 1 of 3 fill(s)")
    assert [row["disposition"] for row in desk.rows()] == [ERROR] * 3


def test_a_contradicted_cluster_that_grows_is_never_published_with_its_new_numbers(desk):
    """Hand-built fills; receipts constructed from the raw taker receipt. The signal is emitted
    unconfirmed (node 503); then the chain contradicts B's fill while three more wallets join with
    200,000 shares each. The contradicted cluster is not emitted: the stored signal keeps the numbers
    it was emitted with and only records the contradiction, so the real CONVERGENCE re-scores it with
    the rubric's contradicted_on_chain veto (0, killed) and BRIEF alerts nothing. The same contradiction
    at the next run writes nothing."""
    desk.settings.polygon_rpc_url = ""
    wallets = (A, B, C, D, E, addr(6))
    desk.service.board = board_of(*wallets)
    started(desk)
    small = three_buys(desk, desk.ts + 10, wallets=wallets[:3], gap=10)
    desk.service.rpc_status = 503
    desk.run(after=60)
    (first,) = desk.signals()
    convergence = Convergence(desk.ctx)
    run(convergence.run_once())
    scored = desk.store.get_signal(first["id"])
    desk.service.rpc_status = 200
    big = [fill(w, small[0]["timestamp"] + 60 + 10 * i, shares="200000") for i, w in enumerate(wallets[3:])]
    desk.service.add(*big)
    desk.service.receipts = {row["transaction_hash"]: receipt(row) for row in (*small, *big)}
    desk.service.receipts[small[1]["transaction_hash"]] = receipt(small[1], shares="190")
    stats = desk.run(after=60)
    (signal,) = desk.signals()
    assert (stats.signals, stats.errors, signal["rescore"]) == (0, 3, 1)  # the run's three new fills
    assert (signal["actor"], signal["amount_usd"], signal["quantity"]) == (
        "3 of 6 tracked wallets",
        330.0,
        600.0,
    )
    facts = ("wallets", "wallet_count", "opposing", "price_now", "last_trade_at", "tx_hashes")
    assert {k: signal["details"][k] for k in facts} == {k: first["details"][k] for k in facts}
    assert signal["details"]["onchain_verified"] is False and first["details"]["onchain_verified"] is None
    assert signal["details"]["onchain_reason"].startswith("the chain contradicts 1 of 6 fill(s)")
    assert [row["disposition"] for row in desk.rows()] == [ERROR] * 6
    run(convergence.run_once())
    again = desk.store.get_signal(first["id"])
    assert (scored["score"], scored["status"]) == (63.0, "killed")
    assert (again["score"], again["status"], again["kill_reason"]) == (0.0, "killed", "score_below_threshold")
    assert again["score_detail"]["vetoed"] is True
    assert "contradicted_on_chain" in {c["code"] for c in again["score_detail"]["components"]}
    run(Brief(desk.ctx).run_once())
    assert desk.store.recent_alerts() == []
    later = desk.run(after=60)  # still contradicted, nothing new: the signal is not written again
    assert later.errors == 1 and desk.store.get_signal(first["id"])["rescore"] == 0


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
        ("clock", True),
        ("leaderboard", True),
        ("on-chain confirmation", None),
        ("tracked list", None),
        ("activity rows", None),
        ("settings", True),
    ]
    checks.pop(1)  # the clock: its Date header is the desk's clock (TIME-3)
    assert checks[0].detail == "serving 3 s behind the chain"
    assert checks[1].detail == (
        "all profit board answered: first 50 rows, 0 zero-volume artefacts, "
        "13 below the profit-per-share minimum"
    )
    assert checks[2].detail.startswith("off (POLYGON_RPC_URL=none)") and checks[3].detail == "not built yet"
    assert checks[4].detail == "no unreadable row recorded"
    assert checks[5].detail == "polls stay warm while a run takes less than 840 s (pause 60 s, window 900 s)"
    assert desk.service.count["rpc"] == 0 and desk.service.count["probe"] == 0
    assert desk.signals() == [] and desk.store.query("SELECT key FROM kv WHERE key LIKE 'whales:%'") == []

    desk.settings.polygon_rpc_url = ""  # the default keyless node
    desk.run()  # the list: the 37 wallets of the board that are not below the minimum
    checks = {check.name: check for check in run(desk.bot.doctor())}
    head = int(RAW_RECEIPT["blockNumber"], 16)  # the hand-built node answers the raw receipt's block
    node = checks["on-chain confirmation"]
    assert (node.ok, node.detail) == (True, f"polygon-bor-rpc.publicnode.com answers: block {head:,}")
    built = checks["tracked list"]
    assert built.ok is True and built.detail.startswith("37 of 50 wallets from 50 of 50 rows")
    desk.service.rpc_status = 503
    node = {check.name: check for check in run(desk.bot.doctor())}["on-chain confirmation"]
    assert node.ok is False and "polygon-bor-rpc.publicnode.com" in node.detail


def test_settings_that_make_every_poll_cold_or_a_cluster_impossible_are_named(desk):
    """Hand-built board (review finding R5). The engine pauses interval() after a run ends and rule B
    makes a poll cold when the last one is older than the window: with the window at its minimum (60 s)
    and the default poll (60 s) every poll is cold. A list of one wallet never holds the two a cluster
    needs. describe() and doctor() name such settings; the doctor also compares the window with the
    length of the last run in the engine's run log."""
    started(desk)
    assert desk.bot.describe()["warnings"] == ""
    desk.settings.whale_window_seconds = 60
    desk.settings.whale_top_n = 1
    desk.settings.whale_min_wallets = 2
    warnings = desk.bot.describe()["warnings"]
    assert warnings == (
        "WHALE_WINDOW_SECONDS (60) is not longer than the 60 s pause between runs: every poll is cold, "
        "every row history, and no live signal can appear; "
        "WHALE_TOP_N (1) is below WHALE_MIN_WALLETS (2): the tracked list alone can never make a cluster"
    )
    checks = {check.name: check for check in run(desk.bot.doctor())}
    assert (checks["settings"].ok, checks["settings"].detail) == (False, warnings)

    stats = desk.run(after=61)  # the list is rebuilt (WHALE_TOP_N changed); B and C left it, still polled
    assert "polled 3 of 3 wallets" in stats.note
    assert "3 polled cold: last polled more than the 60 s window ago" in stats.note
    checks = {check.name: check for check in run(desk.bot.doctor())}
    assert checks["tracked list"].ok is False
    assert checks["tracked list"].detail.endswith("; fewer than the 2 wallets a cluster needs")

    desk.settings.whale_window_seconds = 120
    desk.settings.whale_top_n = 50
    desk.store.execute(
        "INSERT INTO bot_runs(bot, started_at, finished_at, ok) VALUES(?, ?, ?, 1)",
        (BOT_WHALES, "2026-12-13T12:05:00Z", "2026-12-13T12:06:15Z"),
    )
    assert desk.bot.describe()["warnings"] == ""
    check = {check.name: check for check in run(desk.bot.doctor())}["settings"]
    assert (check.ok, check.detail) == (
        False,
        "the last run took 75 s, more than the 60 s that WHALE_WINDOW_SECONDS (120) leaves after the 60 s "
        "pause between runs: polls go cold and their rows are history",
    )
    desk.settings.whale_window_seconds = 900
    check = {check.name: check for check in run(desk.bot.doctor())}["settings"]
    assert (check.ok, check.detail) == (
        True,
        "polls stay warm while a run takes less than 840 s (pause 60 s, window 900 s); the last run took 75 s",
    )
    assert desk.signals() == []
