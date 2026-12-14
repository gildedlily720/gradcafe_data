"""BRIEF: one alert per passed signal, retried with backoff for as long as it is news, never sent once
its signal stops passing, and never dropped without a recorded reason."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx
import pytest
import respx

from factories import insider_signal, whale_signal
from helpers import no_sleep, run
from insiderdesk.bots import brief as brief_module
from insiderdesk.bots.base import Context
from insiderdesk.bots.brief import MAX_ATTEMPTS, RETRY_CAP_SECONDS, Brief, retry_wait
from insiderdesk.bots.convergence import Convergence
from insiderdesk.http import Http, HTTPError
from insiderdesk.paper import Ledger
from insiderdesk.scoring import load_rubric
from insiderdesk.scoring.rubric import DEFAULT_RUBRIC_PATH, RubricError
from insiderdesk.sources import discord
from insiderdesk.store import SIG_BRIEFED, SIG_KILLED, SIG_SUPPRESSED
from insiderdesk.timeutil import utcnow

WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/abcDEF_ghi-JKL.mno"


class Clock:
    def __init__(self):
        self.now = utcnow()

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def pipeline(settings, store, signals):
    """Insert signals published 'now', score them, and return a BRIEF bot on a controllable clock."""
    clock = Clock()
    stamp = clock.now.strftime("%Y-%m-%dT%H:%M:%SZ")
    ids = []
    for s in signals:
        s.published_at = stamp
        ids.append(store.upsert_signal(s)[0])
    http = Http(settings, store, sleep=no_sleep, retries=0)
    ctx = Context(settings=settings, store=store, http=http, now=clock)
    run(Convergence(ctx).run_once())
    return Brief(ctx), clock, ids, http


def test_console_delivery_when_no_webhook_is_configured(settings, store, capsys):
    bot, _, ids, _ = pipeline(settings, store, [insider_signal()])
    assert bot.channel == "console" and bot.pending() == 1
    stats = run(bot.run_once())
    assert (stats.scanned, stats.signals, stats.errors) == (1, 1, 0)
    out = capsys.readouterr().out
    assert "INSIDER BUY · ACME - Acme Robotics Inc · score 85/100" in out and "**" not in out
    alert = store.recent_alerts()[0]
    assert alert["channel"] == "console" and alert["delivered_at"] and alert["attempts"] == 1
    assert store.get_signal(ids[0])["status"] == SIG_BRIEFED
    assert bot.pending() == 0

    again = run(bot.run_once())  # nothing new: no duplicate alert, nothing printed
    assert (again.scanned, again.signals) == (0, 0)
    assert capsys.readouterr().out == "" and len(store.recent_alerts()) == 1


def test_signals_that_did_not_pass_are_never_briefed(settings, store, capsys):
    bot, _, _, _ = pipeline(settings, store, [insider_signal(amount=300_000, role_class="director", role="Director"),
                                              insider_signal(accession="0000999001-26-000040", is_backfill=True)])  # fmt: skip
    stats = run(bot.run_once())
    assert stats.signals == 0 and store.recent_alerts() == [] and capsys.readouterr().out == ""


@respx.mock
def test_discord_delivery_sends_a_mention_safe_payload(settings, store):
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200, json={"id": "1", "channel_id": "2"}))
    bot, _, _, http = pipeline(settings, store, [whale_signal()])
    assert bot.channel == "discord"
    stats = run(bot.run_once())
    run(http.aclose())
    assert stats.signals == 1 and route.call_count == 1
    request = route.calls.last.request
    assert request.url.params["wait"] == "true"
    body = json.loads(request.content)
    assert (
        body["allowed_mentions"] == {"parse": []} and body["flags"] == 4 and body["username"] == "insiderdesk"
    )
    assert body["content"].count("\n") == 4 and body["content"].startswith("**WHALE CLUSTER · BUY Yes**")
    assert request.headers["user-agent"] == settings.user_agent  # the SEC contact never goes to Discord
    alert = store.recent_alerts()[0]
    assert alert["channel"] == "discord" and alert["delivery_error"] is None


@respx.mock
def test_failed_delivery_is_retried_with_backoff_and_then_delivered(settings, store):
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(
        side_effect=[httpx.Response(503, text="upstream down"), httpx.Response(204)]
    )
    bot, clock, ids, http = pipeline(settings, store, [insider_signal()])
    first = run(bot.run_once())
    assert (first.signals, first.errors) == (0, 1)
    alert = store.recent_alerts()[0]
    assert alert["delivered_at"] is None and alert["attempts"] == 1
    assert "HTTP 503" in alert["delivery_error"]
    assert "abcDEF_ghi-JKL.mno" not in alert["delivery_error"]  # the webhook token is never stored or logged
    assert store.get_signal(ids[0])["status"] == SIG_BRIEFED  # the alert exists; it is not re-created

    assert bot.pending() == 0  # inside the backoff window: nothing is due
    waiting = run(bot.run_once())
    assert (waiting.signals, waiting.errors) == (0, 0) and route.call_count == 1

    clock.advance(retry_wait(1) + 1)
    assert bot.pending() == 1
    second = run(bot.run_once())
    run(http.aclose())
    assert second.signals == 1 and route.call_count == 2
    alert = store.recent_alerts()[0]
    assert alert["delivered_at"] and alert["attempts"] == 2 and alert["delivery_error"] is None


@respx.mock
def test_delivery_gives_up_after_the_attempt_limit(settings, store):
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(
        return_value=httpx.Response(404, json={"message": "Unknown Webhook", "code": 10015})
    )
    bot, clock, _, http = pipeline(settings, store, [insider_signal()])
    for _ in range(MAX_ATTEMPTS + 3):
        run(bot.run_once())
        clock.advance(3600)
    run(http.aclose())
    assert route.call_count == MAX_ATTEMPTS
    alert = store.recent_alerts()[0]
    assert (
        alert["attempts"] == MAX_ATTEMPTS
        and alert["delivered_at"] is None
        and "Unknown Webhook" in alert["delivery_error"]
    )
    assert alert["status"] == "given_up" and "Unknown Webhook" in alert["status_reason"]
    assert bot.pending() == 0


def test_a_bad_webhook_url_fails_closed_without_any_request(settings, store):
    settings.discord_webhook_url = "https://discord.com.evil.example/api/webhooks/1/abc"
    bot, _, _, http = pipeline(settings, store, [insider_signal()])
    with respx.mock(assert_all_called=False) as router:
        catch_all = router.route().mock(return_value=httpx.Response(200))
        stats = run(bot.run_once())
        assert catch_all.call_count == 0
    run(http.aclose())
    assert stats.errors == 1
    assert "not a Discord webhook URL" in store.recent_alerts()[0]["delivery_error"]


def test_brief_is_off_and_tries_nothing_while_the_webhook_url_is_not_a_webhook(settings, store):
    from insiderdesk.engine import Engine

    settings.discord_webhook_url = "https://discord.com/channels/123456789012345678/876543210987654321"
    http = Http(settings, store, sleep=no_sleep)
    bot, _, _, _ = pipeline(settings, store, [insider_signal()])
    engine = Engine(settings, store=store, http=http, bots={"brief": bot})
    with respx.mock(assert_all_called=False) as router:
        catch_all = router.route().mock(return_value=httpx.Response(200))
        assert run(engine.run_bot("brief")) is None
        assert catch_all.call_count == 0
    run(http.aclose())
    assert engine.state["brief"]["enabled"] is False
    assert engine.state["brief"]["reason"].startswith(
        "DISCORD_WEBHOOK_URL is not a Discord webhook URL: it is the link of a channel"
    )
    assert store.recent_alerts() == [] and store.signals(status="passed")  # the brief waits, unspent
    settings.discord_webhook_url = ""  # not set: briefs go to the console
    assert bot.enabled() == (True, "")


@respx.mock
def test_the_paper_ledger_is_woken_by_a_delivery_not_by_a_brief_written(settings, store):
    """The ledger books delivered briefs only: a BRIEF run that writes a brief Discord refuses does
    not wake it; the run that delivers the brief does."""
    from insiderdesk.engine import Engine

    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(503, text="down"))
    bot, clock, _, http = pipeline(settings, store, [insider_signal()])
    engine = Engine(settings, store=store, http=http, bots={"brief": bot})
    written = run(engine.run_bot("brief"))
    assert (written.scanned, written.signals) == (1, 0) and not engine._ledger_wake.is_set()
    route.mock(return_value=httpx.Response(204))
    clock.advance(retry_wait(1) + 1)
    assert run(engine.run_bot("brief")).signals == 1 and engine._ledger_wake.is_set()
    run(http.aclose())


def test_retry_wait_grows_and_is_capped():
    assert [retry_wait(n) for n in (1, 2, 3, 4)] == [30, 60, 120, 240]
    assert retry_wait(40) == 900


@pytest.mark.parametrize(
    "url, ok",
    [
        (WEBHOOK, True),
        ("https://discordapp.com/api/webhooks/123/tok-en_1", True),
        ("https://canary.discord.com/api/v10/webhooks/123/tok", True),
        ("https://discord.com/api/webhooks/123/tok/", True),
        ("http://discord.com/api/webhooks/123/tok", False),
        ("https://discord.com.evil.example/api/webhooks/123/tok", False),
        ("https://evil.example/discord.com/api/webhooks/123/tok", False),
        ("https://discord.com/api/webhooks/123/tok?wait=true", False),
        ("https://discord.com/api/webhooks/abc/tok", False),
        ("https://discord.com/api/webhooks/123/tok/slack", False),
        ("", False),
        (None, False),
    ],
)
def test_webhook_url_validation(url, ok):
    assert discord.is_webhook_url(url) is ok


def test_payload_refuses_empty_content_and_truncates():
    with pytest.raises(discord.DiscordError):
        discord.payload("   ")
    assert len(discord.payload("x" * 5000)["content"]) == 2000


# --- a brief is sent only while its signal still passes -----------------------------------------------
def contradicted(store, signal_id: int):
    """The cluster as WHALE TRACKER records it once the chain contradicts its fills (flagged for a
    re-score, every other fact kept)."""
    stored = store.get_signal(signal_id)
    later = whale_signal(onchain_verified=False, onchain_reason="the chain contradicts 1 of 4 fill(s)")
    later.published_at = stored["published_at"]
    return later


@respx.mock
def test_a_brief_vetoed_while_its_delivery_is_retried_is_withdrawn_and_never_sent(settings, store):
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(
        side_effect=[httpx.Response(503, text="upstream down"), httpx.Response(204)]
    )
    bot, clock, ids, http = pipeline(settings, store, [whale_signal()])
    run(bot.run_once())  # Discord is down: the brief waits for a retry
    ledger = Ledger(settings, store, http)
    assert ledger.open_new() == 0  # nobody has read it yet: no position until it is delivered
    store.upsert_signal(contradicted(store, ids[0]))
    run(Convergence(bot.ctx).run_once())
    clock.advance(retry_wait(1) + 1)
    run(bot.run_once())
    run(http.aclose())
    assert route.call_count == 1, "a vetoed brief must never go out"
    signal = store.get_signal(ids[0])
    assert (signal["status"], signal["kill_reason"]) == (SIG_KILLED, "score_below_threshold")
    alert = store.recent_alerts()[0]
    assert alert["delivered_at"] is None and alert["status"] == "withdrawn"
    assert alert["status_reason"].startswith(
        "withdrawn before it was sent: re-scored and vetoed (the Polygon chain"
    )
    assert store.paper_positions() == [] and ledger.open_new() == 0
    assert bot.pending() == 0


@respx.mock
def test_a_withdrawn_brief_is_written_again_if_its_signal_passes_again(settings, store):
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(
        side_effect=[httpx.Response(503, text="upstream down"), httpx.Response(204)]
    )
    bot, clock, ids, http = pipeline(settings, store, [whale_signal()])
    run(bot.run_once())
    store.upsert_signal(contradicted(store, ids[0]))
    convergence = Convergence(bot.ctx)
    run(convergence.run_once())
    assert store.recent_alerts()[0]["status"] == "withdrawn"
    again = whale_signal(onchain_verified=True)  # a later check finds the fills after all
    again.published_at = store.get_signal(ids[0])["published_at"]
    store.upsert_signal(again)
    run(convergence.run_once())
    clock.advance(60)
    run(bot.run_once())
    ledger = Ledger(settings, store, http)
    assert ledger.open_new() == 1
    run(http.aclose())
    (alert,) = store.recent_alerts()
    assert route.call_count == 2 and alert["status"] == "delivered" and alert["attempts"] == 1
    assert store.get_signal(ids[0])["status"] == SIG_BRIEFED


@respx.mock
def test_a_brief_waits_while_new_evidence_on_its_signal_is_scored(settings, store):
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(
        side_effect=[httpx.Response(503, text="upstream down"), httpx.Response(204)]
    )
    bot, clock, ids, http = pipeline(settings, store, [whale_signal()])
    run(bot.run_once())
    # The contradiction lands between two BRIEF runs; CONVERGENCE has not re-scored the cluster yet.
    store.upsert_signal(contradicted(store, ids[0]))
    clock.advance(retry_wait(1) + 1)
    assert bot.pending() == 0
    run(bot.run_once())
    assert route.call_count == 1
    run(Convergence(bot.ctx).run_once())
    run(bot.run_once())
    run(http.aclose())
    assert route.call_count == 1 and store.recent_alerts()[0]["status"] == "withdrawn"


@respx.mock
def test_each_attempt_reads_its_signal_again_even_within_one_pass(settings, store):
    settings.discord_webhook_url = WEBHOOK
    bot, _, ids, http = pipeline(settings, store, [insider_signal(), whale_signal()])

    def first_post(request):
        # While the first brief is being posted, WHALE TRACKER records the chain's contradiction.
        store.upsert_signal(contradicted(store, ids[1]))
        return httpx.Response(204)

    route = respx.post(WEBHOOK).mock(side_effect=[first_post, httpx.Response(204)])
    run(bot.run_once())
    assert route.call_count == 1  # the cluster's brief was held, not sent on the score read before
    run(Convergence(bot.ctx).run_once())
    run(bot.run_once())
    run(http.aclose())
    assert route.call_count == 1
    assert [a["status"] for a in store.query("SELECT status FROM alerts ORDER BY id")] == [
        "delivered",
        "withdrawn",
    ]


@respx.mock
def test_a_brief_killed_on_a_rescore_hands_its_subject_to_the_duplicate_it_held_back(settings, store):
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(
        side_effect=[httpx.Response(503, text="upstream down"), httpx.Response(204)]
    )
    bot, clock, ids, http = pipeline(settings, store, [insider_signal()])  # 85
    run(bot.run_once())
    stamp = store.get_signal(ids[0])["published_at"]
    second, _ = store.upsert_signal(insider_signal(accession="0000999001-26-000050", published_at=stamp))
    convergence = Convergence(bot.ctx)
    run(convergence.run_once())
    assert store.get_signal(second)["status"] == SIG_SUPPRESSED  # 85 does not beat the alert's 85 by 10
    # A correction shrinks the first purchase: re-scored, it falls under the threshold before it went out.
    store.upsert_signal(
        insider_signal(amount=300_000, role_class="director", role="Director", published_at=stamp)
    )
    run(convergence.run_once())
    run(convergence.run_once())  # the duplicate it held back is decided again
    clock.advance(retry_wait(1) + 1)
    run(bot.run_once())
    run(http.aclose())
    assert store.get_signal(ids[0])["status"] == SIG_KILLED
    assert store.get_signal(second)["status"] == SIG_BRIEFED
    assert (
        route.call_count == 2
        and "0000999001-26-000050" in json.loads(route.calls.last.request.content)["content"]
    )
    first = store.query("SELECT * FROM alerts WHERE signal_id = ?", (ids[0],))[0]
    assert first["status"] == "withdrawn" and "scored 55, under the threshold of 80" in first["status_reason"]


def test_a_veto_after_the_brief_went_out_keeps_the_alert_and_says_so(settings, store, capsys):
    bot, _, ids, http = pipeline(settings, store, [whale_signal()])
    run(bot.run_once())  # printed to the console: sent
    ledger = Ledger(settings, store, http)
    assert ledger.open_new() == 1
    store.upsert_signal(contradicted(store, ids[0]))
    run(Convergence(bot.ctx).run_once())
    signal = store.get_signal(ids[0])
    assert signal["status"] == SIG_BRIEFED and signal["score_detail"]["vetoed"] is True
    alert = store.recent_alerts()[0]
    assert alert["status"] == "delivered" and alert["delivered_at"]
    assert alert["status_reason"].startswith(
        "re-scored after the brief was sent and vetoed (the Polygon chain"
    )
    assert alert["status_reason"].endswith("a sent brief cannot be recalled")
    assert len(store.paper_positions()) == 1  # the call was published, so it stays on the scoreboard


# --- an outage delays a brief; only the end of its news value stops it ---------------------------------
@respx.mock
def test_an_outage_outlasting_the_attempt_limit_still_delivers_the_brief(settings, store):
    settings.discord_webhook_url = WEBHOOK
    failures = MAX_ATTEMPTS + 4
    route = respx.post(WEBHOOK).mock(
        side_effect=[httpx.Response(503, text="upstream down")] * failures + [httpx.Response(204)]
    )
    bot, clock, _, http = pipeline(settings, store, [insider_signal()])
    for _ in range(failures + 1):
        run(bot.run_once())
        clock.advance(RETRY_CAP_SECONDS + 1)
    run(http.aclose())
    alert = store.recent_alerts()[0]
    assert route.call_count == failures + 1
    assert alert["delivered_at"] and alert["attempts"] == failures + 1 and alert["status"] == "delivered"


@respx.mock
def test_a_brief_still_failing_when_it_is_no_longer_news_is_given_up_with_a_reason(settings, store):
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(503, text="upstream down"))
    bot, clock, _, http = pipeline(settings, store, [insider_signal()])
    end = clock.now + timedelta(hours=settings.alert_max_age_hours + 2)
    while clock.now < end:
        run(bot.run_once())
        clock.advance(3600)
    tried = route.call_count
    assert tried > MAX_ATTEMPTS  # retried for as long as the brief was news
    alert = store.recent_alerts()[0]
    assert alert["status"] == "given_up" and alert["delivered_at"] is None
    assert "no longer news" in alert["status_reason"] and "HTTP 503" in alert["status_reason"]
    assert bot.pending() == 0
    run(bot.run_once())
    assert route.call_count == tried
    # The terminal, the stats and the doctor all show it.
    assert bot.describe()["not_sent"] == {"waiting": 0, "withdrawn": 0, "given_up": 1}
    assert store.funnel()["alerts"]["given_up"] == 1
    respx.get(WEBHOOK).mock(return_value=httpx.Response(200, json={"name": "desk", "channel_id": "42"}))
    webhook, undelivered = run(bot.doctor())
    run(http.aclose())
    assert webhook.ok is True and undelivered.ok is False
    assert undelivered.detail.startswith("1 given up in the last 7 days; latest: no longer news")


@respx.mock
def test_with_no_age_limit_a_failing_brief_is_still_retried_for_a_bounded_time(settings, store):
    settings.discord_webhook_url = WEBHOOK
    settings.alert_max_age_hours = 0
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(503, text="upstream down"))
    bot, clock, _, http = pipeline(settings, store, [insider_signal()])
    for _ in range(24 * 5):
        run(bot.run_once())
        clock.advance(3600)
    run(http.aclose())
    alert = store.recent_alerts()[0]
    assert alert["status"] == "given_up" and bot.pending() == 0
    assert MAX_ATTEMPTS < route.call_count < 24 * 5


# --- Discord: a POST that may have arrived is not repeated at once ------------------------------------
@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("timed out"),
        httpx.WriteTimeout("timed out"),
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
        httpx.Response(500),
        httpx.Response(503),
        httpx.Response(504),
    ],
    ids=["read-timeout", "write-timeout", "disconnected", "500", "503", "504"],
)
def test_a_post_that_may_have_reached_discord_is_not_sent_again_at_once(settings, failure):
    async def go():
        async with Http(settings, sleep=no_sleep) as http:  # the production retry setting
            return await discord.send(http, WEBHOOK, "a brief")

    with respx.mock:
        route = respx.post(WEBHOOK).mock(side_effect=[failure, httpx.Response(200, json={"id": "1"})])
        with pytest.raises(HTTPError):
            run(go())
    assert route.call_count == 1


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("connection refused"),
        httpx.ConnectTimeout("timed out"),
        httpx.Response(502),
        httpx.Response(429, headers={"Retry-After": "3"}, json={"retry_after": 3.0}),
    ],
    ids=["refused", "connect-timeout", "502", "429"],
)
def test_a_post_discord_never_received_is_sent_again(settings, failure):
    slept: list[float] = []

    async def record(seconds: float) -> None:
        slept.append(seconds)

    async def go():
        async with Http(settings, sleep=record) as http:
            return await discord.send(http, WEBHOOK, "a brief")

    with respx.mock:
        route = respx.post(WEBHOOK).mock(side_effect=[failure, httpx.Response(200, json={"id": "1"})])
        assert run(go()) == {"id": "1"}
    assert route.call_count == 2
    if isinstance(failure, httpx.Response) and failure.status_code == 429:
        assert 3.0 in slept  # Discord's rate limit is waited out


def test_discord_is_asked_a_bounded_number_of_times_in_one_go(settings):
    async def go():
        async with Http(settings, sleep=no_sleep) as http:
            return await discord.send(http, WEBHOOK, "a brief")

    with respx.mock:
        route = respx.post(WEBHOOK).mock(return_value=httpx.Response(502))
        with pytest.raises(HTTPError):
            run(go())
    assert route.call_count == discord.SEND_TRIES


@respx.mock
def test_a_brief_given_up_stops_holding_back_the_next_one_on_its_subject(settings, store):
    """While a brief is still being retried, a weaker signal on its subject waits as its duplicate.
    Once the brief is given up it never went out, so the duplicate is scored again and briefed: the
    reader is told about the subject once, not never."""
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(503, text="upstream down"))
    bot, clock, (first_id,), http = pipeline(settings, store, [insider_signal()])
    convergence = Convergence(bot.ctx)
    run(bot.run_once())
    clock.advance(12 * 3600)  # inside the cooldown of the first brief, which is still being retried
    second = insider_signal(accession="0000999001-26-000011", event_time="2026-12-10")
    second.published_at = clock.now.strftime("%Y-%m-%dT%H:%M:%SZ")
    second_id = store.upsert_signal(second)[0]
    run(convergence.run_once())
    assert store.get_signal(second_id)["status"] == SIG_SUPPRESSED
    for _ in range(96):  # the brief is news for 48 hours: it is given up long before four days
        if store.recent_alerts()[0]["status"] != "pending":
            break
        clock.advance(3600)
        run(bot.run_once())
    else:
        pytest.fail("BRIEF never gave the brief up")
    assert (
        store.recent_alerts()[0]["signal_id"] == first_id and store.recent_alerts()[0]["status"] == "given_up"
    )
    route.mock(return_value=httpx.Response(204))
    run(convergence.run_once())
    run(bot.run_once())
    run(http.aclose())
    briefed = {a["signal_id"]: a["status"] for a in store.recent_alerts()}
    assert briefed == {first_id: "given_up", second_id: "delivered"}
    assert store.get_signal(second_id)["status"] == SIG_BRIEFED


@respx.mock
def test_a_brief_given_up_after_refusals_stops_holding_back_the_next_one_too(settings, store):
    """The webhook was deleted: Discord refuses every POST (404) and the brief is given up after
    MAX_ATTEMPTS, while it is still news. It never went out, so the duplicate it held back is scored
    again, and goes out once a working webhook is in place."""
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(404, json={"message": "Unknown Webhook"}))
    bot, clock, (first_id,), http = pipeline(settings, store, [insider_signal()])
    convergence = Convergence(bot.ctx)
    run(bot.run_once())
    clock.advance(600)
    second = insider_signal(accession="0000999001-26-000011", event_time="2026-12-10")
    second.published_at = clock.now.strftime("%Y-%m-%dT%H:%M:%SZ")
    second_id = store.upsert_signal(second)[0]
    run(convergence.run_once())
    assert store.get_signal(second_id)["status"] == SIG_SUPPRESSED
    for _ in range(MAX_ATTEMPTS + 2):  # under three hours: both briefs are still news
        clock.advance(RETRY_CAP_SECONDS + 100)
        run(bot.run_once())
    first = store.alert_for_signal(first_id)
    assert (first["status"], first["attempts"], route.call_count) == ("given_up", MAX_ATTEMPTS, MAX_ATTEMPTS)
    assert store.get_signal(second_id)["rescore"] == 1
    route.mock(return_value=httpx.Response(204))
    run(convergence.run_once())
    run(bot.run_once())
    run(http.aclose())
    assert {a["signal_id"]: a["status"] for a in store.recent_alerts()} == {
        first_id: "given_up",
        second_id: "delivered",
    }


@respx.mock
@pytest.mark.parametrize("broken", ["a field left empty", "an error nobody foresaw"])
def test_a_broken_rubric_override_never_stops_a_delivery(settings, store, tmp_path, monkeypatch, broken):
    """CONVERGENCE loaded the rubric when it started; the override is broken since. BRIEF reads the
    rubric only for the cool-down of a brief that will not go out: it retries and delivers without
    it, and when it cannot load it, it re-opens every duplicate (the cool-down is None)."""
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(
        side_effect=[httpx.Response(503, text="upstream down"), httpx.Response(204)]
    )
    bot, clock, (signal_id,), http = pipeline(settings, store, [insider_signal()])
    override = tmp_path / "scoring.yaml"
    override.write_text(
        DEFAULT_RUBRIC_PATH.read_text().replace("alert_cooldown_hours: 24", "alert_cooldown_hours:")
    )
    settings.scoring_path = override
    real, reads = brief_module.load_rubric, []

    def load(s):
        reads.append(s.scoring_path)
        if broken == "an error nobody foresaw":
            raise TypeError(broken)
        return real(s)

    monkeypatch.setattr(brief_module, "load_rubric", load)
    failed = run(bot.run_once())  # Discord is down: the brief waits for a retry
    clock.advance(retry_wait(1) + 1)
    sent = run(bot.run_once())
    run(http.aclose())
    assert (failed.errors, sent.signals, sent.errors, route.call_count) == (1, 1, 0, 2)
    assert store.alert_for_signal(signal_id)["status"] == "delivered"
    assert store.get_signal(signal_id)["status"] == SIG_BRIEFED
    assert reads == []  # neither the failed attempt nor the delivery needed it
    assert bot.cooldown_hours is None and reads == [override]


@respx.mock
def test_a_cool_down_too_long_to_count_never_stops_the_next_delivery(settings, store, tmp_path):
    """The override's cool-down is set to a billion hours while two briefs wait for a retry, and one
    of them stops passing (its signal could not be scored again). The rubric refuses a cool-down that
    long, so BRIEF withdraws that brief re-opening every duplicate on its subject (as when it cannot
    read the rubric at all), and the other brief, in the same pass, still goes out."""
    settings.discord_webhook_url = WEBHOOK
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(503, text="upstream down"))
    beta = insider_signal(accession="0000999002-26-000010", ticker="BETA", owner_cik="0001700009")
    bot, clock, (first, second), http = pipeline(settings, store, [insider_signal(), beta])
    run(bot.run_once())  # Discord is down: both briefs wait for a retry
    store.execute(
        "UPDATE signals SET status = ?, kill_reason = 'score_error' WHERE id = ?", (SIG_KILLED, first)
    )
    override = tmp_path / "scoring.yaml"
    override.write_text(
        DEFAULT_RUBRIC_PATH.read_text().replace(
            "alert_cooldown_hours: 24", "alert_cooldown_hours: 1000000000"
        )
    )
    settings.scoring_path = override
    with pytest.raises(
        RubricError, match="alert_cooldown_hours must be a number of at least 0 and at most 876000"
    ):
        load_rubric(settings)
    route.mock(return_value=httpx.Response(204))
    clock.advance(retry_wait(1) + 1)
    stats = run(bot.run_once())
    run(http.aclose())
    assert bot.cooldown_hours is None and (stats.signals, stats.errors) == (1, 0)
    assert {a["signal_id"]: a["status"] for a in store.recent_alerts()} == {
        first: "withdrawn",
        second: "delivered",
    }
