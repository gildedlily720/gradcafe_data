from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from insiderdesk.models import (
    DIR_BUY,
    DIR_OTHER,
    ERROR,
    KEPT,
    KILLED,
    KIND_CONGRESS_TRADE,
    KIND_INSIDER_BUY,
    SRC_FORM4,
    SRC_HOUSE,
    SRC_POLYMARKET,
    SRC_SENATE,
    UNPARSED,
    Filing,
    RunStats,
    Score,
    ScoreComponent,
    Signal,
    Transaction,
)
from insiderdesk.store import (
    SIG_BRIEFED,
    SIG_KILLED,
    SIG_NEW,
    SIG_PASSED,
    SIG_SUPPRESSED,
    OutdatedDatabase,
    Store,
)
from insiderdesk.timeutil import iso, utcnow


def form4(
    ext_id="0001-26-000001", *, disposition=KEPT, kill_reason=None, ticker="ACME", cik="0000001", rows=None
):
    if rows is None:
        rows = [
            Transaction(
                seq=0, tx_code="P", direction=DIR_BUY, disposition=KEPT, actor="Doe Jane", actor_id="0009",
                actor_role="CEO", ticker=ticker, tx_date="2026-12-10", shares=10_000, price=30.0, value=300_000.0,
                owner="D", details={"issuer_cik": cik},
            ),
            Transaction(
                seq=1, tx_code="A", direction=DIR_OTHER, disposition=KILLED, kill_reason="f4_grant_award",
                actor="Doe Jane", actor_id="0009", ticker=ticker, tx_date="2026-12-10", shares=500, price=0.0,
                details={"issuer_cik": cik},
            ),
        ]  # fmt: skip
    return Filing(
        source=SRC_FORM4, ext_id=ext_id, url=f"https://www.sec.gov/x/{ext_id}", actor="Doe Jane", actor_id="0009",
        disposition=disposition, kill_reason=kill_reason, subject=ticker, subject_name="Acme Corp", form_type="4",
        published_at="2026-12-11T21:32:05Z", transactions=rows, payload={"issuer_cik": cik},
    )  # fmt: skip


def signal(key="k1", subject="ACME"):
    return Signal(
        kind=KIND_INSIDER_BUY, key=key, bot="form4", subject=subject, subject_name="Acme Corp", actor="Doe Jane",
        direction=DIR_BUY, official_url="https://www.sec.gov/x", actor_role="CEO", amount_usd=300_000.0,
        quantity=10_000, entry_price=30.0, event_time="2026-12-10", published_at="2026-12-11T21:32:05Z",
        filing_ids=[1], details={"cluster": 1},
    )  # fmt: skip


def test_save_filing_is_idempotent_and_stores_rows(store: Store):
    fid, created = store.save_filing(form4())
    assert created
    again, created_again = store.save_filing(form4())
    assert (again, created_again) == (fid, False)
    stored = store.get_filing(fid)
    assert stored["n_rows"] == 2 and stored["n_kept"] == 1
    assert stored["payload"] == {"issuer_cik": "0000001"}
    rows = store.filing_rows(fid)
    assert [r["tx_code"] for r in rows] == ["P", "A"]
    assert rows[0]["issuer_cik"] == "0000001" and rows[0]["ticker"] == "ACME"
    assert rows[1]["kill_reason"] == "f4_grant_award"


def test_error_filings_are_retried_and_replaced(store: Store):
    err = form4(disposition=ERROR, rows=[])
    fid, created = store.save_filing(err)
    assert created
    assert store.known_filing_ids(SRC_FORM4, ["0001-26-000001"]) == set()  # an ERROR counts as unknown
    assert store.known_filing_ids(SRC_FORM4, ["0001-26-000001"], include_errors=True) == {"0001-26-000001"}
    # A second failure does not duplicate the placeholder.
    assert store.save_filing(form4(disposition=ERROR, rows=[])) == (fid, False)
    new_id, created = store.save_filing(form4())
    assert created and new_id != fid
    assert store.known_filing_ids(SRC_FORM4, ["0001-26-000001", "nope"]) == {"0001-26-000001"}
    assert store.scalar("SELECT COUNT(*) FROM filings") == 1
    assert store.scalar("SELECT COUNT(*) FROM transactions") == 2


def test_save_filing_rejects_whale_source(store: Store):
    bad = form4()
    bad.source = SRC_POLYMARKET
    with pytest.raises(ValueError):
        store.save_filing(bad)


def test_kept_rows_filters(store: Store):
    store.save_filing(form4("a"))
    store.save_filing(form4("b", ticker="OTHR", cik="0000002"))
    rows = store.kept_rows(source=SRC_FORM4, ticker="acme")
    assert (
        len(rows) == 1
        and rows[0]["filing_ext_id"] == "a"
        and rows[0]["published_at"] == "2026-12-11T21:32:05Z"
    )
    assert len(store.kept_rows(issuer_cik="0000002")) == 1
    assert len(store.kept_rows(ticker="ZZZ", issuer_cik="0000001")) == 1  # either identifier matches
    assert store.kept_rows(ticker="ACME", since_date="2026-12-11") == []
    assert len(store.kept_rows(ticker="ACME", since_date="2026-12-10", until_date="2026-12-10")) == 1
    assert store.kept_rows(ticker="ACME", direction="sell") == []
    assert len(store.kept_rows(source=[SRC_FORM4, SRC_HOUSE])) == 2


def test_funnel_counts_every_disposition(store: Store):
    store.save_filing(form4("kept"))
    store.save_filing(form4("grant", disposition=KILLED, kill_reason="f4_grant_award", rows=[]))
    store.save_filing(form4("sale", disposition=KILLED, kill_reason="f4_sale", rows=[]))
    store.save_filing(form4("sale2", disposition=KILLED, kill_reason="f4_sale", rows=[]))
    paper = Filing(source=SRC_HOUSE, ext_id="8220001", url="u", actor="Rep X", disposition=UNPARSED,
                   kill_reason="ptr_paper_unparsed", form_type="PTR-paper")  # fmt: skip
    store.save_filing(paper)
    backfill = form4("old", disposition=KILLED, kill_reason="f4_sale", rows=[])
    backfill.is_backfill = True
    store.save_filing(backfill)
    store.save_whale_trades(
        [
            {"ext_id": "t1", "address": "0xAB", "condition_id": "c", "side": "buy", "traded_at": "2026-12-11T00:00:00Z",
             "disposition": KEPT},
            {"ext_id": "t2", "address": "0xAB", "condition_id": "c", "side": "SELL", "traded_at": "2026-12-11T00:00:01Z",
             "disposition": KILLED, "kill_reason": "pm_not_buy"},
        ]
    )  # fmt: skip
    f = store.funnel()
    assert f["scanned"] == 7  # 5 filings + 2 fills; the backfill row is excluded
    assert f["kept"] == 2 and f["killed"] == 4 and f["unparsed"] == 1
    assert f["noise_killed_pct"] == round(100 * 4 / 7, 1)
    assert f["by_source"][SRC_FORM4]["reasons"] == {"f4_sale": 2, "f4_grant_award": 1}
    assert f["by_source"][SRC_HOUSE]["reasons"] == {"ptr_paper_unparsed": 1}
    assert f["by_source"][SRC_POLYMARKET]["scanned"] == 2
    assert list(f["kill_reasons"])[0] == "f4_sale"
    assert store.funnel(include_backfill=True)["scanned"] == 8
    assert store.funnel("2999-01-01T00:00:00Z")["scanned"] == 0
    assert store.funnel("2999-01-01T00:00:00Z")["noise_killed_pct"] is None


def test_unreadable_rows_are_counted_once_as_scanned_and_unparsed(store: Store):
    rows = [("k1", "unknown_field", False), ("k2", "bad_price", False), ("k3", "unknown_field", True)]
    assert store.save_unreadable_rows(SRC_POLYMARKET, "pm_unreadable_row", rows) == {
        "unknown_field": 2,
        "bad_price": 1,
    }
    assert (
        store.save_unreadable_rows(SRC_POLYMARKET, "pm_unreadable_row", [("k1", "unknown_field", False)])
        == {}
    )
    f = store.funnel()
    pm = f["by_source"][SRC_POLYMARKET]
    assert (pm["scanned"], pm[UNPARSED], pm["reasons"]) == (2, 2, {"pm_unreadable_row": 2})  # k3 is history
    assert (f["scanned"], f["unparsed"], f["kill_reasons"]) == (2, 2, {"pm_unreadable_row": 2})
    assert store.funnel(include_backfill=True)["by_source"][SRC_POLYMARKET]["scanned"] == 3
    assert store.funnel("2999-01-01T00:00:00Z")["scanned"] == 0
    assert store.history_counts()["by_source"][SRC_POLYMARKET] == 1
    assert store.unreadable_reasons(SRC_POLYMARKET) == {"bad_price": 1, "unknown_field": 2}
    assert store.unreadable_reasons(SRC_HOUSE) == {}


def test_whale_trades_dedupe_and_window(store: Store):
    trade = {"ext_id": "t1", "address": "0xABC", "condition_id": "c1", "outcome_index": 0, "side": "BUY",
             "usd": 500.0, "price": 0.4, "size": 1250.0, "traded_at": "2026-12-11T10:00:00Z", "disposition": KEPT}  # fmt: skip
    assert len(store.save_whale_trades([trade])) == 1
    assert store.save_whale_trades([trade]) == []
    assert (
        store.whale_trades(since="2026-12-11T09:59:00Z", condition_id="c1", side="buy")[0]["address"]
        == "0xabc"
    )
    assert store.whale_trades(since="2026-12-11T10:00:01Z") == []
    tid = store.whale_trades()[0]["id"]
    store.set_whale_trade_disposition([tid], KILLED, "pm_no_cluster")
    assert store.whale_trades()[0]["kill_reason"] == "pm_no_cluster"


def test_tracked_whales_replace(store: Store):
    store.replace_tracked_whales(
        [{"address": "0xA", "rank": 1, "name": "a", "pnl": 10.0}, {"address": "0xB", "rank": 2}]
    )
    store.replace_tracked_whales([{"address": "0xB", "rank": 1, "pnl": 5.0}, {"address": "0xC", "rank": 2}])
    assert [w["address"] for w in store.tracked_whales()] == ["0xb", "0xc"]
    assert store.whale("0xA")["tracked"] == 0  # history kept, no longer tracked


def test_signal_lifecycle(store: Store):
    sid, created = store.upsert_signal(signal())
    assert created and store.get_signal(sid)["status"] == SIG_NEW
    assert [s["id"] for s in store.signals_to_score()] == [sid]

    score = Score(
        total=62.0, threshold=80.0, rubric_version="t", components=[ScoreComponent("size", 10, "x")]
    )
    store.save_score(sid, score, status=SIG_KILLED, kill_reason="score_below_threshold")
    assert store.signals_to_score() == []
    stored = store.get_signal(sid)
    assert stored["score"] == 62.0 and stored["score_detail"]["components"][0]["code"] == "size"
    assert stored["score_detail"]["passed"] is False

    # New evidence refreshes the facts and queues a re-score without resetting the status.
    refreshed = signal()
    refreshed.details = {"cluster": 3}
    sid2, created2 = store.upsert_signal(refreshed)
    assert (sid2, created2) == (sid, False)
    assert store.get_signal(sid)["details"] == {"cluster": 3}
    assert [s["id"] for s in store.signals_to_score()] == [sid]
    assert store.get_signal(sid)["status"] == SIG_KILLED

    passed = Score(total=85.0, threshold=80.0, rubric_version="t", components=[])
    store.save_score(sid, passed, status=SIG_PASSED)
    aid, created = store.create_alert(
        sid, kind=KIND_INSIDER_BUY, subject="ACME", score=85.0, brief="line1\nline2"
    )
    assert created and store.get_signal(sid)["status"] == SIG_BRIEFED
    assert store.create_alert(sid, kind=KIND_INSIDER_BUY, subject="ACME", score=85.0, brief="dup") == (
        aid,
        False,
    )

    assert [a["id"] for a in store.pending_alerts()] == [aid]
    store.mark_alert_failed(aid, "boom")
    assert store.pending_alerts()[0]["attempts"] == 1
    store.mark_alert_delivered(aid, "discord")
    assert store.pending_alerts() == []
    recent = store.recent_alerts()
    assert recent[0]["subject_name"] == "Acme Corp" and recent[0]["channel"] == "discord"
    assert store.last_alert_for_subject(KIND_INSIDER_BUY, "ACME")["id"] == aid
    assert store.last_alert_for_subject(KIND_INSIDER_BUY, "ACME", since="2999-01-01T00:00:00Z") is None
    f = store.funnel()
    assert f["signals"]["briefed"] == 1
    assert f["alerts"] == {"total": 1, "pending": 0, "delivered": 1, "withdrawn": 0, "given_up": 0}


def test_an_alert_that_was_not_sent_is_withdrawn_or_given_up_never_deleted(store: Store):
    sid, _ = store.upsert_signal(signal())
    aid, _ = store.create_alert(sid, kind=KIND_INSIDER_BUY, subject="ACME", score=90.0, brief="b")
    store.create_paper_position(aid, venue="equity", instrument="ACME", label="ACME", stake_usd=100)
    assert store.withdraw_alert(aid, "vetoed: the chain contradicts the fills")
    alert = store.alert_for_signal(sid)
    assert (alert["status"], alert["status_reason"]) == (
        "withdrawn",
        "vetoed: the chain contradicts the fills",
    )
    assert store.pending_alerts() == [] and store.paper_positions() == []  # the ledger drops the call
    assert store.last_alert_for_subject(KIND_INSIDER_BUY, "ACME") is None  # nothing holds back the subject
    assert not store.withdraw_alert(aid, "twice")

    # The veto lifts and the signal passes again: the same alert is written afresh.
    assert store.create_alert(sid, kind=KIND_INSIDER_BUY, subject="ACME", score=95.0, brief="b2") == (
        aid,
        True,
    )
    alert = store.alert_for_signal(sid)
    assert (alert["status"], alert["score"], alert["brief"], alert["attempts"]) == ("pending", 95.0, "b2", 0)
    assert "after a withdrawal: vetoed" in alert["status_reason"]
    assert store.get_signal(sid)["status"] == SIG_BRIEFED

    store.mark_alert_failed(aid, "HTTP 503")
    store.refresh_alert(aid, score=96.0, brief="b3")
    assert store.give_up_alert(aid, "no longer news; last error HTTP 503")
    alert = store.alert_for_signal(sid)
    assert (alert["status"], alert["brief"], alert["delivery_error"]) == ("given_up", "b3", "HTTP 503")
    assert store.pending_alerts() == [] and not store.give_up_alert(aid, "twice")
    store.refresh_alert(aid, score=1.0, brief="never")  # only an alert still to be sent is refreshed
    assert store.alert_for_signal(sid)["brief"] == "b3"
    # It never went out, so, like a withdrawn one, it holds back no later brief on the subject.
    assert store.last_alert_for_subject(KIND_INSIDER_BUY, "ACME") is None
    assert store.funnel()["alerts"] == {
        "total": 1,
        "pending": 0,
        "delivered": 0,
        "withdrawn": 0,
        "given_up": 1,
    }


def test_live_alerts_for_subject_are_every_brief_that_can_hold_a_signal_back(store: Store):
    """Every alert of the kind on the subject that was not withdrawn or given up, written at or after
    ``since``, latest first. A brief written again after its withdrawal counts from then."""
    sids = [store.upsert_signal(signal(f"k{n}"))[0] for n in range(5)]
    elsewhere, _ = store.upsert_signal(signal("k9", "INIT"))
    start = utcnow() - timedelta(days=3)

    def stamp(hours: float) -> str:
        return iso(start + timedelta(hours=hours))

    def brief(sid: int, hours: float, *, kind: str = KIND_INSIDER_BUY, subject: str = "ACME") -> int:
        aid, _ = store.create_alert(sid, kind=kind, subject=subject, score=90.0, brief="b")
        store.execute("UPDATE alerts SET created_at = ? WHERE id = ?", (stamp(hours), aid))
        return aid

    sent = brief(sids[0], 0)
    store.mark_alert_delivered(sent, "console")
    waiting = brief(sids[1], 2)
    withdrawn = brief(sids[2], 3)
    assert store.withdraw_alert(withdrawn, "superseded by a stronger signal")
    assert store.give_up_alert(brief(sids[3], 4), "no longer news before it could be sent")
    brief(sids[4], 5, kind=KIND_CONGRESS_TRADE)  # another kind of signal on the same subject
    brief(elsewhere, 6, subject="INIT")

    def live(since: str | None = None) -> list[int]:
        return [a["id"] for a in store.live_alerts_for_subject(KIND_INSIDER_BUY, "ACME", since=since)]

    assert live() == [waiting, sent]
    assert live(stamp(0)) == [waiting, sent]  # the bound is inclusive
    assert live(stamp(0.01)) == [waiting]
    assert live(stamp(2.01)) == []
    store.create_alert(sids[2], kind=KIND_INSIDER_BUY, subject="ACME", score=95.0, brief="b2")
    assert live(stamp(2.01)) == [withdrawn]  # written again now, under its first id
    assert live() == [withdrawn, waiting, sent]


def test_a_brief_that_will_not_go_out_reopens_what_it_held_back_in_the_same_transaction(
    store: Store, monkeypatch
):
    """Giving up or withdrawing a brief re-opens, in the same transaction, the duplicates decided
    within the cool-down before its signal was first recorded, or since; not one decided a month
    earlier, which another brief held back. If the re-open fails, the brief stays pending."""
    old, recent, other_subject, first, second = (
        store.upsert_signal(signal(key, subject))[0]
        for key, subject in (("k0", "ACME"), ("k2", "ACME"), ("k3", "INIT"), ("k1", "ACME"), ("k4", "ACME"))
    )
    for sid in (old, recent, other_subject):
        store.set_signal_status(sid, SIG_SUPPRESSED, "duplicate_recent_alert")
    month_ago = iso(utcnow() - timedelta(days=30))
    store.execute(
        "UPDATE signals SET created_at = ?, scored_at = ? WHERE id = ?", (month_ago, month_ago, old)
    )
    aid, _ = store.create_alert(first, kind=KIND_INSIDER_BUY, subject="ACME", score=90.0, brief="b")
    assert store.give_up_alert(aid, "8 attempts failed; last error HTTP 404", cooldown_hours=24)
    rescore = {sid: store.get_signal(sid)["rescore"] for sid in (old, recent, other_subject)}
    assert rescore == {old: 0, recent: 1, other_subject: 0}

    store.execute("UPDATE signals SET rescore = 0")
    later, _ = store.create_alert(second, kind=KIND_INSIDER_BUY, subject="ACME", score=95.0, brief="b2")

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_reopen", staticmethod(broken))
        for stop in (store.give_up_alert, store.withdraw_alert):
            with pytest.raises(sqlite3.OperationalError):
                stop(later, "no longer news", cooldown_hours=24)
            assert store.alert_for_signal(second)["status"] == "pending"  # retried on BRIEF's next pass
    assert store.withdraw_alert(later, "vetoed before it was sent", cooldown_hours=24)
    assert store.get_signal(recent)["rescore"] == 1 and store.get_signal(old)["rescore"] == 0


def test_a_sent_alert_cannot_be_withdrawn_only_annotated(store: Store):
    sid, _ = store.upsert_signal(signal())
    aid, _ = store.create_alert(sid, kind=KIND_INSIDER_BUY, subject="ACME", score=90.0, brief="b")
    store.mark_alert_delivered(aid, "console")
    assert not store.withdraw_alert(aid, "too late") and not store.give_up_alert(aid, "too late")
    store.note_alert(aid, "vetoed after the brief was sent")
    alert = store.alert_for_signal(sid)
    assert (alert["status"], alert["status_reason"]) == ("delivered", "vetoed after the brief was sent")
    store.note_alert(aid, None)
    assert store.alert_for_signal(sid)["status_reason"] is None


def test_a_signal_that_has_its_alert_is_marked_briefed_again_not_left_waiting(store: Store):
    """A signal set back to passed while its alert stands would otherwise wait for BRIEF for ever."""
    sid, _ = store.upsert_signal(signal())
    aid, _ = store.create_alert(sid, kind=KIND_INSIDER_BUY, subject="ACME", score=90.0, brief="b")
    store.mark_alert_delivered(aid, "console")
    store.set_signal_status(sid, SIG_PASSED)
    assert store.create_alert(sid, kind=KIND_INSIDER_BUY, subject="ACME", score=91.0, brief="b2") == (
        aid,
        False,
    )
    assert store.get_signal(sid)["status"] == SIG_BRIEFED
    alert = store.alert_for_signal(sid)
    assert (alert["status"], alert["brief"]) == ("delivered", "b")


def test_a_database_from_before_alert_statuses_is_brought_up_to_date(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        """
        CREATE TABLE alerts (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          signal_id INTEGER NOT NULL UNIQUE REFERENCES signals(id) ON DELETE CASCADE,
          kind TEXT NOT NULL, subject TEXT NOT NULL, score REAL NOT NULL, brief TEXT NOT NULL,
          created_at TEXT NOT NULL, channel TEXT, delivered_at TEXT, delivery_error TEXT,
          attempts INTEGER NOT NULL DEFAULT 0, last_attempt_at TEXT
        );
        INSERT INTO alerts(signal_id, kind, subject, score, brief, created_at, channel, delivered_at, attempts)
          VALUES (1, 'insider_buy', 'ACME', 90, 'b', '2026-12-01T00:00:00Z', 'console', '2026-12-01T00:00:05Z', 1);
        INSERT INTO alerts(signal_id, kind, subject, score, brief, created_at, delivery_error, attempts)
          VALUES (2, 'insider_buy', 'OTHR', 85, 'b', '2026-12-01T00:00:00Z', 'HTTP 503', 3);
        """
    )
    old.close()
    for _ in range(2):  # opening it again changes nothing
        s = Store(path)
        try:
            assert [(a["subject"], a["status"]) for a in s.query("SELECT * FROM alerts ORDER BY id")] == [
                ("ACME", "delivered"),
                ("OTHR", "pending"),
            ]
            assert s.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == "2"
        finally:
            s.close()


def test_mark_rescore_targets_same_subject_only(store: Store):
    a, _ = store.upsert_signal(signal("a", "ACME"))
    b, _ = store.upsert_signal(signal("b", "ACME"))
    c, _ = store.upsert_signal(signal("c", "OTHR"))
    for sid in (a, b, c):
        store.save_score(sid, Score(10, [], 80, "t"), status=SIG_KILLED, kill_reason="score_below_threshold")
    assert store.mark_rescore(KIND_INSIDER_BUY, "ACME", exclude_id=b) == 1
    assert [s["id"] for s in store.signals_to_score()] == [a]


def test_bot_runs_and_status(store: Store):
    rid = store.start_run("form4")
    stats = RunStats(
        scanned=10, kept=1, killed=9, requests=12, note="ok", kill_reasons={"f4_sale": 6, "f4_gift": 3}
    )
    store.finish_run(rid, stats, ok=True)
    bad = store.start_run("form4")
    store.finish_run(bad, RunStats(), ok=False, error="HTTPError: 500")
    status = store.bot_status()
    assert status["form4"]["last_run"]["ok"] == 0 and status["form4"]["last_run"]["error"] == "HTTPError: 500"
    assert status["form4"]["last_ok"]["scanned"] == 10
    assert "f4_sale=6" in status["form4"]["last_ok"]["note"]
    assert status["form4"]["totals"]["runs"] == 2 and status["form4"]["totals"]["failed"] == 1
    assert status["form4"]["totals"]["requests"] == 12


def test_kv_and_cache_validators(store: Store):
    assert store.kv_get("missing", {"d": 1}) == {"d": 1}
    store.kv_set("cursor", {"last": "abc", "n": 3})
    assert store.kv_get("cursor") == {"last": "abc", "n": 3}
    store.kv_delete("cursor")
    assert store.kv_get("cursor") is None

    store.cache_store("https://x/y", '"etag1"', "Mon, 01 Jan 2026 00:00:00 GMT", changed=True)
    first = store.cache_validators("https://x/y")
    assert first["etag"] == '"etag1"' and first["changed_at"]
    store.cache_store("https://x/y", None, None, changed=False)  # a 304 keeps the validators
    after = store.cache_validators("https://x/y")
    assert after["etag"] == '"etag1"' and after["last_modified"] == "Mon, 01 Jan 2026 00:00:00 GMT"
    assert after["changed_at"] == first["changed_at"]
    store.cache_forget("https://x/y")
    assert store.cache_validators("https://x/y") is None


def test_entities_and_members(store: Store):
    store.put_entities([{"ticker": "acme", "cik": "0000001", "name": "Acme"}])
    store.put_entities([{"ticker": "ACME", "sic": "3674", "sector": "semiconductors"}])  # merges, keeps cik
    e = store.get_entity("Acme")
    assert e["cik"] == "0000001" and e["sic"] == "3674" and e["sector"] == "semiconductors"
    assert store.entity_by_cik("0000001")["ticker"] == "ACME" and store.entity_count() == 1

    store.replace_members([{"bioguide": "P000197", "name": "Nancy Pelosi", "chamber": "house", "state": "CA",
                            "district": 11, "party": "Democrat", "committees": ["HSXX"]}])  # fmt: skip
    m = store.get_member("P000197")
    assert m["district"] == "11" and m["committees"] == ["HSXX"]
    store.replace_members([])
    assert store.all_members() == []


def test_lag_stats(store: Store):
    def ptr(ext, tx_date, published, **payload):
        return Filing(source=SRC_HOUSE, ext_id=ext, url="u", actor="Rep X", disposition=KEPT, form_type="PTR",
                      published_at=published, payload=payload,
                      transactions=[Transaction(seq=0, tx_code="purchase", direction=DIR_BUY, disposition=KEPT,
                                                ticker="ACME", tx_date=tx_date)])  # fmt: skip

    assert store.lag_stats(SRC_HOUSE) is None
    store.save_filing(ptr("1", "2026-11-01", "2026-12-11T15:00:00Z"))  # 40 days
    store.save_filing(ptr("2", "2026-12-01", "2026-12-11T15:00:00Z"))  # 10 days
    store.save_filing(ptr("3", "2026-11-21", "2026-12-11T15:00:00Z"))  # 20 days
    assert store.lag_stats(SRC_HOUSE) == {
        "n": 3, "min": 10, "median": 20, "mean": 23.3, "p90": 40, "max": 40, "negative": 0, "amended_left_out": 0,
    }  # fmt: skip


def test_lag_uses_the_eastern_filing_day_and_reports_late_and_impossible_rows(store: Store):
    def ptr(ext, tx_date, published, **payload):
        return Filing(source=SRC_HOUSE, ext_id=ext, url="u", actor="Rep X", disposition=KEPT, form_type="PTR",
                      published_at=published, payload=payload,
                      transactions=[Transaction(seq=0, tx_code="purchase", direction=DIR_BUY, disposition=KEPT,
                                                ticker="ACME", tx_date=tx_date)])  # fmt: skip

    # Filed 2026-12-03 22:48 Eastern, which is already 12-04 in UTC: the lag is 2 days, not 3.
    store.save_filing(ptr("1", "2026-12-01", "2026-12-04T03:48:32Z"))
    # A date-only stamp (midnight UTC) names the filing day itself.
    store.save_filing(ptr("2", "2026-10-01", "2026-12-01T00:00:00Z"))  # 61 days: past the limit
    # The source's own filing date wins over the timestamp.
    store.save_filing(ptr("3", "2026-11-25", "2026-12-09T15:00:00Z", filing_date="2026-12-05"))  # 10
    # A trade dated after its own report is a data error in the document, not a negative lag.
    store.save_filing(ptr("4", "2026-12-09", "2026-12-08T15:00:00Z"))
    stats = store.lag_stats(SRC_HOUSE, limit_days=45)
    assert (stats["n"], stats["min"], stats["median"], stats["max"]) == (3, 2, 10, 61)
    assert stats["negative"] == 1
    assert (stats["limit_days"], stats["over_limit"], stats["over_limit_pct"]) == (45, 1, 33.3)


@pytest.mark.parametrize("filing_date", [[], {}, ["2026-12-05"], 20261205, None, "not a date"])
def test_a_filing_date_that_is_not_a_date_string_falls_back_to_the_published_day(store: Store, filing_date):
    store.save_filing(
        Filing(source=SRC_HOUSE, ext_id="1", url="u", actor="Rep X", disposition=KEPT, form_type="PTR",
               published_at="2026-12-11T15:00:00Z", payload={"filing_date": filing_date},
               transactions=[Transaction(seq=0, tx_code="purchase", direction=DIR_BUY, disposition=KEPT,
                                         ticker="ACME", tx_date="2026-12-01")])
    )  # fmt: skip
    stats = store.lag_stats(SRC_HOUSE, limit_days=45)
    assert (stats["n"], stats["median"], stats["over_limit"]) == (1, 10, 0)


def test_the_median_is_exact_and_the_percentile_is_an_observed_value(store: Store):
    def ptr(ext, tx_date):
        return Filing(source=SRC_HOUSE, ext_id=ext, url="u", actor="Rep X", disposition=KEPT, form_type="PTR",
                      published_at="2026-12-11T15:00:00Z",
                      transactions=[Transaction(seq=0, tx_code="purchase", direction=DIR_BUY, disposition=KEPT,
                                                ticker="ACME", tx_date=tx_date)])  # fmt: skip

    for ext, day in (("1", "2026-12-10"), ("2", "2026-12-07"), ("3", "2026-12-01"), ("4", "2026-11-11")):
        store.save_filing(ptr(ext, day))  # 1, 4, 10 and 30 days
    stats = store.lag_stats(SRC_HOUSE)
    assert stats["median"] == 7  # the mean of the two middle values, 4 and 10
    assert stats["p90"] == 30 and stats["mean"] == 11.2
    store.save_filing(ptr("5", "2026-12-06"))  # 5 days: the middle values are now 4, 5, 10
    assert store.lag_stats(SRC_HOUSE)["median"] == 5
    store.save_filing(ptr("6", "2026-12-05"))  # 6 days: 5 and 6 in the middle
    assert store.lag_stats(SRC_HOUSE)["median"] == 5.5


def test_an_amendment_counts_its_trades_from_the_report_it_amends(store: Store):
    def report(source, ext, filed, rows, *, form_type="PTR", **payload):
        return Filing(source=source, ext_id=ext, url="u", actor="Sen X", disposition=KEPT, form_type=form_type,
                      published_at=f"{filed}T15:00:00Z", payload={"filing_date": filed, **payload},
                      transactions=rows)  # fmt: skip

    def row(seq, tx_date, kill_reason=None, tx_code="purchase", **details):
        return Transaction(seq=seq, tx_code=tx_code, direction=DIR_BUY, disposition=KILLED if kill_reason else KEPT,
                           kill_reason=kill_reason, ticker="ACME", tx_date=tx_date, details=details)  # fmt: skip

    # The original Senate report, filed 17 days after the trade.
    store.save_filing(report(SRC_SENATE, "orig", "2024-11-15", [row(1, "2024-10-29")]))
    # Its second amendment, filed in 2026. The row that repeats the trade on file is left out (it is
    # counted once, from the original); the other rows count from the date of the report they amend
    # (16 days), not from the amendment's own filing date (644 days).
    amended = {"report_date": "2024-11-15", "link_date": "2024-11-15"}
    store.save_filing(report(SRC_SENATE, "amend-2", "2026-08-05", [
        row(1, "2024-10-29", "ptr_amendment_duplicate"),
        row(2, "2024-10-30"),
        row(3, "2024-10-30", "ptr_below_min_amount"),
    ], form_type="PTR/A", amendment=2, source_extra=amended))  # fmt: skip
    # A heading that could not be read leaves the date in the listing's link.
    store.save_filing(report(SRC_SENATE, "amend-1", "2026-08-20", [row(1, "2025-04-22")], form_type="PTR/A",
                             amendment=1, source_extra={"report_date": None, "link_date": "2025-05-14"}))  # fmt: skip
    stats = store.lag_stats(SRC_SENATE, limit_days=45)
    assert (stats["n"], stats["median"], stats["max"], stats["over_limit"]) == (4, 16.5, 22, 0)
    assert stats["amended_left_out"] == 1
    # A trade dated after the report an amendment amends was not in that report: it counts from the
    # amendment's own date (20 days), and is no "row dated after its own report".
    store.save_filing(report(SRC_SENATE, "amend-3", "2026-08-21", [row(1, "2026-08-01")], form_type="PTR/A",
                             amendment=1, source_extra={"report_date": "2025-05-14"}))  # fmt: skip
    stats = store.lag_stats(SRC_SENATE)
    assert (stats["n"], stats["max"], stats["negative"], stats["amended_left_out"]) == (5, 22, 0, 1)

    # The House marks an amended row without naming the report it amends: with no date to count
    # from, that row is left out. A row printed as new in the same report is a new disclosure.
    store.save_filing(report(SRC_HOUSE, "20099001", "2026-05-15", [
        row(1, "2025-12-26", filing_status="Amended"),
        row(2, "2026-05-01", filing_status="New"),
    ], form_type="PTR/A", amendment=0))  # fmt: skip
    house = store.lag_stats(SRC_HOUSE)
    assert (house["n"], house["max"]) == (1, 14) and house["amended_left_out"] == 1

    # A Form 4/A: the purchase it repeats is counted from the original, and its other rows have no
    # original date on file.
    store.save_filing(form4())
    store.save_filing(replace(form4("0001-26-000002", rows=[
        row(0, "2026-06-01", "f4_amendment_duplicate", tx_code="P"),
        row(1, "2026-06-01", "f4_sale", tx_code="S"),
    ]), form_type="4/A"))  # fmt: skip
    form = store.lag_stats(SRC_FORM4)
    assert (form["n"], form["max"]) == (2, 1) and form["amended_left_out"] == 2


def test_a_trade_whose_amendment_was_read_first_is_counted_once(store: Store):
    def report(source, ext, filed, rows, *, form_type="PTR", **payload):
        return Filing(source=source, ext_id=ext, url="u", actor="Rep X", disposition=KEPT, form_type=form_type,
                      published_at=f"{filed}T15:00:00Z", payload={"filing_date": filed, **payload},
                      transactions=rows)  # fmt: skip

    def row(tx_date, kill_reason=None, tx_code="purchase", **details):
        return Transaction(seq=1, tx_code=tx_code, direction=DIR_BUY, disposition=KILLED if kill_reason else KEPT,
                           kill_reason=kill_reason, ticker="ACME", tx_date=tx_date, details=details)  # fmt: skip

    # The House: the amendment, read first, marks its row "Amended" and names no original date, so
    # that row is left out. The original's row, read next, is killed as its repeat; it counts, from
    # its own filing day (5 days), or the trade would be counted nowhere.
    store.save_filing(report(SRC_HOUSE, "20039002", "2026-12-10", [row("2026-12-03", filing_status="Amended")],
                             form_type="PTR/A", amendment=0))  # fmt: skip
    store.save_filing(report(SRC_HOUSE, "20039001", "2026-12-08", [
        row("2026-12-03", "ptr_amendment_duplicate", duplicate_of=f"{SRC_HOUSE}:20039002", filing_status="New"),
    ]))  # fmt: skip
    house = store.lag_stats(SRC_HOUSE, limit_days=45)
    assert (house["n"], house["median"], house["amended_left_out"], house["over_limit"]) == (1, 5, 1, 0)

    # The Senate: the amendment read first names the report it amends, so its row counts from that
    # report's date (18 days) and the original's repeat of it is left out.
    store.save_filing(report(SRC_SENATE, "amend", "2026-12-09", [row("2026-11-02")], form_type="PTR/A",
                             amendment=1, source_extra={"report_date": "2026-11-20"}))  # fmt: skip
    store.save_filing(report(SRC_SENATE, "orig", "2026-11-20", [
        row("2026-11-02", "ptr_amendment_duplicate", duplicate_of=f"{SRC_SENATE}:amend"),
    ]))  # fmt: skip
    senate = store.lag_stats(SRC_SENATE)
    assert (senate["n"], senate["median"], senate["amended_left_out"]) == (1, 18, 1)

    # Form 4: a 4/A read before its original has no original date on file and is left out; the
    # original's purchase, killed as its repeat, counts (1 day).
    store.save_filing(
        replace(form4("0001-26-000002", rows=[row("2026-12-10", tx_code="P")]), form_type="4/A")
    )
    store.save_filing(form4(rows=[row("2026-12-10", "f4_amendment_duplicate", tx_code="P")]))
    form = store.lag_stats(SRC_FORM4)
    assert (form["n"], form["median"], form["amended_left_out"]) == (1, 1, 1)


def test_a_source_whose_dated_rows_are_all_left_out_still_says_how_many(store: Store):
    def ptr(ext, tx_date, published, form_type="PTR", **details):
        return Filing(source=SRC_HOUSE, ext_id=ext, url="u", actor="Rep X", disposition=KEPT, form_type=form_type,
                      published_at=published,
                      transactions=[Transaction(seq=0, tx_code="purchase", direction=DIR_BUY, disposition=KEPT,
                                                ticker="ACME", tx_date=tx_date, details=details)])  # fmt: skip

    assert store.lag_stats(SRC_HOUSE, limit_days=45) is None  # no dated row at all
    store.save_filing(ptr("1", "2026-11-02", "2026-12-08T15:00:00Z", "PTR/A", filing_status="Amended"))
    assert store.lag_stats(SRC_HOUSE, limit_days=45) == {
        "n": 0, "negative": 0, "amended_left_out": 1, "limit_days": 45,
    }  # fmt: skip
    store.save_filing(ptr("2", "2026-12-09", "2026-12-08T15:00:00Z"))  # dated after its own report
    assert store.lag_stats(SRC_HOUSE) == {"n": 0, "negative": 1, "amended_left_out": 1}


def test_visibility_delay_is_measured_only_for_reports_seen_to_appear(store: Store):
    def ptr(ext, published, **payload):
        return Filing(source=SRC_HOUSE, ext_id=ext, url="u", actor="Rep X", disposition=KILLED,
                      kill_reason="ptr_no_transactions", form_type="PTR", published_at=published,
                      payload=payload)  # fmt: skip

    assert store.visibility_stats(SRC_HOUSE) is None
    store.save_filing(ptr("1", "2026-12-10T15:00:00Z"))  # in the list at first sync: no sighting time
    assert store.visibility_stats(SRC_HOUSE) is None
    store.save_filing(ptr("2", "2026-12-10T15:00:00Z", visible_at="2026-12-11T14:30:00Z"))  # 23.5 h
    store.save_filing(ptr("3", "2026-12-08T21:00:00Z", visible_at="2026-12-11T14:00:00Z"))  # 65 h
    store.save_filing(ptr("4", "2026-12-11T13:00:00Z", visible_at="2026-12-11T14:00:00Z"))  # 1 h
    # A date-only stamp: filed on the 9th, first seen on the 11th (US Eastern) -> 2 days.
    store.save_filing(
        ptr(
            "5",
            "2026-12-09T05:00:00Z",
            visible_at="2026-12-11T14:00:00Z",
            published_precision="date",
            filing_date="2026-12-09",
        )  # fmt: skip
    )
    stats = store.visibility_stats(SRC_HOUSE)
    assert stats["n"] == 4
    assert stats["timed"] == {"n": 3, "median_hours": 23.5, "p90_hours": 65.0, "max_hours": 65.0}
    assert stats["dated"] == {"n": 1, "median_days": 2, "p90_days": 2, "max_days": 2}


@pytest.mark.parametrize("odd", [[], {}, ["2026-12-09"], {"date": "2026-12-09"}, 20261209, 2026.5, True])
def test_a_visibility_date_or_sighting_that_is_not_text_is_left_out_not_an_error(store: Store, odd):
    """OVM-02: lag_stats already read past such a filing_date, but visibility_stats raised
    AttributeError on it, and so did a visible_at of that shape (the terminal's overview answered 500)."""

    def ptr(ext, **payload):
        return Filing(source=SRC_HOUSE, ext_id=ext, url="u", actor="Rep X", disposition=KILLED,
                      kill_reason="ptr_no_transactions", form_type="PTR", published_at="2026-12-09T05:00:00Z",
                      payload={"published_precision": "date", **payload})  # fmt: skip

    # The published day stands in for the filing date; a sighting time that is not text is none.
    store.save_filing(ptr("1", filing_date=odd, visible_at="2026-12-11T14:00:00Z"))
    store.save_filing(ptr("2", filing_date="2026-12-09", visible_at=odd))
    assert store.visibility_stats(SRC_HOUSE) == {
        "n": 1, "dated": {"n": 1, "median_days": 2, "p90_days": 2, "max_days": 2},
    }  # fmt: skip


def test_paper_positions(store: Store):
    sid, _ = store.upsert_signal(signal())
    aid, _ = store.create_alert(sid, kind=KIND_INSIDER_BUY, subject="ACME", score=90, brief="b")
    pid, created = store.create_paper_position(
        aid, venue="equity", instrument="ACME", label="ACME", stake_usd=100
    )
    assert created and store.create_paper_position(
        aid, venue="equity", instrument="ACME", label="ACME", stake_usd=100
    ) == (pid, False)
    store.update_paper_position(pid, status="open", entry_price=30.0, quantity=100 / 30.0)
    assert store.paper_positions("open")[0]["entry_price"] == 30.0
    with pytest.raises(ValueError):
        store.update_paper_position(pid, alert_id=5)


def test_readers_on_other_threads_see_committed_writes(store: Store):
    store.save_filing(form4())
    seen: list[int] = []
    t = threading.Thread(target=lambda: seen.append(store.scalar("SELECT COUNT(*) FROM filings")))
    t.start()
    t.join()
    assert seen == [1]


def test_atomic_writes_a_filing_and_its_signal_together_or_not_at_all(store: Store):
    with pytest.raises(RuntimeError):
        with store.atomic():
            store.save_filing(form4())
            store.upsert_signal(signal())
            raise RuntimeError("the next write failed")
    assert store.find_filing(SRC_FORM4, "0001-26-000001") is None and store.signals() == []

    with store.atomic():
        filing_id, created = store.save_filing(form4())
        store.upsert_signal(signal())
    assert created and store.find_filing(SRC_FORM4, "0001-26-000001")["id"] == filing_id
    assert [s["key"] for s in store.signals()] == ["k1"]


def test_inside_atomic_a_failed_write_undoes_only_itself_and_readers_wait_for_the_commit(store: Store):
    seen: list[int] = []

    def count_from_another_thread() -> None:
        reader = threading.Thread(target=lambda: seen.append(store.scalar("SELECT COUNT(*) FROM filings")))
        reader.start()
        reader.join()

    with store.atomic():
        store.save_filing(form4())
        with pytest.raises(sqlite3.IntegrityError):
            with store.tx() as conn:
                conn.execute("INSERT INTO kv(key, value, updated_at) VALUES('a', '1', 'now')")
                conn.execute("INSERT INTO kv(key, value, updated_at) VALUES('a', '2', 'now')")
        with store.atomic():  # a block inside a block is part of it
            store.kv_set("b", 2)
        count_from_another_thread()
    count_from_another_thread()
    assert seen == [0, 1]
    assert store.kv_get("a") is None and store.kv_get("b") == 2


def test_in_memory_store_is_shared_across_threads():
    s = Store(":memory:")
    try:
        s.kv_set("a", 1)
        seen: list[int] = []
        t = threading.Thread(target=lambda: seen.append(s.kv_get("a")))
        t.start()
        t.join()
        assert seen == [1]
    finally:
        s.close()


# --- who may read the database ----------------------------------------------------------------------
def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def open_umask():
    """The usual umask of a login shell (022), under which new files are readable by everyone."""
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_a_new_database_and_its_folder_are_readable_by_their_owner_only(tmp_path: Path, open_umask):
    """The database holds the Senate session cookie and the desk's records."""
    folder = tmp_path / "home" / "var"
    store = Store(folder / "insiderdesk.db")
    try:
        store.kv_set("senate_efd_session", {"cookies": []})  # a write: the WAL and shared-memory files exist
        files = [folder / name for name in ("insiderdesk.db", "insiderdesk.db-wal", "insiderdesk.db-shm")]
        assert all(path.exists() for path in files)
        assert {path.name: _mode(path) for path in files} == {path.name: 0o600 for path in files}
        assert _mode(folder) == 0o700
        assert _mode(tmp_path / "home") == 0o755  # only the database's own folder is made private
    finally:
        store.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_an_existing_database_readable_by_others_is_made_private(tmp_path: Path, open_umask):
    """A database created by an earlier version (0644, in a 0755 folder) is tightened when it is opened;
    an existing folder is left as it is, since it may be a home folder or /tmp."""
    path = tmp_path / "desk.db"
    Store(path).close()
    for name in ("desk.db", "desk.db-wal", "desk.db-shm"):
        candidate = tmp_path / name
        candidate.touch()
        candidate.chmod(0o644)
    tmp_path.chmod(0o755)
    store = Store(path)
    try:
        store.kv_set("k", 1)
        assert {name: _mode(tmp_path / name) for name in ("desk.db", "desk.db-wal", "desk.db-shm")} == {
            "desk.db": 0o600,
            "desk.db-wal": 0o600,
            "desk.db-shm": 0o600,
        }
        assert _mode(tmp_path) == 0o755 and store.kv_get("k") == 1
    finally:
        store.close()


def _db_fds(path) -> int:
    """Open file descriptors of this process on the database, its -wal and its -shm."""
    fd_dir = Path("/proc/self/fd")
    count = 0
    for fd in fd_dir.iterdir():
        try:
            if os.readlink(fd).startswith(str(path)):
                count += 1
        except OSError:
            continue
    return count


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="counts open files through /proc")
def test_connections_of_finished_threads_are_closed(store: Store, settings):
    """Each thread gets its own connection; a thread that ends must not leave it open. The terminal's
    worker threads come and go all day, and every connection left behind holds file descriptors."""
    store.save_filing(form4())
    before = _db_fds(settings.db_path)

    def read():
        assert store.scalar("SELECT COUNT(*) FROM filings") == 1

    for _ in range(60):
        t = threading.Thread(target=read)
        t.start()
        t.join()
    read()  # the main thread keeps its own connection
    assert _db_fds(settings.db_path) <= before + 4
    assert len(store._all) <= 4


def test_a_live_thread_keeps_its_connection(store: Store):
    store.kv_set("a", 1)
    ready, done = threading.Event(), threading.Event()
    seen: list[int] = []

    def reader():
        conn = store.conn
        seen.append(store.kv_get("a"))
        ready.set()
        done.wait(5)
        assert store.conn is conn  # still the same connection, still open
        seen.append(store.kv_get("a"))

    t = threading.Thread(target=reader)
    t.start()
    ready.wait(5)
    for _ in range(5):  # other threads come and go meanwhile
        other = threading.Thread(target=lambda: store.kv_get("a"))
        other.start()
        other.join()
    done.set()
    t.join()
    assert seen == [1, 1]


def test_a_busy_timeout_applies_to_the_thread_that_sets_it(store: Store):
    """The engine shortens the wait of the event loop's connection; the terminal's readers keep 10 s."""
    store.set_busy_timeout(0.25)
    assert store.scalar("PRAGMA busy_timeout") == 250
    seen: list[int] = []
    reader = threading.Thread(target=lambda: seen.append(store.scalar("PRAGMA busy_timeout")))
    reader.start()
    reader.join()
    assert seen == [10000]


_CLOSE_WHILE_READING = r"""
import sqlite3, sys, threading, time
from insiderdesk.store import Store

store = Store(sys.argv[1])
store.kv_set("a", 1)
started, outcome = threading.Event(), []
LONG = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 3e8) SELECT COUNT(*) FROM c"

def read():
    try:
        if sys.argv[2] == "one long query":
            started.set()
            store.scalar(LONG)
        else:
            for i in range(10**9):
                store.scalar(f"SELECT {i % 120} + ?", (i,))
                if i == 500:
                    started.set()
        outcome.append("finished")
    except sqlite3.Error as exc:
        outcome.append(type(exc).__name__ + ": " + str(exc))

reader = threading.Thread(target=read)
reader.start()
started.wait(30)
time.sleep(0.2)
began = time.monotonic()
store.close()
took = time.monotonic() - began
reader.join(30)
print(outcome, round(took, 1), flush=True)
"""


@pytest.mark.parametrize("load", ["one long query", "many short queries"])
def test_closing_the_store_interrupts_another_threads_reads_and_does_not_crash(tmp_path, load):
    """``run`` and ``serve`` close the store as they stop, while a terminal request may still be
    reading on a worker thread. Closing that thread's connection under it crashed the process
    (a segmentation fault); its statement is interrupted instead, and the store refuses new ones."""
    result = subprocess.run(
        [sys.executable, "-c", _CLOSE_WHILE_READING, str(tmp_path / "desk.db"), load],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    outcome, took = result.stdout.rsplit(" ", 1)
    assert outcome in (
        "['OperationalError: interrupted']",
        "['ProgrammingError: Cannot operate on a closed database.']",
    ), result.stdout
    if load == "one long query":
        assert outcome == "['OperationalError: interrupted']"
    assert float(took) < 5, result.stdout  # the reader let go: close() did not wait out its query


# --- read-only opening (insiderdesk serve) -----------------------------------------------------------
def test_a_read_only_store_reads_the_desk_and_changes_nothing(tmp_path):
    path = tmp_path / "desk.db"
    writer = Store(path)
    writer.save_filing(form4())
    writer.close()
    # An older desk's file: rollback journal, no meta row, one index missing. Opening it read-only must
    # leave all three as they are (a writable open would add them, and switch the journal to WAL).
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA journal_mode=DELETE")
    raw.execute("DROP INDEX filings_subject")
    raw.execute("DELETE FROM meta")
    raw.commit()
    raw.close()
    before = path.read_bytes()

    reader = Store(path, readonly=True)
    try:
        assert reader.readonly is True
        assert reader.scalar("SELECT COUNT(*) FROM filings") == 1
        assert reader.funnel()["scanned"] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.kv_set("x", 1)
        seen: list[int] = []
        t = threading.Thread(target=lambda: seen.append(reader.scalar("SELECT COUNT(*) FROM transactions")))
        t.start()
        t.join()
        assert seen == [2]
    finally:
        reader.close()
    assert path.read_bytes() == before
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert raw.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 0
        assert raw.execute("SELECT name FROM sqlite_master WHERE name = 'filings_subject'").fetchone() is None
    finally:
        raw.close()


@pytest.mark.parametrize(
    ("change", "missing"),
    [
        (  # the previous release: alerts were only delivered or not
            ["ALTER TABLE alerts DROP COLUMN status_reason", "ALTER TABLE alerts DROP COLUMN status"],
            "alerts.status, alerts.status_reason",
        ),
        (["DROP TABLE unreadable_rows"], "table unreadable_rows"),
        (["ALTER TABLE alerts DROP COLUMN status_reason"], "alerts.status_reason"),  # any column, not one
    ],
)
def test_a_read_only_store_refuses_a_database_from_an_earlier_version_and_changes_nothing(
    tmp_path, change, missing
):
    """A writable open adds what an earlier version did not have; a read-only one cannot, and the
    terminal's views that read it would fail one by one (the overview with a 500). It says so instead."""
    path = tmp_path / "desk.db"
    writer = Store(path)
    writer.save_filing(form4())
    writer.close()
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA journal_mode=DELETE")
    for sql in change:
        raw.execute(sql)
    raw.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    raw.commit()
    raw.close()
    before = path.read_bytes()
    with pytest.raises(OutdatedDatabase, match="written by an earlier version") as refused:
        Store(path, readonly=True)
    assert ", ".join(refused.value.missing) == missing
    assert isinstance(refused.value, sqlite3.DatabaseError)  # what a caller of Store already catches
    assert path.read_bytes() == before
    if "status, " in missing or "table" in missing:  # what an earlier version left: a writable open adds it
        Store(path).close()
        Store(path, readonly=True).close()


def test_a_read_only_store_refuses_a_missing_database_and_creates_nothing(tmp_path):
    missing = tmp_path / "typo" / "desk.db"
    with pytest.raises(FileNotFoundError, match="no database"):
        Store(missing, readonly=True)
    assert not missing.parent.exists()


def test_a_read_only_store_refuses_a_file_that_is_not_a_desk_database(tmp_path):
    other = tmp_path / "other.db"
    raw = sqlite3.connect(other)
    raw.execute("CREATE TABLE notes (body TEXT)")
    raw.commit()
    raw.close()
    with pytest.raises(sqlite3.DatabaseError, match="not an insiderdesk database"):
        Store(other, readonly=True)
    text = tmp_path / "notes.txt"
    text.write_text("hello\n" * 200)
    with pytest.raises(sqlite3.DatabaseError):
        Store(text, readonly=True)
    assert text.read_text() == "hello\n" * 200


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root may write a read-only folder"
)
def test_a_read_only_store_in_a_folder_it_cannot_write_says_why(tmp_path):
    """SQLite reads a WAL database through a -shm file it must create beside it. Where it cannot,
    the store says so; it does not read the file as immutable, as a desk may start writing to it."""
    folder = tmp_path / "shared"
    folder.mkdir()
    db = folder / "desk.db"
    Store(db).close()  # closed cleanly: SQLite removes the -wal and -shm files
    folder.chmod(0o555)
    try:
        with pytest.raises(sqlite3.OperationalError, match=r"folder is read-only here.*desk\.db-shm"):
            Store(db, readonly=True)
        assert [p.name for p in folder.iterdir()] == ["desk.db"]
    finally:
        folder.chmod(0o755)


def test_a_database_that_opens_for_reading_only_is_said_and_its_records_kept(tmp_path, monkeypatch):
    """A database file of root's that you may read opens for reading only, and its first write fails.
    That is said in a sentence, the store lets go of the file, and no other file is advised: the
    records are in this one."""
    from insiderdesk import store as store_module

    db = tmp_path / "desk.db"
    Store(db).close()

    def read_only(conn):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(Store, "_migrate", staticmethod(read_only))
    with pytest.raises(store_module.DatabaseUnavailable) as caught:
        Store(db)
    assert str(caught.value) == f"cannot open the database {db}: it cannot be written to here."
    # With no file there, another one is the way: nothing is left behind.
    assert str(
        store_module.DatabaseUnavailable(tmp_path / "none.db", "its folder cannot be written to here")
    ).endswith(". Point --db or INSIDERDESK_DB at a file in a folder of your own.")
