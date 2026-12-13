"""Discord webhook delivery for briefs.

The webhook URL is a credential (anyone holding it can post to the channel), so it is validated
before use and never logged. Mentions are disabled on every message: market titles and filer names
are outside text and must not be able to ping a channel.
"""

from __future__ import annotations

import re
from typing import Any

from ..http import Http

WEBHOOK_RE = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/\d+/[A-Za-z0-9_.\-]+/?$"
)
MAX_CONTENT = 2000
SUPPRESS_EMBEDS = 1 << 2


class DiscordError(RuntimeError):
    pass


def is_webhook_url(url: str | None) -> bool:
    return bool(url) and WEBHOOK_RE.match(url.strip()) is not None


def payload(content: str, *, username: str = "insiderdesk") -> dict[str, Any]:
    if not content.strip():
        raise DiscordError("refusing to send an empty message")
    return {
        "content": content[:MAX_CONTENT],
        "username": username,
        "allowed_mentions": {"parse": []},
        "flags": SUPPRESS_EMBEDS,
    }


async def send(http: Http, webhook_url: str, content: str) -> dict[str, Any]:
    """Post one message. Returns Discord's message object (``wait=true``). Raises on any failure."""
    url = (webhook_url or "").strip()
    if not is_webhook_url(url):
        raise DiscordError(
            "DISCORD_WEBHOOK_URL is not a Discord webhook URL (https://discord.com/api/webhooks/<id>/<token>)"
        )
    resp = await http.post(url.rstrip("/"), params={"wait": "true"}, json_body=payload(content))
    try:
        body = resp.json()
    except Exception:
        body = {}
    return body if isinstance(body, dict) else {}


async def check(http: Http, webhook_url: str) -> dict[str, Any]:
    """Read the webhook's own metadata (name, channel) without posting anything. For `doctor`."""
    url = (webhook_url or "").strip()
    if not is_webhook_url(url):
        raise DiscordError("DISCORD_WEBHOOK_URL is not a Discord webhook URL")
    body = (await http.get(url.rstrip("/"))).json()
    return {"name": body.get("name"), "channel_id": body.get("channel_id"), "guild_id": body.get("guild_id")}
