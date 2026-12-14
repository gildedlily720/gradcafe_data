"""Shared async HTTP layer: polite, identified, and cheap.

Every network call a bot makes goes through :class:`Http`, which guarantees:

* **Identity by host.** sec.gov hosts get ``SEC_USER_AGENT`` (the contact declaration SEC's
  fair-access policy asks every automated client for); every other host gets a generic client
  name. The header is set on every request that leaves, from that request's own host, a redirect
  hop included. The contact address is never sent anywhere else, never quoted in an error message,
  and no sec.gov host is contacted at all until it is set.
* **Redirects stay on one site.** A redirect is followed only to the same host (or from one
  sec.gov host to another), never from https to http, never so that a POST turns into a GET, and
  at most five times; anything else is an error naming where it pointed.
* **Pacing.** Requests to one host are spaced by a per-host minimum interval (SEC allows 10
  requests/second; the default here stays well under it).
* **Conditional requests.** ``conditional=True`` replays stored ``ETag`` / ``Last-Modified``
  validators, so an unchanged index costs one small 304.
* **Bounded.** One request spends at most ``deadline`` seconds (default 120) waiting on the
  network, every attempt, redirect hop and body read together, so a server that trickles its
  answer a byte at a time cannot hold a bot; the client's own pauses (pacing, back-off, an
  honoured ``Retry-After``) do not count. A body is read to at most ``max_bytes`` (default 32 MiB,
  counted after decompression, so a small gzip bomb is caught as well); a longer one is not read
  to the end and raises :class:`BodyTooLarge`. Only one gzip or deflate layer is inflated, here and
  never by httpx; a body in any other coding, two layers included, is not decoded and raises
  :class:`UnsupportedEncoding`. A caller with a larger legitimate download passes a higher
  ``max_bytes`` (or ``deadline``) for that request. An answer whose status line has decided
  already gets less time: the start of an error page, or of the body of a redirect that is not
  followed, five seconds at most (``ERROR_PAGE_SECONDS``), the body of a redirect being followed a
  second at most (``REDIRECT_DRAIN_SECONDS``). The start of the page of an error status the caller
  takes (``ok_statuses``) gets twenty seconds (``OK_STATUS_PAGE_SECONDS``), since the caller may
  tell such answers apart by it.
* **Backing off.** 5xx and transport errors are retried with jittered exponential backoff and
  ``Retry-After``. A refusal (403 or 429) puts the host in a cool-down at once, from its status
  line and before its page is read, instead of being asked again: SEC, for one, blocks an address
  for ten minutes when it is pushed, and a 429's ``Retry-After`` lengthens the cool-down. Discord
  is the exception: its hosts are never paused, as a 429 there is a webhook's documented rate
  limit. A request that may be retried waits out its ``Retry-After``; a webhook POST is never
  repeated by this layer (``sources/discord.py`` waits the ``Retry-After``, two minutes at most,
  and posts again, up to three POSTs in all; a longer wait is left to BRIEF's own retry). Once
  the start of a refusal's page has been read, its cool-down starts again, so that it counts
  from when the caller hears of the refusal.
* **No tracking cookies from data APIs.** Polymarket's hosts (behind Cloudflare, which sets
  ``__cf_bm``) never get a cookie stored or sent back; the Senate eFD session cookies are kept.

* **No credentials in logs.** Addresses that are credentials in themselves (a Discord webhook, a
  keyed RPC endpoint) and credential-like query parameters are redacted in every log line and
  error message (:func:`redact_url`, :func:`scrub`).

Tests mock the network with ``respx``; nothing here needs the real internet.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import http.cookiejar
import json
import logging
import random
import re
import time
import zlib
from collections.abc import Awaitable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, TypeVar
from urllib.parse import unquote_plus, urlsplit

import httpx

from .config import Settings
from .store import Store

log = logging.getLogger("insiderdesk.http")
T = TypeVar("T")

# httpx logs every request URL at INFO. A Discord webhook URL *is* the credential, so those
# loggers are held at WARNING no matter how the application configures logging.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

RETRY_STATUSES = {500, 502, 503, 504}
# Hosts whose 429 is a rate limit to wait out (Discord webhooks document 429 + Retry-After as normal
# flow control). Anywhere else a 429 is a refusal: the host is paused, not asked again.
RETRY_429_SUFFIXES = ("discord.com", "discordapp.com")
# Hosts that never get a cookie stored or sent back (cookiejar block-list syntax: a leading dot
# matches every subdomain).
NO_COOKIE_DOMAINS = (".polymarket.com", "polymarket.com")
# Longest cool-down a server's Retry-After can ask for.
MAX_RETRY_AFTER_COOLDOWN = 3600.0

# Minimum seconds between requests to a host (suffix match). Deliberately conservative.
HOST_MIN_INTERVAL: dict[str, float] = {
    "sec.gov": 0.25,  # 4 requests/second across www/data/efts; SEC's published ceiling is 10
    "disclosures-clerk.house.gov": 1.0,
    "efdsearch.senate.gov": 2.0,
    # At least 0.25 s between requests to one Polymarket host; asyncio timers can wake about 1 ms
    # early, so the slot is 0.26 s.
    "polymarket.com": 0.26,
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

# Seconds one request may spend waiting on the network, every attempt, redirect hop and body read
# together (the client's own pauses do not count). Generous for the largest answer any source gives
# (legislators-historical.json, about 13.5 MB) on a slow line; a trickling server is cut off here.
DEFAULT_DEADLINE = 120.0
# Longest body read, counted after decompression. Above every source's own limit (House documents
# 20 MiB, Form 4 16 MiB), so their messages still come first, and above the largest answer seen.
DEFAULT_MAX_BYTES = 32 * 1024 * 1024
# Of an error page only the start is quoted, so only that much is read.
ERROR_BODY_BYTES = 64 * 1024
# Seconds that start may take to arrive. The status line has decided already, so a page that trickles
# holds neither the caller nor a refusal's cool-down for the rest of the deadline.
ERROR_PAGE_SECONDS = 5.0
# Seconds the start of the page of an error status listed in ok_statuses may take, within the deadline.
# Such an answer goes back to the caller, which may tell it apart by its page (two of the Senate's own
# 403 pages differ from a refusal only there), so a slow line must not cut it at five seconds.
OK_STATUS_PAGE_SECONDS = 20.0
# Seconds the body of a redirect being followed may take to drain before the next hop, and never more
# than half of what is left of the deadline; a slower one is closed unread (its connection is not
# reused) and the next hop gets the rest.
REDIRECT_DRAIN_SECONDS = 1.0

# Redirects are followed by Http.request itself, hop by hop, within one site (same_site).
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = 5
DISCORD_DOMAINS = ("discord.com", "discordapp.com")


class HTTPError(RuntimeError):
    """A request failed. ``str(exc)`` is safe to log or store. ``url`` is the raw address; ``body``
    is the start of the server's answer as :class:`Http` received it, with remembered secrets and
    the values of the cookies of that exchange blanked."""

    def __init__(self, status: int, url: str, body: str = ""):
        if host_of(url) in _SECRET_HOSTS:
            # A user-supplied endpoint (a keyed RPC node) may echo its own address or key in any
            # message, whatever its length, so nothing it said is quoted.
            shown = "the text of a custom endpoint is not shown"
        else:
            shown = repr(clip(body, 200))
        super().__init__(f"HTTP {status} for {redact_url(url)}: {shown}")
        self.status = status
        self.url = url
        self.body = body


class HostBlocked(HTTPError):
    """The host refused us (or is cooling down after a refusal). Do not retry until ``retry_at``."""

    def __init__(self, status: int, url: str, retry_in: float, body: str = ""):
        super().__init__(status, url, body)
        self.retry_in = retry_in


class DeadlineExceeded(HTTPError):
    """No complete answer within the request's deadline (the network time of every attempt and
    redirect hop together). Status 0, like any request that got no usable answer; not retried."""

    def __init__(self, url: str, deadline: float):
        super().__init__(
            0,
            url,
            f"DeadlineExceeded: no complete answer within {deadline:g} s, retries and redirects included",
        )
        self.deadline = deadline


class BodyTooLarge(HTTPError):
    """The answer is longer than the request's ``max_bytes`` (counted after decompression), so it
    was not read to the end. Status 0: there is no usable answer; not retried."""

    def __init__(self, url: str, limit: int, declared: int | None = None):
        if declared is None:
            text = (
                f"BodyTooLarge: the answer is longer than the {limit:,} bytes accepted; the rest was not read"
            )
        else:
            text = f"BodyTooLarge: the answer declares {declared:,} bytes, more than the {limit:,} accepted; not read"
        super().__init__(0, url, text)
        self.limit = limit


class UnsupportedEncoding(HTTPError):
    """The answer is compressed in a way this client does not read: two codings stacked, or one it
    never asks for (it sends ``Accept-Encoding: gzip, deflate``). It is not decoded at all. Status 0:
    there is no usable answer; not retried."""

    def __init__(self, url: str, codings: list[str]):
        super().__init__(
            0,
            url,
            f"UnsupportedEncoding: the answer is encoded as {', '.join(codings)!r}; only one gzip or deflate "
            "layer is read, so it was not decoded",
        )
        self.codings = codings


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


def _within(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def same_site(source: str, target: str) -> bool:
    """Whether a redirect from host ``source`` to host ``target`` stays on one site: the same host,
    two sec.gov hosts (one identity and one request budget), or two Discord hosts (discordapp.com is
    Discord's former name). Anywhere else a followed redirect would take the request, its body and
    its pacing to a host nobody chose."""
    source, target = source.lower(), target.lower()
    if source == target or (is_sec_host(source) and is_sec_host(target)):
        return True
    return any(_within(source, d) for d in DISCORD_DOMAINS) and any(
        _within(target, d) for d in DISCORD_DOMAINS
    )


# Query parameters whose value is a credential on one API or another. Never logged.
SECRET_PARAMS = frozenset(
    {
        "key",
        "apikey",
        "api_key",
        "api-key",
        "token",
        "access_token",
        "auth",
        "secret",
        "signature",
        "sig",
        "password",
    }
)

# Hosts on which the whole address is a credential (a keyed JSON-RPC endpoint looks like
# https://host/v2/<api key>), and the secret pieces of such addresses. Filled by hide_urls_of().
_SECRET_HOSTS: set[str] = set()
_SECRET_TEXT: set[str] = set()
_MIN_SECRET_LENGTH = 12


def remember_secret_url(url: str, *, whole: bool = False) -> None:
    """Never let the secret pieces of ``url`` (tokens, API keys) through :func:`scrub`.

    Every path segment, query value, user name and password of 12 or more characters is remembered
    (a shorter piece would blank common words out of every message). With ``whole=True`` - an
    address that is a credential in itself - the full address, its path, its query and its
    ``user:password`` part are also remembered whatever their length, so an echo of any of them is
    caught even when the key inside is short.
    """
    try:
        parts = urlsplit(url)
        username, password = parts.username, parts.password
    except ValueError:
        return
    pieces = [piece for piece in parts.path.split("/") if piece]
    for pair in parts.query.split("&"):
        pieces.append(pair.partition("=")[2])
    pieces += [piece for piece in (username, password) if piece]
    for piece in pieces:
        if len(piece) >= _MIN_SECRET_LENGTH:
            _SECRET_TEXT.add(piece)
    if whole:
        userinfo = parts.netloc.rpartition("@")[0]
        for text in (url, parts.path, parts.query, userinfo):
            if text and text != "/":
                _SECRET_TEXT.add(text)


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def remember_secret_text(text: str) -> None:
    """Never let ``text``, nor an e-mail address inside it, through :func:`scrub`, whatever their
    length. Used for the operator's SEC contact declaration, which a server could echo back."""
    text = text.strip()
    if text:
        _SECRET_TEXT.add(text)
        _SECRET_TEXT.update(_EMAIL.findall(text))


def hide_urls_of(url: str) -> None:
    """Treat every address on the host of ``url`` as a credential: logs and errors name only the host,
    and an error from that host never quotes its body (:class:`HTTPError`)."""
    host = host_of(url)
    if host:
        _SECRET_HOSTS.add(host)
        remember_secret_url(url, whole=True)


def scrub(text: str, also: Iterable[str] = ()) -> str:
    """Blank out any remembered secret that a server echoed back in an error body, and the strings
    in ``also`` (the secrets of one exchange only, such as the values of its cookies)."""
    secrets = _SECRET_TEXT.union(piece for piece in also if piece)
    # Longest first, so a remembered address is blanked whole before a piece of it is.
    for secret in sorted(secrets, key=len, reverse=True):
        if secret in text:
            text = text.replace(secret, "<redacted>")
    return text


def clip(text: str, limit: int, also: Iterable[str] = ()) -> str:
    """``text`` scrubbed, then cut to ``limit`` characters. Cutting first could leave the head of a
    secret that :func:`scrub` no longer recognises."""
    return scrub(text[: limit + 1024], also)[:limit]


_MIN_COOKIE_SECRET_LENGTH = 8


def _cookie_values(resp: httpx.Response) -> list[str]:
    """The values of the cookies a request sent and its answer set. They are the keys of a session
    and an error page may quote the request back, so they are blanked from the quoted body. Short
    values (a flag, a language) would blank common words and are left alone."""
    pairs = resp.request.headers.get("cookie", "").split(";")
    pairs += [header.split(";", 1)[0] for header in resp.headers.get_list("set-cookie")]
    values = (pair.partition("=")[2].strip().strip('"') for pair in pairs)
    return [value for value in values if len(value) >= _MIN_COOKIE_SECRET_LENGTH]


def _redact_query(query: str) -> str:
    out = []
    for pair in query.split("&"):
        name, sep, _value = pair.partition("=")
        if sep and unquote_plus(name).lower() in SECRET_PARAMS:
            out.append(f"{name}=<redacted>")
        else:
            out.append(pair)
    return "&".join(out)


def redact_url(url: str) -> str:
    """Remove credentials from a URL before it reaches a log line, an error message or the database.

    * a Discord webhook: everything after ``/webhooks/`` (the rest of the path is the token);
    * a host registered with :func:`hide_urls_of` (a user-supplied RPC endpoint normally carries
      its API key in the path): everything after the host;
    * any other URL: ``user:password@`` and the values of query parameters such as ``apikey`` or
      ``token``. A URL with none of these is returned unchanged.
    """
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unreadable url>"
    if not host:
        return url
    origin = f"{parts.scheme}://{host}{port}"
    if host in _SECRET_HOSTS:
        return f"{origin}/<redacted>"
    if host.endswith(("discord.com", "discordapp.com")) and "/webhooks/" in parts.path:
        head = parts.path.split("/webhooks/")[0]
        return f"{origin}{head}/webhooks/<redacted>"
    query = _redact_query(parts.query) if parts.query else ""
    if query == parts.query and parts.username is None and parts.password is None:
        return url
    rebuilt = origin + parts.path
    if query:
        rebuilt += "?" + query
    if parts.fragment:
        rebuilt += "#" + parts.fragment
    return rebuilt


class RequestCounter:
    """The requests sent on behalf of one piece of work (a bot's run), counted as they are sent.

    Bots of one cycle run at the same time on one :class:`Http`, so a difference of
    :attr:`Http.total_requests` taken around a run would also count the requests of the others."""

    __slots__ = ("requests",)

    def __init__(self) -> None:
        self.requests = 0


_COUNTERS: contextvars.ContextVar[tuple[RequestCounter, ...]] = contextvars.ContextVar(
    "insiderdesk_request_counters", default=()
)


@contextlib.contextmanager
def count_requests() -> Iterator[RequestCounter]:
    """Count every request sent inside the block by this task and by the tasks it starts there.
    Blocks may nest: a request counts in each block it is sent in."""
    counter = RequestCounter()
    token = _COUNTERS.set((*_COUNTERS.get(), counter))
    try:
        yield counter
    finally:
        _COUNTERS.reset(token)


def _counted() -> None:
    for counter in _COUNTERS.get():
        counter.requests += 1


class _Budget:
    """The network time one call of :meth:`Http.request` may still spend: each step that waits on
    the server (sending, the answer's headers, reading its body) runs against what is left."""

    def __init__(self, seconds: float, url: str):
        self.seconds = seconds
        self.url = url
        self.spent = 0.0

    def left(self) -> float:
        return self.seconds - self.spent

    async def run(self, step: Awaitable[T], cap: float | None = None) -> T:
        """Await ``step`` within what is left, or within ``cap`` seconds when that is less."""
        left = self.left()
        if left <= 0:
            if asyncio.iscoroutine(step):
                step.close()
            raise DeadlineExceeded(self.url, self.seconds)
        started = time.monotonic()
        try:
            return await asyncio.wait_for(step, timeout=left if cap is None else min(left, cap))
        except asyncio.TimeoutError:
            raise DeadlineExceeded(self.url, self.seconds) from None
        finally:
            self.spent += time.monotonic() - started


def _retry_after(text: str) -> float | None:
    """The seconds a ``Retry-After`` of delay seconds asks for; None for anything else (an HTTP date is
    not read). Header values are outside text: ``str.isdigit`` alone also passes digits such as '²',
    which float() refuses. float() takes any number of ASCII digits (a very long value is inf, and
    every caller caps it)."""
    text = text.strip()
    return float(text) if text.isascii() and text.isdigit() else None


# The codings this client asks for (Accept-Encoding) and inflates itself, and the zlib window of each.
# "x-gzip" is gzip under its old name (RFC 9110, section 8.4.1.3).
_INFLATED = {"gzip": zlib.MAX_WBITS | 16, "x-gzip": zlib.MAX_WBITS | 16, "deflate": zlib.MAX_WBITS}


def _codings(resp: httpx.Response) -> list[str]:
    """The content codings of ``resp`` in the order they were applied, lower-cased, without
    ``identity`` (which changes nothing) and without empty items."""
    values = (value.strip().lower() for value in resp.headers.get_list("Content-Encoding", split_commas=True))
    return [value for value in values if value not in ("", "identity")]


async def _read(
    resp: httpx.Response, limit: int, url: str, *, cut: bool = False, into: list[bytes] | None = None
) -> bytes:
    """The body of a streamed ``resp``, decompressed, with no more than ``limit`` bytes read: past
    it :class:`BodyTooLarge` is raised, or with ``cut=True`` the start is kept and the rest dropped.
    A declared ``Content-Length`` over the limit is refused before a byte is read (when the body
    is not compressed, so that the length is the size after decoding). The pieces are collected in
    ``into`` when given, so that what arrived before an error is still there.

    httpx never decodes a body here: its decoders inflate a whole network read at a time through
    every layer before anything is counted, so 1.5 KB sent as ``gzip, gzip`` became 1.6 GB in memory.
    A body is read as it came when it has no coding, through the bounded inflater below when it has
    exactly one gzip or deflate layer, and not at all otherwise (:class:`UnsupportedEncoding`)."""
    codings = _codings(resp)
    if not cut and resp.request.method != "HEAD":
        declared = resp.headers.get("Content-Length", "").strip()
        # More than 18 digits is never a real length (h11 refuses it), and int() stops at 4300 digits.
        known = declared.isascii() and declared.isdigit() and len(declared) <= 18
        if known and int(declared) > limit and not codings:
            raise BodyTooLarge(url, limit, declared=int(declared))
    chunks: list[bytes] = [] if into is None else into
    size = 0

    def keep(piece: bytes) -> bool:
        """Add ``piece``; False once the limit is reached and the rest is to be dropped."""
        nonlocal size
        if size + len(piece) > limit:
            if not cut:
                raise BodyTooLarge(url, limit)
            chunks.append(piece[: limit - size])
            return False
        chunks.append(piece)
        size += len(piece)
        return True

    if not codings:  # httpx's identity decoder passes the bytes through as they came
        async for chunk in resp.aiter_bytes():
            if not keep(chunk):
                break
        return b"".join(chunks)
    if len(codings) > 1 or codings[0] not in _INFLATED:
        async for raw in resp.aiter_raw():
            if raw:  # an empty body (a HEAD, a 204) has nothing to decode
                raise UnsupportedEncoding(url, codings)
        return b""
    # The encodings this client asks for are inflated here, never more than one byte past the limit
    # at a time: 64 KiB of gzip can hold 64 MB of zeros.
    inflater = zlib.decompressobj(_INFLATED[codings[0]])
    first = True
    async for raw in resp.aiter_raw():
        pending = raw
        while pending and not inflater.eof:  # bytes after the end of the stream are ignored, as by httpx
            try:
                piece = inflater.decompress(pending, limit - size + 1)
            except zlib.error as exc:
                if first and codings[0] == "deflate":  # some servers send deflate without its zlib header
                    inflater, first = zlib.decompressobj(-zlib.MAX_WBITS), False
                    continue
                raise httpx.DecodingError(str(exc), request=resp.request) from exc
            first = False
            pending = inflater.unconsumed_tail
            if not keep(piece):
                return b"".join(chunks)
    keep(inflater.flush())
    return b"".join(chunks)


async def _start_of(resp: httpx.Response, budget: _Budget, url: str, seconds: float) -> bytes:
    """The first :data:`ERROR_BODY_BYTES` of an answer whose status line has already decided what
    happens (an error page, a redirect), or of an error status the caller takes, as far as it arrives
    within ``seconds`` and the budget. A page that is slow, cut off, broken or encoded in a way this
    client does not read gives what came before that, or nothing: it never changes the status.
    Reading it lets the connection be used again."""
    got: list[bytes] = []
    try:
        await budget.run(_read(resp, ERROR_BODY_BYTES, url, cut=True, into=got), cap=seconds)
    except (HTTPError, httpx.TransportError, httpx.TimeoutException, httpx.DecodingError):
        pass
    return b"".join(got)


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
        except (ValueError, RecursionError) as exc:  # RecursionError: nested deeper than the parser goes
            raise HTTPError(self.status, self.url, "invalid JSON: " + clip(self.text, 200)) from exc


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
        deadline: float = DEFAULT_DEADLINE,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ):
        self.settings = settings
        self.store = store
        self.retries = retries
        self.backoff = backoff
        self.deadline = deadline  # seconds of network time per request (see request())
        self.max_bytes = max_bytes  # longest body read, after decompression
        self._sleep = sleep
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=15.0),
            follow_redirects=False,  # request() follows redirects itself, within one site
            transport=transport,
            limits=httpx.Limits(max_connections=24, max_keepalive_connections=12),
            headers={"Accept-Encoding": "gzip, deflate"},
            event_hooks={"request": [self._identify]},
        )
        # Data APIs get no cookie stored or sent back (Cloudflare's __cf_bm would otherwise link
        # every request of a run); other hosts keep the standard policy.
        self._client.cookies.jar.set_policy(
            http.cookiejar.DefaultCookiePolicy(blocked_domains=list(NO_COOKIE_DOMAINS))
        )
        self._locks: dict[str, asyncio.Lock] = {}
        self._next_slot: dict[str, float] = {}
        self.stats: dict[str, HostStats] = {}
        self.total_requests = 0
        # Addresses that are credentials in themselves never reach a log line or an error message.
        if settings.discord_webhook_url:
            remember_secret_url(settings.discord_webhook_url)
        if settings.polygon_rpc_mode == "custom":
            hide_urls_of(settings.polygon_rpc_url)
        if settings.sec_contact_declared:
            remember_secret_text(settings.sec_user_agent)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Http:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # -- identity --------------------------------------------------------------------------------
    async def _identify(self, request: httpx.Request) -> None:
        """Set the User-Agent of every request that leaves, a redirect hop included, from its own
        host (raises ConfigurationError for a sec.gov host without a contact)."""
        request.headers["User-Agent"] = self.user_agent_for(str(request.url))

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

    def _block(self, host: str, at_least: float = 0.0) -> float:
        """Pause ``host`` for its cool-down from now, or for ``at_least`` when that is longer; a pause
        already running that ends later is kept. Returns the seconds until it may be asked again."""
        cooldown = max(_suffix_lookup(host, HOST_COOLDOWN, DEFAULT_COOLDOWN), at_least)
        now, stats = time.time(), self._stats(host)
        if stats.blocked_until > now + cooldown:
            return stats.blocked_until - now
        stats.blocked_until = now + cooldown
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
        max_bytes: int | None = None,
        deadline: float | None = None,
    ) -> Response:
        """Send one request with identity, pacing, retries and cool-downs applied.

        Raises :class:`HTTPError` for a final status >= 400 not listed in ``ok_statuses``,
        :class:`HostBlocked` when the host refused us or is cooling down, and
        :class:`ConfigurationError` when the request cannot be identified correctly.
        ``conditional=True`` (GET only) returns ``not_modified=True`` with an empty body on 304.
        Redirects are followed within one site (:func:`same_site`), never from https to http and
        never when the method would change (a POST answered with 301, 302 or 303); such a redirect,
        or a sixth one, raises :class:`HTTPError`. ``follow_redirects=False`` returns the redirect
        itself; like any 3xx that comes back, it is answered by its status line and ``Location``, and
        its ``content`` is only the start of its body, read like an error page.

        Every attempt, redirect hop and body read of the call share one ``deadline`` (seconds of
        waiting on the network, default :attr:`deadline`); when it runs out the request is abandoned
        with :class:`DeadlineExceeded`. A body longer than ``max_bytes`` (default :attr:`max_bytes`)
        once decompressed raises :class:`BodyTooLarge` without being read to the end, and a body in
        any coding but one gzip or deflate layer raises :class:`UnsupportedEncoding` without being
        decoded. None of them is retried; all are :class:`HTTPError` with status 0. An error status
        is decided by its status line: the start of its page is quoted when it arrives in time, and
        a page that does not (slow, cut off, unreadable) leaves the body empty, not the outcome.
        "In time" is :data:`ERROR_PAGE_SECONDS` at most, and an error status listed in
        ``ok_statuses`` is returned with that start (:data:`ERROR_BODY_BYTES` at most) as its
        ``content``, so the caller always gets the status. As the caller may judge such an answer by
        its page, that page gets :data:`OK_STATUS_PAGE_SECONDS`.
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
        limit = self.max_bytes if max_bytes is None else max_bytes
        budget = _Budget(self.deadline if deadline is None else deadline, url)
        attempt = 0
        while True:
            attempt += 1
            await self._wait_turn(host)
            stats.requests += 1
            self.total_requests += 1
            _counted()
            stats.last_at = time.time()
            resp: httpx.Response | None = None
            try:
                request = self._client.build_request(
                    method,
                    url,
                    params=params,
                    headers=send_headers,
                    data=data,
                    json=json_body,
                    cookies=cookies,
                )
                resp = await budget.run(self._client.send(request, stream=True))
                hops = 0
                while follow_redirects is not False and resp.next_request is not None:
                    hop = resp.next_request
                    to_host = (hop.url.host or "").lower()
                    refusal = ""
                    if not same_site(host, to_host):
                        refusal = f"it leaves {host}"
                    elif resp.url.scheme == "https" and hop.url.scheme != "https":
                        refusal = "it drops https"
                    elif hop.method != method.upper():
                        refusal = f"it would turn the {method.upper()} into a {hop.method}"
                    elif hops == MAX_REDIRECTS:
                        refusal = f"it is redirect number {MAX_REDIRECTS + 1}"
                    if refusal:
                        stats.errors += 1
                        raise HTTPError(
                            resp.status_code,
                            url,
                            f"a redirect to {redact_url(str(hop.url))} is not followed: {refusal}",
                        )
                    # Read, so that the connection goes back to the pool; a slow body is left unread.
                    await _start_of(resp, budget, url, min(REDIRECT_DRAIN_SECONDS, budget.left() / 2))
                    await resp.aclose()
                    hops += 1
                    await self._wait_turn(to_host)
                    stats.requests += 1
                    self.total_requests += 1
                    _counted()
                    resp = await budget.run(self._client.send(hop, stream=True))

                status = resp.status_code
                stats.last_status = status
                if status == 304 and conditional:
                    stats.not_modified += 1
                    if self.store is not None:
                        self.store.cache_store(cache_key, None, None, changed=False)
                    return Response(status, str(resp.url), resp.headers, b"", not_modified=True)

                asked = _retry_after(resp.headers.get("Retry-After", ""))
                waits_out_429 = status == 429 and host.endswith(RETRY_429_SUFFIXES)
                if (status in RETRY_STATUSES or waits_out_429) and attempt <= max_retries:
                    stats.errors += 1
                    await resp.aclose()
                    delay = self.backoff**attempt + random.random()
                    if asked is not None:
                        delay = min(asked, 120.0)
                    log.debug("retry %s %s in %.1fs (status %s)", method, redact_url(url), delay, status)
                    await self._sleep(delay)
                    continue

                if status >= 400 and status not in ok_statuses:
                    stats.errors += 1
                    refused = status in (403, 429) and not host.endswith(DISCORD_DOMAINS)
                    if refused:  # decided by the status line: a slow or broken page cannot skip the pause
                        wanted = asked if status == 429 and asked is not None else 0.0
                        pause = min(wanted, MAX_RETRY_AFTER_COOLDOWN)
                        cooldown = self._block(host, at_least=pause)
                        log.warning(
                            "%s refused the request (HTTP %s); pausing that host for %.0fs",
                            host,
                            status,
                            cooldown,
                        )
                    head = await _start_of(resp, budget, url, ERROR_PAGE_SECONDS)
                    text = head.decode(resp.encoding or "utf-8", errors="replace")
                    body = clip(text, 500, also=_cookie_values(resp))
                    if refused:  # started again: the pause counts from when the caller hears of the refusal
                        raise HostBlocked(status, url, self._block(host, at_least=pause), body)
                    raise HTTPError(status, url, body)

                if status >= 400:  # listed in ok_statuses: the caller decides, perhaps by the page
                    content = await _start_of(resp, budget, url, OK_STATUS_PAGE_SECONDS)
                elif status >= 300:  # a redirect not followed: its status and Location are the answer
                    content = await _start_of(resp, budget, url, ERROR_PAGE_SECONDS)
                else:
                    content = await budget.run(_read(resp, limit, url))
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                stats.errors += 1
                stats.last_status = 0
                if attempt > max_retries or budget.left() <= 0:
                    raise HTTPError(0, url, f"{type(exc).__name__}: {exc}") from exc
                if resp is not None:
                    await resp.aclose()
                await self._sleep(self.backoff**attempt + random.random())
                continue
            except (DeadlineExceeded, BodyTooLarge, UnsupportedEncoding) as exc:
                stats.errors += 1
                if isinstance(exc, DeadlineExceeded):
                    stats.last_status = 0
                log.debug("%s %s abandoned: %s", method, redact_url(url), exc.body)
                raise
            finally:
                if resp is not None:
                    await resp.aclose()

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
