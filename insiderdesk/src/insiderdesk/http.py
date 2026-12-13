"""Shared async HTTP layer: polite, identified, and cheap.

Every network call a bot makes goes through :class:`Http`, which guarantees:

* **Identity by host.** sec.gov hosts get ``SEC_USER_AGENT`` (the contact declaration SEC's
  fair-access policy asks every automated client for); every other host gets a generic client
  name. The contact address is never sent anywhere else, and no sec.gov host is contacted at all
  until it is set.
* **Pacing.** Requests to one host are spaced by a per-host minimum interval (SEC allows 10
  requests/second; the default here stays well under it).
* **Conditional requests.** ``conditional=True`` replays stored ``ETag`` / ``Last-Modified``
  validators, so an unchanged index costs one small 304.
* **Backing off.** 429/5xx and transport errors are retried with jittered exponential backoff and
  ``Retry-After``. A refusal (403, or 429 after retries) puts the host in a cool-down instead of
  being hammered: SEC, for one, blocks an address for ten minutes when it is pushed.

Tests mock the network with ``respx``; nothing here needs the real internet.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .store import Store

log = logging.getLogger("insiderdesk.http")

# httpx logs every request URL at INFO. A Discord webhook URL *is* the credential, so those
# loggers are held at WARNING no matter how the application configures logging.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

RETRY_STATUSES = {429, 500, 502, 503, 504}

# Minimum seconds between requests to a host (suffix match). Deliberately conservative.
HOST_MIN_INTERVAL: dict[str, float] = {
    "sec.gov": 0.25,  # 4 requests/second across www/data/efts; SEC's published ceiling is 10
    "disclosures-clerk.house.gov": 1.0,
    "efdsearch.senate.gov": 2.0,
    "polymarket.com": 0.2,
    "discord.com": 0.5,
    "discordapp.com": 0.5,
    "finance.yahoo.com": 1.0,
    "githubusercontent.com": 0.5,
    "github.io": 0.5,
}
DEFAULT_MIN_INTERVAL = 0.5

# How long to stay away from a host after it refuses us.
HOST_COOLDOWN: dict[str, float] = {"sec.gov": 660.0}
DEFAULT_COOLDOWN = 120.0

SEC_SUFFIX = "sec.gov"


class HTTPError(RuntimeError):
    def __init__(self, status: int, url: str, body: str = ""):
        super().__init__(f"HTTP {status} for {redact_url(url)}: {body[:200]!r}")
        self.status = status
        self.url = url
        self.body = body


class HostBlocked(HTTPError):
    """The host refused us (or is cooling down after a refusal). Do not retry until ``retry_at``."""

    def __init__(self, status: int, url: str, retry_in: float, body: str = ""):
        super().__init__(status, url, body)
        self.retry_in = retry_in


class ConfigurationError(RuntimeError):
    """A request cannot be made correctly with the current settings (e.g. no SEC contact declared)."""


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _suffix_lookup(host: str, table: dict[str, float], default: float) -> float:
    for suffix, value in table.items():
        if host == suffix or host.endswith("." + suffix):
            return value
    return default


def is_sec_host(host: str) -> bool:
    return host == SEC_SUFFIX or host.endswith("." + SEC_SUFFIX)


def redact_url(url: str) -> str:
    """Drop the secret part of URLs that embed a credential (Discord webhooks) before logging."""
    parts = urlsplit(url)
    if (
        parts.hostname
        and parts.hostname.endswith(("discord.com", "discordapp.com"))
        and "/webhooks/" in parts.path
    ):
        head = parts.path.split("/webhooks/")[0]
        return f"{parts.scheme}://{parts.hostname}{head}/webhooks/<redacted>"
    return url


@dataclass
class HostStats:
    requests: int = 0
    errors: int = 0
    not_modified: int = 0
    bytes: int = 0
    last_status: int | None = None
    last_at: float | None = None
    blocked_until: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "errors": self.errors,
            "not_modified": self.not_modified,
            "bytes": self.bytes,
            "last_status": self.last_status,
            "last_at": self.last_at,
            "blocked_for": max(0.0, round(self.blocked_until - time.time(), 1)),
        }


@dataclass
class Response:
    """What bots get back: the body plus whether the stored copy is still current."""

    status: int
    url: str
    headers: httpx.Headers
    content: bytes
    not_modified: bool = False
    _text: str | None = field(default=None, repr=False)
    encoding: str | None = None

    @property
    def text(self) -> str:
        if self._text is None:
            self._text = self.content.decode(self.encoding or "utf-8", errors="replace")
        return self._text

    def json(self) -> Any:
        try:
            return json.loads(self.content)
        except ValueError as exc:
            raise HTTPError(self.status, self.url, "invalid JSON: " + self.text[:200]) from exc


class Http:
    def __init__(
        self,
        settings: Settings,
        store: Store | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
        retries: int = 3,
        backoff: float = 1.6,
        sleep=asyncio.sleep,
    ):
        self.settings = settings
        self.store = store
        self.retries = retries
        self.backoff = backoff
        self._sleep = sleep
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=15.0),
            follow_redirects=True,
            transport=transport,
            limits=httpx.Limits(max_connections=24, max_keepalive_connections=12),
            headers={"Accept-Encoding": "gzip, deflate"},
        )
        self._locks: dict[str, asyncio.Lock] = {}
        self._next_slot: dict[str, float] = {}
        self.stats: dict[str, HostStats] = {}
        self.total_requests = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Http:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # -- identity --------------------------------------------------------------------------------
    def user_agent_for(self, url: str) -> str:
        """The User-Agent for ``url``. Raises ConfigurationError for any sec.gov host without a contact."""
        host = host_of(url)
        if is_sec_host(host):
            if self.settings.sec_contact_declared:
                return self.settings.sec_user_agent
            raise ConfigurationError(
                "SEC_USER_AGENT is not set. SEC asks every automated client to declare a contact, and "
                "www.sec.gov refuses those that do not (e.g. SEC_USER_AGENT='Jane Doe jane@example.com'); "
                "see .env.example."
            )
        return self.settings.user_agent

    # -- pacing ----------------------------------------------------------------------------------
    def _stats(self, host: str) -> HostStats:
        st = self.stats.get(host)
        if st is None:
            st = self.stats[host] = HostStats()
        return st

    def _pace_key(self, host: str) -> str:
        # All sec.gov hosts share one budget: SEC counts requests per address, not per hostname.
        return SEC_SUFFIX if is_sec_host(host) else host

    async def _wait_turn(self, host: str) -> None:
        key = self._pace_key(host)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            slot = max(now, self._next_slot.get(key, 0.0))
            self._next_slot[key] = slot + _suffix_lookup(host, HOST_MIN_INTERVAL, DEFAULT_MIN_INTERVAL)
        delay = slot - now
        if delay > 0:
            await self._sleep(delay)

    def blocked_for(self, url_or_host: str) -> float:
        """Seconds until requests to this host are allowed again (0 when it is not cooling down)."""
        host = host_of(url_or_host) if "://" in url_or_host else url_or_host
        key = self._pace_key(host)
        until = max(
            (st.blocked_until for h, st in self.stats.items() if self._pace_key(h) == key), default=0.0
        )
        return max(0.0, until - time.time())

    def _block(self, host: str) -> float:
        cooldown = _suffix_lookup(host, HOST_COOLDOWN, DEFAULT_COOLDOWN)
        self._stats(host).blocked_until = time.time() + cooldown
        return cooldown

    # -- requests --------------------------------------------------------------------------------
    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: Any = None,
        json_body: Any = None,
        cookies: dict[str, str] | None = None,
        conditional: bool = False,
        retries: int | None = None,
        ok_statuses: tuple[int, ...] = (),
        follow_redirects: bool | None = None,
    ) -> Response:
        """Send one request with identity, pacing, retries and cool-downs applied.

        Raises :class:`HTTPError` for a final status >= 400 not listed in ``ok_statuses``,
        :class:`HostBlocked` when the host refused us or is cooling down, and
        :class:`ConfigurationError` when the request cannot be identified correctly.
        ``conditional=True`` (GET only) returns ``not_modified=True`` with an empty body on 304.
        """
        host = host_of(url)
        stats = self._stats(host)
        wait = self.blocked_for(host)
        if wait > 0:
            raise HostBlocked(0, url, wait, f"{host} is cooling down for another {wait:.0f}s after a refusal")

        send_headers = {"User-Agent": self.user_agent_for(url)}
        if headers:
            send_headers.update(headers)
        cache_key = url if not params else str(httpx.URL(url, params=params))
        if conditional and method.upper() == "GET" and self.store is not None:
            cached = self.store.cache_validators(cache_key)
            if cached:
                if cached.get("etag"):
                    send_headers["If-None-Match"] = cached["etag"]
                if cached.get("last_modified"):
                    send_headers["If-Modified-Since"] = cached["last_modified"]

        max_retries = self.retries if retries is None else retries
        attempt = 0
        while True:
            attempt += 1
            await self._wait_turn(host)
            stats.requests += 1
            self.total_requests += 1
            stats.last_at = time.time()
            try:
                kwargs: dict[str, Any] = {}
                if follow_redirects is not None:
                    kwargs["follow_redirects"] = follow_redirects
                resp = await self._client.request(
                    method,
                    url,
                    params=params,
                    headers=send_headers,
                    data=data,
                    json=json_body,
                    cookies=cookies,
                    **kwargs,
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                stats.errors += 1
                stats.last_status = 0
                if attempt > max_retries:
                    raise HTTPError(0, url, f"{type(exc).__name__}: {exc}") from exc
                await self._sleep(self.backoff**attempt + random.random())
                continue

            status = resp.status_code
            stats.last_status = status
            if status == 304 and conditional:
                stats.not_modified += 1
                if self.store is not None:
                    self.store.cache_store(cache_key, None, None, changed=False)
                return Response(status, str(resp.url), resp.headers, b"", not_modified=True)

            if status in RETRY_STATUSES and attempt <= max_retries:
                stats.errors += 1
                delay = self.backoff**attempt + random.random()
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    delay = min(float(retry_after), 120.0)
                log.debug("retry %s %s in %.1fs (status %s)", method, redact_url(url), delay, status)
                await self._sleep(delay)
                continue

            if status >= 400 and status not in ok_statuses:
                stats.errors += 1
                body = resp.text[:500]
                if status in (403, 429) and not host.endswith(("discord.com", "discordapp.com")):
                    cooldown = self._block(host)
                    log.warning(
                        "%s refused the request (HTTP %s); pausing that host for %.0fs",
                        host,
                        status,
                        cooldown,
                    )
                    raise HostBlocked(status, url, cooldown, body)
                raise HTTPError(status, url, body)

            content = resp.content
            stats.bytes += len(content)
            if conditional and method.upper() == "GET" and self.store is not None and status == 200:
                self.store.cache_store(
                    cache_key, resp.headers.get("ETag"), resp.headers.get("Last-Modified"), changed=True
                )
            return Response(status, str(resp.url), resp.headers, content, encoding=resp.encoding)

    async def get(self, url: str, **kw: Any) -> Response:
        return await self.request("GET", url, **kw)

    async def post(self, url: str, **kw: Any) -> Response:
        return await self.request("POST", url, **kw)

    async def get_json(self, url: str, **kw: Any) -> Any:
        return (await self.get(url, **kw)).json()

    async def get_text(self, url: str, **kw: Any) -> str:
        return (await self.get(url, **kw)).text

    async def get_bytes(self, url: str, **kw: Any) -> bytes:
        return (await self.get(url, **kw)).content

    @property
    def cookies(self) -> httpx.Cookies:
        """The shared cookie jar (the Senate eFD session lives here)."""
        return self._client.cookies

    def snapshot(self) -> dict[str, Any]:
        return {
            "total_requests": self.total_requests,
            "hosts": {host: st.to_dict() for host, st in sorted(self.stats.items())},
        }
