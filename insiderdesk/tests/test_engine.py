from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

from helpers import no_sleep, run
from insiderdesk import engine as engine_module
from insiderdesk.bots.base import Bot
from insiderdesk.config import MAX_DAYS, MAX_INTERVAL_SECONDS, MAX_WINDOW_SECONDS, Settings
from insiderdesk.engine import Engine
from insiderdesk.http import ConfigurationError, HostBlocked, Http
from insiderdesk.models import BOT_BRIEF, BOT_CONGRESS, BOT_CONVERGENCE, BOT_FORM4, BOT_WHALES, RunStats
from insiderdesk.store import Store
from insiderdesk.timeutil import iso, parse_iso, utcnow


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


# --- a database that refuses writes for a while -----------------------------------------------------
DB_ERRORS = ["database is locked", "database or disk is full"]


@pytest.mark.parametrize("message", DB_ERRORS)
def test_a_database_error_never_ends_a_bot_loop(settings, store, monkeypatch, caplog, message):
    """A write the database refuses for a while (a lock held past the busy timeout, a full disk), in
    a bot's own pass or in the loop's bookkeeping of it, is logged with its reason and the loop goes
    on: once the database takes writes again, every bot runs again."""
    broken = {"on": False}

    def flaky(method):
        def call(*args, **kwargs):
            if broken["on"]:
                raise sqlite3.OperationalError(message)
            return method(*args, **kwargs)

        return call

    for name in ("start_run", "finish_run"):
        monkeypatch.setattr(store, name, flaky(getattr(store, name)))

    def source(_n):
        if broken["on"]:
            raise sqlite3.OperationalError(message)  # the pass's own write fails too
        return RunStats(scanned=1, signals=1)

    specs = {
        BOT_FORM4: make_bot(BOT_FORM4, source),
        BOT_CONVERGENCE: make_bot(BOT_CONVERGENCE, lambda n: RunStats(), pending=lambda: 1),
        BOT_BRIEF: make_bot(BOT_BRIEF, lambda n: RunStats(), pending=lambda: 1),
    }
    engine, http, calls = engine_with(settings, store, specs)
    engine.next_delay = lambda name, stats: 0.01  # the back-off has its own test: here the loops must live
    monkeypatch.setattr(engine_module, "PIPELINE_TICK_SECONDS", 0.01)
    seen: dict[str, int] = {}

    async def go():
        task = asyncio.create_task(engine.run_forever())
        try:
            await asyncio.sleep(0.15)
            broken["on"] = True
            await asyncio.sleep(0.25)
            broken["on"] = False
            seen.update({name: len(c) for name, c in calls.items()})
            await asyncio.sleep(0.4)
            assert not task.done(), task
        finally:
            engine.stop()
            await asyncio.wait_for(task, 5)
            await http.aclose()

    with caplog.at_level(logging.WARNING, logger="insiderdesk"):
        run(go())
    for name, c in calls.items():
        assert len(c) > seen[name], f"{name} never ran again after the database recovered"
    logged = [r for r in caplog.records if message in r.getMessage()]
    assert logged, caplog.text
    assert any("FORM 4 WATCH" in r.getMessage() for r in logged)
    assert store.scalar("SELECT COUNT(*) FROM bot_runs WHERE ok = 1") > 0


def test_a_failing_pipeline_pass_backs_off_until_woken(settings, store, monkeypatch):
    """A failed CONVERGENCE or BRIEF pass waits longer before the next timed pass (a locked
    database costs a busy wait per write), but new signals still wake it at once."""
    monkeypatch.setattr(engine_module, "PIPELINE_TICK_SECONDS", 30.0)
    locked = sqlite3.OperationalError("database is locked")
    specs = {BOT_CONVERGENCE: make_bot(BOT_CONVERGENCE, lambda n: locked if n < 10 else RunStats())}
    engine, http, _ = engine_with(settings, store, specs)
    assert engine.pipeline_delay() == 30.0
    run(engine._pipeline_pass())
    assert engine.pipeline_delay() == 60.0
    for _ in range(8):
        run(engine._pipeline_pass())
    assert engine.pipeline_delay() == engine_module.PIPELINE_MAX_BACKOFF_SECONDS
    run(engine._pipeline_pass())  # the tenth pass works
    assert engine.pipeline_delay() == 30.0
    run(http.aclose())


def test_the_pipeline_back_off_ends_once_a_pass_has_no_failure(settings, store, monkeypatch):
    """CONVERGENCE failed once (the database refused its run record, say) and then has nothing to
    score, so it is not run again and its own failure count stays at 1. The timed passes, which carry
    BRIEF's delivery retries, still go back to the tick."""
    monkeypatch.setattr(engine_module, "PIPELINE_TICK_SECONDS", 30.0)
    work = {"convergence": 1}

    def converge(_n):
        work["convergence"] = 0  # nothing left to score after this pass
        return sqlite3.OperationalError("database is locked")

    specs = {
        BOT_CONVERGENCE: make_bot(BOT_CONVERGENCE, converge, pending=lambda: work["convergence"]),
        BOT_BRIEF: make_bot(BOT_BRIEF, lambda n: RunStats(), pending=lambda: 1),  # a retry is due every pass
    }
    engine, http, calls = engine_with(settings, store, specs)
    run(engine._pipeline_pass())
    assert engine.state[BOT_CONVERGENCE]["failures"] == 1 and engine.pipeline_delay() == 60.0
    run(engine._pipeline_pass())
    assert calls[BOT_CONVERGENCE] == [0] and calls[BOT_BRIEF] == [0, 1]
    assert engine.state[BOT_CONVERGENCE]["failures"] == 1  # still what its last run did
    assert engine.pipeline_delay() == 30.0
    run(http.aclose())


def test_a_write_lock_held_elsewhere_stalls_the_event_loop_briefly_not_until_it_is_released(
    settings, store, monkeypatch
):
    """Store calls on the event loop block it while SQLite waits for another connection's write lock,
    and every bot (and under `run` the terminal) freezes meanwhile: a 12 s lock froze them for 12 s.
    The loop's connection gives up after LOOP_BUSY_TIMEOUT_SECONDS; the pass fails and backs off."""
    monkeypatch.setattr(engine_module, "LOOP_BUSY_TIMEOUT_SECONDS", 0.2)
    specs = {BOT_FORM4: make_bot(BOT_FORM4, lambda n: RunStats(), interval=0.01)}
    engine, http, calls = engine_with(settings, store, specs)

    def hold_the_write_lock() -> None:  # another process writing, for 2 s
        other = sqlite3.connect(settings.db_path)
        other.execute("BEGIN IMMEDIATE")
        time.sleep(2.0)
        other.rollback()
        other.close()

    async def go() -> list[float]:
        ticks: list[float] = []

        async def tick() -> None:  # what the terminal's requests see of the loop
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)

        task = asyncio.create_task(engine.run_forever())
        ticker = asyncio.create_task(tick())
        holder = threading.Thread(target=hold_the_write_lock)
        try:
            await asyncio.sleep(0.1)
            holder.start()
            while holder.is_alive():
                await asyncio.sleep(0.05)
            return ticks
        finally:
            ticker.cancel()
            engine.stop()
            await asyncio.wait_for(task, 5)
            await http.aclose()
            holder.join(5)

    ticks = run(go())
    stall = max(b - a for a, b in zip(ticks, ticks[1:], strict=False))
    assert stall < 1.0, f"the event loop stood still for {stall:.2f} s"
    assert calls[BOT_FORM4], "the bot ran before the lock"
    assert engine.state[BOT_FORM4]["failures"] >= 1  # the refused pass is counted, and backs off


def test_a_loop_that_ends_anyway_closes_the_desk_with_an_error(settings, store, caplog):
    """Should a loop still end (a bug outside every guard), the desk does not stay up without it:
    run_forever raises, so `insiderdesk run` exits non-zero and systemd (Restart=on-failure)
    starts it again."""
    specs = {
        BOT_WHALES: make_bot(BOT_WHALES, lambda n: RunStats(), interval=0.01),
        BOT_FORM4: make_bot(BOT_FORM4, lambda n: RunStats(), interval=0.01),
    }
    engine, http, calls = engine_with(settings, store, specs)
    real_loop = engine._source_loop

    async def loop(name):
        if name == BOT_FORM4:
            raise RuntimeError("a bug in the loop itself")
        await real_loop(name)

    engine._source_loop = loop

    async def go():
        try:
            with pytest.raises(RuntimeError, match="bot:form4"):
                await asyncio.wait_for(engine.run_forever(), 5)
        finally:
            await http.aclose()

    with caplog.at_level(logging.ERROR, logger="insiderdesk"):
        run(go())
    assert any(
        r.levelno >= logging.ERROR and "a bug in the loop itself" in (r.getMessage() + str(r.exc_info))
        for r in caplog.records
    ), caplog.text
    assert calls[BOT_WHALES], "the other loops ran until the desk closed"


@pytest.mark.parametrize("interval", [1e12, math.inf, math.nan], ids=["year-33715", "inf", "nan"])
def test_a_next_pass_past_the_calendar_never_ends_a_bot_loop(settings, store, interval):
    """A next pass the calendar cannot hold (1e12 seconds from now is in the year 33715) raised in
    the loop after the first pass, and the desk closed (R8M-04). Its time is now unknown and the bot
    waits it out. An interval that is not a finite number counts as 300 seconds: NaN would run the
    next pass at once, infinity never."""
    specs = {
        BOT_FORM4: make_bot(BOT_FORM4, lambda n: RunStats(scanned=1), interval=interval),
        BOT_WHALES: make_bot(BOT_WHALES, lambda n: RunStats(), interval=0.01),
    }
    engine, http, calls = engine_with(settings, store, specs)

    async def go():
        task = asyncio.create_task(engine.run_forever())
        try:
            await asyncio.sleep(0.3)
            assert not task.done(), task
        finally:
            engine.stop()
            await asyncio.wait_for(task, 5)
            await http.aclose()

    started = time.time()
    run(go())
    assert len(calls[BOT_FORM4]) == 1 and len(calls[BOT_WHALES]) > 1
    due = engine.state[BOT_FORM4]["next_run_at"]
    if math.isfinite(interval):
        assert due is None
    else:
        assert parse_iso(due).timestamp() == pytest.approx(started + 300, abs=5)


def test_the_desk_runs_with_every_interval_and_day_count_at_its_maximum(settings, store, monkeypatch, capsys):
    """Each maximum (tests/test_config.py) keeps the time arithmetic inside the calendar: the source
    loops write down a next pass a week ahead and go on, and CONVERGENCE (which reads both cluster
    windows) and BRIEF score and brief fresh signals with no error."""
    from factories import congress_signal, insider_signal
    from insiderdesk.bots.brief import Brief
    from insiderdesk.bots.convergence import Convergence

    polls = ("FORM4_POLL_SECONDS", "HOUSE_POLL_SECONDS", "SENATE_POLL_SECONDS", "WHALE_POLL_SECONDS")
    days = ("FORM4_CLUSTER_DAYS", "CONGRESS_CLUSTER_DAYS", "CONGRESS_BACKFILL_DAYS", "WHALE_ACTIVE_DAYS")
    env = dict.fromkeys((*polls, "WHALE_LEADERBOARD_REFRESH_SECONDS"), f"{MAX_INTERVAL_SECONDS:.0f}")
    env.update(dict.fromkeys((*days, "PAPER_HOLD_DAYS"), str(MAX_DAYS)))
    env["WHALE_WINDOW_SECONDS"] = f"{MAX_WINDOW_SECONDS:.0f}"
    limits = Settings.load(env, use_files=False)
    for name in env:
        setattr(settings, name.lower(), getattr(limits, name.lower()))
    now = utcnow()
    insider, _ = store.upsert_signal(insider_signal(published_at=iso(now)))
    congress, _ = store.upsert_signal(
        congress_signal(published_at=iso(now), event_time=now.date().isoformat())
    )
    specs = {
        BOT_FORM4: make_bot(BOT_FORM4, lambda n: RunStats(), interval=settings.form4_poll_seconds),
        BOT_CONGRESS: make_bot(BOT_CONGRESS, lambda n: RunStats(), interval=settings.senate_poll_seconds),
        BOT_WHALES: make_bot(BOT_WHALES, lambda n: RunStats(), interval=settings.whale_poll_seconds),
        BOT_CONVERGENCE: (Convergence, []),
        BOT_BRIEF: (Brief, []),
    }
    engine, http, calls = engine_with(settings, store, specs)
    monkeypatch.setattr(engine_module, "PIPELINE_TICK_SECONDS", 0.01)

    async def go():
        task = asyncio.create_task(engine.run_forever())
        try:
            for _ in range(100):
                await asyncio.sleep(0.05)
                if all(
                    store.get_signal(sid)["status"] in {"briefed", "killed"} for sid in (insider, congress)
                ):
                    break
            assert not task.done(), task
        finally:
            engine.stop()
            await asyncio.wait_for(task, 5)
            await http.aclose()

    run(go())
    assert {name: len(calls[name]) for name in (BOT_FORM4, BOT_CONGRESS, BOT_WHALES)} == dict.fromkeys(
        (BOT_FORM4, BOT_CONGRESS, BOT_WHALES), 1
    )
    for name in (BOT_FORM4, BOT_CONGRESS, BOT_WHALES):
        due = parse_iso(engine.state[name]["next_run_at"])
        assert (due - now).total_seconds() == pytest.approx(MAX_INTERVAL_SECONDS, abs=60), name
    status = store.bot_status()
    assert status[BOT_CONVERGENCE]["last_run"]["errors"] == 0 and status[BOT_BRIEF]["last_run"]["errors"] == 0
    assert store.get_signal(insider)["status"] == "briefed" and "INSIDER BUY" in capsys.readouterr().out
    row = store.get_signal(congress)
    assert (row["status"], row["kill_reason"]) in {("briefed", None), ("killed", "score_below_threshold")}, (
        row
    )


# --- one desk per database -----------------------------------------------------------------------------
@pytest.mark.skipif(engine_module.fcntl is None, reason="no flock on this platform")
def test_the_desk_lock_lets_one_desk_hold_a_database(tmp_path):
    db = tmp_path / "desk.db"
    first = engine_module.DeskLock(db)
    assert first.acquire() is True and first.held
    assert first.acquire() is True  # holding it already: nothing changes
    assert Path(f"{db}.lock").read_text().strip() == str(os.getpid())
    second = engine_module.DeskLock(db)
    with pytest.raises(
        engine_module.DeskBusy,
        match=rf"another desk is already running on .*desk\.db \(process {os.getpid()}\)",
    ):
        second.acquire()
    assert not second.held
    other = engine_module.DeskLock(tmp_path / "other.db")  # another database is another desk
    assert other.acquire() is True and other.held
    other.release()
    first.release()
    assert not first.held and Path(f"{db}.lock").read_text() == ""
    assert second.acquire() is True and second.held  # free again once the first desk let go
    second.release()
    second.release()  # twice is harmless


@pytest.mark.skipif(engine_module.fcntl is None, reason="no flock on this platform")
@pytest.mark.parametrize("linked", ["file", "folder"])
def test_a_second_desk_reaching_the_database_through_a_symbolic_link_is_refused(tmp_path, linked):
    """SQLite follows the link, so both desks would write the same file and its -wal."""
    real = tmp_path / "real"
    real.mkdir()
    db = real / "desk.db"
    Store(db).close()
    elsewhere = tmp_path / "elsewhere"
    if linked == "file":
        elsewhere.mkdir()
        link = elsewhere / "link.db"
        link.symlink_to(db)
    else:
        elsewhere.symlink_to(real, target_is_directory=True)
        link = elsewhere / "desk.db"
    first = engine_module.DeskLock(db)
    assert first.acquire()
    try:
        with pytest.raises(engine_module.DeskBusy, match=rf"already running on {re.escape(str(link))} "):
            engine_module.DeskLock(link).acquire()  # named as the operator gave it
    finally:
        first.release()
    assert sorted(p.name for p in real.iterdir() if p.suffix == ".lock") == ["desk.db.lock"]
    if linked == "file":
        assert not any(p.suffix == ".lock" for p in elsewhere.iterdir())


def test_the_desk_lock_waits_for_the_store_to_create_a_new_folder(tmp_path):
    lock = engine_module.DeskLock(tmp_path / "new" / "desk.db")
    assert lock.acquire() is False and not lock.held  # no folder, so no desk can be using it
    assert not (tmp_path / "new").exists()  # creating the folder (and its mode) is the store's job
    lock.release()


def test_a_pass_whose_record_the_database_refuses_counts_as_failed(settings, store, monkeypatch, caplog):
    """The pass worked but its record was refused: the database is refusing writes, which `once
    --strict` must report and the loop must back off from."""
    engine = Engine(settings, store=store, bot_names=[BOT_CONVERGENCE])

    def refuse(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(store, "finish_run", refuse)
    try:
        assert run(engine.run_bot(BOT_CONVERGENCE)) is None
        assert engine.state[BOT_CONVERGENCE]["failures"] == 1
        assert (
            "the database refused the record of a run (OperationalError: database or disk is full)"
            in caplog.text
        )
    finally:
        run(engine.aclose())
