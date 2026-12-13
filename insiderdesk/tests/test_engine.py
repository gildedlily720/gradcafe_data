from __future__ import annotations

import asyncio

import httpx

from helpers import no_sleep, run
from insiderdesk.bots.base import Bot
from insiderdesk.config import Settings
from insiderdesk.engine import Engine
from insiderdesk.http import ConfigurationError, HostBlocked, Http
from insiderdesk.models import BOT_BRIEF, BOT_CONGRESS, BOT_CONVERGENCE, BOT_FORM4, BOT_WHALES, RunStats
from insiderdesk.store import Store


def make_bot(name: str, behaviour, *, enabled=(True, ""), pending=None, interval=0.01):
    calls: list[int] = []

    class Fake(Bot):
        def enabled(self):
            return enabled

        def interval(self):
            return interval

        async def run_once(self):
            calls.append(len(calls))
            result = behaviour(len(calls))
            if isinstance(result, Exception):
                raise result
            return result

    Fake.name = name
    if pending is not None:
        Fake.pending = lambda self: pending()
    return Fake, calls


def engine_with(settings: Settings, store: Store, specs: dict):
    http = Http(settings, store, sleep=no_sleep)
    engine = Engine(settings, store=store, http=http, bots={})
    calls = {}
    for name, (cls, c) in specs.items():
        engine.bots[name] = cls(engine.ctx)
        engine.state[name] = {
            "enabled": True,
            "reason": "",
            "running": False,
            "failures": 0,
            "next_run_at": None,
        }
        calls[name] = c
    return engine, http, calls


def test_cycle_runs_sources_then_pipeline_and_records_runs(settings, store):
    order: list[str] = []

    def tracker(name, stats):
        def behaviour(_n):
            order.append(name)
            return stats

        return behaviour

    specs = {
        BOT_FORM4: make_bot(BOT_FORM4, tracker(BOT_FORM4, RunStats(scanned=5, kept=1, killed=4, signals=1))),
        BOT_WHALES: make_bot(BOT_WHALES, tracker(BOT_WHALES, RunStats(scanned=2))),
        BOT_CONVERGENCE: make_bot(BOT_CONVERGENCE, tracker(BOT_CONVERGENCE, RunStats(signals=1))),
        BOT_BRIEF: make_bot(BOT_BRIEF, tracker(BOT_BRIEF, RunStats(signals=1))),
    }
    engine, http, _ = engine_with(settings, store, specs)

    async def go():
        try:
            return await engine.run_cycle()
        finally:
            await http.aclose()

    results = run(go())
    assert set(order[:2]) == {BOT_FORM4, BOT_WHALES} and order[2:] == [BOT_CONVERGENCE, BOT_BRIEF]
    assert results[BOT_FORM4].scanned == 5
    status = store.bot_status()
    assert status[BOT_FORM4]["last_run"]["ok"] == 1 and status[BOT_FORM4]["last_run"]["killed"] == 4
    assert store.kv_get("session_started_at") == engine.started_at


def test_one_failing_bot_does_not_stop_the_others(settings, store):
    specs = {
        BOT_FORM4: make_bot(BOT_FORM4, lambda n: RuntimeError("parser exploded")),
        BOT_CONGRESS: make_bot(BOT_CONGRESS, lambda n: HostBlocked(403, "https://x", 120.0)),
        BOT_WHALES: make_bot(BOT_WHALES, lambda n: RunStats(scanned=3)),
        BOT_CONVERGENCE: make_bot(BOT_CONVERGENCE, lambda n: RunStats()),
    }
    engine, http, calls = engine_with(settings, store, specs)

    async def go():
        try:
            return await engine.run_cycle()
        finally:
            await http.aclose()

    results = run(go())
    assert results[BOT_FORM4] is None and results[BOT_CONGRESS] is None
    assert results[BOT_WHALES].scanned == 3 and results[BOT_CONVERGENCE] is not None
    status = store.bot_status()
    assert (
        status[BOT_FORM4]["last_run"]["ok"] == 0
        and "parser exploded" in status[BOT_FORM4]["last_run"]["error"]
    )
    assert "cooling down" in status[BOT_CONGRESS]["last_run"]["note"]
    assert engine.state[BOT_FORM4]["failures"] == 1


def test_disabled_and_misconfigured_bots_report_why(settings, store):
    specs = {
        BOT_FORM4: make_bot(BOT_FORM4, lambda n: ConfigurationError("SEC_USER_AGENT is not set")),
        BOT_CONGRESS: make_bot(BOT_CONGRESS, lambda n: RunStats(), enabled=(False, "Senate opt-in missing")),
    }
    engine, http, calls = engine_with(settings, store, specs)

    async def go():
        try:
            return await engine.run_cycle()
        finally:
            await http.aclose()

    results = run(go())
    assert results == {BOT_FORM4: None, BOT_CONGRESS: None}
    assert calls[BOT_CONGRESS] == []  # never ran
    assert (
        engine.state[BOT_CONGRESS] | {"enabled": False, "reason": "Senate opt-in missing"}
        == engine.state[BOT_CONGRESS]
    )
    assert (
        engine.state[BOT_FORM4]["enabled"] is False and "SEC_USER_AGENT" in engine.state[BOT_FORM4]["reason"]
    )
    assert engine.status()[BOT_WHALES]["reason"] == "not selected"


def test_run_forever_wakes_pipeline_on_signals_and_skips_idle_runs(settings, store):
    backlog = {"n": 0}

    def source(n):
        backlog["n"] += 1
        return RunStats(scanned=1, signals=1)

    def score(n):
        backlog["n"] = 0
        return RunStats(signals=1)

    specs = {
        BOT_WHALES: make_bot(BOT_WHALES, source, interval=0.02),
        BOT_CONVERGENCE: make_bot(BOT_CONVERGENCE, score, pending=lambda: backlog["n"]),
        BOT_BRIEF: make_bot(BOT_BRIEF, lambda n: RunStats(), pending=lambda: 0),
    }
    engine, http, calls = engine_with(settings, store, specs)

    async def go():
        task = asyncio.create_task(engine.run_forever())
        await asyncio.sleep(0.25)
        engine.stop()
        await asyncio.wait_for(task, 2)
        await http.aclose()

    run(go())
    assert len(calls[BOT_WHALES]) >= 3
    assert len(calls[BOT_CONVERGENCE]) >= 1  # woken by the source bot, not by the 30s tick
    assert calls[BOT_BRIEF] == []  # nothing pending: no empty runs recorded
    assert store.scalar("SELECT COUNT(*) FROM bot_runs WHERE bot = ?", (BOT_BRIEF,)) == 0


def test_unknown_bot_name_is_rejected(settings, store):
    import pytest

    with pytest.raises(ValueError):
        Engine(settings, store=store, http=Http(settings, store), bot_names=["form4", "nonsense"])


def test_the_next_pass_backs_off_after_failures_and_waits_out_a_cool_down(settings, store):
    fake, _ = make_bot(BOT_CONGRESS, lambda n: RunStats(), interval=60.0)
    engine, http, _ = engine_with(settings, store, {BOT_CONGRESS: (fake, [])})
    state = engine.state[BOT_CONGRESS]
    assert engine.next_delay(BOT_CONGRESS, RunStats()) == 60.0
    state["failures"] = 3  # a failed pass returns no stats: 60 s doubled twice
    assert engine.next_delay(BOT_CONGRESS, None) == 240.0
    state["failures"] = 9
    assert engine.next_delay(BOT_CONGRESS, None) == 900.0  # capped
    state["failures"] = 0
    http._block("disclosures-clerk.house.gov", at_least=600.0)
    # A pass that finished, but with item errors, while the host cools down: wait the cool-down out.
    assert 600.0 < engine.next_delay(BOT_CONGRESS, RunStats(errors=2)) <= 605.0
    # A clean pass keeps its cadence: the HTTP layer refuses early requests on its own.
    assert engine.next_delay(BOT_CONGRESS, RunStats()) == 60.0
    state["enabled"] = False
    assert engine.next_delay(BOT_CONGRESS, RunStats(errors=2)) == 300.0


def test_each_run_records_only_the_requests_it_sent(settings, store):
    """The source bots of a cycle run at the same time on one Http. Each run records the requests
    it sent itself; a difference of the shared total would also count the other bot's."""
    plan = {BOT_FORM4: ("a.example.org", 3), BOT_WHALES: ("b.example.org", 5)}

    def chatty(name: str) -> type[Bot]:
        host, count = plan[name]

        class Chatty(Bot):
            def enabled(self):
                return True, ""

            def interval(self):
                return 0.01

            async def run_once(self):
                for _ in range(count):
                    await self.http.get(f"https://{host}/ping")
                    await asyncio.sleep(0)  # the other bot sends in between
                return RunStats(scanned=count)

        Chatty.name = name
        return Chatty

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    http = Http(settings, store, sleep=no_sleep, transport=transport)
    engine = Engine(settings, store=store, http=http, bots={})
    for name in plan:
        engine.bots[name] = chatty(name)(engine.ctx)
        engine.state[name] = {
            "enabled": True,
            "reason": "",
            "running": False,
            "failures": 0,
            "next_run_at": None,
        }

    async def go():
        try:
            return await engine.run_cycle()
        finally:
            await http.aclose()

    results = run(go())
    assert http.total_requests == 8
    assert {name: results[name].requests for name in plan} == {BOT_FORM4: 3, BOT_WHALES: 5}
    status = store.bot_status()
    assert {name: status[name]["last_run"]["requests"] for name in plan} == {BOT_FORM4: 3, BOT_WHALES: 5}
