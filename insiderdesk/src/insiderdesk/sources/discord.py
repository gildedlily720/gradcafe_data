"""Discord webhook delivery for briefs.

The webhook URL is a credential (anyone holding it can post to the channel), so it is validated
before use and never logged. Mentions are disabled on every message: market titles and filer names
are outside text and must not be able to ping a channel.

A POST is repeated here only when Discord cannot have received it: no connection was made, Discord's
edge answered 502, or its rate limit (429) asked for a wait. After a timeout, a dropped connection or
another 5xx the message may already be in the channel, so :func:`send` raises and BRIEF tries again
later. Delivery is therefore at-least-once: rarely, a brief shows twice.
"""

from __future__ import annotations

import math
import re
from typing import Any

import httpx

from ..config import DISCORD_WEBHOOK_RE, webhook_problem
from ..http import Http, HTTPError, Response

WEBHOOK_RE = DISCORD_WEBHOOK_RE  # the one rule, kept with the settings (config.webhook_problem)
MAX_CONTENT = 2000
SUPPRESS_EMBEDS = 1 << 2
SEND_TRIES = 3  # POSTs of one message in one go, when Discord cannot have received the earlier ones
NOT_RECEIVED_STATUSES = (429, 502)  # rate limited, or Discord's edge never reached its API
RATE_LIMIT_MAX_WAIT = 120.0  # seconds; a longer wait is left to BRIEF's own retry
# Failures that leave before the request is sent (the HTTP layer raises them as status 0).
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError)


class DiscordError(RuntimeError):
    pass


def is_webhook_url(url: str | None) -> bool:
    return bool(url) and webhook_problem(url) is None


def _refuse(url: str) -> DiscordError:
    """The error for an address that is not a webhook's, saying why without repeating it."""
    why = webhook_problem(url) if url else "it is not set"
    return DiscordError(
        f"DISCORD_WEBHOOK_URL is not a Discord webhook URL: {why} (https://discord.com/api/webhooks/<id>/<token>)"
    )


def payload(content: str, *, username: str = "insiderdesk") -> dict[str, Any]:
    if not content.strip():
        raise DiscordError("refusing to send an empty message")
    return {
        "content": content[:MAX_CONTENT],
        "username": username,
        "allowed_mentions": {"parse": []},
        "flags": SUPPRESS_EMBEDS,
    }


def _rate_limit_wait(resp: Response) -> float:
    """Seconds Discord asked us to wait (``Retry-After``, or ``retry_after`` in the body), capped.

    Only a plain number counts: ASCII digits with an optional fraction in the header, a finite
    number in the body (an integer is capped before it becomes a float, which a huge one cannot).
    float() alone would take 'nan', which asyncio.sleep refuses on Python 3.13 and never wakes from
    on 3.10, and Unicode digits; anything else waits one second."""
    asked: Any = resp.headers.get("Retry-After")
    if asked is None:
        try:
            asked = resp.json().get("retry_after")
        except Exception:
            asked = None
    seconds = 1.0
    if isinstance(asked, str) and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6})?", asked.strip()):
        seconds = float(asked)
    elif isinstance(asked, int) and not isinstance(asked, bool):
        seconds = float(min(max(asked, 0), RATE_LIMIT_MAX_WAIT))  # compared exactly, whatever its size
    elif isinstance(asked, float) and math.isfinite(asked):
        seconds = asked
    return min(max(seconds, 0.0), RATE_LIMIT_MAX_WAIT)


async def send(http: Http, webhook_url: str, content: str) -> dict[str, Any]:
    """Post one message. Returns Discord's message object (``wait=true``). Raises on any failure.

    The HTTP layer never repeats this POST (``retries=0``): only a failure Discord cannot have
    received is tried again here, at most :data:`SEND_TRIES` times in all.
    """
    url = (webhook_url or "").strip()
    if not is_webhook_url(url):
        raise _refuse(url)
    body = payload(content)
    attempt = 0
    while True:
        attempt += 1
        last = attempt >= SEND_TRIES
        try:
            resp = await http.post(
                url.rstrip("/"),
                params={"wait": "true"},
                json_body=body,
                retries=0,
                ok_statuses=() if last else NOT_RECEIVED_STATUSES,
            )
        except HTTPError as exc:
            if last or not (exc.status == 0 and isinstance(exc.__cause__, _NOT_SENT)):
                raise
            await http._sleep(http.backoff**attempt)  # the client's own sleep, which tests replace
            continue
        if resp.status in NOT_RECEIVED_STATUSES:
            await http._sleep(_rate_limit_wait(resp) if resp.status == 429 else http.backoff**attempt)
            continue
        try:
            answer = resp.json()
        except Exception:
            answer = {}
        return answer if isinstance(answer, dict) else {}


async def check(http: Http, webhook_url: str) -> dict[str, Any]:
    """Read the webhook's own metadata (name, channel) without posting anything. For `doctor`."""
    url = (webhook_url or "").strip()
    if not is_webhook_url(url):
        raise _refuse(url)
    body = (await http.get(url.rstrip("/"))).json()
    return {"name": body.get("name"), "channel_id": body.get("channel_id"), "guild_id": body.get("guild_id")}
