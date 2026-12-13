"""BRIEF: one alert per passed signal, delivered once, retried with backoff, never dropped."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx
import pytest
import respx

from factories import insider_signal, whale_signal
from helpers import no_sleep, run
from insiderdesk.bots.base import Context
from insiderdesk.bots.brief import MAX_ATTEMPTS, Brief, retry_wait
from insiderdesk.bots.convergence import Convergence
from insiderdesk.http import Http
from insiderdesk.sources import discord
from insiderdesk.store import SIG_BRIEFED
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
